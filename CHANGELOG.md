# Changelog

## 12.0.3 (2026-12-18)

### Privacy

- The Account sensor's `organization_name` is left out when it contains an email address. Personal claude.ai organizations are named after the account email ("…@…'s Organization").

## 12.0.2 (2026-12-18)

### Privacy

- The Account sensor no longer exposes the account email. `account_email` and `entry_unique_id` are gone from its attributes, and the state and `entry_title` never show an email address (entity states are readable by every Home Assistant user and kept by the recorder).

## 12.0.1 (2026-12-18)

Security hardening from an audit of 12.0.0.

### Security

- Authenticated requests (the OAuth token exchange and refresh, the usage endpoint, and the Admin API) no longer follow redirects. aiohttp keeps `x-api-key` across a redirect to another host and re-sends the POST body on 307/308, so a redirect could have sent the Admin key, refresh token or PKCE verifier elsewhere.
- Diagnostics now redact the account email, name, account and organization ids, and the Admin report's organization, API key and workspace names and creator ids.
- Admin API paging stops when a cursor repeats, instead of fetching the same page up to 50 times per poll.
- `Retry-After` is capped at one day, so a huge value can no longer overflow and skip the 429 backoff.
- CI: read-only token, actions pinned to commits, no persisted checkout credentials.
- Tests use placeholder ids.

## 12.0.0 (2026-12-18)

First release of the maintained fork ([alws34/hass-claude-usage](https://github.com/alws34/hass-claude-usage)), based on upstream release 11. Same domain (`hass_claude_usage`): existing entries, entity ids and history carry over without signing in again.

### Upstream pull requests merged

Each is merged with its original commits and authorship.

- [#21](https://github.com/trickv/hass-claude-usage/pull/21) Credit grant sensors (Credit Remaining, Credit Limit, Credit Reset Time). By @JudoChinX ([#20](https://github.com/trickv/hass-claude-usage/pull/20)), with a parser fix by @alws34 for the null dollar fields on the usage windows.
- [#19](https://github.com/trickv/hass-claude-usage/pull/19) Retry transient token refresh failures (rate limits, server errors) instead of forcing reauthentication. By @Nebr88.
- [#23](https://github.com/trickv/hass-claude-usage/pull/23) Derive the Extra Usage percent when the API sends null. By @DeltaTangoLima.
- [#26](https://github.com/trickv/hass-claude-usage/pull/26) Support several organizations on one Claude login (entries keyed by account and organization, config entry version 3). By @vpecquerie-abby.
- [#18](https://github.com/trickv/hass-claude-usage/pull/18) Local brand assets for Home Assistant 2026.3+. By @frenck.
- [#16](https://github.com/trickv/hass-claude-usage/pull/16) Shared device info in `entity.py`. By @esp8266good. Upstream had since made its own `_device_info` helper; the conflict was resolved in favour of `entity.py`, with identical device names and identifiers.

### Fixed

- Reauthentication failed with "Token exchange failed (400)" ([upstream #25](https://github.com/trickv/hass-claude-usage/issues/25)). The token request now always sends the state this sign-in generated, instead of whatever followed `#` in the pasted text (an empty state when the callback page shows only the code). The OAuth endpoints now match Claude Code's current ones (`claude.com/cai/oauth/authorize`, `platform.claude.com` token and callback; `console.anthropic.com` only redirects there now). The dialog accepts the bare code, `code#state`, or the whole callback URL, and explains a rejected or mismatched code instead of a generic error. The log names the OAuth error (`invalid_grant`, ...) instead of only the status.
- Migration to config entry version 3 (#26) replaced a v2 entry's real account id with a placeholder whenever the profile API was unreachable at startup. A v2 entry now keeps its id and retries on the next start.
- Migration stored the combined `account:organization` key in the entry's `account_id` field. `account_id` stays the account id; the organization goes in its own fields.
- A failed profile fetch during reauthentication erased the stored account name, email and plan.
- A 401 from the usage endpoint asked for reauthentication straight away, even when the access token had only been revoked early. The integration now refreshes the token once and retries first.
- HTTP responses from the usage, profile and migration requests were never released.
- Week Usage Pace could go beyond ±100 when the reset time was stale or further away than a week; elapsed time is now clamped to the window.
- The options listener fired on every token refresh; it now acts only when the interval changes, and applies a new interval right away instead of after the old timer runs out.
- Test isolation: the extra-usage tests stubbed Home Assistant in `sys.modules`, which broke the token refresh tests when both ran.

### Added

- **Organization API usage (Admin API key)**: a second setup option. Per API key: Cost Month to Date, Cost Today, Input Tokens Month to Date, Output Tokens Month to Date, plus Organization Cost Month to Date and Today. Hourly polling by default, 429 backoff, reauth when the key is rejected, UTC month and day periods.
- **Session Usage Pace** sensor ([upstream #17](https://github.com/trickv/hass-claude-usage/issues/17), requested by @Thelib77).
- Settings as entities: an **Account** diagnostic sensor (all non-secret settings as attributes), a **Plan** diagnostic sensor, an **Organization** diagnostic sensor for Admin API entries, and an **Update Interval** select on every device.
- The options dialog offers interval choices in minutes.
- Diagnostics download, with tokens, the Admin API key and the email redacted.

### Changed

- Manifest points at this fork (documentation, issue tracker, code owner). Version scheme moves to `MAJOR.MINOR.PATCH`, starting above upstream's 11.
- CI runs on `main`, on Python 3.14.
