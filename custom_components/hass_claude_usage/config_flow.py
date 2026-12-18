"""Config flow for Claude Usage integration."""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import aiohttp_client
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import (
    async_apply_interval,
    entry_interval,
    interval_choices,
    is_admin_entry,
    profile_details,
    profile_unique_id,
    user_agent,
)
from .admin_api import (
    AdminApiAuthError,
    AdminApiClient,
    AdminApiError,
    AdminApiPermissionError,
    AdminApiRateLimited,
)
from .const import (
    API_BETA_HEADER,
    CONF_ACCESS_TOKEN,
    CONF_ACCOUNT_NAME,
    CONF_ADMIN_API_KEY,
    CONF_ENTRY_TYPE,
    CONF_EXPIRES_AT,
    CONF_ORGANIZATION_ID,
    CONF_ORGANIZATION_NAME,
    CONF_REFRESH_TOKEN,
    CONF_SUBSCRIPTION_LEVEL,
    CONF_UPDATE_INTERVAL,
    DEFAULT_ADMIN_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    ENTRY_TYPE_ADMIN,
    OAUTH_AUTHORIZE_URL,
    OAUTH_CLIENT_ID,
    OAUTH_REDIRECT_URI,
    OAUTH_SCOPES,
    OAUTH_TOKEN_URL,
    PROFILE_API_URL,
)

_LOGGER = logging.getLogger(__name__)

ADMIN_KEYS_URL = "https://platform.claude.com/keys/admin-keys"

AUTH_CODE_SCHEMA = vol.Schema({vol.Required("auth_code"): str})
ADMIN_KEY_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ADMIN_API_KEY): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="off")
        )
    }
)


def split_auth_code(raw: str) -> tuple[str, str]:
    """Split what the user pasted into (code, state).

    The callback page shows "code#state". Accept the bare code too, and the
    whole callback URL (".../oauth/code/callback?code=...&state=...").
    """
    raw = raw.strip()
    if raw.startswith("http"):
        query = parse_qs(urlparse(raw).query)
        return (query.get("code") or [""])[0], (query.get("state") or [""])[0]
    code, _, state = raw.partition("#")
    return code.strip(), state.strip()


def oauth_title(account_name: str | None, subscription_level: str | None) -> str:
    """'Claude Usage (Alice - Max)'."""
    if not account_name:
        return "Claude Usage"
    suffix = f" - {subscription_level}" if subscription_level else ""
    return f"Claude Usage ({account_name}{suffix})"


class ClaudeUsageConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Claude Usage."""

    VERSION = 3

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._pkce_verifier: str | None = None
        self._pkce_challenge: str | None = None
        self._state: str | None = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose what to set up: a Claude account, or an organization's API usage."""
        return self.async_show_menu(step_id="user", menu_options=["oauth", "admin_api"])

    # --- Claude account (OAuth) ------------------------------------------

    def _oauth_url(self) -> str:
        """Authorization URL; PKCE and state are made once per flow."""
        if self._pkce_verifier is None:
            self._pkce_verifier, self._pkce_challenge = generate_pkce()
            self._state = secrets.token_urlsafe(32)
        params = urlencode(
            {
                "code": "true",
                "client_id": OAUTH_CLIENT_ID,
                "response_type": "code",
                "redirect_uri": OAUTH_REDIRECT_URI,
                "scope": OAUTH_SCOPES,
                "code_challenge": self._pkce_challenge,
                "code_challenge_method": "S256",
                "state": self._state,
            }
        )
        return f"{OAUTH_AUTHORIZE_URL}?{params}"

    async def _oauth_login(
        self, user_input: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
        """Exchange the pasted code and read the profile: (tokens, profile, error)."""
        auth_code = (user_input.get("auth_code") or "").strip()
        if not auth_code:
            return None, None, "missing_code"
        token_data, error = await self._exchange_code(auth_code)
        if token_data is None:
            return None, None, error
        profile = await self._fetch_profile(token_data["access_token"]) or {}
        return token_data, profile, None

    async def async_step_oauth(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Sign in with a Claude account and paste the authorization code."""
        errors: dict[str, str] = {}
        oauth_url = self._oauth_url()

        if user_input is not None:
            token_data, profile, error = await self._oauth_login(user_input)
            if error:
                errors["auth_code"] = error
            else:
                details = profile_details(profile)
                unique_id = profile_unique_id(profile) or details[CONF_ACCOUNT_NAME] or DOMAIN
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=oauth_title(details[CONF_ACCOUNT_NAME], details[CONF_SUBSCRIPTION_LEVEL]),
                    data={**_token_fields(token_data, ""), **details},
                    options={CONF_UPDATE_INTERVAL: DEFAULT_UPDATE_INTERVAL},
                )

        return self.async_show_form(
            step_id="oauth",
            data_schema=AUTH_CODE_SCHEMA,
            description_placeholders={"url": oauth_url},
            errors=errors,
        )

    async def _exchange_code(self, raw_code: str) -> tuple[dict[str, Any] | None, str]:
        """Exchange an authorization code for tokens: (token_data, error_key).

        The state sent to the token endpoint is the one this flow generated,
        not whatever came after "#" in the pasted text. The callback page no
        longer always shows "#state", and sending an empty state got a 400
        (issue #25).
        """
        auth_code, pasted_state = split_auth_code(raw_code)
        if not auth_code:
            return None, "missing_code"
        if pasted_state and self._state and pasted_state != self._state:
            _LOGGER.error(
                "OAuth state mismatch: the code came from a different sign-in link. "
                "Use the link shown in this dialog"
            )
            return None, "state_mismatch"

        payload = {
            "grant_type": "authorization_code",
            "code": auth_code,
            "state": self._state,
            "client_id": OAUTH_CLIENT_ID,
            "redirect_uri": OAUTH_REDIRECT_URI,
            "code_verifier": self._pkce_verifier,
        }

        try:
            session = aiohttp_client.async_get_clientsession(self.hass)
            async with session.post(
                OAUTH_TOKEN_URL,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=15),
                allow_redirects=False,
            ) as resp:
                try:
                    body = await resp.json(content_type=None)
                except ValueError:
                    body = None
                if resp.status >= 300:
                    # error / error_description are OAuth error strings, no secrets.
                    err = body if isinstance(body, dict) else {}
                    _LOGGER.error(
                        "Token exchange failed (%s): %s %s",
                        resp.status,
                        err.get("error"),
                        err.get("error_description") or "",
                    )
                    if err.get("error") == "invalid_grant":
                        return None, "invalid_code"
                    return None, "exchange_failed"
        except (aiohttp.ClientError, TimeoutError):
            _LOGGER.error("Token exchange request failed")
            return None, "exchange_failed"

        if not isinstance(body, dict) or not body.get("access_token"):
            _LOGGER.error("Token exchange response missing access_token")
            return None, "exchange_failed"
        return body, ""

    async def _fetch_profile(self, access_token: str) -> dict[str, Any] | None:
        """Fetch the account profile (account and organization)."""
        try:
            session = aiohttp_client.async_get_clientsession(self.hass)
            async with session.get(
                PROFILE_API_URL,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "anthropic-beta": API_BETA_HEADER,
                },
                timeout=aiohttp.ClientTimeout(total=15),
                allow_redirects=False,
            ) as resp:
                if resp.status >= 300:
                    _LOGGER.warning("Failed to fetch account profile (%s)", resp.status)
                    return None
                profile = await resp.json()
        except (aiohttp.ClientError, TimeoutError, ValueError):
            _LOGGER.warning("Error fetching account profile")
            return None
        return profile if isinstance(profile, dict) else None

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Handle reauth when the token or the Admin API key is rejected."""
        if entry_data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_ADMIN:
            return await self.async_step_admin_reauth()
        return await self.async_step_reauth_confirm()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Re-authenticate, switch account, or rotate the Admin API key."""
        if is_admin_entry(self._get_reconfigure_entry()):
            return await self.async_step_admin_reauth(user_input)
        return await self.async_step_reauth_confirm(user_input)

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reauth confirmation with new OAuth code."""
        errors: dict[str, str] = {}
        oauth_url = self._oauth_url()

        if user_input is not None:
            token_data, profile, error = await self._oauth_login(user_input)
            if error:
                errors["auth_code"] = error
            else:
                details = profile_details(profile)
                entry = (
                    self._get_reconfigure_entry()
                    if self.source == SOURCE_RECONFIGURE
                    else self._get_reauth_entry()
                )

                # Both reauth and reconfigure may re-point an entry at a
                # different account, so guard against two entries ending up
                # tracking the same account. This also replaces the entry_id
                # placeholder left by migration when the account couldn't be
                # identified, since no other entry will hold the real id.
                new_unique_id = profile_unique_id(profile) or details[CONF_ACCOUNT_NAME]
                if new_unique_id and any(
                    other.entry_id != entry.entry_id and other.unique_id == new_unique_id
                    for other in self._async_current_entries()
                ):
                    return self.async_abort(reason="already_configured")

                updates = {**_token_fields(token_data, entry.data.get(CONF_REFRESH_TOKEN, ""))}
                # A failed profile fetch must not wipe the stored account details.
                updates.update({k: v for k, v in details.items() if v is not None})
                return self.async_update_reload_and_abort(
                    entry,
                    unique_id=new_unique_id or entry.unique_id,
                    data_updates=updates,
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=AUTH_CODE_SCHEMA,
            description_placeholders={"url": oauth_url},
            errors=errors,
        )

    # --- Organization API usage (Admin API key) --------------------------

    async def _validate_admin_key(self, api_key: str) -> tuple[dict[str, Any] | None, str | None]:
        """Check the key with GET /v1/organizations/me and one small analytics call."""
        client = AdminApiClient(
            aiohttp_client.async_get_clientsession(self.hass), api_key, user_agent(self.hass)
        )
        try:
            organization = await client.validate()
        except AdminApiAuthError:
            return None, "invalid_auth"
        except AdminApiPermissionError:
            return None, "no_permission"
        except AdminApiRateLimited:
            return None, "rate_limited"
        except AdminApiError as err:
            _LOGGER.warning("Admin API key check failed: %s", err)
            return None, "cannot_connect"
        if not organization.get("id"):
            return None, "no_permission"
        return organization, None

    async def async_step_admin_api(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Set up per-API-key usage and cost for an organization."""
        errors: dict[str, str] = {}
        if user_input is not None:
            api_key = user_input[CONF_ADMIN_API_KEY].strip()
            organization, error = await self._validate_admin_key(api_key)
            if error:
                errors["base"] = error
            else:
                org_id = organization["id"]
                org_name = organization.get("name") or org_id
                await self.async_set_unique_id(f"admin_{org_id}")
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"Claude API Usage ({org_name})",
                    data={
                        CONF_ENTRY_TYPE: ENTRY_TYPE_ADMIN,
                        CONF_ADMIN_API_KEY: api_key,
                        CONF_ORGANIZATION_ID: org_id,
                        CONF_ORGANIZATION_NAME: org_name,
                    },
                    options={CONF_UPDATE_INTERVAL: DEFAULT_ADMIN_UPDATE_INTERVAL},
                )

        return self.async_show_form(
            step_id="admin_api",
            data_schema=ADMIN_KEY_SCHEMA,
            description_placeholders={"admin_keys_url": ADMIN_KEYS_URL},
            errors=errors,
        )

    async def async_step_admin_reauth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Replace a rejected, expired or rotated Admin API key."""
        entry = (
            self._get_reconfigure_entry()
            if self.source == SOURCE_RECONFIGURE
            else self._get_reauth_entry()
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            api_key = user_input[CONF_ADMIN_API_KEY].strip()
            organization, error = await self._validate_admin_key(api_key)
            if error:
                errors["base"] = error
            elif organization["id"] != entry.data.get(CONF_ORGANIZATION_ID):
                errors["base"] = "wrong_organization"
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={
                        CONF_ADMIN_API_KEY: api_key,
                        CONF_ORGANIZATION_NAME: organization.get("name")
                        or entry.data.get(CONF_ORGANIZATION_NAME),
                    },
                )

        return self.async_show_form(
            step_id="admin_reauth",
            data_schema=ADMIN_KEY_SCHEMA,
            description_placeholders={
                "organization": entry.data.get(CONF_ORGANIZATION_NAME) or "",
                "admin_keys_url": ADMIN_KEYS_URL,
            },
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Get the options flow."""
        return ClaudeUsageOptionsFlow()


def _token_fields(token_data: dict[str, Any], old_refresh_token: str) -> dict[str, Any]:
    return {
        CONF_ACCESS_TOKEN: token_data["access_token"],
        CONF_REFRESH_TOKEN: token_data.get("refresh_token") or old_refresh_token,
        CONF_EXPIRES_AT: time.time() + token_data.get("expires_in", 3600),
    }


class ClaudeUsageOptionsFlow(OptionsFlow):
    """Poll interval, as a list of minute choices."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Manage the options."""
        if user_input is not None:
            seconds = int(user_input[CONF_UPDATE_INTERVAL])
            async_apply_interval(self.config_entry, seconds)
            return self.async_create_entry(
                data={**self.config_entry.options, CONF_UPDATE_INTERVAL: seconds}
            )

        current = entry_interval(self.config_entry)
        choices = [m * 60 for m in interval_choices(self.config_entry)]
        if current not in choices:
            choices.append(current)
        options = [{"value": str(s), "label": f"{s / 60:g} min"} for s in sorted(choices)]
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_UPDATE_INTERVAL, default=str(current)): SelectSelector(
                        SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN)
                    ),
                }
            ),
        )


def generate_pkce() -> tuple[str, str]:
    """Generate PKCE code_verifier and code_challenge."""
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge
