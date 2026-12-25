"""Сохранение содержимого корзины Яндекс.Диска в локальный архив.

Корзину читаем страницами; у файлов в ней есть md5, размер и прямая ссылка. Файл, которого у нас ещё нет
(по md5 и размеру в архиве или по исходному пути в зеркале), скачивается в archive_root/<дата удаления>/<исходный путь>
и записывается в таблицу arch, так что дальше он находится при восстановлении так же, как остальной архив.
Два режима: «scan» только считает (ничего не качает), «download» качает недостающее. Запуск только по кнопке."""
import concurrent.futures as cf
import datetime
import hashlib
import logging
import os
import shutil
import threading
import time

log = logging.getLogger("ydsync.trashsync")

PAGE = 100
WORKERS = 2
_lock = threading.Lock()


def new_state():
    return {"state": "нет", "mode": "", "files": 0, "bytes": 0, "have_files": 0, "have_bytes": 0,
            "todo_files": 0, "todo_bytes": 0, "done_files": 0, "done_bytes": 0, "errors": 0,
            "last_error": "", "t0": 0.0, "t1": 0.0, "now": [], "cur": ""}


def _day(eng, deleted):
    """Папка даты: день удаления (по местному времени); если он старше срока хранения архива, то сегодняшний."""
    today = datetime.date.today()
    try:
        d = datetime.datetime.fromisoformat(str(deleted)).astimezone().date()
    except (TypeError, ValueError):
        d = today
    keep = int(eng.cfg.get("archive_keep_days") or 0)
    if keep > 0 and d < today - datetime.timedelta(days=keep - 1):
        d = today
    return d.isoformat()


def _entries(eng, stop):
    """Файлы корзины: словари {origin, md5, size, file, deleted, modified, tpath}; ссылки свежие (страница за страницей)."""
    api = eng.api

    def walk(path, top):
        offset = 0
        while True:
            items, total = api.trash_page(path, offset, PAGE)
            for it in items:
                if stop.is_set():
                    return
                if it.get("type") == "dir":
                    yield from walk(it["path"], top if top is not None else it)
                else:
                    t = top if top is not None else it
                    org = str(t.get("origin_path") or "")
                    org = org[5:] if org.startswith("disk:") else org
                    if top is not None:
                        rel = it["path"][len(top["path"]):]
                        org = org.rstrip("/") + rel
                    yield {"origin": org, "md5": it.get("md5"), "size": int(it.get("size") or 0), "file": it.get("file"),
                           "deleted": t.get("deleted"), "modified": it.get("modified"), "tpath": it["path"]}
            offset += len(items)
            if not items or offset >= total:
                return

    yield from walk("trash:/", None)


def _target(eng, e):
    """Путь в архиве для файла из корзины; None, если исходный путь непригоден."""
    parts = [x for x in str(e["origin"]).split("/") if x]
    if not parts or any(x in (".", "..") for x in parts):
        return None
    return os.path.join(eng.archive_root, _day(eng, e["deleted"]), *parts)


def _have(eng, e):
    """Такой файл у нас уже есть: в архиве (md5 + размер, файл на месте) или в зеркале по исходному пути."""
    md5, size = e.get("md5"), e["size"]
    if not md5:
        return False
    for r in eng.db.arch_find(md5, size):
        try:
            if os.path.getsize(r["apath"]) == size:
                return True
        except OSError:
            pass
    loc = eng.db.local_get(e["origin"])
    return bool(loc is not None and loc["md5"] == md5 and loc["size"] == size)


def archive_copy(eng, md5, size):
    """Путь копии с таким md5 и размером в архиве (относительно archive_root) или None."""
    if not md5:
        return None
    for r in eng.db.arch_find(md5, size):
        try:
            if os.path.getsize(r["apath"]) == size:
                rel = os.path.relpath(r["apath"], eng.archive_root).replace(os.sep, "/")
                if not rel.startswith(".."):
                    return rel
        except OSError:
            pass
    return None


def _unique(path):
    if not os.path.lexists(path):
        return path
    base, ext = os.path.splitext(path)
    n = 2
    while os.path.lexists("%s (%d)%s" % (base, n, ext)):
        n += 1
    return "%s (%d)%s" % (base, n, ext)


def _fetch_one(eng, e, st, stop):
    tgt = _target(eng, e)
    if tgt is None or not e.get("file") or not e.get("md5"):
        raise RuntimeError("нет ссылки, md5 или пути")
    free = shutil.disk_usage(eng.archive_root if os.path.isdir(eng.archive_root) else os.path.dirname(eng.archive_root)).free
    if free < e["size"] + (1 << 30):
        raise RuntimeError("мало места для архива")
    os.makedirs(eng.tmpdir, exist_ok=True)
    tmp = os.path.join(eng.tmpdir, hashlib.sha1(e["tpath"].encode()).hexdigest() + ".trash.part")
    got = None
    for attempt in range(3):
        if stop.is_set():
            return False
        try:
            got = eng.api.fetch(e["file"], tmp, e["size"])
            break
        except Exception as ex:
            if attempt == 2:
                raise
            log.warning("корзина: %s: %s (попытка %d)", e["origin"], ex, attempt + 1)
            time.sleep(2 ** attempt)
    if os.path.getsize(tmp) != e["size"] or got != e["md5"]:
        os.remove(tmp)
        raise RuntimeError("не сошлась проверка md5")
    tgt = _unique(tgt) if os.path.lexists(tgt) and os.path.getsize(tgt) != e["size"] else tgt
    if not os.path.lexists(tgt):
        os.makedirs(os.path.dirname(tgt), exist_ok=True)
        ts = None
        try:
            ts = datetime.datetime.fromisoformat(str(e.get("modified"))).timestamp() if e.get("modified") else None
        except ValueError:
            pass
        if ts:
            os.utime(tmp, (ts, ts))
        shutil.move(tmp, tgt)
    else:
        os.remove(tmp)
    eng.db.arch_put(tgt, e["origin"], e["md5"], e["size"], os.stat(tgt).st_mtime)
    from . import archive
    archive.mark_dirty(eng, os.path.dirname(tgt))
    eng._arch_idx = None
    eng.ev("сохранён из корзины в архив", e["origin"], tgt)
    return True


def run(eng, mode, stop):
    """mode: "scan" (только подсчёт) или "download" (скачать недостающее). Один проход за раз."""
    st = eng.trash_imp
    if not _lock.acquire(blocking=False):
        return
    try:
        st.clear()
        st.update(new_state())
        st.update({"state": "идёт", "mode": mode, "t0": time.time()})
        ex = cf.ThreadPoolExecutor(max_workers=WORKERS) if mode == "download" else None
        pending = []

        active = []

        def job(e):
            with eng.stat_lock:
                active.append(e["origin"])
                st["now"] = list(active)
            try:
                if _fetch_one(eng, e, st, stop):
                    with eng.stat_lock:
                        st["done_files"] += 1
                        st["done_bytes"] += e["size"]
            except Exception as ex_:
                st["errors"] += 1
                st["last_error"] = ("%s: %s" % (e["origin"], ex_))[:300]
                log.warning("корзина: не сохранён %s: %s", e["origin"], ex_)
            finally:
                with eng.stat_lock:
                    if e["origin"] in active:
                        active.remove(e["origin"])
                    st["now"] = list(active)

        try:
            for e in _entries(eng, stop):
                if stop.is_set():
                    break
                st["files"] += 1
                st["bytes"] += e["size"]
                st["cur"] = e["origin"]
                if _have(eng, e):
                    st["have_files"] += 1
                    st["have_bytes"] += e["size"]
                    continue
                st["todo_files"] += 1
                st["todo_bytes"] += e["size"]
                if ex is not None:
                    pending.append(ex.submit(job, e))
                    while len([f for f in pending if not f.done()]) >= WORKERS * 4 and not stop.is_set():
                        time.sleep(0.2)
            for f in pending:
                f.result()
            st["state"] = "остановлен" if stop.is_set() else "готово"
        except Exception as ex_:
            st["state"] = "ошибка"
            st["last_error"] = str(ex_)[:300]
            log.exception("корзина: проход")
        finally:
            if ex is not None:
                ex.shutdown(wait=True)
            st["t1"] = time.time()
            st["now"], st["cur"] = [], ""
        log.info("корзина (%s): %s; файлов %d (%.1f ГБ), уже есть %d, недостающих %d (%.1f ГБ), сохранено %d, ошибок %d",
                 mode, st["state"], st["files"], st["bytes"] / 1e9, st["have_files"], st["todo_files"],
                 st["todo_bytes"] / 1e9, st["done_files"], st["errors"])
    finally:
        _lock.release()
    if mode == "download":
        # сохранение создаёт папки перед записью файлов (в том числе при остановке и ошибках): после прохода
        # блокировка свободна, пустые папки архива убираем сразу, не дожидаясь суточной очистки
        try:
            eng.prune_empty_archive()
        except Exception:
            log.exception("очистка пустых папок архива после корзины")


def start(eng, mode):
    """Запускает проход в фоне; False, если уже идёт."""
    if _lock.locked():
        return False
    eng.trash_stop = threading.Event()
    threading.Thread(target=run, args=(eng, mode, eng.trash_stop), daemon=True, name="trash-import").start()
    return True


def stop(eng):
    ev = getattr(eng, "trash_stop", None)
    if ev is not None:
        ev.set()
