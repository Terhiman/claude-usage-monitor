"""
Claude Usage Monitor - a small always-on-top desktop widget for Windows and macOS.

Shows, refreshed live:
  * Plan limits (5-hour session and weekly %) from your Claude account, using the
    sign-in Claude Code already saves (Windows: ~/.claude/.credentials.json,
    macOS: the Keychain) - the same numbers /usage shows in Claude Code.
    Unofficial endpoint: if it fails, the rest of the app still works. When that
    sign-in has expired, the app runs one tiny hidden `claude -p ... --model haiku`
    request so Claude Code renews it itself (at most once per 10 minutes).
  * Claude Code token usage parsed from the local session logs in
    ~/.claude/projects/**/*.jsonl (current 5-hour block, today, 7 days,
    per model, burn rate and a 60-minute activity chart).

Run:
  Windows:  pythonw claude_usage_monitor.pyw          (no console window)
  macOS:    python3 claude_usage_monitor.pyw
            python3 claude_usage_monitor.pyw --install-login-item   (start at login)
Needs only the Python standard library (tkinter). On macOS, the menu-bar item
additionally needs PyObjC (`pip3 install pyobjc-framework-Cocoa`); without it
the app uses the Dock instead.
"""

import ctypes
import json
import os
import queue
import shutil
import ssl
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
FROZEN = getattr(sys, "frozen", False)          # running as a packaged .exe / .app
# Bundled files (icons) live in PyInstaller's unpack folder when packaged.
RES_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))

CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
PROJECTS_DIR = CLAUDE_DIR / "projects"
CREDS_FILE = CLAUDE_DIR / ".credentials.json"
KEYCHAIN_SERVICE = "Claude Code-credentials"   # where Claude Code keeps its sign-in on macOS
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"

if IS_WIN:
    APP_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ClaudeUsageMonitor"
elif IS_MAC:
    APP_DIR = Path.home() / "Library" / "Application Support" / "ClaudeUsageMonitor"
else:
    APP_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "ClaudeUsageMonitor"

LOG_REFRESH_MS = 3000          # local logs: every 3 s
LIMITS_REFRESH_S = 60          # plan limits: every 60 s
RENEW_COOLDOWN_S = 600         # at most one background sign-in renewal per 10 min
ALERT_THRESHOLDS = (80, 95)    # notify when a plan limit crosses these percentages
ALERT_STATE_FILE = APP_DIR / "alerts.json"
BLOCK_HOURS = 5
LAUNCH_AGENT_LABEL = "com.github.terhiman.claude-usage-monitor"

BG = "#1e1f22"
PANEL = "#2b2d31"
FG = "#e6e6e6"
MUTED = "#9aa0a6"
ACCENT = "#d97757"             # Claude-ish orange
OK = "#5cb85c"
WARN = "#f0ad4e"
BAD = "#d9534f"
FONT = "Segoe UI" if IS_WIN else "Helvetica Neue" if IS_MAC else "DejaVu Sans"
MONO = "Consolas" if IS_WIN else "Menlo" if IS_MAC else "DejaVu Sans Mono"


_SSL_CTX = None


def ssl_context():
    """HTTPS settings with a usable list of trusted certificates. A packaged
    (PyInstaller) or python.org Python on macOS has none of its own, so every
    HTTPS request would fail; use certifi's list if bundled, else the Mac's
    own root certificates."""
    global _SSL_CTX
    if _SSL_CTX is None:
        ctx = ssl.create_default_context()
        try:
            import certifi
            ctx.load_verify_locations(cafile=certifi.where())
        except Exception:
            if IS_MAC:
                try:
                    pem = subprocess.run(
                        ["security", "find-certificate", "-a", "-p",
                         "/System/Library/Keychains/SystemRootCertificates.keychain"],
                        capture_output=True, text=True, timeout=30).stdout
                    if pem:
                        ctx.load_verify_locations(cadata=pem)
                except Exception:
                    pass
        _SSL_CTX = ctx
    return _SSL_CTX


def read_credentials():
    """Claude Code's saved sign-in: the macOS Keychain on a Mac, otherwise
    ~/.claude/.credentials.json. Raises FileNotFoundError if there is none,
    PermissionError if macOS refused access to the Keychain item."""
    keychain_problem = None
    if IS_MAC:
        try:
            out = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                                 capture_output=True, text=True, timeout=60)
            if out.returncode == 0 and out.stdout.strip():
                return json.loads(out.stdout.strip())
            if out.returncode != 44:            # 44 = item not found
                keychain_problem = out.returncode
        except subprocess.TimeoutExpired:
            keychain_problem = "timed out waiting for the Keychain prompt"
        except OSError:
            pass
    if CREDS_FILE.exists():
        return json.loads(CREDS_FILE.read_text(encoding="utf-8"))
    if keychain_problem is not None:
        raise PermissionError(keychain_problem)
    raise FileNotFoundError("no saved Claude Code sign-in")


def mac_notify(title, text):
    """macOS notification via the built-in osascript (no extra packages)."""
    def q(s):
        return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'
    try:
        subprocess.Popen(["osascript", "-e", f"display notification {q(text)} with title {q(title)}"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def fmt_tokens(n):
    n = float(n)
    for unit, div in (("B", 1e9), ("M", 1e6), ("k", 1e3)):
        if abs(n) >= div:
            return f"{n / div:.2f}{unit}"
    return f"{int(n)}"


def parse_ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Local log reader (incremental)
# --------------------------------------------------------------------------- #
class LogReader:
    def __init__(self):
        self.offsets = {}      # path -> bytes consumed
        self.seen = set()      # dedup keys
        self.records = []      # (ts, model, in, out, cache_write, cache_read)

    def scan(self):
        if not PROJECTS_DIR.exists():
            return
        for path in self._jsonl_files():
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            off = self.offsets.get(path, 0)
            if size < off:      # file rewritten
                off = 0
            if size == off:
                continue
            try:
                with open(path, "rb") as fh:
                    fh.seek(off)
                    chunk = fh.read()
            except OSError:
                continue
            last_nl = chunk.rfind(b"\n")
            if last_nl < 0:
                continue        # wait for a complete line
            self.offsets[path] = off + last_nl + 1
            for raw in chunk[: last_nl + 1].splitlines():
                self._ingest(raw)
        self.records.sort(key=lambda r: r[0])

    @staticmethod
    def _jsonl_files():
        # \\?\ prefix lets Windows handle paths longer than 260 chars;
        # onerror=None-ish handler skips folders that vanish mid-walk.
        root = str(PROJECTS_DIR.resolve())
        if os.name == "nt" and not root.startswith("\\\\?\\"):
            root = "\\\\?\\" + root
        for dirpath, _dirs, files in os.walk(root, onerror=lambda e: None):
            for name in files:
                if name.endswith(".jsonl"):
                    yield os.path.join(dirpath, name)

    def _ingest(self, raw):
        if b'"usage"' not in raw:
            return
        try:
            obj = json.loads(raw)
        except Exception:
            return
        msg = obj.get("message")
        if not isinstance(msg, dict):
            return
        usage = msg.get("usage")
        if not isinstance(usage, dict):
            return
        key = (msg.get("id"), obj.get("requestId"))
        if key != (None, None):
            if key in self.seen:
                return
            self.seen.add(key)
        ts = parse_ts(obj.get("timestamp", ""))
        if ts is None:
            return
        model = msg.get("model") or "unknown"
        if model.startswith("<"):   # synthetic messages
            return
        self.records.append((
            ts, model,
            int(usage.get("input_tokens") or 0),
            int(usage.get("output_tokens") or 0),
            int(usage.get("cache_creation_input_tokens") or 0),
            int(usage.get("cache_read_input_tokens") or 0),
        ))

    # ---- aggregations ---------------------------------------------------- #
    @staticmethod
    def _sum(recs):
        t = [0, 0, 0, 0]
        for r in recs:
            for i in range(4):
                t[i] += r[2 + i]
        return t

    def since(self, start):
        return [r for r in self.records if r[0] >= start]

    def current_block(self, now):
        """Claude Code-style 5-hour blocks: a block starts at the (hour-floored)
        first message after a gap / end of the previous block."""
        block_start = None
        last = None
        for r in self.records:
            ts = r[0]
            if (block_start is None or ts >= block_start + timedelta(hours=BLOCK_HOURS)
                    or (last and ts - last >= timedelta(hours=BLOCK_HOURS))):
                block_start = ts.replace(minute=0, second=0, microsecond=0)
            last = ts
        if block_start is None or now >= block_start + timedelta(hours=BLOCK_HOURS):
            return None, []
        return block_start, self.since(block_start)


# --------------------------------------------------------------------------- #
# Plan-limit fetcher (background thread)
# --------------------------------------------------------------------------- #
class LimitsFetcher:
    def __init__(self):
        self.data = None
        self.error = None
        self.updated = None
        self._last_renew = 0.0
        self.renewals = 0
        self._lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True).start()

    @staticmethod
    def _oauth_or_none():
        try:
            return read_credentials()["claudeAiOauth"]
        except Exception:
            return None

    @staticmethod
    def _expired(o):
        exp = (o or {}).get("expiresAt")
        return bool(exp) and exp / 1000 < time.time()

    @staticmethod
    def _claude_exe():
        exe = shutil.which("claude")
        if exe:
            return exe
        home = Path.home()
        # Apps started from the Dock / a login item get a minimal PATH, so look
        # in the usual install locations too.
        for cand in (home / ".local" / "bin" / "claude.exe",
                     Path(os.environ.get("APPDATA", "")) / "npm" / "claude.cmd",
                     home / ".local" / "bin" / "claude",
                     home / ".claude" / "local" / "claude",
                     Path("/opt/homebrew/bin/claude"),
                     Path("/usr/local/bin/claude")):
            if cand.is_file():
                return str(cand)
        return None

    def _renew_signin(self):
        """Let Claude Code renew its own sign-in by making one tiny Haiku request.
        Rate-limited so a persistent failure can't keep spending usage."""
        now = time.time()
        if now - self._last_renew < RENEW_COOLDOWN_S:
            return False
        self._last_renew = now
        exe = self._claude_exe()
        if not exe:
            with self._lock:
                self.error = "sign-in expired and the 'claude' CLI wasn't found - run 'claude' once"
            return False
        with self._lock:
            self.error = "sign-in expired - renewing in the background..."
        try:
            subprocess.run([exe, "-p", "Reply with just: ok", "--model", "haiku"],
                           cwd=str(Path.home()), stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=180,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            pass
        self.renewals += 1
        o = self._oauth_or_none()
        return bool(o) and not self._expired(o)

    @staticmethod
    def _logged_out(o):
        """The whole login has ended (not just the short-lived token): only a
        fresh sign-in by the user fixes this, so background renewal is pointless."""
        if not o:
            return False
        if o.get("loginEnded"):
            return True
        if o.get("expiresAt") == 0:
            return True
        rexp = o.get("refreshTokenExpiresAt")
        return bool(rexp) and rexp / 1000 < time.time()

    def fetch_now(self, _retry=True):
        try:
            o = read_credentials()["claudeAiOauth"]
        except FileNotFoundError:
            with self._lock:
                self.data = None
                self.error = "Not signed in to Claude Code - run 'claude' in a terminal and sign in"
            return
        except PermissionError as e:
            with self._lock:
                self.data = None
                self.error = ("macOS didn't allow access to Claude Code's sign-in in the Keychain "
                              f"({e}). Click Refresh and choose 'Always Allow' when macOS asks.")
            return
        except Exception as e:
            with self._lock:
                self.error = f"couldn't read Claude Code's sign-in ({type(e).__name__})"
            return
        if self._logged_out(o):
            with self._lock:
                self.data = None
                self.error = ("Claude Code's login has ended. Open a terminal, run 'claude' "
                              "and sign in (it opens your browser) - the bars come back "
                              "within a minute")
            return
        if self._expired(o):
            if not self._renew_signin():
                with self._lock:
                    if not (self.error or "").startswith("sign-in expired and"):
                        self.error = ("sign-in expired and auto-renew failed - run 'claude' in a "
                                      "terminal once (retrying in 10 min)")
                return
            o = self._oauth_or_none() or o
        try:
            req = urllib.request.Request(USAGE_URL, headers={
                "Authorization": f"Bearer {o['accessToken']}",
                "anthropic-beta": "oauth-2025-04-20",
                "Content-Type": "application/json",
                "User-Agent": "claude-usage-monitor/1.0",
            })
            with urllib.request.urlopen(req, timeout=15, context=ssl_context()) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            with self._lock:
                self.data, self.error, self.updated = data, None, datetime.now()
        except urllib.error.HTTPError as e:
            # Token revoked/rotated early: renew once and retry.
            if e.code == 401 and _retry and self._renew_signin():
                return self.fetch_now(_retry=False)
            with self._lock:
                self.error = (f"HTTP {e.code} - run Claude Code once to refresh sign-in"
                              if e.code in (401, 403) else f"HTTP {e.code}")
        except Exception as e:
            with self._lock:
                self.error = f"{type(e).__name__}: {e}"[:160]

    def _loop(self):
        while True:
            self.fetch_now()
            time.sleep(LIMITS_REFRESH_S)

    def snapshot(self):
        with self._lock:
            return self.data, self.error, self.updated


# --------------------------------------------------------------------------- #
# System tray icon (pure ctypes / Win32, runs its own message loop in a thread)
# --------------------------------------------------------------------------- #
TRAY_CLASS = "ClaudeUsageMonitorTray"
WM_DESTROY, WM_CLOSE, WM_NULL = 0x0002, 0x0010, 0x0000
WM_LBUTTONUP, WM_RBUTTONUP = 0x0202, 0x0205
WM_TRAY = 0x8000 + 1          # WM_APP + 1: tray icon callback
WM_SHOW_REQUEST = 0x8000 + 2  # WM_APP + 2: a second launch asks us to show
MENU_SHOW, MENU_EXIT, MENU_TEST, MENU_LOGIN = 1, 2, 3, 4

if os.name == "nt":
    from ctypes import wintypes as W

    _u32 = ctypes.WinDLL("user32", use_last_error=True)
    _sh32 = ctypes.WinDLL("shell32", use_last_error=True)
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, W.HWND, W.UINT, W.WPARAM, W.LPARAM)

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", W.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", W.HINSTANCE), ("hIcon", W.HICON),
                    ("hCursor", W.HANDLE), ("hbrBackground", W.HBRUSH),
                    ("lpszMenuName", W.LPCWSTR), ("lpszClassName", W.LPCWSTR)]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [("cbSize", W.DWORD), ("hWnd", W.HWND), ("uID", W.UINT), ("uFlags", W.UINT),
                    ("uCallbackMessage", W.UINT), ("hIcon", W.HICON), ("szTip", W.WCHAR * 128),
                    ("dwState", W.DWORD), ("dwStateMask", W.DWORD), ("szInfo", W.WCHAR * 256),
                    ("uVersion", W.UINT), ("szInfoTitle", W.WCHAR * 64), ("dwInfoFlags", W.DWORD),
                    ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", W.HICON)]

    _u32.DefWindowProcW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
    _u32.DefWindowProcW.restype = LRESULT
    _u32.CreateWindowExW.argtypes = [W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, ctypes.c_int, W.HWND, W.HMENU,
                                     W.HINSTANCE, W.LPVOID]
    _u32.CreateWindowExW.restype = W.HWND
    _u32.LoadImageW.argtypes = [W.HINSTANCE, W.LPCWSTR, W.UINT, ctypes.c_int, ctypes.c_int, W.UINT]
    _u32.LoadImageW.restype = W.HANDLE
    _u32.PostMessageW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
    _u32.FindWindowW.argtypes = [W.LPCWSTR, W.LPCWSTR]
    _u32.FindWindowW.restype = W.HWND
    _u32.TrackPopupMenu.argtypes = [W.HMENU, W.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    W.HWND, W.LPVOID]
    _u32.AppendMenuW.argtypes = [W.HMENU, W.UINT, ctypes.c_size_t, W.LPCWSTR]
    _u32.CreatePopupMenu.restype = W.HMENU
    _u32.SetForegroundWindow.argtypes = [W.HWND]
    _u32.DestroyMenu.argtypes = [W.HMENU]
    _u32.DestroyWindow.argtypes = [W.HWND]
    _sh32.Shell_NotifyIconW.argtypes = [W.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    _k32.GetModuleHandleW.restype = W.HMODULE
    _k32.CreateMutexW.argtypes = [W.LPVOID, W.BOOL, W.LPCWSTR]
    _k32.CreateMutexW.restype = W.HANDLE


class TrayIcon:
    """Notification-area icon. Left-click toggles the window, right-click
    shows a Show/Exit menu. Events go to `events` (a queue read by Tk)."""

    def __init__(self, icon_path, tip, events):
        self.events = events
        self.hwnd = None
        self._icon_path = str(icon_path)
        self._tip = tip
        self._ready = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()
        self._ready.wait(5)
        if not self.hwnd:
            raise RuntimeError("tray icon could not be created")

    def _nid(self, flags):
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd, nid.uID, nid.uFlags = self.hwnd, 1, flags
        nid.uCallbackMessage, nid.hIcon = WM_TRAY, self._hicon
        nid.szTip = self._tip[:127]
        return nid

    def _add(self):
        _sh32.Shell_NotifyIconW(0, ctypes.byref(self._nid(1 | 2 | 4)))  # NIM_ADD, msg|icon|tip

    def notify(self, title, text):
        """Windows notification from the tray icon (shows as a toast on Win 10/11)."""
        if not self.hwnd:
            return
        nid = self._nid(0x10)                                          # NIF_INFO
        nid.szInfoTitle = title[:63]
        nid.szInfo = text[:255]
        nid.dwInfoFlags = 0x2                                          # NIIF_WARNING
        _sh32.Shell_NotifyIconW(1, ctypes.byref(nid))

    def set_tip(self, tip, short=None):
        if tip != self._tip and self.hwnd:
            self._tip = tip
            _sh32.Shell_NotifyIconW(1, ctypes.byref(self._nid(4)))     # NIM_MODIFY, tip

    def close(self):
        if self.hwnd:
            _u32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)

    def _menu(self):
        menu = _u32.CreatePopupMenu()
        _u32.AppendMenuW(menu, 0, MENU_SHOW, "Show / hide")
        _u32.AppendMenuW(menu, 0, MENU_TEST, "Test notification")
        _u32.AppendMenuW(menu, 0x8 if login_item_enabled() else 0,     # MF_CHECKED
                         MENU_LOGIN, "Start with Windows")
        _u32.AppendMenuW(menu, 0x800, 0, None)                         # separator
        _u32.AppendMenuW(menu, 0, MENU_EXIT, "Exit")
        pt = W.POINT()
        _u32.GetCursorPos(ctypes.byref(pt))
        _u32.SetForegroundWindow(self.hwnd)
        cmd = _u32.TrackPopupMenu(menu, 0x0100 | 0x0080, pt.x, pt.y, 0, self.hwnd, None)
        _u32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
        _u32.DestroyMenu(menu)
        if cmd == MENU_SHOW:
            self.events.put("toggle")
        elif cmd == MENU_EXIT:
            self.events.put("exit")
        elif cmd == MENU_TEST:
            self.events.put("test")
        elif cmd == MENU_LOGIN:
            self.events.put("login_toggle")

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == WM_TRAY:
            ev = lparam & 0xFFFF
            if ev == WM_LBUTTONUP:
                self.events.put("toggle")
            elif ev == 0x0405:                     # NIN_BALLOONUSERCLICK
                self.events.put("show")
            elif ev == WM_RBUTTONUP:
                self._menu()
            return 0
        if msg == WM_SHOW_REQUEST:
            self.events.put("show")
            return 0
        if msg == self._taskbar_created:          # Explorer restarted: re-add icon
            self._add()
            return 0
        if msg == WM_CLOSE:
            _sh32.Shell_NotifyIconW(2, ctypes.byref(self._nid(0)))     # NIM_DELETE
            _u32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            _u32.PostQuitMessage(0)
            return 0
        return _u32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _run(self):
        try:
            hinst = _k32.GetModuleHandleW(None)
            self._proc = WNDPROC(self._wndproc)        # keep a reference
            wc = WNDCLASSW()
            wc.lpfnWndProc, wc.hInstance, wc.lpszClassName = self._proc, hinst, TRAY_CLASS
            _u32.RegisterClassW(ctypes.byref(wc))
            self._taskbar_created = _u32.RegisterWindowMessageW("TaskbarCreated")
            self.hwnd = _u32.CreateWindowExW(0, TRAY_CLASS, "Claude Usage Monitor", 0,
                                             0, 0, 0, 0, None, None, hinst, None)
            size = _u32.GetSystemMetrics(49)            # SM_CXSMICON
            self._hicon = _u32.LoadImageW(None, self._icon_path, 1, size, size, 0x10)  # file
            self._add()
        finally:
            self._ready.set()
        msg = W.MSG()
        while _u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _u32.TranslateMessage(ctypes.byref(msg))
            _u32.DispatchMessageW(ctypes.byref(msg))


class MacMenuBar:
    """macOS menu-bar item (shows the session % as its title) with a
    Show/hide, Test notification and Quit menu. Needs PyObjC
    (`pip install pyobjc-framework-Cocoa`); without it the app still runs,
    using the Dock instead. Tk already drives the Cocoa event loop, so the
    item works alongside Tk's mainloop. Must be created on the main thread."""

    def __init__(self, events):
        from AppKit import NSMenu, NSMenuItem, NSStatusBar
        from Foundation import NSObject

        class _Target(NSObject):
            def toggle_(self, sender):
                events.put("toggle")

            def test_(self, sender):
                events.put("test")

            def login_(self, sender):
                events.put("login_toggle")

            def quit_(self, sender):
                events.put("exit")

        self.events = events
        self._target = _Target.alloc().init()
        self._item = NSStatusBar.systemStatusBar().statusItemWithLength_(-1)  # variable length
        self._button = self._item.button()
        self._button.setTitle_("Claude")
        menu = NSMenu.alloc().init()
        self._login_item = None
        for title, action in (("Show / hide", "toggle:"), ("Test notification", "test:"),
                              ("Start at login", "login:"),
                              (None, None), ("Quit Claude Usage Monitor", "quit:")):
            if title is None:
                menu.addItem_(NSMenuItem.separatorItem())
                continue
            mi = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, "")
            mi.setTarget_(self._target)
            menu.addItem_(mi)
            if action == "login:":
                self._login_item = mi
        self._menu = menu
        self.refresh_login_state()
        self._item.setMenu_(menu)
        self._title = "Claude"

    def set_tip(self, tip, short=None):
        title = short or "Claude"
        if title != self._title:
            self._title = title
            self._button.setTitle_(title)
        self._button.setToolTip_(tip)

    def notify(self, title, text):
        mac_notify(title, text)

    def refresh_login_state(self):
        if self._login_item is not None:
            self._login_item.setState_(1 if login_item_enabled() else 0)

    def close(self):
        from AppKit import NSStatusBar
        NSStatusBar.systemStatusBar().removeStatusItem_(self._item)


def already_running():
    """True if another copy is open (on Windows it also asks that copy to show)."""
    if not IS_WIN:
        try:
            import fcntl
            APP_DIR.mkdir(parents=True, exist_ok=True)
            already_running._lockfile = open(APP_DIR / "instance.lock", "w")
            fcntl.flock(already_running._lockfile, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
        except Exception:
            return False
    already_running._mutex = _k32.CreateMutexW(None, False, "ClaudeUsageMonitor.SingleInstance")
    if ctypes.get_last_error() != 183:                  # ERROR_ALREADY_EXISTS
        return False
    hwnd = _u32.FindWindowW(TRAY_CLASS, None)
    if hwnd:
        _u32.PostMessageW(hwnd, WM_SHOW_REQUEST, 0, 0)
    return True


# --------------------------------------------------------------------------- #
# UI
# --------------------------------------------------------------------------- #
class Bar(tk.Frame):
    def __init__(self, master, label):
        super().__init__(master, bg=PANEL)
        top = tk.Frame(self, bg=PANEL)
        top.pack(fill="x")
        tk.Label(top, text=label, bg=PANEL, fg=FG, font=(FONT, 9, "bold")).pack(side="left")
        self.pct = tk.Label(top, text="--", bg=PANEL, fg=FG, font=(FONT, 9, "bold"))
        self.pct.pack(side="right")
        self.canvas = tk.Canvas(self, height=10, bg="#3a3c42", highlightthickness=0)
        self.canvas.pack(fill="x", pady=(2, 0))
        self.sub = tk.Label(self, text="", bg=PANEL, fg=MUTED, font=(FONT, 8))
        self.sub.pack(anchor="w")

    def set(self, pct, sub):
        self.canvas.update_idletasks()
        w = self.canvas.winfo_width()
        self.canvas.delete("all")
        if pct is None:
            self.pct.config(text="--")
        else:
            color = OK if pct < 60 else WARN if pct < 85 else BAD
            self.canvas.create_rectangle(0, 0, w * min(pct, 100) / 100, 10, fill=color, width=0)
            self.pct.config(text=f"{pct:.0f}%", fg=color)
        self.sub.config(text=sub)


def section(master, title):
    tk.Label(master, text=title.upper(), bg=BG, fg=ACCENT,
             font=(FONT, 8, "bold")).pack(anchor="w", padx=10, pady=(10, 2))
    f = tk.Frame(master, bg=PANEL, padx=10, pady=8)
    f.pack(fill="x", padx=8)
    return f


def human_reset(iso):
    ts = parse_ts(iso) if iso else None
    if not ts:
        return ""
    delta = ts - datetime.now(timezone.utc)
    secs = max(0, int(delta.total_seconds()))
    h, m = divmod(secs // 60, 60)
    d, h = divmod(h, 24)
    left = f"{d}d {h}h" if d else f"{h}h {m}m"
    return f"resets in {left} ({ts.astimezone().strftime('%a %H:%M')})"


class App:
    LIMIT_KEYS = [
        ("five_hour", "Current session (5h)"),
        ("seven_day", "Weekly - all models"),
        ("seven_day_opus", "Weekly - Opus"),
        ("seven_day_sonnet", "Weekly - Sonnet"),
    ]

    def __init__(self, root):
        self.root = root
        root.title("Claude Usage")
        try:
            if IS_WIN:
                root.iconbitmap(default=str(RES_DIR / "icon.ico"))
            else:   # PNG for the Dock (macOS) / window icon (Linux)
                self._icon_img = tk.PhotoImage(file=str(RES_DIR / "icon.png"))
                root.iconphoto(True, self._icon_img)
        except Exception:
            pass
        root.configure(bg=BG)
        if IS_MAC:                     # larger text on macOS needs a wider window
            root.geometry("430x900")
            root.minsize(380, 480)
        else:
            root.geometry("340x720")
            root.minsize(300, 400)
        self.topmost = tk.BooleanVar(value=True)
        root.attributes("-topmost", True)

        hdr = tk.Frame(root, bg=BG)
        hdr.pack(fill="x", padx=10, pady=(8, 0))
        tk.Label(hdr, text="Claude Usage", bg=BG, fg=FG, font=(FONT, 13, "bold")).pack(side="left")
        tk.Checkbutton(hdr, text="On top", variable=self.topmost, command=self._toggle_top,
                       bg=BG, fg=MUTED, selectcolor=PANEL, activebackground=BG,
                       activeforeground=FG, font=(FONT, 8)).pack(side="right")
        # macOS draws native light buttons and ignores bg, so the text must be dark.
        tk.Button(hdr, text="Refresh", command=self._force_refresh, bg=PANEL,
                  fg="black" if IS_MAC else FG,
                  relief="flat", font=(FONT, 8), activebackground="#3a3c42").pack(side="right", padx=4)

        # Plan limits
        lim = section(root, "Plan limits")
        self.bars = {}
        for key, label in self.LIMIT_KEYS:
            b = Bar(lim, label)
            self.bars[key] = b
        self.limits_status = tk.Label(lim, text="Loading...", bg=PANEL, fg=MUTED,
                                      font=(FONT, 8), wraplength=370 if IS_MAC else 290,
                                      justify="left")
        self.limits_status.pack(anchor="w")

        # Claude Code tokens
        cc = section(root, "Claude Code tokens (this computer)")
        self.stats = {}
        grid = tk.Frame(cc, bg=PANEL)
        grid.pack(fill="x")
        for i, (key, label) in enumerate([("block", "5h block"), ("today", "Today"),
                                          ("week", "7 days"), ("rate", "Burn /min")]):
            cell = tk.Frame(grid, bg=PANEL)
            cell.grid(row=i // 2, column=i % 2, sticky="w", padx=(0, 20), pady=2)
            tk.Label(cell, text=label, bg=PANEL, fg=MUTED, font=(FONT, 8)).pack(anchor="w")
            v = tk.Label(cell, text="--", bg=PANEL, fg=FG, font=(FONT, 14, "bold"))
            v.pack(anchor="w")
            self.stats[key] = v
        grid.columnconfigure(0, weight=1)
        grid.columnconfigure(1, weight=1)
        self.block_info = tk.Label(cc, text="", bg=PANEL, fg=MUTED, font=(FONT, 8))
        self.block_info.pack(anchor="w", pady=(4, 0))
        self.breakdown = tk.Label(cc, text="", bg=PANEL, fg=MUTED, font=(MONO, 8),
                                  justify="left")
        self.breakdown.pack(anchor="w", pady=(4, 0))

        # Activity chart
        ch = section(root, "Last 60 minutes (tokens/min)")
        self.chart = tk.Canvas(ch, height=70, bg=PANEL, highlightthickness=0)
        self.chart.pack(fill="x")

        # Per-model today
        pm = section(root, "Today by model")
        self.models = tk.Label(pm, text="", bg=PANEL, fg=FG, font=(MONO, 8), justify="left")
        self.models.pack(anchor="w")

        self.footer = tk.Label(root, text="", bg=BG, fg=MUTED, font=(FONT, 7))
        self.footer.pack(side="bottom", anchor="w", padx=10, pady=4)

        self.reader = LogReader()
        self.limits = LimitsFetcher()

        # Tray icon (Windows) / menu-bar item (macOS): closing or minimising the
        # window hides it there; Exit/Quit is in its menu.
        self.events = queue.Queue()
        self.alert_state = self._load_alert_state()
        self.tray = None
        try:
            if IS_WIN:
                self.tray = TrayIcon(RES_DIR / "icon.ico", "Claude Usage", self.events)
            elif IS_MAC:
                self.tray = MacMenuBar(self.events)
        except Exception:
            self.tray = None
        if self.tray:
            root.protocol("WM_DELETE_WINDOW", root.withdraw)
            root.bind("<Unmap>", self._on_unmap)
        if IS_MAC:
            # Clicking the Dock icon brings the window back; Cmd+Q quits.
            root.protocol("WM_DELETE_WINDOW", root.withdraw)
            try:
                root.createcommand("::tk::mac::ReopenApplication", self.show)
                root.createcommand("::tk::mac::Quit", self.exit)
            except Exception:
                pass
        self._poll_events()
        self._tick()

    # ---- near-limit notifications ------------------------------------ #
    def _load_alert_state(self):
        try:
            return json.loads(ALERT_STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_alert_state(self):
        try:
            ALERT_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            items = list(self.alert_state.items())[-40:]      # keep it small
            ALERT_STATE_FILE.write_text(json.dumps(dict(items)), encoding="utf-8")
        except Exception:
            pass

    def _check_alerts(self, data):
        """Notify once per threshold per limit window (a window is identified by
        its reset time, so a new window can alert again)."""
        if not (self.tray or IS_MAC):
            return
        changed = False
        for key, label in self.LIMIT_KEYS:
            item = data.get(key)
            if not (isinstance(item, dict) and item.get("utilization") is not None):
                continue
            pct = float(item["utilization"])
            crossed = [t for t in ALERT_THRESHOLDS if pct >= t]
            if not crossed:
                continue
            level = max(crossed)
            state_key = f"{key}|{(item.get('resets_at') or '')[:16]}"
            if self.alert_state.get(state_key, 0) >= level:
                continue
            self.alert_state[state_key] = level
            changed = True
            title = f"Claude: {label} at {pct:.0f}%"
            if level >= max(ALERT_THRESHOLDS):
                title = f"Claude: {label} almost used up ({pct:.0f}%)"
            reset = human_reset(item.get("resets_at"))
            self._notify(title, (reset[:1].upper() + reset[1:]) if reset
                         else "Approaching your plan limit")
        if changed:
            self._save_alert_state()

    def _notify(self, title, text):
        if self.tray:
            self.tray.notify(title, text)
        elif IS_MAC:
            mac_notify(title, text)

    def _on_unmap(self, event):
        if event.widget is self.root and self.root.state() == "iconic":
            self.root.after(0, self.root.withdraw)

    def show(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        self._tick_now()

    def _tick_now(self):
        self.root.after(50, lambda: (self._render_tokens(), self._render_limits()))

    def exit(self):
        if self.tray:
            self.tray.close()
        self.root.destroy()

    def _poll_events(self):
        try:
            while True:
                ev = self.events.get_nowait()
                if ev == "show":
                    self.show()
                elif ev == "toggle":
                    if self.root.state() in ("withdrawn", "iconic"):
                        self.show()
                    else:
                        self.root.withdraw()
                elif ev == "test":
                    self._notify("Claude usage - test",
                                 "Notifications are working. You'll get one at "
                                 + " and ".join(f"{t}%" for t in ALERT_THRESHOLDS)
                                 + " of a limit.")
                elif ev == "login_toggle":
                    try:
                        set_login_item(not login_item_enabled())
                    except Exception as e:
                        self._notify("Claude Usage Monitor",
                                     f"Couldn't change Start at login: {type(e).__name__}")
                    if hasattr(self.tray, "refresh_login_state"):
                        self.tray.refresh_login_state()
                elif ev == "exit":
                    self.exit()
                    return
        except queue.Empty:
            pass
        self.root.after(150, self._poll_events)

    def _toggle_top(self):
        self.root.attributes("-topmost", self.topmost.get())

    def _force_refresh(self):
        threading.Thread(target=self.limits.fetch_now, daemon=True).start()
        self.root.after(1500, self._render_limits)

    # ---------------------------------------------------------------- #
    def _tick(self):
        try:
            self.reader.scan()
            self._render_tokens()
            self._render_limits()
        except Exception as e:  # never let the UI loop die
            self.footer.config(text=f"Error: {e}")
        self.root.after(LOG_REFRESH_MS, self._tick)

    def _render_limits(self):
        data, err, updated = self.limits.snapshot()
        shown = 0
        for key, _ in self.LIMIT_KEYS:
            bar = self.bars[key]
            item = (data or {}).get(key)
            if isinstance(item, dict) and item.get("utilization") is not None:
                if not bar.winfo_manager():
                    bar.pack(fill="x", pady=(0, 6), before=self.limits_status)
                bar.set(float(item["utilization"]), human_reset(item.get("resets_at")))
                shown += 1
            elif key in ("five_hour", "seven_day"):
                if not bar.winfo_manager():
                    bar.pack(fill="x", pady=(0, 6), before=self.limits_status)
                bar.set(None, "")
            else:
                bar.pack_forget()
        if data:
            self._check_alerts(data)
        if self.tray:
            parts = []
            short = "Claude"                      # menu-bar title on macOS
            for key, name in (("five_hour", "Session"), ("seven_day", "Week")):
                item = (data or {}).get(key)
                if isinstance(item, dict) and item.get("utilization") is not None:
                    pct = float(item["utilization"])
                    parts.append(f"{name} {pct:.0f}%")
                    if key == "five_hour":
                        short = f"Claude {pct:.0f}%"
            tip = "Claude Usage"
            if parts:
                tip += " - " + " | ".join(parts)
            elif err:
                tip += " - plan limits unavailable"
                short = "Claude --"
            self.tray.set_tip(tip, short)
        if err:
            self.limits_status.config(text=f"Plan limits unavailable: {err}", fg=WARN)
        elif updated:
            self.limits_status.config(text=f"Updated {updated:%H:%M:%S}", fg=MUTED)

    def _render_tokens(self):
        now = datetime.now(timezone.utc)
        local_midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        r = self.reader
        S = r._sum

        block_start, block_recs = r.current_block(now)
        today = r.since(local_midnight)
        week = r.since(now - timedelta(days=7))
        recent = r.since(now - timedelta(minutes=10))

        bt = S(block_recs)
        self.stats["block"].config(text=fmt_tokens(sum(bt)))
        self.stats["today"].config(text=fmt_tokens(sum(S(today))))
        self.stats["week"].config(text=fmt_tokens(sum(S(week))))
        rate = sum(S(recent)) / 10
        self.stats["rate"].config(text=fmt_tokens(rate), fg=ACCENT if rate else FG)

        if block_start:
            end = block_start + timedelta(hours=BLOCK_HOURS)
            mins = int((end - now).total_seconds() // 60)
            self.block_info.config(text=f"Block {block_start.astimezone():%H:%M}-{end.astimezone():%H:%M}"
                                        f"  ·  {mins // 60}h {mins % 60}m left  ·  {len(block_recs)} msgs")
        else:
            self.block_info.config(text="No active 5-hour block")
        self.breakdown.config(text=(f"in {fmt_tokens(bt[0]):>8}   out {fmt_tokens(bt[1]):>8}\n"
                                    f"cache write {fmt_tokens(bt[2]):>8}   read {fmt_tokens(bt[3]):>8}"))

        # per model today
        per = defaultdict(lambda: [0, 0, 0, 0, 0])
        for rec in today:
            p = per[rec[1]]
            for i in range(4):
                p[i] += rec[2 + i]
            p[4] += 1
        lines = [f"{m.replace('claude-', '')[:20]:<20} {fmt_tokens(sum(v[:4])):>8}  {v[4]:>4} msg"
                 for m, v in sorted(per.items(), key=lambda kv: -sum(kv[1][:4]))]
        self.models.config(text="\n".join(lines) or "No Claude Code activity today")

        self._draw_chart(now)
        self.footer.config(text=f"{len(r.records)} messages from {len(r.offsets)} log files  ·  "
                                f"logs {datetime.now():%H:%M:%S}")

    def _draw_chart(self, now):
        c = self.chart
        c.update_idletasks()
        w, h = c.winfo_width(), 70
        c.delete("all")
        buckets = [0] * 60
        start = now - timedelta(minutes=60)
        for rec in self.reader.since(start):
            idx = int((rec[0] - start).total_seconds() // 60)
            if 0 <= idx < 60:
                buckets[idx] += sum(rec[2:6])
        peak = max(buckets) or 1
        bw = w / 60
        for i, v in enumerate(buckets):
            if v:
                bh = max(2, (h - 14) * v / peak)
                c.create_rectangle(i * bw + 1, h - bh, (i + 1) * bw - 1, h, fill=ACCENT, width=0)
        c.create_line(0, h - 1, w, h - 1, fill="#3a3c42")
        c.create_text(2, 2, anchor="nw", text=f"peak {fmt_tokens(peak) if max(buckets) else 0}",
                      fill=MUTED, font=(FONT, 7))
        c.create_text(w - 2, 2, anchor="ne", text="now", fill=MUTED, font=(FONT, 7))


def launch_agent_path():
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_AGENT_LABEL}.plist"


def startup_shortcut_path():
    return (Path(os.environ.get("APPDATA", Path.home())) / "Microsoft" / "Windows" / "Start Menu"
            / "Programs" / "Startup" / "Claude Usage Monitor.lnk")


def launch_command():
    """How to start this copy of the monitor: the packaged app itself, or
    Python + this script (pythonw on Windows so no console window opens)."""
    if FROZEN:
        return [sys.executable]
    exe = Path(sys.executable)
    if IS_WIN and exe.with_name("pythonw.exe").exists():
        exe = exe.with_name("pythonw.exe")
    return [str(exe), str(Path(__file__).resolve())]


def login_item_enabled():
    if IS_WIN:
        return startup_shortcut_path().exists()
    if IS_MAC:
        return launch_agent_path().exists()
    return False


def set_login_item(enabled):
    """Start (hidden in the tray / menu bar) when you sign in, or stop doing so."""
    if IS_WIN:
        lnk = startup_shortcut_path()
        if not enabled:
            lnk.unlink(missing_ok=True)
            return
        cmd = launch_command()
        env = dict(os.environ, CUM_LNK=str(lnk), CUM_TARGET=cmd[0],
                   CUM_ARGS=" ".join(f'"{a}"' for a in cmd[1:]) + " --tray",
                   CUM_DIR=str(Path(cmd[-1]).parent),
                   CUM_ICON=(f"{cmd[0]},0" if FROZEN else f"{RES_DIR / 'icon.ico'},0"))
        ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:CUM_LNK);"
              "$s.TargetPath=$env:CUM_TARGET;$s.Arguments=$env:CUM_ARGS.Trim();"
              "$s.WorkingDirectory=$env:CUM_DIR;$s.IconLocation=$env:CUM_ICON;"
              "$s.Description='Live Claude usage monitor';$s.Save()")
        lnk.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       env=env, timeout=60, check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    elif IS_MAC:
        import plistlib
        path = launch_agent_path()
        if not enabled:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        APP_DIR.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as fh:
            plistlib.dump({
                "Label": LAUNCH_AGENT_LABEL,
                "ProgramArguments": launch_command() + ["--tray"],
                "RunAtLoad": True,
                "ProcessType": "Interactive",
                "StandardErrorPath": str(APP_DIR / "launchd.log"),
            }, fh)


def check_connection():
    """Diagnostic: can this copy make an HTTPS request to Anthropic? Sends no
    sign-in, so any HTTP reply (normally 401) means the connection works."""
    try:
        urllib.request.urlopen(urllib.request.Request(USAGE_URL, headers={
            "User-Agent": "claude-usage-monitor/1.0"}), timeout=20, context=ssl_context())
        print("Connection OK")
        return 0
    except urllib.error.HTTPError as e:
        print(f"Connection OK (server replied HTTP {e.code}, expected without a sign-in)")
        return 0
    except Exception as e:
        print(f"Connection FAILED: {type(e).__name__}: {e}")
        return 1


def main():
    if "--check-connection" in sys.argv:
        sys.exit(check_connection())
    for flag, value in (("--install-login-item", True), ("--uninstall-login-item", False)):
        if flag in sys.argv:
            set_login_item(value)
            print("Start at login is now", "on" if login_item_enabled() else "off")
            return
    # A second launch (e.g. the desktop shortcut while it sits in the tray)
    # just brings the running copy's window up (Windows) or exits (macOS:
    # click the Dock or menu-bar icon of the running copy instead).
    try:
        if already_running():
            return
    except Exception:
        pass
    try:  # own taskbar entry/icon instead of Python's
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ClaudeUsageMonitor")
    except Exception:
        pass
    try:  # crisp text on high-DPI screens
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    root = tk.Tk()
    if IS_MAC:
        # macOS Tk uses 72 dpi points, which makes text tiny; scale every font up
        # so the smallest text is about 12-13 px, like normal Mac app text.
        try:
            root.tk.call("tk", "scaling", 1.6)
        except Exception:
            pass
    app = App(root)
    if "--tray" in sys.argv:          # used by the Startup shortcut / login item
        if app.tray or IS_MAC:        # macOS: the Dock icon brings it back
            root.withdraw()
        else:
            root.iconify()
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # pythonw / login items have no console, so record the error and say so.
        import traceback
        log = APP_DIR / "error.log"
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(f"\n--- {datetime.now():%Y-%m-%d %H:%M:%S} ---\n{traceback.format_exc()}")
        except Exception:
            pass
        msg = f"Claude Usage Monitor failed to start. Details were saved to: {log}"
        if IS_WIN:
            ctypes.windll.user32.MessageBoxW(None, msg, "Claude Usage Monitor", 0x10)
        elif IS_MAC:
            mac_notify("Claude Usage Monitor", msg)
        traceback.print_exc()
