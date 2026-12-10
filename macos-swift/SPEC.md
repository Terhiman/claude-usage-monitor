# Claude Usage Monitor for macOS (Swift) — build brief

This folder will hold a native Swift/SwiftUI version of the Mac app, built and
run from Xcode on the user's own Mac. It replaces the PyInstaller Mac build for
personal use: an app built and run locally by Xcode is not quarantined, so
macOS doesn't ask for "Open Anyway" in Privacy & Security.

The Windows app (`../claude_usage_monitor.pyw`) stays as it is and is the
reference for behaviour. Everything below was taken from it.

## Target

- macOS 13 or later, SwiftUI, no third-party packages.
- Xcode project in this folder: `macos-swift/ClaudeUsageMonitor.xcodeproj`,
  bundle id `com.github.terhiman.claude-usage-monitor`.
- Signing: "Sign to Run Locally" or the user's free Personal Team. **App
  Sandbox off** (it must read `~/.claude` and run the `claude` CLI). Hardened
  Runtime may stay on.
- Menu-bar app (`MenuBarExtra`) plus a normal window that can be opened from
  the menu. `LSUIElement` = YES is fine if the window is reachable from the
  menu-bar item.
- Reuse `../icon.png` (256 px gauge icon) for the app icon.

## 1. Plan limits (the important part)

### Where the sign-in lives
Claude Code stores its sign-in in the login Keychain:

- generic password, service **`Claude Code-credentials`** (account = the
  user's macOS user name; match on service only).
- The password data is JSON: `{"claudeAiOauth": {...}}`.
- Fallback if not found: the file `~/.claude/.credentials.json` (same JSON).
  If `CLAUDE_CONFIG_DIR` is set, use that folder instead of `~/.claude`.

Read it with `SecItemCopyMatching` (kSecClassGenericPassword,
kSecAttrService, kSecReturnData). The first read shows a Keychain prompt;
tell the user to choose **Always Allow**. If the result is
`errSecItemNotFound`, fall back to the file. Any other error: show
"macOS didn't allow access to Claude Code's sign-in in the Keychain. Click
Refresh and choose 'Always Allow'."

If the Keychain API proves awkward (the item belongs to another app, so a
prompt per rebuild is likely), `/usr/bin/security find-generic-password -s
"Claude Code-credentials" -w` is an acceptable alternative.

`claudeAiOauth` fields used:
| field | meaning |
|---|---|
| `accessToken` | Bearer token for the request |
| `expiresAt` | ms since epoch; `0` means the login has ended |
| `refreshTokenExpiresAt` | ms since epoch, optional |
| `loginEnded` | present (e.g. `"time_limit"`) when the login has ended |
| `subscriptionType` | e.g. `"max"`, `"pro"` (show it if handy) |

### States, checked in this order
1. No credentials anywhere → "Not signed in to Claude Code — run `claude` in
   Terminal and sign in."
2. Logged out (`loginEnded` present, or `expiresAt == 0`, or
   `refreshTokenExpiresAt` in the past) → "Claude Code's login has ended. Run
   `claude` in Terminal and sign in; the bars come back within a minute."
   Don't try to renew.
3. Expired (`expiresAt` in the past) → renew (below), then re-read the
   credentials.
4. Otherwise fetch.

### Fetch
```
GET https://api.anthropic.com/api/oauth/usage
Authorization: Bearer <accessToken>
anthropic-beta: oauth-2025-04-20
Content-Type: application/json
User-Agent: claude-usage-monitor/1.0
```
Every 60 s, and when the user clicks Refresh. URLSession uses the system
certificates, so no extra TLS setup is needed. On HTTP 401, renew once and
retry once. Other errors: show `HTTP <code>` or the error text under the bars.

Response (only these keys matter; any may be missing or `null`):
```json
{
  "five_hour":        {"utilization": 42.0, "resets_at": "2026-12-10T15:00:00+00:00"},
  "seven_day":        {"utilization": 18.0, "resets_at": "..."},
  "seven_day_opus":   {"utilization": 3.0,  "resets_at": "..."},
  "seven_day_sonnet": {"utilization": 0.0,  "resets_at": "..."}
}
```
`utilization` is a percentage (0–100). Bars and labels:

| key | label | when missing |
|---|---|---|
| five_hour | Current session (5h) | show an empty bar |
| seven_day | Weekly - all models | show an empty bar |
| seven_day_opus | Weekly - Opus | hide |
| seven_day_sonnet | Weekly - Sonnet | hide |

Next to each bar: "resets in 2h 14m" (or "resets Mon 09:00" when over a day
away). Under the bars: "Updated HH:MM:SS" or the error message.

### Renewing the sign-in
Claude Code renews its own token when it runs. Run, hidden, from the home
folder, with a 3-minute timeout:
```
claude -p "Reply with just: ok" --model haiku
```
At most once every 10 minutes (it uses a tiny bit of usage). Apps launched
from Finder have a minimal PATH, so look for `claude` in: `~/.local/bin/claude`,
`~/.claude/local/claude`, `/opt/homebrew/bin/claude`, `/usr/local/bin/claude`,
then fall back to `/bin/zsh -lc 'command -v claude'`. If not found: "Sign-in
expired and the `claude` CLI wasn't found — run `claude` once."

## 2. Claude Code token usage (from local logs)

- Files: every `*.jsonl` under `~/.claude/projects/` (recursive). Rescan every
  3 s, reading only bytes appended since the last scan (keep an offset per
  file; start again from 0 if a file shrinks).
- Each line is a JSON object. Use lines where `message.usage` is an object:
  - id for de-duplication: (`message.id`, `requestId`); skip repeats.
  - `timestamp`: ISO 8601 with fractional seconds and `Z`.
  - `message.model`; skip models starting with `<` (synthetic).
  - tokens: `input_tokens`, `output_tokens`, `cache_creation_input_tokens`,
    `cache_read_input_tokens` (missing = 0).
- Show: tokens in the current 5-hour block, today (since local midnight),
  last 7 days, and the rate per minute over the last 10 minutes.
- 5-hour block: walk records in time order; a new block starts at the first
  message (rounded down to the hour) when there is no block yet, or the
  message is ≥5 h after the block start, or ≥5 h after the previous message.
  The block is active if now < start + 5 h. Show "Block 14:00–19:00 · 2h 10m
  left · 37 msgs" and the in/out/cache write/cache read split.
- Per-model list for today (model name without `claude-`, tokens, message
  count), biggest first.
- A 60-minute bar chart of tokens per minute.
- Number format: `1.23k`, `4.56M`, `7.89B`.

## 3. Menu bar, alerts, login item

- Menu-bar title: `Claude 42%` (session %), or `Claude --` when limits are
  unavailable. Menu: Show/Hide window, Refresh, Test notification, Start at
  login (checkmark), Quit.
- Notifications (`UserNotifications`): when a limit's utilization reaches 80%
  and again at 95%, once per threshold per limit window. Identify the window
  by `key|first 16 chars of resets_at` and remember the highest threshold sent
  in `UserDefaults`, so restarts don't repeat alerts. Titles: "Claude: Current
  session (5h) at 82%" and, at 95%, "Claude: Current session (5h) almost used
  up (96%)". Body: "Resets in 1h 05m".
- Start at login: `SMAppService.mainApp.register()` / `unregister()`.
- Single instance comes free with a normal app bundle.

## 4. Look

Dark theme like the Windows app (background `#1e1e2e`-ish, accent orange
`#d97757`), with text large enough to read comfortably on a Mac: body at
least 13 pt. Buttons should use the system style so their text is readable.
Bars turn amber from 80% and red from 95%.

## Done when

1. Built and run from Xcode, the app opens with no Gatekeeper prompt.
2. The plan-limit bars fill in with the same numbers as `/usage` in Claude
   Code (one Keychain "Always Allow" is fine).
3. Token figures update while Claude Code is in use.
4. "Test notification" shows a notification; Start at login survives a
   log out and back in.
5. Signed-out and expired states show the messages above, not a crash.
