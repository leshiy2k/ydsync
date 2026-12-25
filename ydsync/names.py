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
        try:
            open(p, "w").close()
            return os.path.exists(q)
        finally:
            try:
                os.remove(p)
            except OSError:
                pass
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
    items: [(облачное имя, 'file'|'dir'[, md5])]; current: {облачное имя: уже назначенное}; plain(имя) -> имя по правилу без состояния.
    Возвращает {облачное имя: имя на устройстве}. Уже назначенное сохраняется, новые коллизии получают « (N)».
    Исключение: два файла, различающиеся только регистром и имеющие одинаковый md5, считаются одним файлом
    (получают одно и то же имя на устройстве, без суффикса); если содержимое разошлось, второй получает суффикс."""
    def k(x):
        return fold(x) if ci else x
    info = {it[0]: (it[1], it[2] if len(it) > 2 else None) for it in items}
    plain_keys: dict = {}
    for n in info:
        plain_keys.setdefault(k(plain(n)), []).append(n)
    used: dict = {}
    out: dict = {}
    # владельцы имён: сначала уже назначенные (не «близнецы»), затем те, у кого есть только имя по правилу
    for name in sorted(info):
        loc = current.get(name)
        if loc and (loc == plain(name) or not [o for o in plain_keys.get(k(loc), []) if o != name]):
            used.setdefault(k(loc), name)
    for name in sorted(info):
        if not current.get(name):
            used.setdefault(k(plain(name)), name)

    def twin(a, b):
        (ta, ma), (tb, mb) = info[a], info[b]
        return ci and ta == tb == "file" and ma is not None and ma == mb
    for name in sorted(info, key=lambda n: (n not in current, n)):
        local = current.get(name) or plain(name)
        owner = used.get(k(local))
        if owner is None:
            used[k(local)] = name
        elif owner != name:
            if twin(name, owner):
                local = current.get(owner) or plain(owner)       # тот же файл: то же имя на устройстве
            else:
                local = _unique(local, info[name][0] == "dir", used, ci)
                used[k(local)] = name
        out[name] = local
    return out
