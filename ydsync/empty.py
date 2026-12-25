"""Поиск и удаление пустых папок: пустых и в облаке, и на NAS.

Облако судим по индексу: папка пуста, если в индексе под ней нет файлов и она сама и все вложенные
прочитаны демоном (иначе мы не знаем, что внутри). Перед удалением всё перепроверяется по живому облаку и диску.
"""
import logging
import os
import posixpath

from .uploader import skip_name

log = logging.getLogger("ydsync.empty")


def _has_file_local(lp):
    for _, _, files in os.walk(lp):
        if files:
            return True
    return False


def local_dir_empty(lp):
    """Нет файлов (папки допустимы) или папки нет вовсе."""
    return not os.path.isdir(lp) or not _has_file_local(lp)


def find(eng, progress=None):
    """progress: словарь, в который пишется ход поиска (phase, n), чтобы интерфейс показывал, что поиск идёт."""
    pg = progress if progress is not None else {}
    pg.setdefault("items", [])                    # найденное по ходу: интерфейс показывает это, не дожидаясь конца
    db = eng.db
    counts = set()                                # папки, под которыми есть файл
    file_paths = set()
    pg.update(phase="индекс файлов", n=0)
    for r in db.iter_files():
        pg["n"] += 1
        file_paths.add(r["path"])
        d = posixpath.dirname(r["path"])
        while d and d != "/" and d not in counts:
            counts.add(d)
            d = posixpath.dirname(d)
    # в scanned попадают и отдельно выбранные файлы (scan_file): это не папки, пустыми они не бывают
    scanned = {p for p in eng.scanned if p not in file_paths}
    known = {r["path"] for r in db.q("SELECT path FROM nodes WHERE type='dir'", fresh=False)} | (scanned - {"/"})
    dirs = list(known)
    empty_idx = {d for d in dirs if d not in counts}
    tainted = set()
    for x in empty_idx:
        if x not in scanned:                      # что внутри, не знаем: все родители ненадёжны
            a = x
            while a and a != "/" and a not in tainted:
                tainted.add(a)
                a = posixpath.dirname(a)
    found = {}
    pg.update(phase="пустые папки облака", n=0)
    for d in empty_idx - tainted:
        pg["n"] += 1
        lp = eng.local_path(d)
        if local_dir_empty(lp):
            found[d] = {"path": d, "cloud": True, "local": os.path.isdir(lp)}
            pg["items"].append(found[d])
    # папки только на NAS (в облаке неизвестны) без файлов
    pg.update(phase="папки на устройстве", n=0)
    for walk_root in [r for r in eng.local_roots() if os.path.isdir(r)]:        # зеркало и папки привязок
        for d, subs, files in os.walk(walk_root):
            pg["n"] += 1
            subs[:] = [s for s in subs if not skip_name(s)]
            if d == walk_root:
                continue
            p = eng.cloud_of_local(d)
            if p not in known and not _has_file_local(d):
                found[p] = {"path": p, "cloud": False, "local": True}
                pg["items"].append(found[p])
    # оставляем только самые верхние
    keys = sorted(found)
    top: list = []
    for k in keys:
        if top and (k == top[-1] or k.startswith(top[-1] + "/")):
            continue
        top.append(k)
    out = []
    for k in top:
        it = found[k]
        it["nested"] = sum(1 for x in keys if x.startswith(k + "/"))
        out.append(it)
    return out


def _cloud_has_files(api, p):
    """True/False; None, если папки в облаке нет."""
    stack = [p]
    first = True
    n = 0
    while stack:
        d = stack.pop()
        items = api.list_dir(d)
        n += 1
        if items is None:
            if first:
                return None
            continue
        first = False
        for it in items:
            if it["type"] == "file":
                return True
            stack.append(posixpath.join(d, it["name"]))
        if n > 500:
            return True                            # слишком большая «пустая» ветка: не рискуем
    return False


def delete(eng, paths):
    res = []
    for raw in paths:
        p = "/" + "/".join(x for x in str(raw).split("/") if x)
        r = {"path": p, "ok": False, "msg": ""}
        res.append(r)
        if p == "/":
            r["msg"] = "корень нельзя"
            continue
        lp = eng.local_path(p)
        if os.path.isfile(lp):
            r["msg"] = "это файл, а не папка"
            continue
        if not local_dir_empty(lp):
            r["msg"] = "на устройстве появились файлы"
            continue
        try:
            has = _cloud_has_files(eng.api, p)
            if has:
                r["msg"] = "в облаке есть файлы"
                continue
            if has is False:
                eng.api.trash(p)                   # в корзину Диска, не навсегда
        except Exception as e:
            r["msg"] = str(e)
            continue
        if os.path.isdir(lp):
            for d, subs, _ in os.walk(lp, topdown=False):
                try:
                    os.rmdir(d)
                except OSError as e:
                    r["msg"] = "на устройстве не удалилось: %s" % e
                    break
        eng.db.del_subtree(p)
        eng.sel.forget_subtree(p)
        eng.scanned.difference_update({x for x in eng.scanned if x == p or x.startswith(p + "/")})
        if not r["msg"]:
            r["ok"] = True
        log.info("пустая папка удалена: %s (%s)", p, r["msg"] or "ок")
    return res


class _Stopped(Exception):
    pass


def find_live(eng, progress=None, stop=None, include_excluded=False):
    """Пустые папки в тех частях облака, которых нет в индексе (папки, не выбранные для синхронизации): читает облако
    через API, поэтому долго и по запросу на каждую папку. Папка пуста, если в ней и во всех вложенных нет файлов.
    Явно исключённые («-») пропускаются, пока не попросят. Возвращает (список верхних пустых папок, закончен ли поиск)."""
    pg = progress if progress is not None else {}
    pg.setdefault("items", [])
    api = eng.api
    empties = []
    pg.update(phase="облако через API (невыбранные папки)", n=0)

    seen = set()

    def walk(path):
        """True, если в папке (или глубже) есть файл или это неизвестно (прочитанное индексом, исключённое, ошибка)."""
        if path in eng.scanned:
            return True                                  # эту папку уже ищет обычный поиск по индексу
        if path in seen:
            return True
        seen.add(path)
        if stop is not None and stop.is_set():
            raise _Stopped()
        items = api.list_dir(path)
        pg["n"] += 1
        if items is None:
            return True                                  # папки уже нет или не прочитать: пустой не объявляем
        has = False
        for it in items:
            if stop is not None and stop.is_set():
                raise _Stopped()
            if it["type"] == "file":
                has = True
                continue
            sub = posixpath.join(path, it["name"])
            if not include_excluded and eng.sel.excluded(sub):
                has = True                               # исключённое не трогаем и пустым не считаем
            elif walk(sub):
                has = True
        if not has:
            empties.append(path)
            pg["items"].append({"path": path, "cloud": True, "local": os.path.isdir(eng.local_path(path))})
        return has

    done = True
    try:
        top = api.list_dir("/") or []
        starts = [posixpath.join("/", it["name"]) for it in top if it["type"] == "dir"]
        starts += list(eng.db.unscanned_dirs())          # невыбранные папки внутри прочитанных
        for p in starts:
            if p != "/" and (include_excluded or not eng.sel.excluded(p)):
                walk(p)
    except _Stopped:
        done = False
    found = [{"path": p, "cloud": True, "local": os.path.isdir(eng.local_path(p))} for p in sorted(set(empties))]
    return merge(found, []), done


def merge(a, b):
    """Объединяет списки пустых папок, оставляя только самые верхние (вложенные считаются в «nested»)."""
    items: dict = {}
    for it in list(a) + list(b):
        items.setdefault(it["path"], dict(it))
    keys = sorted(items)
    top: list = []
    for k in keys:
        if top and k.startswith(top[-1] + "/"):
            top_it = items[top[-1]]
            top_it["nested"] = top_it.get("nested", 0) + 1 + items[k].get("nested", 0)
            continue
        top.append(k)
    out = []
    for k in top:
        it = items[k]
        it.setdefault("nested", 0)
        out.append(it)
    return out
