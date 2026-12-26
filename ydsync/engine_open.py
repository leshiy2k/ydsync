"""Engine: открытие файлов из облака через кэш."""
import hashlib
import os
import posixpath
import shutil
import time

from .api import Cancelled
from .enghelp import GIB, DiskFull, log, parse_ts
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engine_host import Host as _Base
else:
    _Base = object


class OpenMixin(_Base):
    # ---------- открыть файл по двойному клику ----------
    def cache_path(self, p):
        parts = [self.plain_comp(x) for x in p.split("/") if x]
        if any(x in (".", "..") for x in parts):
            raise ValueError("небезопасный путь: %r" % p)
        base = os.path.join(os.path.abspath(self.cfg["state_dir"]), "open-cache")
        return os.path.join(base, *parts)

    def node(self, p):
        rows = self.db.q("SELECT path,type,md5,size,modified FROM nodes WHERE path=?", (p,), fresh=False)
        if rows:
            return rows[0]
        parent = posixpath.dirname(p) or "/"
        for it in self.api.list_dir(parent) or []:
            if posixpath.join(parent, it["name"]) == p:
                return {"path": p, "type": it["type"], "md5": it.get("md5"), "size": it.get("size"),
                        "modified": it.get("modified")}
        return None

    def locate(self, p):
        """Путь к локальной копии файла (в зеркале или в кэше открытых файлов) или None."""
        r = self.node(p)
        if not r or r["type"] != "file":
            return None
        lp = self.local_path(p)
        if os.path.isfile(lp) and os.path.getsize(lp) == (r["size"] or 0):
            return lp
        cp = self.cache_path(p)
        if os.path.isfile(cp) and os.path.getsize(cp) == (r["size"] or 0):
            return cp
        return None

    def fetch_for_open(self, p, job):
        """Открытие файла: скачиваем его в то место зеркала, где он лежит при синхронизации, и ставим на синхронизацию
        (как «Сохранить на компьютере»). Если файл уже в зеркале, просто берём его. job: size, done и событие cancel."""
        r = self.node(p)
        if not r or r["type"] != "file":
            raise ValueError("это не файл или его нет в облаке")
        size = r["size"] or 0
        job["size"] = size
        lp = self.local_path(p)
        row = (p, None, None, r["md5"], size, r["modified"])
        if os.path.isfile(lp) and os.path.getsize(lp) == size and (self._cheap_synced(row) or self.is_synced(
                {"path": p, "md5": r["md5"], "size": size, "modified": r["modified"]})):
            job["done"] = size
            self.sel.add_includes([p])
            return lp
        if self.offline(p):
            raise ValueError("папка привязки недоступна: %s" % self.base_for(p))
        base = self.base_for(p)
        if base == self.root:
            os.makedirs(self.root, exist_ok=True)
        if shutil.disk_usage(base).free - size < self.cfg["min_free_gb"] * GIB:
            raise DiskFull("мало места для скачивания")
        tmpd = self.tmp_for(p)
        os.makedirs(tmpd, exist_ok=True)
        tmp = os.path.join(tmpd, hashlib.sha1(p.encode()).hexdigest() + ".open.part")
        href = self.api.download_href(p)
        if href is None:
            raise ValueError("файл исчез из облака")

        def prog(n):
            job["done"] = n
        try:
            got = self.api.fetch(href, tmp, size, progress=prog, cancel=job["cancel"])
        except Cancelled:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        if os.path.getsize(tmp) != size or (r["md5"] and got != r["md5"]):
            os.remove(tmp)
            raise RuntimeError("файл скачался с ошибкой (не сошлась проверка), попробуй ещё раз")
        ts = parse_ts(r["modified"])
        if ts:
            os.utime(tmp, (ts, ts))
        os.makedirs(os.path.dirname(lp), exist_ok=True)
        # запись о синхронизации раньше, чем файл появится в зеркале: выгрузка не примет его за новый
        self.db.local_put(p, r["md5"] or got, size, os.stat(tmp).st_mtime)
        try:
            os.replace(tmp, lp)
        except OSError:
            self.db.local_del(p)
            raise
        self.sel.add_includes([p])
        self.ev("скачан для открытия", p, "%d байт" % size)
        log.info("открытие: %s скачан в зеркало и поставлен на синхронизацию", p)
        return lp

    def clean_open_cache(self, days=7):
        base = os.path.join(os.path.abspath(self.cfg["state_dir"]), "open-cache")
        limit = time.time() - days * 86400
        for d, _, fs in os.walk(base, topdown=False):
            for f in fs:
                fp = os.path.join(d, f)
                try:
                    if os.path.getmtime(fp) < limit and os.stat(fp).st_atime < limit:
                        os.remove(fp)
                except OSError:
                    pass
            try:
                if d != base:
                    os.rmdir(d)
            except OSError:
                pass

    # ---------- очистка ----------
    def cleanup_now(self, p):
        """Снят выбор с p: убираем локальные копии сразу, не дожидаясь конца текущего (долгого) цикла."""
        victims = [r["path"] for r in self.db.local_in_subtree(p)
                   if not self.wanted(r["path"]) and r["path"] not in self.adopt_pending and not self.offline(r["path"])]
        self.db.dlq_del_subtree(p)
        self.db.fail_del_subtree(p)
        if not victims:
            return 0
        if len(victims) > self.cfg["max_delete"]:
            log.warning("снят выбор с %s: %d файлов больше max_delete, жду подтверждения при очистке", p, len(victims))
            return 0
        for v in victims:
            if self.halted:
                break
            self.dispose_local(v, self.cfg["on_unselect"], "снят выбор")
        log.info("снят выбор с %s: убрано с устройства файлов: %d (%s)", p, len(victims), self.cfg["on_unselect"])
        return len(victims)

    def cleanup(self, force=False):
        victims = [r["path"] for r in self.db.iter_local()
                   if not self.wanted(r["path"]) and r["path"] not in self.adopt_pending and not self.offline(r["path"])]
        force = force or self.force_once
        self.blocked_delete = 0
        hold = set() if force else self.blocked_hold
        held_now = [v for v in victims if v in hold]          # человек уже разбирает список: остальное без него не трогаем
        todo = [v for v in victims if v not in hold]
        if len(todo) > self.cfg["max_delete"] and not force:
            log.error("к удалению %d файлов, это больше max_delete=%d; подтверди в веб-интерфейсе "
                      "или запусти sync --force", len(todo), self.cfg["max_delete"])
            self.blocked_paths = victims
            self.blocked_hold = set(victims)
            self.blocked_delete = len(victims)
            self.errors += 1
            return 0
        self.force_once = False
        self.blocked_paths = held_now
        self.blocked_hold = set(held_now)
        self.blocked_delete = len(held_now)
        for p in todo:
            if self.halted:
                break
            self.dispose_local(p, self.cfg["on_unselect"], "снят выбор")
        return len(todo)

    def blocked_apply(self, paths, action):
        """Решение по списку, остановленному защитой max_delete: action «delete» — убрать отмеченные по политике on_unselect,
        «keep» — оставить на устройстве (файл больше не отслеживается и в облако не уходит). Остальные продолжают ждать."""
        cur = set(self.blocked_paths)
        todo = [p for p in paths if p in cur]
        policy = self.cfg["on_unselect"] if action == "delete" else "keep"
        done = 0
        for p in todo:
            if self.halted:
                break
            self.dispose_local(p, policy, "снят выбор (подтверждено в списке)" if action == "delete" else "оставлен по решению в списке")
            done += 1
        gone = set(todo[:done])
        self.blocked_paths = [p for p in self.blocked_paths if p not in gone]
        self.blocked_hold -= gone
        self.blocked_delete = len(self.blocked_paths)
        log.info("список удаления: %s %d файлов, осталось ждёт решения: %d", "убрано" if action == "delete" else "оставлено",
                 done, self.blocked_delete)
        return done
