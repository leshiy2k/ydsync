"""Браузер по умолчанию в системе пользователя (Linux, Windows, macOS) и признак «на Chromium» (умеет окно --app)."""
import configparser
import glob
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys

CHROMIUM_WORDS = ("chrome", "chromium", "yandex", "browser.exe", "msedge", "edge", "brave", "vivaldi", "opera")
NOT_CHROMIUM = ("firefox", "safari", "librewolf", "waterfox", "falkon", "epiphany", "midori")


def is_chromium_like(exe):
    n = os.path.basename(exe or "").lower()
    if not n or any(w in n for w in NOT_CHROMIUM):
        return False
    return any(w in n for w in CHROMIUM_WORDS)


def _linux_exec_from_desktop(desktop):
    dirs = [os.path.expanduser("~/.local/share/applications"), "/usr/local/share/applications", "/usr/share/applications",
            "/var/lib/snapd/desktop/applications", os.path.expanduser("~/.local/share/flatpak/exports/share/applications"),
            "/var/lib/flatpak/exports/share/applications"]
    for d in os.environ.get("XDG_DATA_DIRS", "").split(":"):
        if d:
            dirs.append(os.path.join(d, "applications"))
    for d in dirs:
        pth = os.path.join(d, desktop)
        if os.path.isfile(pth):
            cp = configparser.RawConfigParser(strict=False)
            try:
                cp.read(pth, encoding="utf-8")
                line = cp.get("Desktop Entry", "Exec")
            except (configparser.Error, OSError, UnicodeDecodeError):
                return None
            try:
                parts = shlex.split(line)
            except ValueError:
                parts = line.split()
            parts = [x for x in parts if x != "env" and "=" not in x.split("/")[0]]
            return parts[0] if parts else None
    return None


def _linux():
    try:
        r = subprocess.run(["xdg-settings", "get", "default-web-browser"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    desktop = r.stdout.strip()
    if r.returncode != 0 or not desktop:
        return None
    exe = _linux_exec_from_desktop(desktop)
    if exe and not os.path.isabs(exe):
        exe = shutil.which(exe) or exe
    return exe or desktop


def _windows():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice") as k:
            prog = winreg.QueryValueEx(k, "ProgId")[0]
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, prog + r"\shell\open\command") as k:
            cmd = winreg.QueryValueEx(k, "")[0]
    except (ImportError, OSError):
        return None
    m = re.match(r'\s*"([^"]+)"', cmd) or re.match(r"\s*(\S+)", cmd)
    return os.path.expandvars(m.group(1)) if m else None


def _mac_app_exe(bundle_id):
    try:
        out = subprocess.run(["mdfind", "kMDItemCFBundleIdentifier == '%s'" % bundle_id], capture_output=True, text=True,
                             timeout=10).stdout.split("\n")
    except (OSError, subprocess.SubprocessError):
        return None
    for app in out:
        info = os.path.join(app.strip(), "Contents", "Info.plist")
        if app.strip().endswith(".app") and os.path.isfile(info):
            try:
                with open(info, "rb") as f:
                    ex = plistlib.load(f).get("CFBundleExecutable")
            except (OSError, plistlib.InvalidFileException, ValueError):
                continue
            if ex:
                return os.path.join(app.strip(), "Contents", "MacOS", ex)
    return None


def _mac():
    pth = os.path.expanduser("~/Library/Preferences/com.apple.LaunchServices/com.apple.launchservices.secure.plist")
    try:
        with open(pth, "rb") as f:
            handlers = plistlib.load(f).get("LSHandlers", [])
    except (OSError, plistlib.InvalidFileException, ValueError):
        return "com.apple.safari"                       # настройки нет: стандартный Safari
    for h in handlers:
        if h.get("LSHandlerURLScheme") in ("https", "http") and h.get("LSHandlerRoleAll"):
            bid = str(h["LSHandlerRoleAll"])
            return _mac_app_exe(bid) or bid
    return "com.apple.safari"


def default_browser():
    """Путь к программе браузера по умолчанию (или его идентификатор), None — определить не удалось."""
    try:
        if os.name == "nt":
            return _windows()
        if sys.platform == "darwin":
            return _mac()
        return _linux()
    except Exception:
        return None


def is_snap(exe):
    try:
        if os.path.realpath(exe).startswith("/snap/") or exe.startswith("/snap/"):
            return True
        with open(exe, "rb") as f:
            head = f.read(4096)
        return head[:2] == b"#!" and b"snap" in head
    except OSError:
        return False
