"""Просмотр локального архива (archive_root/ГГГГ-ММ-ДД/путь…) и восстановление файлов из него на устройство."""
import logging
import os
import posixpath
import threading
import re
import shutil

from . import names as _names

log = logging.getLogger("ydsync.archive")

_TS_SUFFIX = re.compile(r"\.\d{10}$")           # engine.dispose_local добавляет «.время», если файл с таким именем уже есть


def safe_abs(eng, rel):
    """Путь внутри архива по относительному; ValueError, если выходит за его пределы."""
    root = eng.archive_root
    parts = [x for x in str(rel or "").replace("\\", "/").split("/") if x]
    if any(x in (".", "..") for x in parts):
        raise ValueError("небезопасный путь: %r" % rel)
    ap = os.path.join(root, *parts)
    if ap != root and not ap.startswith(root + os.sep):
        raise ValueError("путь вне архива: %r" % rel)
    cur = root
    for x in parts[:-1]:                       # ссылка в середине пути увела бы удаление и восстановление за пределы архива
        cur = os.path.join(cur, x)
        if os.path.islink(cur):
            raise ValueError("в пути архива символическая ссылка: %r" % rel)
    if parts and os.path.islink(ap) and os.path.isdir(ap):      # ссылка на каталог: просмотр и удаление пошли бы за пределы архива
        raise ValueError("в архиве символическая ссылка на каталог: %r" % rel)
    return ap, parts


def scan_fs(eng, rel):
    """Содержимое папки архива с диска: [(rel, type, size, mtime)]; None, если папки нет."""
    ap, parts = safe_abs(eng, rel)
    out = []
    try:
        with os.scandir(ap) as it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                    isdir = e.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                out.append(("/".join(parts + [e.name]), "dir" if isdir else "file", 0 if isdir else st.st_size, st.st_mtime))
    except (FileNotFoundError, NotADirectoryError):
        return None
    return out


def refresh(eng, rel):
    """Перечитывает папку архива с диска в индекс (база). Возвращает записи или None, если папки больше нет."""
    rel = "/".join(x for x in str(rel or "").replace("\\", "/").split("/") if x)
    ents = scan_fs(eng, rel)
    with eng._aidx_lock:
        eng._aidx_dirty.discard(rel)
    if ents is None:
        eng.db.aidx_forget(rel) if rel else None
        return None
    eng.db.aidx_set_dir(rel, ents)
    return ents


def mark_dirty(eng, abs_dir):
    """Папка архива (или её содержимое) изменилась: перечитаем её и родителей (фоновый поток или при просмотре)."""
    try:
        rel = os.path.relpath(abs_dir, eng.archive_root).replace(os.sep, "/")
    except ValueError:
        return
    if rel.startswith(".."):
        return
    parts = [] if rel == "." else rel.split("/")
    with eng._aidx_lock:
        for i in range(len(parts) + 1):
            eng._aidx_dirty.add("/".join(parts[:i]))


def _scan_loop(eng, stop=None):
    """Проход по архиву после старта и затем раз в 6 часов (если включён в настройках)."""
    import time
    while stop is None or not stop.is_set():
        try:
            if eng.cfg.get("archive_scan", True):
                scan_all(eng, stop)
        except Exception:
            log.exception("архив: фоновый проход")
            eng.arch_scan["state"] = "ошибка"
        stopped = eng.arch_scan.get("state") == "остановлен"
        for _ in range(6 * 720):
            if stop is not None and stop.is_set():
                return
            time.sleep(5)
            if stopped and eng.cfg.get("archive_scan", True):
                break                                   # проход остановили настройкой, потом включили снова


def worker(eng, stop=None):
    """Фон: после старта пересверка уже известных папок индекса с диска, дальше обработка помеченных изменённых."""
    import time
    time.sleep(30)
    try:
        for rel in eng.db.aidx_scanned_dirs():
            if stop is not None and stop.is_set():
                return
            refresh(eng, rel)
            time.sleep(0.05)
    except Exception:
        log.exception("архив: пересверка индекса")
    threading.Thread(target=_scan_loop, args=(eng, stop), daemon=True, name="aidx-scan").start()
    while stop is None or not stop.is_set():
        time.sleep(5)
        with eng._aidx_lock:
            todo = sorted(eng._aidx_dirty)
        for rel in todo:
            try:
                if eng.db.aidx_scanned(rel) or rel == "":
                    refresh(eng, rel)
                else:
                    with eng._aidx_lock:
                        eng._aidx_dirty.discard(rel)
            except Exception:
                log.exception("архив: обновление индекса %s", rel)


def _hash_file(eng, f, mbps, stop):
    """md5 с ограничением скорости чтения (МБ/с); None, если остановили или файл недоступен."""
    import hashlib
    import time
    h = hashlib.md5()
    chunk = 1 << 20
    try:
        with open(f, "rb") as fh:
            while True:
                t0 = time.time()
                b = fh.read(chunk)
                if not b:
                    return h.hexdigest()
                h.update(b)
                if (stop is not None and stop.is_set()) or not eng.cfg.get("archive_scan", True):
                    return None
                if mbps > 0:
                    need = len(b) / (mbps * 1048576.0) - (time.time() - t0)
                    if need > 0:
                        time.sleep(need)
    except OSError:
        return None


def _wait_idle(eng, stop=None):
    """Проход по архиву уступает скачиванию: пока в очереди скачивания есть файлы, ждём (база и диск заняты ими).
    False, если проход остановили."""
    import time
    st = eng.arch_scan
    while True:
        if (stop is not None and stop.is_set()) or not eng.cfg.get("archive_scan", True):
            return False
        try:
            busy = bool(eng.db.qr("SELECT 1 FROM dlq LIMIT 1", fresh=False))
        except Exception:
            busy = False
        if not busy:
            if st.get("state") == "ждёт загрузку":
                st["state"] = "идёт"
            return True
        st["state"] = "ждёт загрузку"
        time.sleep(15)


def scan_all(eng, stop=None):
    """Один проход по всему архиву: заполняет индекс папок и md5 файлов, о которых база не знает (в том числе чужих,
    например скачанные другой программой). Чтение ограничено по скорости (archive_hash_mbps), проход можно остановить настройкой."""
    import time
    st = eng.arch_scan
    st.update({"state": "идёт", "dirs": 0, "files": 0, "hashed": 0, "bytes": 0, "t0": time.time(), "cur": ""})
    mbps = float(eng.cfg.get("archive_hash_mbps") or 0)
    known = eng.db.arch_all()                          # apath -> (size, mtime)
    todo = [""]
    while todo:
        if (stop is not None and stop.is_set()) or not eng.cfg.get("archive_scan", True):
            st["state"] = "остановлен"
            return
        if not _wait_idle(eng, stop):
            st["state"] = "остановлен"
            return
        rel = todo.pop()
        try:
            ents = refresh(eng, rel)
        except Exception:
            log.exception("архив: индекс %s", rel)
            continue
        st["dirs"] += 1
        time.sleep(0.2)
        for e_rel, typ, size, mtime in ents or []:
            if typ == "dir":
                todo.append(e_rel)
                continue
            st["files"] += 1
            parts = e_rel.split("/")
            if len(parts) < 2 or mbps <= 0:
                continue                                   # файл прямо в корне архива или хеширование выключено
            ap = os.path.join(eng.archive_root, *parts)
            old = known.get(ap)
            if old is not None and old[0] == size and abs(old[1] - mtime) < 2:
                continue
            if not _wait_idle(eng, stop):
                st["state"] = "остановлен"
                return
            st["cur"] = e_rel
            md5 = _hash_file(eng, ap, mbps, stop)
            if md5 is None:
                if not os.path.exists(ap):
                    continue
                st["state"] = "остановлен"
                return
            sub = _TS_SUFFIX.sub("", "/".join(parts[1:]))
            eng.db.arch_put(ap, "/" + sub, md5, size, mtime)
            st["hashed"] += 1
            st["bytes"] += size
    st["state"] = "готово"
    st["t1"] = time.time()
    log.info("архив: проход завершён: папок %d, файлов %d, посчитано md5 у %d (%.1f ГБ)",
             st["dirs"], st["files"], st["hashed"], st["bytes"] / 1e9)


def cloud_name(eng, rel, typ):
    """Имя элемента архива так, как оно называется в облаке. В архив файлы кладутся с именем, подправленным для Windows
    (запрещённые символы заменены), а облачный путь записан в таблице arch. None: имя на диске и есть облачное или оно неизвестно."""
    if not eng.fs_win:
        return None
    parts = rel.split("/")
    k = len(parts) - 1                               # parts[0] - дата, облачному пути соответствует parts[1:]
    if k < 1:
        return None
    ap = os.path.join(eng.archive_root, *parts)
    if typ == "file":
        cp = eng.db.arch_get(ap)
        if not cp:
            return None
        base = posixpath.basename(cp)
        disk = parts[-1]
        suffix = ""
        m = _TS_SUFFIX.search(disk)
        if m and not disk == _names.sanitize_win(base):
            suffix = m.group(0)
        return base + suffix if _names.sanitize_win(base) + suffix == disk else None
    row = eng.db.arch_under(ap)                      # у папок своей записи нет: берём любую запись внутри
    if not row:
        return None
    comps = [x for x in row.split("/") if x]
    if len(comps) < k:
        return None
    c = comps[k - 1]
    return c if _names.sanitize_win(c) == parts[-1] else None


def list_dir(eng, rel="", fresh=False):
    """Содержимое папки архива: из индекса в базе; с диска только если папка ещё не читалась, помечена
    изменённой или запрошено обновление."""
    ap, parts = safe_abs(eng, rel)
    key = "/".join(parts)
    with eng._aidx_lock:
        dirty = key in eng._aidx_dirty
    if fresh or dirty or not eng.db.aidx_scanned(key):
        ents = refresh(eng, key)
        rows = [{"path": e[0], "type": e[1], "size": e[2], "mtime": e[3]} for e in (ents or [])]
    else:
        rows = eng.db.aidx_children(key)
    out = []
    for r in rows:
        disk = r["path"].rsplit("/", 1)[-1]
        shown = cloud_name(eng, r["path"], r["type"]) or disk
        it = {"name": shown, "type": r["type"], "size": 0 if r["type"] == "dir" else r["size"],
              "mtime": r["mtime"], "rel": r["path"]}
        if shown != disk:
            it["disk"] = disk                        # как лежит на диске (подсказка)
        out.append(it)
    out.sort(key=lambda x: (x["type"] != "dir", x["name"].casefold()), reverse=False)
    if not parts:                                    # корень: свежие даты сверху
        out.sort(key=lambda x: x["name"], reverse=True)
    return {"rel": key, "items": out[:5000], "truncated": len(out) > 5000}


def _files(ap):
    if os.path.isfile(ap):
        yield ap
        return
    for r, _, fs in os.walk(ap):
        for f in sorted(fs):
            yield os.path.join(r, f)


def _unique(lp):
    if not os.path.lexists(lp):
        return lp
    base, ext = os.path.splitext(lp)
    n = 2
    while os.path.lexists("%s (%d)%s" % (base, n, ext)):
        n += 1
    return "%s (%d)%s" % (base, n, ext)


def _prune_tree(eng, ap):
    """Убирает пустые папки внутри ap, потом саму ap и пустых родителей (в пределах архива)."""
    if os.path.isdir(ap):
        for r, ds, _ in os.walk(ap, topdown=False):
            for d in ds:
                try:
                    os.rmdir(os.path.join(r, d))
                except OSError:
                    pass
        eng.prune_archive(ap)
    else:
        eng.prune_archive(os.path.dirname(ap))


def restore(eng, rels):
    """Возвращает файлы из архива на прежние места в зеркале (при совпадении имени добавляется « (2)»).
    Результат: {"restored": n, "errors": [...], "upload": включена ли выгрузка}."""
    done, errors = 0, []
    for rel in rels:
        try:
            ap, parts = safe_abs(eng, rel)
        except ValueError as e:
            errors.append(str(e))
            continue
        if len(parts) < 2 and not (len(parts) == 1 and os.path.isdir(ap)):
            errors.append("не архивная запись: %s" % rel)
            continue
        if not os.path.lexists(ap):
            errors.append("нет в архиве: %s" % rel)
            continue
        day_dir = os.path.join(eng.archive_root, parts[0])
        for f in list(_files(ap)):
            sub = os.path.relpath(f, day_dir).replace(os.sep, "/")
            sub = _TS_SUFFIX.sub("", sub)
            cloud = eng.db.arch_get(f) or "/" + sub      # исходный облачный путь (имя на диске могло быть сокращено)
            try:
                lp = _unique(eng.local_path(cloud))
                os.makedirs(os.path.dirname(lp), exist_ok=True)
                shutil.move(f, lp)
            except (OSError, ValueError) as e:
                errors.append("%s: %s" % (cloud, e))
                continue
            final = eng.cloud_of_local(lp)
            eng.sel.add_includes([final])
            eng.db.arch_del(f)
            eng.ev("восстановлен из архива (вручную)", final, f)
            done += 1
        _prune_tree(eng, ap)
        mark_dirty(eng, os.path.dirname(ap))
    if done:
        eng.request_cycle()
    log.info("архив: вручную возвращено на устройство файлов: %d", done)
    return {"restored": done, "errors": errors[:20], "upload": bool(eng.cfg.get("upload_enabled"))}


def purge(eng, rels):
    """Окончательно удаляет записи архива."""
    n, errors = 0, []
    for rel in rels:
        try:
            ap, parts = safe_abs(eng, rel)
        except ValueError as e:
            errors.append(str(e))
            continue
        if not parts or not os.path.lexists(ap):
            continue
        n += sum(1 for _ in _files(ap))
        try:
            if os.path.isdir(ap):
                shutil.rmtree(ap)
            else:
                os.remove(ap)
        except OSError as e:
            errors.append("%s: %s" % (rel, e))
            continue
        eng.db.arch_del_prefix(ap)
        eng.db.arch_del(ap)
        eng.prune_archive(os.path.dirname(ap))
        mark_dirty(eng, os.path.dirname(ap))
        eng.ev("удалён из архива навсегда", "/" + "/".join(parts[1:]) if len(parts) > 1 else "/" + parts[0], rel)
    eng._arch_idx = None
    return {"purged": n, "errors": errors[:20]}


def purge_all(eng):
    """Окончательно удаляет всё содержимое архива (сама папка archive_root остаётся)."""
    try:
        names = sorted(os.listdir(eng.archive_root))
    except OSError:
        return {"purged": 0, "errors": []}
    n, errors = 0, []
    for i in range(0, len(names), 50):
        r = purge(eng, names[i:i + 50])
        n += r["purged"]
        errors += r["errors"]
    return {"purged": n, "errors": errors[:20]}
