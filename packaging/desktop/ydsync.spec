# PyInstaller: три программы в одной папке (общие библиотеки): ydsync (консоль), ydsync-daemon и ydsync-tray (без окна консоли).
# Сборка из корня репозитория: pyinstaller --noconfirm --distpath dist-desktop packaging/desktop/ydsync.spec
import os
import sys

spec_dir = os.path.abspath(os.path.dirname(__file__)) if "__file__" in globals() else os.path.abspath(os.getcwd())
root = os.path.abspath(os.path.join(spec_dir, "..", ".."))
data = [(os.path.join(root, "ydsync", "webui.html"), "ydsync")]
for extra in ("ydsync.svg",):
    pth = os.path.join(root, "packaging", extra)
    if os.path.exists(pth):
        data.append((pth, "."))
hidden = ["ydsync._secret"] if os.path.exists(os.path.join(root, "ydsync", "_secret.py")) else []
hidden += ["watchdog.observers", "certifi"]
try:                                                   # набор сертификатов для macOS (там системных Python не видит)
    from PyInstaller.utils.hooks import collect_data_files
    data += collect_data_files("certifi")
except Exception:
    pass
win = sys.platform == "win32"
mac = sys.platform == "darwin"

def A(script):
    return Analysis([os.path.join(root, "packaging", "desktop", script)], pathex=[root], datas=data,
                    hiddenimports=hidden, excludes=["tkinter", "unittest", "pytest"])

a_cli, a_dm, a_tr = A("entry_cli.py"), A("entry_daemon.py"), A("entry_tray.py")
MERGE((a_cli, "ydsync", "ydsync"), (a_dm, "ydsync-daemon", "ydsync-daemon"), (a_tr, "ydsync-tray", "ydsync-tray"))

# Файлы версии Windows (packaging/desktop/make-version.py): путь к каталогу в YDSYNC_WIN_VERSION_DIR.
vdir = os.environ.get("YDSYNC_WIN_VERSION_DIR", "")
if vdir:
    vdir = os.path.abspath(vdir if os.path.isabs(vdir) else os.path.join(root, vdir))

def ver_file(name):
    pth = os.path.join(vdir, name + ".txt") if vdir else ""
    return pth if win and pth and os.path.exists(pth) else None

def exe(a, name, console):
    return EXE(PYZ(a.pure), a.scripts, [], exclude_binaries=True, name=name, console=console, upx=False,
               version=ver_file(name),
               icon=(os.path.join(root, "packaging", "desktop", "ydsync.ico") if win and os.path.exists(os.path.join(root, "packaging", "desktop", "ydsync.ico")) else None))

e_cli, e_dm, e_tr = exe(a_cli, "ydsync", True), exe(a_dm, "ydsync-daemon", False), exe(a_tr, "ydsync-tray", False)
coll = COLLECT(e_cli, a_cli.binaries, a_cli.datas, e_dm, a_dm.binaries, a_dm.datas, e_tr, a_tr.binaries, a_tr.datas,
               name="ydsync", upx=False)
