"""«Показать в проводнике»: открыть файловый менеджер той машины, где работает демон, с выбранным файлом или папкой."""
import os
import shutil
import subprocess
import sys
from urllib.parse import quote

from .enghelp import log

LOCAL = ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def available():
    """Есть ли у машины демона рабочий стол: Windows, macOS или Linux с графической сессией (не контейнер)."""
    if sys.platform in ("win32", "darwin"):
        return True
    if os.path.exists("/.dockerenv"):
        return False
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def command(path):
    """Список команд для запуска (по очереди, пока не удастся). Выбор элемента в родительской папке, как в самом проводнике."""
    if sys.platform == "win32":
        return [("explorer /select,\"%s\"" % os.path.normpath(path), True)]
    if sys.platform == "darwin":
        return [(["open", "-R", path], False)]
    cmds = []
    if shutil.which("dbus-send"):
        cmds.append((["dbus-send", "--session", "--print-reply", "--dest=org.freedesktop.FileManager1",
                      "/org/freedesktop/FileManager1", "org.freedesktop.FileManager1.ShowItems",
                      "array:string:file://" + quote(path), "string:"], False))
    cmds.append((["xdg-open", os.path.dirname(path) or "/"], False))
    return cmds


def show(path):
    """Запускает файловый менеджер. Возвращает None или текст ошибки."""
    if not os.path.lexists(path):
        return "нет на этом компьютере (файл только в облаке или ещё не скачан)"
    last = ""
    for cmd, shell in command(path):
        try:
            if shell:       # explorer разбирает командную строку сам: список аргументов он принимает хуже
                subprocess.Popen(cmd)
                return None
            r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=10)
            if r.returncode == 0:
                return None
            last = r.stderr.decode("utf-8", "replace").strip()[:200]
        except (OSError, subprocess.SubprocessError) as e:
            last = str(e)
    log.warning("показать в проводнике %s: %s", path, last)
    return "файловый менеджер не запустился: " + last
