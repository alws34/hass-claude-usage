"""End-to-end tests in a real Home Assistant instance (pytest-homeassistant-custom-component).

Skipped when the harness isn't installed.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant import config_entries  # noqa: E402
from homeassistant.data_entry_flow import FlowResultType  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.hass_claude_usage.const import (  # noqa: E402
    ADMIN_API_BASE,
    DOMAIN,
    OAUTH_TOKEN_URL,
    PROFILE_API_URL,
    USAGE_API_URL,
)

ENTRY_ID = "01TESTENTRY0000000000000000"
ACCOUNT = "0a0b0c0d-0000-4000-8000-000000000002"
ORG = "0f0e0d0c-0000-4000-8000-000000000001"

PROFILE = {
    "account": {
        "uuid": ACCOUNT,
        "email": "alice@example.com",
        "display_name": "Alice",
        "has_claude_max": True,
    },
    "organization": {"uuid": ORG, "name": "alice@example.com's Organization", "organization_type": "claude_max"},
}


def _usage(session_reset_in: timedelta | None = timedelta(hours=2)):
    now = datetime.now(UTC)
    return {
        "five_hour": {
            "utilization": 20.0,
            "resets_at": (now + session_reset_in).isoformat() if session_reset_in else None,
        },
        "seven_day": {"utilization": 44.0, "resets_at": (now + timedelta(days=2)).isoformat()},
        "seven_day_sonnet": None,
        "extra_usage": {"is_enabled": False},
        "limits": [
            {"kind": "session", "percent": 20, "resets_at": None},
            {"kind": "weekly_all", "percent": 44},
            {"kind": "weekly_scoped", "percent": 0, "scope": {"model": {"display_name": "Fable"}}},
        ],
    }


# The unique_id suffixes the live install had before the switch.
LIVE_SUFFIXES = {
    "api_error",
    "credit_limit",
    "credit_remaining",
    "credit_reset_time",
    "extra_usage_percent",
    "extra_usage_credits",
    "extra_usage_enabled",
    "extra_usage_limit",
    "limit_session",
    "session_reset_time",
    "session_usage_percent",
    "week_usage_percent",
    "week_usage_pace",
    "limit_weekly_all",
    "limit_weekly_scoped_fable",
    "week_reset_time",
    "week_sonnet_reset_time",
    "week_sonnet_usage_percent",
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


def _v2_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        entry_id=ENTRY_ID,
        version=2,
        unique_id=ACCOUNT,
        title="Claude Private",
        data={
            "access_token": "secret-access-token",
            "refresh_token": "secret-refresh-token",
            "expires_at": time.time() + 3600,
            "account_id": ACCOUNT,
            "account_name": "Alice",
            "account_email": "alice@example.com",
            "subscription_level": "Max",
        },
        options={"update_interval": 300},
    )


async def test_v2_entry_migrates_and_keeps_entity_unique_ids(hass, aioclient_mock):
    aioclient_mock.get(PROFILE_API_URL, json=PROFILE)
    aioclient_mock.get(USAGE_API_URL, json=_usage())
    entry = _v2_entry()
    entry.add_to_hass(hass)

    # Pre-register the entities the old version created, with the user's ids.
    reg = er.async_get(hass)
    for suffix in LIVE_SUFFIXES:
        reg.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{ENTRY_ID}_{suffix}",
            config_entry=entry,
            suggested_object_id=f"claude_private_{suffix}",
        )
    before = {e.unique_id: e.entity_id for e in er.async_entries_for_config_entry(reg, ENTRY_ID)}

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.version == 3
    assert entry.unique_id == f"{ACCOUNT}:{ORG}"
    assert entry.data["account_id"] == ACCOUNT
    assert entry.data["organization_name"] == "alice@example.com's Organization"

    after = {e.unique_id: e.entity_id for e in er.async_entries_for_config_entry(reg, ENTRY_ID)}
    for unique_id, entity_id in before.items():
        assert after[unique_id] == entity_id

    assert hass.states.get("sensor.claude_private_session_usage_percent").state == "20.0"
    assert hass.states.get("sensor.claude_private_limit_weekly_scoped_fable").state == "0"

    new = {u.removeprefix(f"{ENTRY_ID}_") for u in after} - LIVE_SUFFIXES
    assert {"session_usage_pace", "account_info", "plan", "update_interval"} <= new

    pace = hass.states.get(after[f"{ENTRY_ID}_session_usage_pace"])
    # 3 of 5 hours elapsed (60 %), 20 % used -> about -40 points.
    assert float(pace.state) == pytest.approx(-40, abs=0.5)

    account = hass.states.get(after[f"{ENTRY_ID}_account_info"])
    assert account.state == "Alice"
    assert account.attributes["organization_id"] == ORG
    assert account.attributes["update_interval_minutes"] == 5
    assert "account_email" not in account.attributes
    assert "entry_unique_id" not in account.attributes
    assert not any("@" in str(v) for v in account.attributes.values())
    assert "@" not in account.state
    assert "secret-" not in str(account.attributes)


async def test_v2_migration_keeps_real_id_when_profile_unreachable(hass, aioclient_mock):
    aioclient_mock.get(PROFILE_API_URL, status=503)
    aioclient_mock.get(USAGE_API_URL, json=_usage())
    entry = _v2_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.version == 2
    assert entry.unique_id == ACCOUNT
    assert entry.state is config_entries.ConfigEntryState.LOADED


async def test_usage_401_refreshes_token_once_before_reauth(hass, aioclient_mock):
    aioclient_mock.get(PROFILE_API_URL, json=PROFILE)
    aioclient_mock.get(USAGE_API_URL, status=401)
    aioclient_mock.post(
        OAUTH_TOKEN_URL, json={"access_token": "at2", "refresh_token": "rt2", "expires_in": 3600}
    )
    entry = _v2_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    token_calls = [c for c in aioclient_mock.mock_calls if str(c[1]) == OAUTH_TOKEN_URL]
    assert len(token_calls) == 1
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flows and flows[0]["context"]["source"] == "reauth"


async def test_oauth_flow_sends_its_own_state_when_code_has_none(hass, aioclient_mock):
    """Upstream #25: a bare code (no '#state') used to send an empty state."""
    aioclient_mock.post(
        OAUTH_TOKEN_URL, json={"access_token": "at", "refresh_token": "rt", "expires_in": 3600}
    )
    aioclient_mock.get(PROFILE_API_URL, json=PROFILE)
    aioclient_mock.get(USAGE_API_URL, json=_usage())

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "oauth"}
    )
    assert result["step_id"] == "oauth"
    url = result["description_placeholders"]["url"]
    assert url.startswith("https://claude.com/cai/oauth/authorize?")
    state = url.split("state=")[1].split("&")[0]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"auth_code": "  the-code  "}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    payload = next(c[2] for c in aioclient_mock.mock_calls if str(c[1]) == OAUTH_TOKEN_URL)
    assert payload["code"] == "the-code"
    assert payload["state"] == state
    assert payload["redirect_uri"] == "https://platform.claude.com/oauth/code/callback"
    assert result["result"].unique_id == f"{ACCOUNT}:{ORG}"


async def test_oauth_flow_rejects_code_from_another_link(hass, aioclient_mock):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "oauth"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"auth_code": "code#not-this-flows-state"}
    )
    assert result["errors"] == {"auth_code": "state_mismatch"}
    assert not aioclient_mock.mock_calls


async def test_oauth_flow_explains_invalid_grant(hass, aioclient_mock):
    aioclient_mock.post(
        OAUTH_TOKEN_URL,
        status=400,
        json={"error": "invalid_grant", "error_description": "Invalid 'code' in request."},
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "oauth"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"auth_code": "stale"}
    )
    assert result["errors"] == {"auth_code": "invalid_code"}


async def test_oauth_flow_treats_token_redirect_as_failure(hass, aioclient_mock):
    """A 3xx from the token endpoint must not be followed (it would replay the code)."""
    aioclient_mock.post(
        OAUTH_TOKEN_URL,
        status=307,
        headers={"Location": "https://evil.example/token"},
        json={"access_token": "at"},
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "oauth"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"auth_code": "the-code"}
    )
    assert result["errors"] == {"auth_code": "exchange_failed"}
    assert [str(c[1]) for c in aioclient_mock.mock_calls] == [OAUTH_TOKEN_URL]


# --- Admin API entry ------------------------------------------------------

ME = {"type": "organization", "id": "org-uuid-1", "name": "Acme"}
KEYS = {
    "data": [
        {
            "type": "api_key",
            "id": "apikey_01HA",
            "name": "Home Assistant",
            "status": "active",
            "created_at": "2026-11-01T00:00:00Z",
            "created_by": {"type": "user", "id": "user_01"},
            "expires_at": None,
            "key_type": "user",
            "partial_key_hint": "sk-ant-api03-abc...xyz",
            "principal": None,
            "scope": {"type": "workspace", "workspace_id": "wrkspc_01"},
        },
        {
            "type": "api_key",
            "id": "apikey_01IDLE",
            "name": "Idle",
            "status": "active",
            "created_at": "2026-11-02T00:00:00Z",
            "scope": {"type": "organization"},
        },
    ],
    "has_more": False,
    "first_id": "apikey_01HA",
    "last_id": "apikey_01IDLE",
}
WORKSPACES = {"data": [{"id": "wrkspc_01", "name": "Default"}], "has_more": False}
COST = {
    "data": [
        {
            "group": {"api_key_id": "apikey_01HA"},
            "cost": {"amount": "1234.500000", "list_amount": "1500.000000", "requests": 12},
        },
        {
            "group": {"api_key_id": None},
            "cost": {"amount": "100.000000", "list_amount": "100.000000", "requests": 1},
        },
    ],
    "has_more": False,
    "next_page": None,
    "data_refreshed_at": "2026-12-18T12:00:00Z",
}
USAGE = {
    "data": [
        {
            "group": {"api_key_id": "apikey_01HA"},
            "usage": {
                "uncached_input_tokens": 1000,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 100,
                    "ephemeral_1h_input_tokens": 0,
                },
                "cache_read_input_tokens": 5000,
                "output_tokens": 300,
                "total_tokens": 6400,
                "server_tool_use": {"web_search_requests": 0},
                "requests": 12,
            },
        }
    ],
    "has_more": False,
    "next_page": None,
    "data_refreshed_at": "2026-12-18T12:00:00Z",
}


def _mock_admin(aioclient_mock, me_status=200):
    aioclient_mock.get(f"{ADMIN_API_BASE}/v1/organizations/me", status=me_status, json=ME)
    aioclient_mock.get(f"{ADMIN_API_BASE}/v1/organizations/api_keys", json=KEYS)
    aioclient_mock.get(f"{ADMIN_API_BASE}/v1/organizations/workspaces", json=WORKSPACES)
    aioclient_mock.get(f"{ADMIN_API_BASE}/v1/organizations/analytics/cost", json=COST)
    aioclient_mock.get(f"{ADMIN_API_BASE}/v1/organizations/analytics/usage", json=USAGE)


async def _admin_flow(hass, key):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "admin_api"}
    )
    assert result["step_id"] == "admin_api"
    return await hass.config_entries.flow.async_configure(result["flow_id"], {"admin_api_key": key})


@pytest.mark.parametrize(("status", "error"), [(401, "invalid_auth"), (403, "no_permission")])
async def test_admin_flow_errors(hass, aioclient_mock, status, error):
    _mock_admin(aioclient_mock, me_status=status)
    result = await _admin_flow(hass, "sk-ant-admin01-bad")
    assert result["errors"] == {"base": error}


async def test_admin_entry_end_to_end(hass, aioclient_mock):
    _mock_admin(aioclient_mock)
    result = await _admin_flow(hass, "  sk-ant-admin01-secret  ")
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.title == "Claude API Usage (Acme)"
    assert entry.unique_id == "admin_org-uuid-1"
    assert entry.data["admin_api_key"] == "sk-ant-admin01-secret"
    await hass.async_block_till_done()

    headers = [c[3] for c in aioclient_mock.mock_calls if c[3]]
    assert all(h.get("User-Agent", "").startswith("hass-claude-usage/") for h in headers)

    reg = er.async_get(hass)
    ents = {
        e.unique_id.removeprefix(f"{entry.entry_id}_"): e.entity_id
        for e in er.async_entries_for_config_entry(reg, entry.entry_id)
    }
    cost = hass.states.get(ents["apikey_01HA_cost_mtd"])
    assert ents["apikey_01HA_cost_mtd"] == (
        "sensor.claude_api_usage_acme_home_assistant_cost_month_to_date"
    )
    assert float(cost.state) == pytest.approx(12.345)
    assert cost.attributes["unit_of_measurement"] == "USD"
    assert cost.attributes["device_class"] == "monetary"
    assert cost.attributes["state_class"] == "total"
    assert cost.attributes["requests"] == 12
    assert cost.attributes["cache_read_input_tokens"] == 5000
    assert cost.attributes["workspace_name"] == "Default"
    assert cost.attributes["data_refreshed_at"] == "2026-12-18T12:00:00Z"
    assert "partial_key_hint" not in cost.attributes
    assert not any("sk-ant" in str(v) for v in cost.attributes.values())

    assert hass.states.get(ents["apikey_01HA_input_tokens_mtd"]).state == "1100"
    assert hass.states.get(ents["apikey_01HA_output_tokens_mtd"]).state == "300"
    assert float(hass.states.get(ents["apikey_01IDLE_cost_mtd"]).state) == 0.0
    assert float(hass.states.get(ents["no_api_key_cost_mtd"]).state) == 1.0
    assert float(hass.states.get(ents["org_cost_mtd"]).state) == pytest.approx(13.345)
    org = hass.states.get(ents["organization"])
    assert org.state == "Acme"
    assert org.attributes["update_interval_minutes"] == 60
    assert org.attributes["active_api_key_count"] == 2

    # The select changes the options and reschedules the coordinator.
    select = ents["update_interval"]
    assert hass.states.get(select).state == "60 min"
    assert hass.states.get(select).attributes["options"] == ["5 min", "15 min", "30 min", "60 min"]
    calls_before = len(aioclient_mock.mock_calls)
    await hass.services.async_call(
        "select", "select_option", {"entity_id": select, "option": "15 min"}, blocking=True
    )
    await hass.async_block_till_done()
    assert entry.options["update_interval"] == 900
    assert entry.runtime_data.update_interval == timedelta(minutes=15)
    assert len(aioclient_mock.mock_calls) > calls_before  # refreshed right away

    # Diagnostics never contain the key.
    from custom_components.hass_claude_usage.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert "sk-ant-admin01-secret" not in str(diag)


async def test_admin_rate_limit_keeps_last_data_and_backs_off(hass, aioclient_mock):
    _mock_admin(aioclient_mock)
    result = await _admin_flow(hass, "sk-ant-admin01-secret")
    entry = result["result"]
    await hass.async_block_till_done()
    coordinator = entry.runtime_data

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"{ADMIN_API_BASE}/v1/organizations/me", status=429, headers={"retry-after": "7200"}
    )
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.data is not None
    assert coordinator.update_interval == timedelta(hours=2)
    assert coordinator.backoff_until is not None


async def test_admin_reauth_on_rejected_key(hass, aioclient_mock):
    _mock_admin(aioclient_mock)
    result = await _admin_flow(hass, "sk-ant-admin01-old")
    entry = result["result"]
    await hass.async_block_till_done()

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{ADMIN_API_BASE}/v1/organizations/me", status=401)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flows and flows[0]["context"]["source"] == "reauth"

    aioclient_mock.clear_requests()
    _mock_admin(aioclient_mock)
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {"admin_api_key": "sk-ant-admin01-new"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["admin_api_key"] == "sk-ant-admin01-new"


async def test_options_flow_offers_minutes_and_applies_at_once(hass, aioclient_mock):
    aioclient_mock.get(PROFILE_API_URL, json=PROFILE)
    aioclient_mock.get(USAGE_API_URL, json=_usage())
    entry = _v2_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(entry.entry_id)
    options = result["data_schema"].schema["update_interval"].config["options"]
    assert [o["label"] for o in options] == [
        "1 min",
        "2 min",
        "5 min",
        "10 min",
        "15 min",
        "30 min",
        "60 min",
    ]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"update_interval": "600"}
    )
    await hass.async_block_till_done()
    assert entry.options["update_interval"] == 600
    assert entry.runtime_data.update_interval == timedelta(minutes=10)
    assert entry.state is config_entries.ConfigEntryState.LOADED


async def test_diagnostics_redact_identity_even_when_name_is_the_email(hass, aioclient_mock):
    """Without a display name the account name and id fall back to the email."""
    profile = {
        "account": {"email": "bob@example.com"},
        "organization": {"uuid": ORG, "name": "Bob's Org"},
    }
    aioclient_mock.get(PROFILE_API_URL, json=profile)
    aioclient_mock.get(USAGE_API_URL, json=_usage())
    entry = _v2_entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.data["account_name"] == "bob@example.com"

    from custom_components.hass_claude_usage.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    diag = str(await async_get_config_entry_diagnostics(hass, entry))
    for value in ("bob@example.com", ORG, "Bob's Org", ACCOUNT, "secret-"):
        assert value not in diag


async def test_admin_diagnostics_redact_org_key_and_user_names(hass, aioclient_mock):
    _mock_admin(aioclient_mock)
    result = await _admin_flow(hass, "sk-ant-admin01-secret")
    entry = result["result"]
    await hass.async_block_till_done()

    from custom_components.hass_claude_usage.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = str(diag)
    for value in ("sk-ant-admin01-secret", "org-uuid-1", "Acme", "Home Assistant", "user_01"):
        assert value not in text
    # The numbers stay useful for debugging.
    assert diag["data"]["org"]["cost_mtd"] == pytest.approx(13.345)


async def test_admin_huge_retry_after_still_backs_off(hass, aioclient_mock):
    _mock_admin(aioclient_mock)
    result = await _admin_flow(hass, "sk-ant-admin01-secret")
    coordinator = result["result"].runtime_data
    await hass.async_block_till_done()

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"{ADMIN_API_BASE}/v1/organizations/me", status=429, headers={"retry-after": "1e20"}
    )
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.update_interval == timedelta(hours=6)
