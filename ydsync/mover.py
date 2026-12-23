"""Перенос папки зеркала на новое место (rename на том же диске, иначе копирование с удалением источника)."""
import errno
import os
import shutil


class MoveError(ValueError):
    pass


def _size(root):
    t = 0
    for d, _, fs in os.walk(root):
        for f in fs:
            try:
                t += os.lstat(os.path.join(d, f)).st_size
            except OSError:
                pass
    return t


def check(old, new):
    old, new = os.path.abspath(old), os.path.abspath(new)
    if old == new:
        raise MoveError("новый путь совпадает со старым")
    if new.startswith(old + os.sep) or old.startswith(new + os.sep):
        raise MoveError("папки не должны лежать одна внутри другой")
    if os.path.exists(new) and (not os.path.isdir(new) or os.listdir(new)):
        raise MoveError("новая папка должна быть пустой или не существовать")
    return old, new


def move(old, new, state, min_free=0):
    """state: словарь {'done','total','mode'} обновляется по ходу. Копирование можно безопасно повторить."""
    old, new = check(old, new)
    state.update(done=0, total=0, mode="")
    if not os.path.isdir(old):
        os.makedirs(new, exist_ok=True)
        state["mode"] = "пусто"
        return
    os.makedirs(os.path.dirname(new) or "/", exist_ok=True)
    try:
        if os.path.isdir(new):
            os.rmdir(new)
        os.rename(old, new)
        state["mode"] = "rename"
        return
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise MoveError("не удалось переименовать: %s" % e)
    state["mode"] = "copy"
    total = _size(old)
    state["total"] = total
    probe = new
    while not os.path.exists(probe):
        probe = os.path.dirname(probe)
    if shutil.disk_usage(probe).free < total + min_free:
        raise MoveError("в новом месте не хватает свободного места")
    os.makedirs(new, exist_ok=True)
    for d, _, fs in os.walk(old):
        dest_d = os.path.join(new, os.path.relpath(d, old))
        os.makedirs(dest_d, exist_ok=True)
        for f in fs:
            src, dst = os.path.join(d, f), os.path.join(dest_d, f)
            size = os.path.getsize(src)
            if not (os.path.exists(dst) and os.path.getsize(dst) == size):
                tmp = dst + ".ydmove"
                shutil.copy2(src, tmp)
                os.replace(tmp, dst)
            os.remove(src)
            state["done"] += size
    for d, _, _ in os.walk(old, topdown=False):
        try:
            os.rmdir(d)
        except OSError:
            pass


# ---------- перенос содержимого между папками (папка привязки может быть точкой монтирования: её саму не переименовать) ----------
SKIP = (".ydsync-tmp",)


def _entries(d):
    try:
        return [e for e in os.listdir(d) if e not in SKIP]
    except OSError:
        return []


def check_contents(src, dst):
    """src (может не существовать) -> содержимое переносим в существующую dst; одноимённых записей быть не должно."""
    src, dst = os.path.abspath(src), os.path.abspath(dst)
    if src == dst:
        raise MoveError("папки совпадают")
    if src.startswith(dst + os.sep) or dst.startswith(src + os.sep):
        raise MoveError("папки не должны лежать одна внутри другой")
    if not os.path.isdir(dst):
        raise MoveError("папка назначения недоступна: %s" % dst)
    clash = sorted(set(_entries(src)) & set(_entries(dst)))
    if clash:
        raise MoveError("в папке назначения уже есть: %s" % ", ".join(clash[:5]))
    return src, dst


def move_contents(src, dst, state, min_free=0):
    """Переносит всё из src внутрь dst (dst остаётся на месте). Тот же том: переименования; иначе копирование
    с проверкой места, которое можно безопасно повторить. src после переноса остаётся пустой папкой (её убирает вызывающий)."""
    src, dst = check_contents(src, dst)
    state.update(done=0, total=0, mode="")
    if not os.path.isdir(src) or not _entries(src):
        state["mode"] = "пусто"
        return
    same = os.stat(src).st_dev == os.stat(dst).st_dev
    if not same:
        total = _size(src)
        state["total"] = total
        if shutil.disk_usage(dst).free < total + min_free:
            raise MoveError("в новом месте не хватает свободного места")
    state["mode"] = "rename" if same else "copy"
    for name in _entries(src):
        a, b = os.path.join(src, name), os.path.join(dst, name)
        if same:
            os.rename(a, b)
            continue
        if os.path.isdir(a) and not os.path.islink(a):
            for d, _, fs in os.walk(a):
                dd = os.path.join(b, os.path.relpath(d, a))
                os.makedirs(dd, exist_ok=True)
                for f in fs:
                    s_, d_ = os.path.join(d, f), os.path.join(dd, f)
                    size = os.path.getsize(s_)
                    if not (os.path.exists(d_) and os.path.getsize(d_) == size):
                        tmp = d_ + ".ydmove"
                        shutil.copy2(s_, tmp)
                        os.replace(tmp, d_)
                    os.remove(s_)
                    state["done"] += size
            for d, _, _ in os.walk(a, topdown=False):
                try:
                    os.rmdir(d)
                except OSError:
                    pass
        else:
            size = os.path.getsize(a)
            tmp = b + ".ydmove"
            shutil.copy2(a, tmp)
            os.replace(tmp, b)
            os.remove(a)
            state["done"] += size
