# Claude Usage Monitor

A small desktop widget for **Windows and macOS** that shows your Claude usage live: your plan limits (the 5-hour session and weekly %) and your Claude Code token usage. It sits in the system tray (Windows) or the menu bar (macOS) and warns you when you're close to a limit.

## Get it

You need [Claude Code](https://claude.com/claude-code), installed and signed in: that's where the app gets its data.

### Windows

Download `ClaudeUsageMonitor-windows.exe` from the [**Releases**](../../releases/latest) page and double-click it. There's nothing else to install: Python is bundled in. The app isn't code-signed, so if SmartScreen says "Windows protected your PC", choose **More info → Run anyway**.

Right-click the tray icon and tick **Start with Windows** if you want it to start when you sign in.

### macOS: native Swift app (recommended)

The Mac version is a native SwiftUI menu-bar app in [`macos-swift/`](macos-swift). Build it yourself with Xcode. An app that Xcode builds on your own Mac opens straight away, with no "Open Anyway" step in Privacy & Security.

1. Install Xcode from the App Store and open it once to finish setting it up.
2. Install Claude Code and sign in: `curl -fsSL https://claude.ai/install.sh | bash`, then run `claude`.
3. Clone this repository and open the Xcode project in `macos-swift/`.
4. Choose your Mac as the run destination and press **Run** (⌘R).
5. When macOS asks whether the app may use the "Claude Code-credentials" Keychain item, click **Always Allow**.
6. In the menu-bar menu, tick **Start at login** if you want it to start when you log in.

[`macos-swift/SPEC.md`](macos-swift/SPEC.md) describes exactly what the Mac app does and where it gets its data.

The Releases page also has an older Mac build of the Python app (`ClaudeUsageMonitor-macos.zip`). It isn't notarised, so macOS makes you allow it in **System Settings → Privacy & Security → Open Anyway** for every new version. The Swift app avoids that.

## Features

- **Plan limits:** bars for the current 5-hour session, the weekly limit and (if your plan has them) the Opus and Sonnet weekly limits, each with when it resets. These are the same numbers `/usage` shows in Claude Code. Refreshed every 60 s.
- **Claude Code tokens:** totals for the current 5-hour block, today and the last 7 days, your burn rate, an input/output/cache breakdown, a 60-minute activity chart and today's usage per model. Read from Claude Code's local session logs every 3 s.
- **Tray / menu bar:**
  - **Windows:** a tray icon. Hover for your current %, left-click to show or hide the window, right-click for the menu.
  - **macOS:** a menu-bar item showing your session %, e.g. `Claude 42%`, with a menu. Clicking the Dock icon also brings the window back.
  - On both, closing or minimising the window hides it rather than quitting.
- **Near-limit notifications:** a notification at 80% and 95% of any limit, sent once per limit window.
- **Automatic sign-in renewal:** when Claude Code's saved sign-in has expired, the app has Claude Code renew it with one tiny Haiku request (at most once every 10 minutes).
- Only one copy runs at a time.

## Running the Python app from source

The Python app (`claude_usage_monitor.pyw`) is the Windows version. It also runs on macOS, but the Swift app above is the better choice there.

### Requirements

- Windows 10/11 or macOS
- Python 3.8+ with tkinter
  - Windows / macOS: the [python.org](https://www.python.org/downloads/) installers include it
  - macOS with Homebrew Python: `brew install python-tk`
- [Claude Code](https://claude.com/claude-code), installed and signed in with a Claude subscription. The plan-limit bars use its saved sign-in, and the token stats come from its logs.

### Windows

```powershell
pythonw claude_usage_monitor.pyw                         # open the window
pythonw claude_usage_monitor.pyw --tray                  # start hidden in the tray
pythonw claude_usage_monitor.pyw --install-login-item    # start with Windows
pythonw claude_usage_monitor.pyw --uninstall-login-item  # stop starting with Windows
```

Or tick **Start with Windows** in the tray icon's right-click menu.

### macOS (Python version)

```bash
pip3 install pyobjc-framework-Cocoa             # optional: adds the menu-bar item
python3 claude_usage_monitor.pyw                # open the window
python3 claude_usage_monitor.pyw --tray         # start hidden
python3 claude_usage_monitor.pyw --install-login-item     # start at login (hidden)
python3 claude_usage_monitor.pyw --uninstall-login-item   # stop starting at login
```

- **Keychain prompt:** the first time the app reads Claude Code's sign-in, macOS asks whether `security` may access the "Claude Code-credentials" Keychain item. Click **Always Allow** so it doesn't ask every minute.
- **Notifications** are sent with the built-in `osascript`, so they appear under **Script Editor** in System Settings → Notifications. Allow them there if they don't show.
- Without PyObjC everything still works except the menu-bar item: use the Dock icon to bring the window back, and Cmd+Q to quit.
- **Start at login** is also in the menu-bar menu.
- The login item is a LaunchAgent at `~/Library/LaunchAgents/com.github.terhiman.claude-usage-monitor.plist`, using the Python you ran the install command with.

## How it works

| Data | Source |
| --- | --- |
| Plan limits | `GET https://api.anthropic.com/api/oauth/usage`, using the sign-in Claude Code saves: `~/.claude/.credentials.json` on Windows, the Keychain on macOS |
| Token usage | `~/.claude/projects/**/*.jsonl` (Claude Code session logs), read incrementally |

Your sign-in is only ever sent to Anthropic's own API. The app never changes your saved sign-in; when renewal is needed it runs `claude -p` and lets Claude Code renew the sign-in itself.

**Caveats**

- The usage endpoint is not publicly documented and could change. If it fails, the token stats keep working.
- Chats on claude.ai and in the desktop app aren't logged locally, so they're not in the token counts. They do count towards the plan-limit bars.
- Claude Code's login itself expires roughly monthly. When it does, the app tells you to run `claude` and sign in again; that step can't be automated.

## Settings

Near the top of `claude_usage_monitor.pyw` (the Swift app was specified with the same values; see `macos-swift/SPEC.md`):

```python
LOG_REFRESH_MS = 3000          # local logs refresh
LIMITS_REFRESH_S = 60          # plan limits refresh
ALERT_THRESHOLDS = (80, 95)    # notification thresholds (%)
RENEW_COOLDOWN_S = 600         # min seconds between background sign-in renewals
```

App state (notifications already sent, error log) is kept in `%LOCALAPPDATA%\ClaudeUsageMonitor\` on Windows and `~/Library/Application Support/ClaudeUsageMonitor/` on macOS.

## Building the Python apps

The Swift Mac app is built with Xcode (see above). The Python app is packaged with PyInstaller:

```bash
pip install pyinstaller                          # macOS: also pyobjc-framework-Cocoa pillow
python build.py
```

This produces `dist/ClaudeUsageMonitor.exe` on Windows or `dist/Claude Usage Monitor.app` on macOS. Each platform has to be built on that platform.

GitHub Actions does this for you ([`.github/workflows/build.yml`](.github/workflows/build.yml)):

- **Run workflow** on the Actions tab builds both and offers them as downloads on the run's page.
- Pushing a tag such as `v1.0.0` builds both and publishes them as a Release.

## Icon

`icon.ico` (Windows) and `icon.png` (macOS) are generated by `python make_icon.py`. Edit the colours or the gauge fill in that script to restyle them.

## Disclaimer

This is an unofficial tool and is not affiliated with or endorsed by Anthropic.

## Licence

MIT
