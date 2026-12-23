"""Операции над файлами и папками из веб-интерфейса: создать папку, переименовать, переместить, копировать.
Сначала меняем облако, затем зеркало на устройстве и базу (чтобы выгрузка не приняла перенос за «удалено + новое»)."""
import logging
import os
import threading
import posixpath
import shutil
import time
import uuid

from .db import sub_range  # noqa: F401  (используется косвенно через db)
from .selection import norm

log = logging.getLogger("ydsync")


def valid_name(name):
    n = (name or "").strip()
    if not n or "/" in n or "\x00" in n or n in (".", ".."):
        raise ValueError("недопустимое имя")
    if len(n) > 255:
        raise ValueError("имя длиннее 255 символов")
    return n


def _join(parent, name):
    return posixpath.join(parent if parent else "/", name)


def _under(p, base):
    return p == base or p.startswith(base.rstrip("/") + "/")


def _exists(eng, p):
    return eng.api.meta(p) is not None


def unique_name(eng, parent, name, copy=False):
    if not _exists(eng, _join(parent, name)):
        return name
    stem, ext = posixpath.splitext(name)
    if not stem:
        stem, ext = name, ""
    for i in range(1, 1000):
        cand = "%s (копия%s)%s" % (stem, "" if i == 1 else " %d" % i, ext)
        if not _exists(eng, _join(parent, cand)):
            return cand
    raise ValueError("не подобрать свободное имя")


def _put_node(eng, p, typ="dir"):
    eng.db.put_nodes([(p, posixpath.dirname(p) or "/", typ, None, None, None)])


def _scan_new(eng, newp):
    try:
        eng.scan([(newp, True)])
    except Exception as e:                      # индекс дочитает обычный цикл
        log.warning("обход после операции %s: %s", newp, e)


def make_dir(eng, parent, name):
    parent = norm(parent)
    name = valid_name(name)
    p = _join(parent, name)
    if _exists(eng, p):
        raise ValueError("«%s» уже существует" % name)
    if parent != "/" and not _exists(eng, parent):
        raise ValueError("родительской папки нет в облаке")
    if eng.offline(p):
        raise ValueError("папка привязки недоступна на устройстве: %s" % eng.base_for(p))
    eng.api.mkdir(p)
    os.makedirs(eng.local_path(p), exist_ok=True)          # на устройстве папка появляется сразу, даже если родитель только в облаке
    _put_node(eng, p)
    eng.db.mark_scanned(p, 0.0)                            # новая папка пуста: не ждём обхода, значок сразу верный
    eng.scanned.add(p)
    eng.sel.add_includes([p])
    eng.request_cycle()
    log.info("создана папка: %s", p)
    eng.ev("создана папка", p)
    return p


def _rewrite_state(eng, old, new, was_wanted):
    """Переносим локальные записи, правила выбора и закрепления со старого пути на новый."""
    for r in eng.db.local_in_subtree(old):
        np = new + r["path"][len(old):]
        eng.db.local_put(np, r["md5"], r["size"], r["mtime"])
        eng.db.local_del(r["path"])
    eng.db.del_subtree(old)
    for rp, inc in list(eng.sel.rules):
        if _under(rp, old):
            eng.sel.forget(rp)
            eng.sel.set_rule(new + rp[len(old):], inc)
    for x in [x for x in eng.db.pins() if _under(x, old)]:
        eng.db.pin_del(x)
        eng.db.pin_add(new + x[len(old):])
    eng.reload_pins()
    eng.scanned.difference_update({x for x in eng.scanned if _under(x, old)})
    if was_wanted and not eng.wanted(new):
        eng.sel.add_includes([new])


def _move_local(eng, old, new):
    lo, ln = eng.local_path(old), eng.local_path(new)
    if not os.path.lexists(lo):
        return
    os.makedirs(os.path.dirname(ln), exist_ok=True)
    try:
        os.rename(lo, ln)
    except OSError:
        shutil.move(lo, ln)
    eng.prune(os.path.dirname(lo))


def move(eng, src, dst):
    """Переименование и перемещение: src -> dst (полные пути, dst не существует)."""
    src, dst = norm(src), norm(dst)
    if src == "/" or _under(dst, src):
        raise ValueError("нельзя переместить папку в саму себя")
    if _exists(eng, dst):
        raise ValueError("«%s» уже существует" % posixpath.basename(dst))
    was = eng.wanted(src)
    eng.api.move(src, dst)
    _move_local(eng, src, dst)
    _rewrite_state(eng, src, dst, was)
    _put_node(eng, dst, "dir" if os.path.isdir(eng.local_path(dst)) else "file")
    if eng.wanted(dst):
        _scan_new(eng, dst)
    eng.request_cycle()
    log.info("перемещено: %s -> %s", src, dst)
    eng.ev("перемещён / переименован", src, "→ " + dst)
    eng.ev("появился (перемещён)", dst, "← " + src)
    return dst


def rename(eng, path, name):
    path = norm(path)
    name = valid_name(name)
    if path == "/":
        raise ValueError("корень нельзя")
    if name == posixpath.basename(path):
        return path
    return move(eng, path, _join(posixpath.dirname(path), name))


def copy(eng, src, dst):
    src, dst = norm(src), norm(dst)
    if src == "/" or _under(dst, src):
        raise ValueError("нельзя скопировать папку в саму себя")
    was = eng.wanted(src)
    eng.api.copy(src, dst)
    ls, ld = eng.local_path(src), eng.local_path(dst)
    if os.path.lexists(ls):
        os.makedirs(os.path.dirname(ld), exist_ok=True)
        if os.path.isdir(ls):
            shutil.copytree(ls, ld, copy_function=shutil.copy2)
        else:
            shutil.copy2(ls, ld)
        for r in eng.db.local_in_subtree(src):
            eng.db.local_put(dst + r["path"][len(src):], r["md5"], r["size"], r["mtime"])
    if was:
        eng.sel.add_includes([dst])
        _put_node(eng, dst, "dir" if os.path.isdir(ld) else "file")
        _scan_new(eng, dst)
    eng.request_cycle()
    log.info("скопировано: %s -> %s", src, dst)
    eng.ev("скопирован", src, "→ " + dst)
    eng.ev("появился (копия)", dst, "← " + src)
    return dst


def paste(eng, mode, paths, dest):
    dest = norm(dest)
    res = []
    for raw in paths:
        src = norm(raw)
        r = {"path": src, "ok": False, "msg": "", "new": ""}
        res.append(r)
        try:
            base = posixpath.basename(src)
            if mode == "cut":
                if (posixpath.dirname(src) or "/") == dest:
                    r["ok"] = True
                    r["new"] = src
                    continue
                name = unique_name(eng, dest, base)
                r["new"] = move(eng, src, _join(dest, name))
            else:
                name = unique_name(eng, dest, base, copy=True)
                r["new"] = copy(eng, src, _join(dest, name))
            r["ok"] = True
        except Exception as e:
            r["msg"] = str(e)
            log.warning("вставка %s -> %s: %s", src, dest, e)
    return res


def _free_name(eng, folder, name):
    """Имя, свободное и в облаке, и на NAS (иначе « (копия)», « (копия 2)»…)."""
    stem, ext = posixpath.splitext(name)
    if not stem:
        stem, ext = name, ""
    cand = name
    for i in range(0, 1000):
        if i:
            cand = "%s (копия%s)%s" % (stem, "" if i == 1 else " %d" % i, ext)
        p = _join(folder, cand)
        if not os.path.lexists(eng.local_path(p)) and not _exists(eng, p):
            return cand
    raise ValueError("не подобрать свободное имя")


def receive_upload(eng, folder, name, read, length):
    """Файл с компьютера пользователя: принимаем его и сразу кладём на место в зеркале (виден как «ждёт выгрузки»),
    а в облако отправляем отдельным потоком вне очереди; повторного скачивания нет.
    read(n): читает очередной кусок тела запроса. Возвращает словарь с итогом (cloud=None: уже отправляется)."""
    folder = norm(folder)
    name = valid_name(name)
    if folder != "/" and not _exists(eng, folder):
        raise ValueError("такой папки нет в облаке")
    if eng.offline(folder):
        raise ValueError("папка привязки недоступна на устройстве: %s" % eng.base_for(folder))
    base = eng.base_for(folder)
    if shutil.disk_usage(base if os.path.isdir(base) else os.path.dirname(base)).free \
            - length < eng.cfg["min_free_gb"] * (1 << 30):
        raise ValueError("мало места на устройстве")
    final = _free_name(eng, folder, name)
    p = _join(folder, final)
    lp = eng.local_path(p)
    tmpd = eng.tmp_for(p)
    os.makedirs(tmpd, exist_ok=True)
    tmp = os.path.join(tmpd, uuid.uuid4().hex + ".upload")
    got = 0
    try:
        with open(tmp, "wb") as f:
            while got < length:
                chunk = read(min(1 << 20, length - got))
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
        if got != length:
            raise ValueError("передача файла оборвалась")
        os.makedirs(os.path.dirname(lp), exist_ok=True)
        with eng.stat_lock:             # пока файл не ушёл, обход выгрузки его не трогает (он уже отправляется)
            eng.active[p] = {"size": got, "done": 0, "t": time.time(), "up": True}
            eng.up_busy.add(p)          # до переименования: inotify не должен успеть начать вторую отправку
        try:
            os.replace(tmp, lp)
        except Exception:
            with eng.stat_lock:
                eng.up_busy.discard(p)
            raise             # tmp внутри зеркала: переименование мгновенное
    except Exception:
        with eng.stat_lock:
            eng.active.pop(p, None)
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    try:
        eng.sel.add_includes([p])
        log.info("загружен с компьютера: %s (%d байт); отправляю в облако", p, length)
        eng.ev("загружен с компьютера", p, "%d байт" % length)
        th = threading.Thread(target=_send_to_cloud, args=(eng, p, lp), daemon=True, name="upload-now")
        eng._bg_up = [t for t in getattr(eng, "_bg_up", []) if t.is_alive()] + [th]
        th.start()
    except Exception:
        with eng.stat_lock:                  # поток отправки не стартовал: путь не должен остаться занятым навсегда
            eng.up_busy.discard(p)
            eng.active.pop(p, None)
        raise
    return {"path": p, "name": final, "cloud": None, "error": ""}


def _send_to_cloud(eng, p, lp):
    """Отправка принятого файла в облако вне общей очереди; три попытки, дальше его подберёт обычная выгрузка."""
    try:
        return _send_to_cloud_inner(eng, p, lp)
    finally:
        with eng.stat_lock:
            eng.up_busy.discard(p)


def _send_to_cloud_inner(eng, p, lp):
    err = ""
    for attempt in range(3):
        deadline = time.time() + 60
        while eng.interrupt.is_set() and time.time() < deadline:       # идёт перезапуск цикла: выгрузка отменилась бы
            time.sleep(0.5)
        try:
            res = eng.up.upload_one(p, lp, False, claimed=True)
            if res:
                eng.ev("отправлен в облако", p, "")
                log.info("отправлен в облако: %s", p)
                return True
            err = "облако не приняло файл"
        except Exception as e:
            err = str(e)
        log.warning("отправка в облако %s: %s (попытка %d)", p, err, attempt + 1)
        time.sleep(5 * (attempt + 1))
    with eng.stat_lock:
        eng.active.pop(p, None)
    eng.ev("не ушёл в облако", p, err[:200])
    log.error("файл %s остался на устройстве, в облако не ушёл: %s%s", p, err,
              "" if eng.cfg.get("upload_enabled") else " (выгрузка выключена: включи её в настройках, и он уйдёт сам)")
    return False


def wait_uploads(eng, timeout=30):
    """Дождаться фоновых отправок (для тестов и аккуратной остановки)."""
    end = time.time() + timeout
    for t in list(getattr(eng, "_bg_up", [])):
        t.join(max(0.0, end - time.time()))
