"""Engine: правила выбора: сброс мёртвых правил, сворачивание."""
import posixpath
import time

from .api import ApiError
from .db import sub_range
from .enghelp import log
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engine_host import Host as _Base
else:
    _Base = object


class RulesMixin(_Base):
    def drop_rules(self, dead):
        for d in dead:
            self.sel.forget_subtree(d)
            for x in [x for x in self.db.pins() if x == d or x.startswith(d + "/")]:
                self.db.pin_del(x)
        self.reload_pins()
        for d in dead:
            log.info("правило выбора убрано: %s больше нет в облаке", d)
            self.ev("правило убрано (нет в облаке)", d)

    def drop_rules_now(self, paths):
        """Сразу после обнаружения удаления в облаке: если для пути (или внутри него) есть правило или закрепление,
        одним запросом убеждаемся, что пути правда нет (404), и убираем правила, не дожидаясь общей проверки."""
        if self.dry:
            return
        try:
            rp = {r for r, inc in self.sel.rules} | set(self.pins)
            dead: list = []
            for p in paths:
                if p == "/" or not any(r == p or r.startswith(p + "/") for r in rp):
                    continue
                if len(dead) >= 50:
                    break                               # массовое удаление: остальное сделает общая проверка
                if self.api.meta(p) is None:
                    dead.append(p)
            if dead:
                self.drop_rules(dead)
        except ApiError:
            pass                                        # не уверены: правила остаются до общей проверки
        except Exception:
            log.exception("снятие правил удалённого пути")

    def prune_dead_rules(self, limit=3000):
        """Правила выбора (selection.txt) и закрепления для путей, которых в облаке больше нет (удалены на сайте, в другом
        клиенте и т. п.), убираются: иначе родительская папка вечно помечена как частично синхронизируемая.
        Решает только ответ «нет такого пути» (404); любая другая ошибка или подозрительно массовое исчезновение правил
        ничего не меняет."""
        paths = sorted({rp for rp, inc in self.sel.rules if rp != "/"} | {x for x in self.pins if x != "/"},
                       key=lambda x: (x.count("/"), x))
        dead: list = []
        checked = 0
        for p in paths:
            if any(p.startswith(d + "/") for d in dead):
                dead.append(p)                          # внутри уже пропавшей папки: отдельный запрос не нужен
                continue
            if self.interrupt.is_set():
                return 0
            if checked >= limit:
                self.rules_checked = time.time()
                return 0
            if p in self.alive:
                continue
            checked += 1
            try:
                if self.api.meta(p) is None:
                    dead.append(p)
            except ApiError as e:
                log.warning("проверка правил выбора прервана: %s", e)
                return 0
        self.rules_dirty = False
        self.rules_checked = time.time()
        if not dead:
            return 0
        if len(dead) > max(10, len(paths) // 2):
            log.warning("проверка правил выбора: в облаке не найдено %d из %d путей; похоже на сбой, правила не трогаю",
                        len(dead), len(paths))
            return 0                                    # следующая проверка по расписанию (раз в 6 ч)
        self.drop_rules(dead)
        return len(dead)

    def compact_selection(self):
        """Записи selection.txt по отдельным файлам сворачиваются в папку, если в облаке все файлы этой папки
        (со всеми подпапками) уже выбраны, обход папок завершён и исключений внутри нет."""
        if not self.cfg.get("selection_compact"):
            return 0
        sel, db = self.sel, self.db
        cand = set()
        for rp, inc in sel.rules:
            if inc:
                d = posixpath.dirname(rp)
                if d and d != "/":
                    cand.add(d)
        folded = 0
        while cand:
            d = max(cand, key=lambda x: x.count("/"))
            cand.discard(d)
            lo, hi = sub_range(d)
            if any((not inc) and (rp == d or (rp >= lo and rp < hi)) for rp, inc in sel.rules):
                continue                                              # внутри есть исключение: не трогаем
            row = db.q("SELECT scanned FROM dirs WHERE path=?", (d,), fresh=False)
            if not row or not row[0]["scanned"]:
                continue
            if db.q("SELECT 1 FROM nodes n LEFT JOIN dirs x ON x.path=n.path WHERE n.type='dir' AND n.path>=? AND n.path<? "
                    "AND COALESCE(x.scanned,0)=0 LIMIT 1", (lo, hi), fresh=False):
                continue
            files = db.q("SELECT path FROM nodes WHERE type='file' AND path>=? AND path<?", (lo, hi), fresh=False)
            if not files or not all(sel.selected(f["path"]) for f in files):
                continue
            below = [rp for rp, inc in sel.rules if inc and rp != d and rp >= lo and rp < hi]
            if not below and sel._exact.get(d) is True:
                continue
            n = sel.collapse(d)
            folded += n
            up = posixpath.dirname(d)
            if up and up != "/":
                cand.add(up)
        if folded:
            log.info("выбор: свёрнуто записей по файлам: %d", folded)
        return folded
