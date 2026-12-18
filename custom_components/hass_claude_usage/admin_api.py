"""Client and parser for the Admin API's Usage and Cost Analytics endpoints.

Kept free of Home Assistant imports so the parser can be unit tested on its own.

Docs: https://platform.claude.com/docs/en/manage-claude/usage-cost-analytics-api

- Rows come back as ``{starting_at, ending_at, group, usage | cost}``; with
  ``group_by[]=api_key_id`` each row's ``group.api_key_id`` is the key, or
  null for usage no API key authenticated (Console, Claude Code sign-in
  without a key, Workload Identity Federation).
- ``cost.amount`` is a decimal string in cents with six decimals:
  ``"41280.000000"`` is $412.80.
- Without ``time_bucket_width`` both ends of the range are rounded down to the
  hour, a request spans at most 31 days, and data lags 4-24 hours behind
  (``data_refreshed_at``).
- Pages: ``has_more`` / ``next_page`` (passed back as ``page``). A cursor can
  expire when the data refreshes (HTTP 410); paging then restarts.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp

from .const import ADMIN_ANALYTICS_BETA, ADMIN_API_BASE, ADMIN_API_VERSION

_LOGGER = logging.getLogger(__name__)

NO_KEY = "no_api_key"
NO_KEY_NAME = "No API key"
PAGE_LIMIT = 1000
MAX_PAGES = 50


class AdminApiError(Exception):
    """Any failure talking to the Admin API."""


class AdminApiAuthError(AdminApiError):
    """The key was rejected (401: invalid, revoked or expired)."""


class AdminApiPermissionError(AdminApiError):
    """The key is valid but lacks admin rights or org access (403)."""


class AdminApiRateLimited(AdminApiError):
    """HTTP 429. ``retry_after`` is in seconds."""

    def __init__(self, retry_after: float) -> None:
        super().__init__(f"Rate limited, retry after {retry_after:.0f}s")
        self.retry_after = retry_after


class _CursorExpired(AdminApiError):
    """HTTP 410 on a page cursor."""


MAX_RETRY_AFTER = 24 * 3600


def retry_after_seconds(value: str | None, default: float = 60) -> float:
    """Parse a Retry-After header (seconds or HTTP date), bounded to 1 s..1 day.

    Unbounded, a huge value overflowed timedelta in the coordinator's 429
    handler, which then skipped the backoff.
    """
    if not value:
        return default
    try:
        delay = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
            delay = when.timestamp() - time.time()
        except (TypeError, ValueError, OverflowError):
            return default
    if not math.isfinite(delay):
        return default
    return min(max(1.0, delay), MAX_RETRY_AFTER)


def cents_to_usd(amount: Any) -> float:
    """Convert a cents decimal string ("41280.000000") to US dollars (412.8)."""
    if amount is None:
        return 0.0
    try:
        return float(Decimal(str(amount)) / 100)
    except (InvalidOperation, ValueError):
        return 0.0


def _key_of(row: dict[str, Any]) -> str:
    return ((row.get("group") or {}).get("api_key_id")) or NO_KEY


def _int(value: Any) -> int:
    return int(value) if isinstance(value, int | float) else 0


def sum_cost_rows(rows: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """Total cost rows per api_key_id: {key: {cost_usd, list_cost_usd, requests}}."""
    out: dict[str, dict[str, float]] = {}
    for row in rows:
        cost = row.get("cost") or {}
        bucket = out.setdefault(
            _key_of(row), {"cost_usd": 0.0, "list_cost_usd": 0.0, "requests": 0}
        )
        bucket["cost_usd"] += cents_to_usd(cost.get("amount"))
        bucket["list_cost_usd"] += cents_to_usd(cost.get("list_amount"))
        bucket["requests"] += _int(cost.get("requests"))
    return out


def sum_usage_rows(rows: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Total usage rows per api_key_id.

    ``input_tokens`` is uncached input plus cache creation (both 5m and 1h
    writes); cache reads are kept separate because they are billed far lower.
    """
    out: dict[str, dict[str, int]] = {}
    for row in rows:
        usage = row.get("usage") or {}
        cache_creation = usage.get("cache_creation") or {}
        created = _int(cache_creation.get("ephemeral_5m_input_tokens")) + _int(
            cache_creation.get("ephemeral_1h_input_tokens")
        )
        uncached = _int(usage.get("uncached_input_tokens"))
        bucket = out.setdefault(
            _key_of(row),
            {
                "input_tokens": 0,
                "uncached_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "requests": 0,
                "web_search_requests": 0,
            },
        )
        bucket["input_tokens"] += uncached + created
        bucket["uncached_input_tokens"] += uncached
        bucket["cache_creation_input_tokens"] += created
        bucket["cache_read_input_tokens"] += _int(usage.get("cache_read_input_tokens"))
        bucket["output_tokens"] += _int(usage.get("output_tokens"))
        bucket["total_tokens"] += _int(usage.get("total_tokens"))
        bucket["requests"] += _int(usage.get("requests"))
        bucket["web_search_requests"] += _int(
            (usage.get("server_tool_use") or {}).get("web_search_requests")
        )
    return out


def key_metadata(key: dict[str, Any], workspaces: dict[str, str]) -> dict[str, Any]:
    """Non-secret metadata for one List API Keys entry.

    ``partial_key_hint`` is deliberately left out: no part of a key is exposed.
    """
    scope = key.get("scope") or {}
    workspace_id = scope.get("workspace_id") if scope.get("type") == "workspace" else None
    created_by = key.get("created_by") or {}
    return {
        "name": key.get("name") or key.get("id"),
        "status": key.get("status"),
        "key_type": key.get("key_type"),
        "scope": scope.get("type"),
        "workspace_id": workspace_id,
        "workspace_name": workspaces.get(workspace_id) if workspace_id else None,
        "created_at": key.get("created_at"),
        "expires_at": key.get("expires_at"),
        "created_by_type": created_by.get("type"),
        "created_by_id": created_by.get("id"),
    }


def month_start(now: datetime) -> datetime:
    """First instant of the current UTC month."""
    now = now.astimezone(UTC)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def day_start(now: datetime) -> datetime:
    """First instant of the current UTC day."""
    now = now.astimezone(UTC)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _has_whole_hour(start: datetime, now: datetime) -> bool:
    """The API rounds both ends down to the hour; an empty range would 400."""
    hour = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    return hour > start


@dataclass
class AdminReport:
    """Everything the sensors need, computed once per poll."""

    organization: dict[str, Any]
    keys: dict[str, dict[str, Any]]
    org: dict[str, Any]
    month_start: str
    day_start: str
    data_refreshed_at: str | None


def build_report(
    *,
    organization: dict[str, Any],
    api_keys: list[dict[str, Any]],
    workspaces: list[dict[str, Any]],
    cost_mtd: list[dict[str, Any]],
    usage_mtd: list[dict[str, Any]],
    cost_today: list[dict[str, Any]],
    now: datetime,
    data_refreshed_at: str | None,
) -> AdminReport:
    """Join the List API Keys result with the per-key cost and usage rows.

    A key gets an entry when it is active or has any usage or cost this month.
    Archived, inactive and expired keys with nothing this month are skipped so
    an org with a long key history doesn't get hundreds of idle sensors.
    Usage without an API key is reported under ``NO_KEY``.
    """
    ws_names = {w["id"]: w.get("name") or w["id"] for w in workspaces if w.get("id")}
    costs = sum_cost_rows(cost_mtd)
    usage = sum_usage_rows(usage_mtd)
    today = sum_cost_rows(cost_today)
    listed = {k["id"]: k for k in api_keys if isinstance(k, dict) and k.get("id")}

    ids = {kid for kid, k in listed.items() if k.get("status") == "active"}
    ids |= set(costs) | set(usage) | set(today)

    keys: dict[str, dict[str, Any]] = {}
    for kid in ids:
        if kid == NO_KEY:
            meta: dict[str, Any] = {"name": NO_KEY_NAME}
        elif kid in listed:
            meta = key_metadata(listed[kid], ws_names)
        else:
            # Usage from a key List API Keys no longer returns (e.g. deleted).
            meta = {"name": kid, "status": "unknown"}
        u = usage.get(kid, {})
        c = costs.get(kid, {})
        keys[kid] = {
            **meta,
            "api_key_id": None if kid == NO_KEY else kid,
            "cost_mtd": round(c.get("cost_usd", 0.0), 6),
            "list_cost_mtd": round(c.get("list_cost_usd", 0.0), 6),
            "cost_today": round(today.get(kid, {}).get("cost_usd", 0.0), 6),
            "requests_mtd": int(u.get("requests") or c.get("requests") or 0),
            "input_tokens_mtd": u.get("input_tokens", 0),
            "uncached_input_tokens_mtd": u.get("uncached_input_tokens", 0),
            "cache_creation_input_tokens_mtd": u.get("cache_creation_input_tokens", 0),
            "cache_read_input_tokens_mtd": u.get("cache_read_input_tokens", 0),
            "output_tokens_mtd": u.get("output_tokens", 0),
            "total_tokens_mtd": u.get("total_tokens", 0),
            "web_search_requests_mtd": u.get("web_search_requests", 0),
        }

    org = {
        "cost_mtd": round(sum(c["cost_usd"] for c in costs.values()), 6),
        "list_cost_mtd": round(sum(c["list_cost_usd"] for c in costs.values()), 6),
        "cost_today": round(sum(c["cost_usd"] for c in today.values()), 6),
        "requests_mtd": sum(u["requests"] for u in usage.values()),
        "input_tokens_mtd": sum(u["input_tokens"] for u in usage.values()),
        "cache_read_input_tokens_mtd": sum(u["cache_read_input_tokens"] for u in usage.values()),
        "output_tokens_mtd": sum(u["output_tokens"] for u in usage.values()),
        "api_key_count": len(listed),
        "active_api_key_count": sum(1 for k in listed.values() if k.get("status") == "active"),
        "workspace_count": len(ws_names),
    }
    return AdminReport(
        organization=organization,
        keys=keys,
        org=org,
        month_start=_iso(month_start(now)),
        day_start=_iso(day_start(now)),
        data_refreshed_at=data_refreshed_at,
    )


def _new_cursor(cursor: Any, seen: set[str], what: str) -> bool:
    """True for a usable cursor not seen before in this listing.

    A cursor that comes back again would re-read (and double count) the same
    page until MAX_PAGES; stop instead.
    """
    if not cursor or not isinstance(cursor, str):
        return False
    if cursor in seen:
        _LOGGER.warning("Stopped paging %s: the API repeated a page cursor", what)
        return False
    seen.add(cursor)
    return True


class AdminApiClient:
    """Minimal async client for the endpoints this integration reads."""

    def __init__(self, session: aiohttp.ClientSession, api_key: str, user_agent: str) -> None:
        self._session = session
        self._api_key = api_key
        self._user_agent = user_agent

    def _headers(self, analytics: bool) -> dict[str, str]:
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": ADMIN_API_VERSION,
            "User-Agent": self._user_agent,
        }
        if analytics:
            headers["anthropic-beta"] = ADMIN_ANALYTICS_BETA
        return headers

    async def _get(
        self, path: str, params: list[tuple[str, str]], analytics: bool = False
    ) -> dict[str, Any]:
        try:
            async with self._session.get(
                f"{ADMIN_API_BASE}{path}",
                params=params,
                headers=self._headers(analytics),
                timeout=aiohttp.ClientTimeout(total=30),
                # aiohttp keeps custom headers like x-api-key on a redirect to
                # another host; never send the Admin key anywhere else.
                allow_redirects=False,
            ) as resp:
                if resp.status == 401:
                    raise AdminApiAuthError("The Admin API key was rejected (401)")
                if resp.status == 403:
                    raise AdminApiPermissionError("The key has no admin access (403)")
                if resp.status == 429:
                    raise AdminApiRateLimited(retry_after_seconds(resp.headers.get("retry-after")))
                if resp.status == 410:
                    raise _CursorExpired("Page cursor expired (410)")
                if resp.status >= 300:
                    raise AdminApiError(f"{path} returned HTTP {resp.status}")
                data = await resp.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            # Never include the exception text: it can echo request headers.
            raise AdminApiError(f"{path} request failed: {type(err).__name__}") from None
        if not isinstance(data, dict):
            raise AdminApiError(f"{path} returned an unexpected body")
        return data

    async def get_organization(self) -> dict[str, Any]:
        """GET /v1/organizations/me -> {type, id, name}."""
        return await self._get("/v1/organizations/me", [])

    async def _list_by_id(self, path: str, params: list[tuple[str, str]]) -> list[dict[str, Any]]:
        """Page through a list endpoint that uses has_more / last_id / after_id."""
        items: list[dict[str, Any]] = []
        after: str | None = None
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            page_params = [*params, ("limit", str(PAGE_LIMIT))]
            if after:
                page_params.append(("after_id", after))
            body = await self._get(path, page_params)
            items.extend(x for x in body.get("data") or [] if isinstance(x, dict))
            after = body.get("last_id")
            if not body.get("has_more") or not _new_cursor(after, seen, path):
                break
        return items

    async def list_api_keys(self) -> list[dict[str, Any]]:
        """GET /v1/organizations/api_keys, every status."""
        return await self._list_by_id("/v1/organizations/api_keys", [])

    async def list_workspaces(self) -> list[dict[str, Any]]:
        """GET /v1/organizations/workspaces including the default workspace."""
        return await self._list_by_id("/v1/organizations/workspaces", [("include_default", "true")])

    async def analytics(
        self, endpoint: str, starting_at: datetime, extra: list[tuple[str, str]] | None = None
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Fetch every row of /v1/organizations/analytics/{endpoint} grouped by API key.

        Returns (rows, data_refreshed_at). Restarts once from page one if a
        cursor expires mid-way (HTTP 410).
        """
        base = [
            ("starting_at", _iso(starting_at)),
            ("group_by[]", "api_key_id"),
            ("limit", str(PAGE_LIMIT)),
            *(extra or []),
        ]
        for _attempt in range(2):
            rows: list[dict[str, Any]] = []
            refreshed: str | None = None
            page: str | None = None
            seen: set[str] = set()
            try:
                for _ in range(MAX_PAGES):
                    params = [*base, ("page", page)] if page else base
                    body = await self._get(
                        f"/v1/organizations/analytics/{endpoint}", params, analytics=True
                    )
                    rows.extend(r for r in body.get("data") or [] if isinstance(r, dict))
                    refreshed = body.get("data_refreshed_at") or refreshed
                    page = body.get("next_page")
                    if not body.get("has_more") or not _new_cursor(page, seen, endpoint):
                        return rows, refreshed
                _LOGGER.warning("Stopped paging %s after %s pages", endpoint, MAX_PAGES)
                return rows, refreshed
            except _CursorExpired:
                _LOGGER.debug("Cursor expired while paging %s; restarting", endpoint)
        raise AdminApiError(f"{endpoint}: page cursor kept expiring")

    async def validate(self, now: datetime | None = None) -> dict[str, Any]:
        """Cheap check used by the config flow: org info plus a one-row analytics call."""
        organization = await self.get_organization()
        now = now or datetime.now(UTC)
        start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
        await self._get(
            "/v1/organizations/analytics/cost",
            [("starting_at", _iso(start)), ("limit", "1")],
            analytics=True,
        )
        return organization

    async def fetch_report(self, now: datetime) -> AdminReport:
        """Fetch keys, workspaces, month-to-date cost and usage, and today's cost."""
        organization = await self.get_organization()
        api_keys = await self.list_api_keys()
        try:
            workspaces = await self.list_workspaces()
        except AdminApiPermissionError:
            workspaces = []

        m_start, d_start = month_start(now), day_start(now)
        cost_mtd: list[dict[str, Any]] = []
        usage_mtd: list[dict[str, Any]] = []
        cost_today: list[dict[str, Any]] = []
        refreshed: list[str] = []
        if _has_whole_hour(m_start, now):
            cost_mtd, r1 = await self.analytics("cost", m_start)
            usage_mtd, r2 = await self.analytics("usage", m_start)
            refreshed += [r for r in (r1, r2) if r]
        if _has_whole_hour(d_start, now):
            cost_today, r3 = await self.analytics("cost", d_start)
            refreshed += [r for r in (r3,) if r]

        return build_report(
            organization=organization,
            api_keys=api_keys,
            workspaces=workspaces,
            cost_mtd=cost_mtd,
            usage_mtd=usage_mtd,
            cost_today=cost_today,
            now=now,
            data_refreshed_at=min(refreshed) if refreshed else None,
        )
