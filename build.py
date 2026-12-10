"""Builds the standalone app with PyInstaller (same settings locally and in CI).

    pip install pyinstaller          (macOS: also pyobjc-framework-Cocoa pillow certifi)
    python build.py

Windows -> dist/ClaudeUsageMonitor.exe          (single file)
macOS   -> dist/Claude Usage Monitor.app        (zip it with `ditto` to share)
"""
import subprocess
import sys

APP_VERSION = "1.0.2"

args = [
    sys.executable, "-m", "PyInstaller", "claude_usage_monitor.pyw",
    "--noconfirm", "--clean", "--windowed",
    "--add-data", f"icon.ico{';' if sys.platform == 'win32' else ':'}.",
    "--add-data", f"icon.png{';' if sys.platform == 'win32' else ':'}.",
]

if sys.platform == "win32":
    args += ["--onefile", "--name", "ClaudeUsageMonitor", "--icon", "icon.ico"]
elif sys.platform == "darwin":
    args += [
        "--name", "Claude Usage Monitor",
        "--icon", "icon.png",                       # converted to .icns (needs Pillow)
        "--osx-bundle-identifier", "com.github.terhiman.claude-usage-monitor",
        "--hidden-import", "AppKit", "--hidden-import", "Foundation",
        "--hidden-import", "certifi",                # trusted certificates for HTTPS
    ]
else:
    args += ["--onefile", "--name", "claude-usage-monitor"]

print(" ".join(args))
subprocess.run(args, check=True)

if sys.platform == "darwin":
    # Version shown in Finder's Get Info.
    import plistlib
    plist = "dist/Claude Usage Monitor.app/Contents/Info.plist"
    with open(plist, "rb") as fh:
        info = plistlib.load(fh)
    info.update(CFBundleShortVersionString=APP_VERSION, CFBundleVersion=APP_VERSION,
                NSHumanReadableCopyright="MIT licence")
    with open(plist, "wb") as fh:
        plistlib.dump(info, fh)
    # Editing Info.plist breaks the ad-hoc signature PyInstaller applied, and
    # macOS then calls the downloaded app "damaged". Sign it again, then check.
    app = "dist/Claude Usage Monitor.app"
    subprocess.run(["codesign", "--force", "--deep", "--sign", "-", app], check=True)
    subprocess.run(["codesign", "--verify", "--deep", "--strict", "--verbose=2", app], check=True)
