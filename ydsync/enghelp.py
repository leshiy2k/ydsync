"""Engine: общие мелкие функции и константы."""
import datetime
import hashlib
import logging

log = logging.getLogger("ydsync")

# временные файлы других клиентов, которые остаются в облаке при оборванной закачке (родной клиент пишет `имя.filepart`):
# Яндекс считает их готовыми файлами, но содержимое неполное: не скачиваем (бывают десятки гигабайт) и в архив не кладём
REMOTE_TEMP = (".filepart",)
# служебные файлы сторонних программ и систем (Dropbox, macOS, Windows): не скачиваем, не выгружаем (имена в нижнем регистре)
ADOPT_MIN = 16 << 20        # меньше этого искать двойника с другим именем не стоит: проще скачать или выгрузить
FOREIGN_SERVICE = (".dropbox.attr", ".localized", ".ds_store", "thumbs.db", "desktop.ini")
GIB = 1 << 30


class DiskFull(Exception):
    pass


WIN_PATH_MAX = 259       # MAX_PATH (260) без завершающего нуля
WIN_DIR_MAX = 247        # путь папки: Windows оставляет 12 знаков под имя 8.3, поэтому папка не длиннее 248 (с нулём)
_long_ok = None


def long_paths_enabled():
    """Включены ли в Windows длинные пути (HKLM\\SYSTEM\\CurrentControlSet\\Control\\FileSystem\\LongPathsEnabled = 1).
    Вне Windows ограничения нет. Результат запоминается на время работы."""
    global _long_ok
    if _long_ok is None:
        import os
        if os.name != "nt":
            _long_ok = True
        else:
            try:
                import winreg
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as k:
                    _long_ok = int(winreg.QueryValueEx(k, "LongPathsEnabled")[0]) == 1
            except (OSError, ImportError, ValueError):
                _long_ok = False
    return _long_ok


def path_too_long(lp, win):
    """True, если Windows не даст создать файл по этому пути (ограничение MAX_PATH при выключенных длинных путях)."""
    from . import longpath
    if not win or long_paths_enabled() or longpath.active():
        return False
    import os
    return len(lp) > WIN_PATH_MAX or len(os.path.dirname(lp)) > WIN_DIR_MAX


def parse_ts(s):
    try:
        return datetime.datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                return h.hexdigest()
            h.update(b)



def fs_name(name, limit=230):
    """Имя файла для локальной ФС: в Яндексе имя до 255 символов, а на Btrfs/ext4 до 255 БАЙТ (кириллица 2 байта).
    Длинное имя режется по границе символа, в конец добавляется ~хеш, расширение сохраняется."""
    if len(name.encode("utf-8")) <= limit:
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot or len(ext.encode("utf-8")) > 16:
        stem, ext = name, ""
    else:
        ext = "." + ext
    tag = "~" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
    room = limit - len(tag.encode()) - len(ext.encode("utf-8"))
    cut = stem.encode("utf-8")[:room].decode("utf-8", "ignore")
    return cut + tag + ext
