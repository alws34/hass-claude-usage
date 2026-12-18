# Claude Usage - Home Assistant Integration

A custom Home Assistant integration that monitors your Claude (Anthropic) subscription usage and, optionally, your organization's API usage and cost per API key.

> **This is the maintained fork** of [trickv/hass-claude-usage](https://github.com/trickv/hass-claude-usage).
> It folds in the open upstream pull requests, fixes the reauthentication bug ([upstream #25](https://github.com/trickv/hass-claude-usage/issues/25)), and adds organization API usage per API key.
> It keeps the same domain (`hass_claude_usage`), so existing entries, entity ids and history carry over. Report issues [here](https://github.com/alws34/hass-claude-usage/issues).

![Claude Usage Screenshot](screenshot.jpg)

## Two ways to set it up

When you add the integration, Home Assistant asks what to monitor:

- **Claude account usage (sign in with Claude)**: your Pro/Max/Team plan limits (session, weekly, extra usage), through Anthropic's OAuth sign-in. Add one entry per account.
- **Organization API usage (Admin API key)**: cost and tokens per API key for a Claude Console organization, through the [Usage and Cost Analytics API](https://platform.claude.com/docs/en/manage-claude/usage-cost-analytics-api). See [Organization API usage](#organization-api-usage-admin-api-key) below.

## Sensors (Claude account)

- **Session Usage** - Current 5-hour session utilization (%)
- **Session Usage Pace** - How far ahead (+) or behind (-) an even pace through the 5-hour session you are, in percentage points. Unavailable when no session is running.
- **Session Reset Time** - When the session limit resets
- **Week Usage** - Current 7-day utilization, all models (%)
- **Week Usage Pace** - The same, for the 7-day window
- **Weekly Reset Time** - When the weekly limit resets
- **Weekly Sonnet Usage** - Current 7-day Sonnet utilization (%)
- **Weekly Sonnet Reset Time** - When the Sonnet weekly limit resets
- **Per-bucket limit sensors (dynamic)** - One sensor per entry in the API's `limits[]` array, created automatically as buckets appear: e.g. **Session Limit Usage**, **Weekly All Models Limit Usage**, **Weekly Fable Limit Usage**. State is the bucket's percent; `resets_at`, `severity`, `is_active`, `kind`, `model`, and `surface` are attributes. New models or surfaces appear as new sensors with no integration update; buckets that disappear from the payload read unavailable (history is preserved). Note: a model rename by Anthropic creates a new sensor (the API exposes no stable model id — `display_name` is the only identifier).
- **Promotional credit sensors (dynamic)** - One sensor per entry in the API's `promo_credits[]` array (e.g. **Claude Duet Promo Credits** for the Duet launch promo's weekly $500). State is dollars used this period; `limit_dollars`, `utilization` (%), `resets_at`, `ends_at` (when the promo itself expires), `program_id`, and `terms_line` are attributes. Promos that end read unavailable.
- **Extra Usage Enabled** - Whether extra usage is enabled
- **Extra Usage** - Extra usage utilization (%)
- **Extra Usage Credits** - Credits consumed this month
- **Extra Usage Limit** - Monthly credit limit
- **Credit Remaining** / **Credit Limit** / **Credit Reset Time** - The plan's dollar credit grant (USD left, its size, and when it resets), where the account has one
- **API Error** - 1 while the last poll failed, else 0
- **Account** (diagnostic) - The account name; every setting of the entry is an attribute: email, account id, organization id/name/type, plan, update interval, when the current access token expires. Tokens are never exposed.
- **Plan** (diagnostic) - The subscription tier (Pro, Max, Team)
- **Update Interval** (configuration select) - How often to poll: 1, 2, 5, 10, 15, 30 or 60 minutes. Same setting as the options dialog; changing it applies right away.

## Installation

### HACS (recommended)

1. Search for "Claude Usage" in HACS and install it
2. Restart Home Assistant
3. Go to Settings → Devices & Services → Add Integration → "Claude Usage"
4. Follow the instructions

### Manual

1. Copy `custom_components/hass_claude_usage/` to your HA `custom_components/` directory
2. Restart Home Assistant
3. Add the integration via the UI

## Setup (Claude account)

The integration uses Anthropic's OAuth flow:

1. Settings → Devices & services → Add integration → **Claude Usage** → **Claude account usage (sign in with Claude)**
2. Open the link shown in the dialog and log in to your Claude account
3. After authorizing, you'll be redirected to a page with an authorization code
4. Copy the code (the whole string, including anything after `#`) and paste it into the dialog. Pasting the full callback URL also works.

Use the link from the same dialog you paste into: each dialog makes its own sign-in link, and a code from another one is rejected.

To sign in again (expired token, or to switch the account an entry tracks), use **Reconfigure** on the entry.

## Options

- **Update interval** - How often to poll. Claude account entries: 1–60 minutes (default 5). Organization API usage entries: 5, 15, 30 or 60 minutes (default 60). Also available as the **Update Interval** select entity on each device.

## Organization API usage (Admin API key)

This entry type reads your organization's API usage and cost, broken down per API key, from the [Usage and Cost Analytics API](https://platform.claude.com/docs/en/manage-claude/usage-cost-analytics-api).

> [!WARNING]
> **An Admin API key has full admin power over your organization.** It can manage members, workspaces and API keys, not only read usage.
> - Create a **dedicated key just for Home Assistant**, set an **expiration**, and rotate it.
> - **Never share it** or paste it anywhere except Home Assistant's setup dialog.
> - Home Assistant stores it **in plain text** in `.storage/core.config_entries`. Anyone with your config folder or **a backup** has the key, so protect your backups.
> - If Home Assistant is ever compromised, **revoke the key** at once on the Console's Admin keys page.

### Requirements

- **A Claude Console organization.** The Admin API works only for organizations. An individual Console account must first set up an organization on the [Organization settings](https://platform.claude.com/settings/organization) page (`platform.claude.com/settings/organization`). Organizations on the **claude.ai Team plan can't use the Admin API**.
- **The admin role in that organization**, to create an Admin API key (Console → Admin keys).
- **Patience with the data.** Usage and cost typically appear within 4 hours and can take up to 24 hours. Recent hours read low until the data catches up, and values can still be revised later. Each sensor has a `data_refreshed_at` attribute: data after that time is missing or partial.
- **UTC periods.** "Month to date" starts at 00:00 UTC on the 1st and "today" at 00:00 UTC, whatever your Home Assistant time zone. In time zones far from UTC the day rolls over at an odd local hour.

Because the data only refreshes every few hours upstream, polling every 5 minutes mostly re-reads the same numbers. The default is 60 minutes. On a rate limit (HTTP 429) the integration waits at least the server's `retry-after`, doubles the wait on each further 429 (up to 6 hours), and keeps showing the last numbers meanwhile.

### Create an Admin API key

1. You need a Claude **Console organization** (platform.claude.com) and the **admin** role in it. An individual Console account can't create admin keys: set up an organization first at [platform.claude.com/settings/organization](https://platform.claude.com/settings/organization).
2. Open **[platform.claude.com/keys/admin-keys](https://platform.claude.com/keys/admin-keys)** (Console → Admin keys).
3. Click **Create admin key**, give it a name (e.g. "Home Assistant"), pick an **expiration**, and click **Add**.
4. Copy the secret. It starts with `sk-ant-admin01-` and is shown only once.
5. In Home Assistant: **Settings → Devices & services → Add integration → Claude Usage → "Organization API usage (Admin API key)"**, and paste it.
6. To rotate: create a new key, then on the entry choose **Reconfigure** and paste the new key, then delete the old key on the same Admin keys page.

Notes:

- An Admin API key can't call Claude. It isn't the same thing as a normal API key.
- If your organization has the Safety Cases API available, a key created then can also read flagged messages. One more reason to limit who holds it.
- The setup dialog checks the key with `GET /v1/organizations/me` and one small analytics request. A personal or service-account key scoped to the organization, with admin rights, also works.
- Claude Enterprise organizations use a claude.ai key with the `read:analytics` scope instead. This integration doesn't support those: their usage has no API key, so per-key sensors would be empty.

### Sensors (organization)

The device is named **Claude API Usage (&lt;organization&gt;)**. Sensors are created for every API key that is active or has usage this month, named after the key's name in the Console. Unique ids use the key's `apikey_...` id, so renaming a key changes the friendly name but not the entity id. Archived, inactive and expired keys with no usage this month get no sensors.

Per API key:

- **&lt;key name&gt; Cost Month to Date** - USD (`device_class: monetary`, `state_class: total`). Attributes: `requests`, the token breakdown (`input_tokens`, `uncached_input_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens`, `output_tokens`, `web_search_requests`), `list_cost_usd`, and the key's metadata: `api_key_id`, `status`, `key_type`, `workspace_id`, `workspace_name`, `created_at`, `expires_at`, `created_by_type`, `created_by_id`. No part of the key itself is ever exposed.
- **&lt;key name&gt; Cost Today** - USD since 00:00 UTC
- **&lt;key name&gt; Input Tokens Month to Date** - uncached input plus cache writes (cache creation). Cache reads, billed far lower, are the `cache_read_input_tokens` attribute.
- **&lt;key name&gt; Output Tokens Month to Date**

Usage that no API key authenticated (the Console workbench, Claude Code signed in without a key, Workload Identity Federation) is reported as a pseudo-key named **No API key**.

For the organization:

- **Organization Cost Month to Date** / **Organization Cost Today** - USD, all keys plus usage without a key
- **Organization** (diagnostic) - The organization name; attributes: organization id, update interval, API key and workspace counts, `data_refreshed_at`, last successful poll, and `rate_limited_until` while backing off
- **Data Refreshed At** (diagnostic) - The data watermark as a timestamp
- **Update Interval** (configuration select) - 5, 15, 30 or 60 minutes

Every sensor's `data_refreshed_at` attribute and `last_reset` (the start of the UTC month or day) are set, so long-term statistics treat month and day rollovers as resets.

If the key is revoked, expires or loses admin rights, the entry asks you to re-authenticate: paste a new key from the same organization.

## Dashboard

A pre-built dashboard is included in the `dashboards/` directory. To use it:

1. Go to Settings → Dashboards → Add Dashboard
2. Click the three-dot menu → "Edit Dashboard"
3. Click the three-dot menu again → "Raw configuration editor"
4. Copy the contents of `dashboards/claude_usage.yaml` and paste it
5. Click "Save"

Alternatively, you can manually add the cards to any existing dashboard by referencing the YAML file.

## Rate Limit

I have found Anthropic rate limits the usage API when you hit it too fast; usually a couple of dozen bursts in a minute is enough. The backoff time is around 24 hours, during which you won't be able to see your usage here, in Claude Code, or on https://claude.ai.  I recommend keeping the polling frequency at 300 :)

## Development

### Pre-commit Hook

Install the pre-commit hook to automatically format code before committing:

```bash
pip install pre-commit
pre-commit install
```

This will run black, isort, ruff, and other checks before each commit.

### Manual Formatting

```bash
pip install black isort ruff
black custom_components/hass_claude_usage/
isort custom_components/hass_claude_usage/
ruff check --fix custom_components/hass_claude_usage/
```

## Credits

- [Patrick van Staveren (trickv)](https://github.com/trickv), who wrote the integration and maintained it upstream. This fork keeps his license and history.
- Upstream contributors whose pull requests are merged here, with their commits and authorship kept:
  - [@JudoChinX](https://github.com/JudoChinX) — credit grant sensors ([#20](https://github.com/trickv/hass-claude-usage/pull/20), via [#21](https://github.com/trickv/hass-claude-usage/pull/21))
  - [@Nebr88](https://github.com/Nebr88) — retry transient token refresh failures ([#19](https://github.com/trickv/hass-claude-usage/pull/19))
  - [@DeltaTangoLima](https://github.com/DeltaTangoLima) — extra usage percent fallback ([#23](https://github.com/trickv/hass-claude-usage/pull/23))
  - [@vpecquerie-abby](https://github.com/vpecquerie-abby) — several organizations on one login ([#26](https://github.com/trickv/hass-claude-usage/pull/26))
  - [@frenck](https://github.com/frenck) — local brand assets ([#18](https://github.com/trickv/hass-claude-usage/pull/18))
  - [@esp8266good](https://github.com/esp8266good) — shared device info in `entity.py` ([#16](https://github.com/trickv/hass-claude-usage/pull/16))
- Earlier upstream contributors: @thematrixdev (entry migration, #9), @jacobwilsonnet (multi-account, #4), @PineappleEmperor (token refresh fix, #8), @t0mr0zier (weekly usage buckets, #11), @chrisns and @TheDK.
- The session pace sensor was requested by @Thelib77 ([upstream #17](https://github.com/trickv/hass-claude-usage/issues/17)).

See [CHANGELOG.md](CHANGELOG.md) for what changed in each release.

## License

MIT License - see [LICENSE](LICENSE) file for details.
