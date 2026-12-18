"""Admin API client and parser, against mocked HTTP responses (no Home Assistant needed)."""

import asyncio
import importlib
import sys
import types
from datetime import UTC, datetime
from pathlib import Path

import pytest

COMPONENT_DIR = Path(__file__).parent.parent / "custom_components" / "hass_claude_usage"


def _load_admin_api():
    # Import admin_api.py and const.py without running the package __init__.
    pkg = types.ModuleType("_hcu_admin")
    pkg.__path__ = [str(COMPONENT_DIR)]
    sys.modules["_hcu_admin"] = pkg
    return importlib.import_module("_hcu_admin.admin_api")


api = _load_admin_api()

NOW = datetime(2026, 12, 18, 15, 30, tzinfo=UTC)


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    async def json(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class FakeSession:
    """Routes GETs by path to a list of queued responses (or one sticky response)."""

    def __init__(self, routes):
        self.routes = {k: list(v) if isinstance(v, list) else v for k, v in routes.items()}
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None, allow_redirects=True):
        path = url.replace(api.ADMIN_API_BASE, "")
        self.calls.append(
            {
                "path": path,
                "params": list(params or []),
                "headers": headers,
                "allow_redirects": allow_redirects,
            }
        )
        route = self.routes[path]
        if isinstance(route, list):
            return route.pop(0)
        return route


def client(session):
    return api.AdminApiClient(session, "sk-ant-admin01-test", "hass-claude-usage/test")


def run(coro):
    return asyncio.run(coro)


def cost_row(key_id, amount, requests=1, list_amount=None):
    return {
        "starting_at": "2026-12-01T00:00:00Z",
        "ending_at": "2026-12-18T15:00:00Z",
        "group": {"api_key_id": key_id, "model": None},
        "cost": {
            "currency": "USD",
            "amount": amount,
            "list_amount": list_amount or amount,
            "requests": requests,
        },
    }


def usage_row(key_id, uncached=0, c5m=0, c1h=0, read=0, out=0, requests=0, web=0):
    return {
        "starting_at": "2026-12-01T00:00:00Z",
        "ending_at": "2026-12-18T15:00:00Z",
        "group": {"api_key_id": key_id},
        "usage": {
            "uncached_input_tokens": uncached,
            "cache_creation": {"ephemeral_5m_input_tokens": c5m, "ephemeral_1h_input_tokens": c1h},
            "cache_read_input_tokens": read,
            "output_tokens": out,
            "total_tokens": uncached + c5m + c1h + read + out,
            "server_tool_use": {"web_search_requests": web},
            "requests": requests,
        },
    }


def page(rows, next_page=None, refreshed="2026-12-18T12:00:00Z"):
    return FakeResponse(
        body={
            "data": rows,
            "has_more": next_page is not None,
            "next_page": next_page,
            "data_refreshed_at": refreshed,
        }
    )


def key(kid, name, status="active", **extra):
    return {
        "type": "api_key",
        "id": kid,
        "name": name,
        "status": status,
        "created_at": "2026-11-01T10:00:00Z",
        "created_by": {"type": "user", "id": "user_01"},
        "expires_at": None,
        "key_type": "user",
        "partial_key_hint": "sk-ant-api03-R2D...igAA",
        "principal": None,
        "scope": {"type": "workspace", "workspace_id": "wrkspc_01"},
        **extra,
    }


# --- cents -> USD ---------------------------------------------------------


def test_cents_to_usd():
    assert api.cents_to_usd("41280.000000") == 412.8
    assert api.cents_to_usd("1.234567") == pytest.approx(0.01234567)
    assert api.cents_to_usd("0.000000") == 0.0
    assert api.cents_to_usd(None) == 0.0
    assert api.cents_to_usd("garbage") == 0.0


def test_cost_rows_sum_per_key_in_dollars():
    out = api.sum_cost_rows(
        [cost_row("apikey_a", "150.500000", 3), cost_row("apikey_a", "49.500000", 2)]
    )
    assert out["apikey_a"]["cost_usd"] == pytest.approx(2.0)
    assert out["apikey_a"]["requests"] == 5


# --- usage ----------------------------------------------------------------


def test_input_tokens_include_cache_creation_but_not_reads():
    out = api.sum_usage_rows([usage_row("apikey_a", uncached=100, c5m=20, c1h=5, read=1000, out=7)])
    a = out["apikey_a"]
    assert a["input_tokens"] == 125
    assert a["cache_creation_input_tokens"] == 25
    assert a["cache_read_input_tokens"] == 1000
    assert a["output_tokens"] == 7


def test_null_api_key_id_is_reported_as_no_key():
    report = api.build_report(
        organization={"id": "org", "name": "Acme"},
        api_keys=[],
        workspaces=[],
        cost_mtd=[cost_row(None, "1000.000000", 4)],
        usage_mtd=[usage_row(None, uncached=10, out=2, requests=4)],
        cost_today=[],
        now=NOW,
        data_refreshed_at=None,
    )
    assert set(report.keys) == {api.NO_KEY}
    no_key = report.keys[api.NO_KEY]
    assert no_key["name"] == "No API key"
    assert no_key["api_key_id"] is None
    assert no_key["cost_mtd"] == 10.0
    assert report.org["cost_mtd"] == 10.0


def test_keys_without_usage():
    report = api.build_report(
        organization={"id": "org", "name": "Acme"},
        api_keys=[
            key("apikey_idle", "Idle but active"),
            key("apikey_old", "Archived, nothing this month", status="archived"),
            key("apikey_arch_used", "Archived, used this month", status="archived"),
        ],
        workspaces=[{"id": "wrkspc_01", "name": "Home"}],
        cost_mtd=[cost_row("apikey_arch_used", "25.000000")],
        usage_mtd=[],
        cost_today=[],
        now=NOW,
        data_refreshed_at="2026-12-18T12:00:00Z",
    )
    assert set(report.keys) == {"apikey_idle", "apikey_arch_used"}
    idle = report.keys["apikey_idle"]
    assert idle["cost_mtd"] == 0.0
    assert idle["cost_today"] == 0.0
    assert idle["input_tokens_mtd"] == 0
    assert idle["output_tokens_mtd"] == 0
    assert idle["workspace_name"] == "Home"
    assert report.keys["apikey_arch_used"]["cost_mtd"] == 0.25
    assert report.org["api_key_count"] == 3
    assert report.org["active_api_key_count"] == 1


def test_key_metadata_never_includes_any_part_of_the_key():
    meta = api.key_metadata(key("apikey_a", "HA"), {})
    assert "partial_key_hint" not in meta
    assert not any("sk-ant" in str(v) for v in meta.values())


def test_periods_are_utc_month_and_day():
    report = api.build_report(
        organization={},
        api_keys=[],
        workspaces=[],
        cost_mtd=[],
        usage_mtd=[],
        cost_today=[],
        now=datetime(2026, 12, 18, 23, 30, tzinfo=UTC),
        data_refreshed_at=None,
    )
    assert report.month_start == "2026-12-01T00:00:00Z"
    assert report.day_start == "2026-12-18T00:00:00Z"


# --- HTTP: pagination, headers, errors ------------------------------------


def test_analytics_follows_next_page():
    session = FakeSession(
        {
            "/v1/organizations/analytics/cost": [
                page([cost_row("apikey_a", "100.000000")], next_page="page_2"),
                page([cost_row("apikey_b", "200.000000")], refreshed="2026-12-18T13:00:00Z"),
            ]
        }
    )
    rows, refreshed = run(client(session).analytics("cost", api.month_start(NOW)))
    assert [r["group"]["api_key_id"] for r in rows] == ["apikey_a", "apikey_b"]
    assert refreshed == "2026-12-18T13:00:00Z"
    first, second = session.calls
    assert ("page", "page_2") not in first["params"]
    assert ("page", "page_2") in second["params"]
    assert ("group_by[]", "api_key_id") in second["params"]
    assert ("starting_at", "2026-12-01T00:00:00Z") in second["params"]


def test_expired_cursor_restarts_from_the_first_page():
    session = FakeSession(
        {
            "/v1/organizations/analytics/usage": [
                page([usage_row("apikey_a", out=1)], next_page="page_2"),
                FakeResponse(410, {"error": {"type": "not_found_error"}}),
                page([usage_row("apikey_a", out=1)], next_page="page_2b"),
                page([usage_row("apikey_b", out=2)]),
            ]
        }
    )
    rows, _ = run(client(session).analytics("usage", api.month_start(NOW)))
    assert len(rows) == 2
    assert all(("page", "page_2") not in c["params"] for c in session.calls[2:3])


def test_list_api_keys_pages_with_after_id():
    session = FakeSession(
        {
            "/v1/organizations/api_keys": [
                FakeResponse(
                    body={"data": [key("apikey_a", "A")], "has_more": True, "last_id": "apikey_a"}
                ),
                FakeResponse(
                    body={"data": [key("apikey_b", "B")], "has_more": False, "last_id": "apikey_b"}
                ),
            ]
        }
    )
    keys = run(client(session).list_api_keys())
    assert [k["id"] for k in keys] == ["apikey_a", "apikey_b"]
    assert ("after_id", "apikey_a") in session.calls[1]["params"]


@pytest.mark.parametrize(
    ("status", "exc"),
    [(401, "AdminApiAuthError"), (403, "AdminApiPermissionError"), (500, "AdminApiError")],
)
def test_error_statuses(status, exc):
    session = FakeSession({"/v1/organizations/me": FakeResponse(status, {"error": {}})})
    with pytest.raises(getattr(api, exc)):
        run(client(session).get_organization())


def test_rate_limit_carries_retry_after():
    session = FakeSession(
        {"/v1/organizations/me": FakeResponse(429, {}, headers={"retry-after": "120"})}
    )
    with pytest.raises(api.AdminApiRateLimited) as raised:
        run(client(session).get_organization())
    assert raised.value.retry_after == 120


def test_transport_error_message_does_not_echo_the_key():
    class Boom:
        def get(self, *a, **k):
            raise api.aiohttp.ClientError("x-api-key: sk-ant-admin01-test")

    with pytest.raises(api.AdminApiError) as raised:
        run(client(Boom()).get_organization())
    assert "sk-ant" not in str(raised.value)


def _report_session(cost_mtd, usage_mtd, cost_today):
    return FakeSession(
        {
            "/v1/organizations/me": FakeResponse(
                body={"type": "organization", "id": "org-uuid", "name": "Acme"}
            ),
            "/v1/organizations/api_keys": FakeResponse(
                body={"data": [key("apikey_a", "Home Assistant")], "has_more": False}
            ),
            "/v1/organizations/workspaces": FakeResponse(
                body={"data": [{"id": "wrkspc_01", "name": "Default"}], "has_more": False}
            ),
            "/v1/organizations/analytics/cost": [cost_mtd, cost_today],
            "/v1/organizations/analytics/usage": [usage_mtd],
        }
    )


def test_fetch_report_end_to_end():
    session = _report_session(
        page([cost_row("apikey_a", "1234.500000", 9), cost_row(None, "100.000000", 1)]),
        page([usage_row("apikey_a", uncached=1000, c5m=100, read=5000, out=300, requests=9)]),
        page([cost_row("apikey_a", "50.000000", 1)]),
    )
    report = run(client(session).fetch_report(NOW))

    a = report.keys["apikey_a"]
    assert a["name"] == "Home Assistant"
    assert a["cost_mtd"] == pytest.approx(12.345)
    assert a["cost_today"] == 0.5
    assert a["input_tokens_mtd"] == 1100
    assert a["cache_read_input_tokens_mtd"] == 5000
    assert a["output_tokens_mtd"] == 300
    assert a["requests_mtd"] == 9
    assert report.org["cost_mtd"] == pytest.approx(13.345)
    assert report.org["cost_today"] == 0.5
    assert report.data_refreshed_at == "2026-12-18T12:00:00Z"

    analytics = [c for c in session.calls if "/analytics/" in c["path"]]
    starts = [dict(c["params"])["starting_at"] for c in analytics]
    assert starts == ["2026-12-01T00:00:00Z", "2026-12-01T00:00:00Z", "2026-12-18T00:00:00Z"]
    for call in session.calls:
        headers = call["headers"]
        assert headers["x-api-key"] == "sk-ant-admin01-test"
        assert headers["anthropic-version"] == "2026-10-21"
        assert headers["User-Agent"] == "hass-claude-usage/test"
        is_analytics = "/analytics/" in call["path"]
        assert (headers.get("anthropic-beta") == "analytics-usage-cost-2026-08-24") is is_analytics


def test_first_hour_of_the_day_skips_the_empty_today_range():
    session = _report_session(page([]), page([]), page([]))
    run(client(session).fetch_report(datetime(2026, 12, 18, 0, 20, tzinfo=UTC)))
    analytics = [c for c in session.calls if "/analytics/" in c["path"]]
    assert len(analytics) == 2  # month-to-date cost and usage only


def test_requests_never_follow_redirects():
    """aiohttp would carry x-api-key along to a foreign host on a redirect."""
    session = _report_session(page([]), page([]), page([]))
    run(client(session).fetch_report(NOW))
    assert session.calls
    assert all(call["allow_redirects"] is False for call in session.calls)


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirect_is_an_error_not_a_body(status):
    session = FakeSession(
        {
            "/v1/organizations/me": FakeResponse(
                status, {"id": "org"}, headers={"Location": "https://evil.example/"}
            )
        }
    )
    with pytest.raises(api.AdminApiError) as raised:
        run(client(session).get_organization())
    assert type(raised.value) is api.AdminApiError
    assert str(status) in str(raised.value)


def test_repeated_next_page_cursor_stops_paging():
    """A cursor loop would re-read and double count the same page 50 times."""
    loop = page([cost_row("apikey_a", "100.000000")], next_page="same")
    session = FakeSession({"/v1/organizations/analytics/cost": loop})
    rows, _ = run(client(session).analytics("cost", NOW.replace(day=1, hour=0, minute=0)))
    assert len(session.calls) == 2
    assert len(rows) == 2


def test_repeated_last_id_stops_paging():
    loop = FakeResponse(body={"data": [key("apikey_a", "A")], "has_more": True, "last_id": "x"})
    session = FakeSession({"/v1/organizations/api_keys": loop})
    keys = run(client(session).list_api_keys())
    assert len(session.calls) == 2
    assert [k["id"] for k in keys] == ["apikey_a", "apikey_a"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [("120", 120), ("0", 1), (None, 60), ("bad", 60), ("inf", 60), ("1e20", 86400)],
)
def test_retry_after_is_bounded(value, expected):
    assert api.retry_after_seconds(value) == expected
