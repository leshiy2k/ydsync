"""Engine: архив удалённого: восстановление, срок хранения, очистка."""
import datetime
import os
import posixpath
import re
import shutil
import time

from .enghelp import log, md5_file, parse_ts
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engine_host import Host as _Base
else:
    _Base = object


COPY_RE = re.compile(r"^(?P<stem>.*) \(облако до замены (?P<d>\d{4}-\d{2}-\d{2})(?: \d+)?\)(?P<ext>\.[^.]*)?$")
COPIES_PER_PASS = 100


class ArchiveMixin(_Base):
    def restore_from_archive(self, p, md5, size, modified, lp):
        """Файл, удалённый в облаке и убранный в архив, потом восстановили из корзины: возвращаем архивную копию
        (совпали md5 и размер) на место, облако не качаем. True, если вернули."""
        try:
            cands = list(self.db.arch_find(md5, size))
        except Exception:
            return False
        name = posixpath.basename(p)
        if not cands:                                        # архив мог появиться до учёта: ищем по имени и размеру, сверка по md5 ниже
            cands = [{"apath": a, "path": p, "mtime": None} for a in self._legacy_archive(name, size)]
        if not cands:
            return False
        cands.sort(key=lambda r: posixpath.basename(r["path"]) != name)      # с тем же именем первыми (сортировка устойчивая)
        for r in cands:
            ap = r["apath"]
            try:
                st = os.stat(ap)
            except OSError:
                self.db.arch_del(ap)                       # из архива файл убрали вручную
                continue
            if st.st_size != size:
                self.db.arch_del(ap)
                continue
            if r["mtime"] is None or abs(st.st_mtime - r["mtime"]) >= 2:
                if md5_file(ap) != md5:                    # правили в архиве: доверять нельзя
                    self.db.arch_del(ap)
                    continue
            try:
                os.makedirs(os.path.dirname(lp), exist_ok=True)
                shutil.move(ap, lp)
            except OSError as e:
                log.warning("архив: не вернул %s → %s: %s", ap, lp, e)
                continue
            ts = parse_ts(modified)
            if ts:
                os.utime(lp, (ts, ts))
            self.db.local_put(p, md5, size, os.stat(lp).st_mtime)
            self.db.arch_del(ap)
            self.db.fail_del(p)
            self.prune_archive(os.path.dirname(ap))
            self.ev("восстановлен из архива", p, ap)
            log.info("восстановлен из архива, без скачивания: %s", p)
            with self.stat_lock:
                self.files_done += 1
                self.bytes_done += size
            return True
        return False

    def _legacy_archive(self, name, size):
        """Файлы архива, о которых нет записи в базе (убраны прежними версиями): индекс (имя, размер) строится один раз."""
        idx = getattr(self, "_arch_idx", None)
        if idx is None:
            idx = {}
            try:
                for r, _, fs in os.walk(self.archive_root):
                    for f in fs:
                        fp = os.path.join(r, f)
                        try:
                            idx.setdefault((f, os.path.getsize(fp)), []).append(fp)
                        except OSError:
                            pass
            except Exception:
                pass
            self._arch_idx = idx
        return [a for a in idx.get((name, size), []) if os.path.isfile(a)]

    def archive_alert(self):
        """(сколько файлов ушло в архив за сутки, порог), если порог превышен и предупреждение не снято; иначе None."""
        lim = int(self.cfg.get("archive_warn_files") or 0)
        if lim <= 0:
            return None
        since = max(time.time() - 86400, float(self.db.meta_get("archive_ack", "0") or 0))
        n = (self.db.events_count("убран с устройства (archive)", since)
             - self.db.events_count("восстановлен из архива", since))        # вернувшиеся из архива не считаем
        n = max(0, n)
        return (n, lim) if n > lim else None

    def archive_ack(self):
        self.db.meta_set("archive_ack", time.time())

    def archive_expired(self):
        """Папки архива (ГГГГ-ММ-ДД), старше срока хранения: [(имя, путь)]. Срок 0 или архива нет: пусто."""
        days = int(self.cfg.get("archive_keep_days") or 0)
        if days <= 0:
            return []
        limit = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
        try:
            names = os.listdir(self.archive_root)
        except OSError:
            return []
        out = []
        for name in sorted(names):
            if len(name) != 10 or name >= limit:
                continue
            try:
                datetime.date.fromisoformat(name)
            except ValueError:
                continue
            d = os.path.join(self.archive_root, name)
            if os.path.isdir(d):
                out.append((name, d))
        return out

    def prune_empty_archive(self):
        """Удаляет пустые папки внутри архива (остаются после ручной чистки файлов; сам archive_root не трогается).
        Пока идёт сохранение корзины в архив, не работает: оно создаёт папки перед записью файла. Возвращает число папок."""
        from . import trashsync
        root = self.archive_root
        if self.dry or not os.path.isdir(root) or trashsync._lock.locked():
            return 0
        n = 0
        for r, _, _ in os.walk(root, topdown=False):
            if r == root:
                continue
            try:
                os.rmdir(r)
                n += 1
            except OSError:
                pass
        if n:
            from . import archive as _ar
            _ar.mark_dirty(self, root)
            self._arch_idx = None
            log.info("архив: удалено пустых папок: %d", n)
        return n

    def clean_archive(self, force=False):
        """Раз в сутки удаляет папки архива (archive_root/ГГГГ-ММ-ДД) старше archive_keep_days и пустые папки внутри архива;
        force: сразу, без суточного ожидания. Возвращает число удалённых по сроку папок."""
        if self.dry:
            return 0
        now = time.time()
        if force or now - float(self.db.meta_get("archive_pruned", "0") or 0) >= 20 * 3600:
            self.db.meta_set("archive_pruned", now)
            self.pruned_empty = self.prune_empty_archive()
        days = int(self.cfg.get("archive_keep_days") or 0)
        if days <= 0:
            return 0
        if not force and now - float(self.db.meta_get("archive_cleaned", "0") or 0) < 20 * 3600:
            return 0
        self.db.meta_set("archive_cleaned", now)
        n = 0
        for name, d in self.archive_expired():
            shutil.rmtree(d, ignore_errors=True)
            self.db.arch_del_prefix(d)
            n += 1
            log.info("архив: удалена папка %s (старше %d дн.)", name, days)
            from . import archive as _ar
            _ar.mark_dirty(self, self.archive_root)
        self._arch_idx = None
        return n

    def clean_conflict_copies(self, force=False):
        """Раз в сутки убирает в корзину Диска копии «имя (облако до замены ДАТА).расш», которые мы сами оставили при замене облачной
        версии, когда они старше cloud_copies_keep_days. Копию не трогаем, если исходного файла в облаке нет (она может быть единственной).
        Возвращает число убранных копий."""
        days = int(self.cfg.get("cloud_copies_keep_days") or 0)
        if self.dry or days <= 0 or self.halted or self.fatal:
            return 0
        now = time.time()
        if not force and now - float(self.db.meta_get("copies_cleaned", "0") or 0) < 20 * 3600:
            return 0
        self.db.meta_set("copies_cleaned", now)
        limit = datetime.date.today() - datetime.timedelta(days=days)
        old = []
        for r in self.db.q("SELECT path FROM nodes WHERE type='file' AND path LIKE '% (облако до замены %'"):
            m = COPY_RE.match(posixpath.basename(r["path"]))
            if not m:
                continue
            try:
                when = datetime.date.fromisoformat(m.group("d"))
            except ValueError:
                continue
            if when > limit:
                continue
            orig = posixpath.join(posixpath.dirname(r["path"]), m.group("stem") + (m.group("ext") or ""))
            old.append((r["path"], orig))
        if not old:
            return 0
        from . import remove as _remove
        done = []
        for cp, orig in sorted(old)[:COPIES_PER_PASS]:
            try:
                if self.api.meta(orig) is None:              # исходного файла в облаке нет: копия может быть единственной
                    continue
                res = _remove.remove(self, [cp])
            except Exception as e:
                log.warning("копии «облако до замены»: %s: %s", cp, e)
                continue
            if res and res[0]["ok"]:
                done.append(cp)
        if done:
            log.info("убрано копий «облако до замены» старше %d дн.: %d", days, len(done))
        return len(done)

    def prune_archive(self, d):
        while d.startswith(self.archive_root + os.sep):
            try:
                os.rmdir(d)
            except OSError:
                return
            from . import archive as _ar
            _ar.mark_dirty(self, os.path.dirname(d))
            d = os.path.dirname(d)
