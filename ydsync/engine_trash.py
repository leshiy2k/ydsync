"""Engine: корзина Яндекс Диска: опрос, применение удалений."""
import datetime
import threading
import time

from .api import ApiError
from .db import sub_range
from .enghelp import log
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engine_host import Host as _Base
else:
    _Base = object


class TrashMixin(_Base):
    def trash_collect(self):
        """Читает корзину Диска (долго, можно в отдельном потоке) и возвращает пути, удалённые в облаке и известные нам."""
        self.last_trash = time.time()
        mark = self.db.meta_get("trash_mark")
        if not mark:                                        # первый проход: только недавние удаления, старые подхватит обход
            mark = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        items = self.api.list_trash(since=mark)            # со второго прохода берём только новые удаления
        newest = max([it.get("deleted") or "" for it in items] + [mark or ""])
        out = []
        for it in items:
            key = it.get("path")
            if not key or key in self.trash_seen:
                continue
            self.trash_seen.add(key)
            op = it.get("origin_path") or ""
            if not op.startswith("disk:"):
                continue
            p = "/" + "/".join(x for x in op[5:].split("/") if x)
            if p == "/":
                continue
            lo, hi = sub_range(p)
            if not self.db.q("SELECT 1 FROM nodes WHERE path=? OR (path>=? AND path<?) LIMIT 1", (p, lo, hi), fresh=False):
                continue                                    # нам этого пути не нужно
            if self.api.meta(p) is not None:
                continue                                    # удалили и создали заново
            out.append(p)
        if newest:
            self.db.meta_set("trash_mark", newest)
        return out

    def trash_apply(self, paths):
        """Убирает по политике on_remote_delete то, что нашли в корзине (быстро, выполняется между циклами)."""
        removed = 0
        for p in paths:
            log.info("корзина: %s удалён в облаке", p)
            removed += 1
        if paths:
            self.remote_removed_many(list(paths))
        self.trash_removed += removed
        if removed:
            log.info("корзина: обработано удалений в облаке: %d", removed)
        return removed

    def trash_poll(self):
        """Синхронный вариант: прочитать корзину и сразу применить (для тестов и командной строки)."""
        return self.trash_apply(self.trash_collect())

    def _trash_thread(self):
        try:
            found = self.trash_collect()
            with self.stat_lock:
                self.trash_ready.extend(found)
        except ApiError as e:
            log.error("корзина: %s", e)
        except Exception:
            log.exception("чтение корзины")
        finally:
            self.trash_busy = False

    def maybe_trash(self):
        """Корзина читается в отдельном потоке: долгое чтение не задерживает циклы и задания «Скачать»."""
        mins = self.cfg.get("trash_poll_minutes", 60)
        if self.trash_ready and not self.paused and not self.halted:
            with self.stat_lock:
                ready, self.trash_ready = self.trash_ready, []
            try:
                self.trash_apply(ready)
            except Exception:
                log.exception("применение корзины")
        if not mins or self.dry or self.paused or self.halted or self.trash_busy or self.need_login or time.time() - self.last_trash < mins * 60:
            return
        self.trash_busy = True
        self.last_trash = time.time()
        threading.Thread(target=self._trash_thread, daemon=True, name="trash").start()
