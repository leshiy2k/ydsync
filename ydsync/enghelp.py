"""Engine: общие мелкие функции и константы."""
import datetime
import hashlib
import logging

log = logging.getLogger("ydsync")
GIB = 1 << 30


class DiskFull(Exception):
    pass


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
