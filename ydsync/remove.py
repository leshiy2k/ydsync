"""Удаление файла или папки из веб-интерфейса: в корзину Диска и в «корзину» NAS (archive/<дата>/…)."""
import datetime
import logging
import os
import shutil
import time

from .db import sub_range
from .enghelp import REMOTE_TEMP

log = logging.getLogger("ydsync")


def remove(eng, paths):
    res: list = []
    for raw in paths:
        p = "/" + "/".join(x for x in str(raw).split("/") if x)
        r = {"path": p, "ok": False, "msg": ""}
        res.append(r)
        if p == "/":
            r["msg"] = "корень нельзя"
            continue
        try:
            eng.api.trash(p)                       # в корзину Диска, не навсегда; 404 — уже нет
        except Exception as e:
            r["msg"] = "облако: %s" % e
            continue
        lp = eng.local_path(p)
        twin = eng.twin_survivor(p, {x for x in (str(y) for y in paths)})
        if twin:
            eng.db.local_del(p)                    # файл на диске нужен оставшейся записи облака (имя отличается регистром)
            eng.adopt_twin_name(twin)
        elif os.path.lexists(lp) and p.lower().endswith(REMOTE_TEMP):
            try:
                os.remove(lp)                      # недокачанный .filepart в архиве не нужен
            except OSError as e:
                r["msg"] = "в облаке удалено, на NAS не удалось: %s" % e
        elif os.path.lexists(lp):
            dest = os.path.join(eng.archive_root, datetime.date.today().isoformat(), *[x for x in p.split("/") if x])
            if os.path.lexists(dest):
                dest += ".%d" % int(time.time())
            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.move(lp, dest)
            except OSError as e:
                r["msg"] = "в облаке удалено, на NAS не удалось: %s" % e
        lo, hi = sub_range(p)
        for row in eng.db.local_in_subtree(p):
            eng.db.local_del(row["path"])
        eng.db.del_subtree(p)
        eng.sel.forget_subtree(p)
        for x in [x for x in eng.db.pins() if x == p or x.startswith(p + "/")]:
            eng.db.pin_del(x)
        eng.reload_pins()
        eng.scanned.difference_update({x for x in eng.scanned if x == p or x.startswith(p + "/")})
        eng.prune(os.path.dirname(lp))
        r["ok"] = not r["msg"]
        log.info("удалено: %s (%s)", p, r["msg"] or "облако + NAS")
        eng.ev("удалён (корзина Диска + archive)", p, r["msg"])
    eng.up.protect.difference_update({x for x in eng.up.protect if any(x == r["path"] or x.startswith(r["path"] + "/") for r in res)})
    return res
