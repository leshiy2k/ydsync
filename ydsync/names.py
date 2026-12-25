"""Имена файлов на устройстве.

Облачное имя годится не для каждой файловой системы: Windows запрещает часть символов и названий, а Windows и macOS
по умолчанию не различают регистр (на macOS ещё и разные записи одной буквы Юникода считаются одним именем). Правило без
состояния (`plain`) делает из облачного имени допустимое; если из-за него или регистра два имени в одной папке совпали,
второму добавляется « (1)», « (2)» и т.д., как в родном клиенте. Такое имя запоминается в таблице fsnames, потому что
по одному имени понять его нельзя: оно зависит от соседей.
"""
import os
import posixpath
import unicodedata

_BAD = '<>:"/\\|?*'
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {"COM%d" % i for i in range(1, 10)} | {"LPT%d" % i for i in range(1, 10)}


def sanitize_win(name, colon="-"):
    """Имя, допустимое в Windows: запрещённые символы, управляющие символы, точка или пробел в конце, зарезервированные имена.
    Двоеточие заменяется на «-» (как в родном клиенте), остальные запрещённые символы на «_».
    До 0.34 двоеточие тоже заменялось на «_» (colon="_"): такие имена уже лежат на дисках, см. Engine.migrate_colon_names."""
    out = "".join(colon if c == ":" else ("_" if (c in _BAD or ord(c) < 32) else c) for c in name)
    body = out.rstrip(" .")
    out = body + "_" * (len(out) - len(body))
    stem = out.split(".", 1)[0].rstrip(" ")
    if stem.upper() in _RESERVED:
        out = "_" + out
    return out or "_"


def fold(name):
    """Ключ сравнения имён на файловой системе без учёта регистра."""
    return unicodedata.normalize("NFC", name).casefold()


def case_insensitive(root):
    """Не различает ли каталог регистр: пробный файл. Нет каталога или не получилось: считаем, что различает (Linux)."""
    if not root or not os.path.isdir(root):
        return False
    p = os.path.join(root, ".ydsync-case-probe")
    q = os.path.join(root, ".YDSYNC-CASE-PROBE")
    try:
        open(p, "w").close()
        try:
            return os.path.exists(q)
        finally:
            os.remove(p)
    except OSError:
        return False


def _unique(local, is_dir, used, ci):
    stem, ext = (local, "") if is_dir else posixpath.splitext(local)
    n = 1
    while True:
        cand = "%s (%d)%s" % (stem, n, ext)
        if (fold(cand) if ci else cand) not in used:
            return cand
        n += 1


def assign(items, current, plain, ci):
    """Имена на устройстве для детей одной папки.
    items: [(облачное имя, 'file'|'dir')]; current: {облачное имя: уже назначенное}; plain(имя) -> имя по правилу без состояния.
    Возвращает {облачное имя: имя на устройстве}. Уже назначенное сохраняется, новые коллизии получают « (N)»."""
    used, out = {}, {}
    for name, t in sorted(items, key=lambda x: (x[0] not in current, x[0])):
        local = current.get(name) or plain(name)
        key = fold(local) if ci else local
        if key in used and used[key] != name:
            local = _unique(local, t == "dir", used, ci)
            key = fold(local) if ci else local
        used[key] = name
        out[name] = local
    return out
