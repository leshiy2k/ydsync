"""Выгрузка изменений с NAS на Диск (двусторонняя синхронизация выбранных папок).

Правила:
- файл на NAS изменён, в облаке не менялся с последней синхронизации: загружаем поверх;
- изменён и там, и там: версия облака остаётся на месте, версия с NAS сохраняется рядом как
  «имя (конфликт NAS дата).расширение» и тоже уходит в облако;
- новый файл на NAS: загружаем (папки создаём);
- файл пропал на NAS: через grace-период отправляем в корзину Диска (не навсегда);
- защита: слишком много новых/изменённых или удаляемых файлов за проход ждут подтверждения.
"""
import datetime
import hashlib
import logging
import os
import posixpath
import threading
import time
from typing import Any
import concurrent.futures as cf

from .api import ApiError, Cancelled, ResumeRefused
from .selection import norm
from .enghelp import ADOPT_MIN

log = logging.getLogger("ydsync.up")

RESUME_MIN = 32 << 20           # меньшие файлы после обрыва проще отправить заново
RESUME_MARGIN = 16 << 20        # сколько отступить от «отправлено» (часть ушла в буферы и не дошла до сервера)

SKIP_NAMES = {".ds_store", "thumbs.db", "desktop.ini", "lost+found", "#recycle", "#snapshot", ".trash",
              ".sync",                 # .sync: служебная папка родного клиента Яндекс Диска
              ".dropbox.attr", ".localized"}   # служебные файлы Dropbox и macOS


def md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def dir_empty(lp):
    try:
        return not any(not skip_name(e.name) for e in os.scandir(lp))
    except OSError:
        return False


def skip_name(n):
    low = n.lower()
    return (low in SKIP_NAMES or low.startswith(".~lock") or low.startswith("~$") or low.endswith((".part", ".filepart", ".ydmove", ".tmp", ".crdownload"))
            or n.startswith("@") or n.startswith(".@") or low.startswith(".ydsync-"))   # .ydsync-*: служебные папки и пробные файлы


def conflict_name(lp):
    d, n = os.path.split(lp)
    stem, ext = os.path.splitext(n)
    day = datetime.date.today().isoformat()
    cand = os.path.join(d, "%s (конфликт NAS %s)%s" % (stem, day, ext))
    i = 2
    while os.path.lexists(cand):
        cand = os.path.join(d, "%s (конфликт NAS %s %d)%s" % (stem, day, i, ext))
        i += 1
    return cand



class ScanAborted(Exception):
    pass

CONFIRM_TTL = 24 * 3600                  # подтверждённое человеком разрешение живёт сутки


class _Confirm:
    """Разрешение человека (выгрузить много / удалить много / вернуть файлы) хранится в базе, а не в памяти:
    перезапуск демона (обновление, остановка контейнера) его не теряет. Через сутки оно устаревает."""

    def __init__(self, key):
        self.key = key

    def __get__(self, obj, owner=None):
        if obj is None:
            return self
        try:
            ts = float(obj.eng.db.meta_get(self.key, 0) or 0)
        except (TypeError, ValueError):
            return False
        return ts > 0 and time.time() - ts < CONFIRM_TTL

    def __set__(self, obj, value):
        if not value and not self.__get__(obj):
            return                                     # лишних записей в базу не делаем
        obj.eng.db.meta_set(self.key, time.time() if value else 0)


class Uploader:
    ok_big_delete: Any = _Confirm("confirm_delete")
    restore: Any = _Confirm("confirm_restore")

    def __init__(self, eng):
        self.eng = eng
        self.gone_first = {}           # путь -> когда впервые не нашли на NAS
        self.held = set()              # удаления, ждущие подтверждения
        self.blocked_upload = 0
        self.kick = False              # человек подтвердил выгрузку: проход нужен сразу, не по расписанию
        self.blocked_sets: dict = {"full": set(), "new": set()}   # неподтверждённые файлы, из-за которых стоит плашка «к выгрузке»
        self.blocked_up_delete = 0
        self.pending = {"new": 0, "mod": 0, "gone": 0}
        self.last_scan = 0.0
        self.adopt_last = 0.0          # когда последний раз искали файлы для принятия при выключенной выгрузке
        self.made_dirs = set()
        self.pending_ver = 0
        self.running = False           # идёт обход зеркала для выгрузки
        self.run_lock = threading.RLock()  # один проход выгрузки за раз (цикл, inotify, открытие папки)
        self.cancel_paths: set = set()   # файлы, выгрузку которых надо прервать (усыновлены как копия облачного)
        self.pending_paths = set()     # файлы и папки на NAS, ещё не выгруженные в облако (для значков в интерфейсе)
        self.new_dirs = {}             # новые пустые папки на NAS: путь -> что добавить в выбор
        self.errors = 0
        self.grace_next = 0.0
        self.protect: set = set()           # изменены на NAS, ещё не выгружены: reconcile не должен затирать их версией облака

    # ---------- управление из интерфейса ----------
    def confirm_upload(self):
        """«Выгрузить»: пути, которые человек видел на плашке (за вычетом убранных из списка), записываются в базу как разрешённые.
        Они больше не считаются против max_upload ни после перезапуска, ни в следующих проходах; стираются по мере выгрузки."""
        approve: set = set()
        for ps in self.blocked_sets.values():
            approve |= {p for p in ps if p in self.pending_paths}
        log.info("выгрузка: подтверждено человеком; на плашке %d, в списке ожидания %d, разрешено %d",
                 sum(len(v) for v in self.blocked_sets.values()), len(self.pending_paths), len(approve))
        for k in self.blocked_sets:
            self.blocked_sets[k] = set()
        if approve:
            self.eng.db.upq_add(approve)
        self.blocked_upload = 0                 # плашка уходит сразу; если появятся другие неподтверждённые файлы, вернётся
        self.kick = True                        # ближайший проход выгрузки не ждёт расписания
        self.eng.request_cycle()

    @property
    def ok_big_upload(self):
        """В базе есть разрешённые к выгрузке файлы, которые ещё не ушли."""
        return self.eng.db.upq_count() > 0

    def gate_upload(self, items, kind, full=True):
        """Делит файлы к выгрузке на разрешённые человеком (лежат в базе) и новые. Если новых больше max_upload,
        выгружаем только разрешённые, а новых показываем на плашке. Возвращает список к выгрузке."""
        limit = int(self.eng.cfg["max_upload"])
        approved = self.eng.db.upq_set() if self.eng.db.upq_count() else set()
        fresh = [x for x in items if x[0] not in approved]
        if approved:
            log.info("выгрузка (%s): к выгрузке %d, разрешено в базе %d, из них среди найденных %d, новых %d",
                     kind, len(items), len(approved), len(items) - len(fresh), len(fresh))
        # Точечный проход (одна-две папки) видит лишь часть файлов: плашку он может только пополнить, но не стереть список,
        # собранный полным проходом, иначе «Выгрузить» разрешало бы пустой список, а плашка (её счётчик сбрасывает только полный проход) возвращалась
        whole = full or kind == "new"
        if len(fresh) <= limit:
            if whole:
                self.blocked_sets[kind] = set()
            return items
        if whole:
            self.blocked_upload = len(fresh)
            self.blocked_sets[kind] = {x[0] for x in fresh}
        else:
            self.blocked_sets[kind] |= {x[0] for x in fresh}
            self.blocked_upload = max(self.blocked_upload, sum(len(v) for v in self.blocked_sets.values()))
        log.error("к выгрузке %d новых файлов, это больше max_upload=%d; подтверди в веб-интерфейсе", len(fresh), limit)
        return [x for x in items if x[0] in approved]

    def confirm_delete(self):
        self.ok_big_delete = True
        self.blocked_up_delete = 0
        self.eng.request_cycle()

    def restore_held(self):
        """Не удалять в облаке: пропавшие файлы будут скачаны обратно."""
        self.restore = True
        self.blocked_up_delete = 0
        self.eng.request_cycle()

    @property
    def confirming(self):
        """Решение человека принято, но проход, который его выполнит, ещё не дошёл до дела."""
        return bool(self.ok_big_upload or self.ok_big_delete or self.restore)

    def skip_download(self, p):
        return p in self.gone_first or p in self.held or p in self.protect

    def should_run(self):
        return self.due() or self.kick or self.ok_big_delete or self.restore

    # ---------- один проход ----------
    def adopt_due(self):
        """Режим «только принять»: выгрузка выключена, но файлы на устройстве, совпадающие с облаком, берём под синхронизацию."""
        return time.time() - self.adopt_last >= self.eng.cfg.get("adopt_local_hours", 6) * 3600

    def due(self):
        return time.time() - self.last_scan >= self.eng.cfg["upload_scan_minutes"] * 60

    def grace_dirs(self):
        """Папки, где выдержка удаления истекла: пора проверить ещё раз (без полного обхода)."""
        now = time.time()
        if now < self.grace_next or not self.gone_first:
            return []
        grace = self.eng.cfg["upload_grace_minutes"] * 60
        out = {posixpath.dirname(p) or "/" for p, t in self.gone_first.items()
               if now - t >= grace and p not in self.held}
        if out:
            self.grace_next = now + 60
        return sorted(out)

    def remote_of(self, ld):
        """Локальная папка зеркала -> путь в облаке (с учётом сокращённых длинных имён)."""
        k, base = self.eng.place_by_local(ld)             # папка привязки или зеркало
        rel = os.path.relpath(ld, base)
        if rel == ".":
            return k
        p = k
        for comp in rel.split(os.sep):
            cname = comp
            for n in self.eng.db.children(p, fresh=True):
                nm = posixpath.basename(n["path"])
                if self.eng.rev_key(self.eng.local_comp(n["path"])) == self.eng.rev_key(comp):
                    cname = nm
                    break
            p = posixpath.join(p, cname)
        return p

    def run(self, dirs=None):
        """dirs=None: полный обход зеркала; иначе точечная проверка перечисленных папок облака."""
        with self.run_lock:
            prev = self.running               # цикл мог поднять флаг заранее (чтобы скачивание не воскресило удалённое)
            self.running = True
            try:
                self._run(dirs)
            except ScanAborted:
                # пришёл сигнал (смена выбора и т. п.): неполный обход ничего не выгружает и не удаляет
                if dirs is None:
                    self.last_scan = 0.0
                log.info("обход для выгрузки прерван, начну заново в следующем цикле")
            finally:
                self.running = prev

    def _run(self, dirs=None):
        eng, cfg = self.eng, self.eng.cfg
        full = dirs is None
        if full:
            self.last_scan = time.time()
        self.errors = 0
        self.kick = False
        if full:
            self.made_dirs.clear()      # папку могли удалить в облаке: кэш «уже создана» не должен переживать полный проход
        if not os.path.isdir(eng.root):
            log.error("выгрузка: папка зеркала недоступна (%s), ничего не делаю", eng.root)
            return
        restoring = set()
        if self.restore:
            self.restore = False
            restoring = set(self.held) | set(self.gone_first)
            self.held.clear()
            self.gone_first.clear()
            for rp in restoring:
                self.eng.db.local_del(rp)             # «был у нас» больше не считаем: их скачает reconcile, а не примет за удалённые
            self.blocked_up_delete = 0
        self.new_dirs = {}
        adopt_only = not cfg.get("upload_enabled")
        if adopt_only and full:
            self.adopt_last = time.time()
        new, mod, gone = self.scan_local(dirs)
        if adopt_only:
            # выгрузка выключена: только принимаем файлы, что уже есть в облаке с тем же содержимым; ничего не выгружаем,
            # не удаляем и не создаём папок в облаке
            if new:
                new = self._drop_already_in_cloud(new)
            return
        self.make_empty_dirs()
        if new:
            new = self._drop_already_in_cloud(new)
        gone = [g for g in gone if g[0] not in restoring]         # их скачает reconcile
        cur_pending = {n[0] for n in new} | {m[0] for m in mod} | set(self.new_dirs)
        # точечная проверка смотрит только на файлы прямо в указанных папках (не глубже), поэтому и «ждёт выгрузки»
        # она пересчитывает только для них; метки глубже остаются до полного прохода
        scope0 = set() if full else set(dirs)
        self.pending_paths = {x for x in self.pending_paths
                              if not full and x not in scope0 and (posixpath.dirname(x) or "/") not in scope0} | cur_pending
        self.pending_ver += 1
        if full:
            self.pending = {"new": len(new), "mod": len(mod), "gone": len(gone)}
            self.protect = {m[0] for m in mod if m[2]}
        else:
            self.protect |= {m[0] for m in mod if m[2]}
        # --- защита от массовой выгрузки ---
        if full:
            self.blocked_upload = 0
        todo_up = self.gate_upload(new + mod, "full", full)
        # --- удаления с выдержкой ---
        now = time.time()
        grace = cfg["upload_grace_minutes"] * 60
        current = {p for p, _ in gone}
        scope = ["/"] if full else list(dirs)
        in_scope = lambda p: any(d == "/" or p.startswith(d.rstrip("/") + "/") for d in scope)  # noqa: E731
        for p in list(self.gone_first):
            if p not in current and in_scope(p):
                del self.gone_first[p]                     # файл вернулся
        for p in list(self.held):
            if p not in current and in_scope(p):
                self.held.discard(p)
        for p, _ in gone:
            self.gone_first.setdefault(p, now)
        used_ok = False
        ready = [p for p, _ in gone if now - self.gone_first[p] >= grace or p in self.held]
        if full:
            self.blocked_up_delete = 0
        if len(ready) > cfg["max_upload_delete"] and not self.ok_big_delete:
            self.blocked_up_delete = len(ready)
            self.held |= set(ready)
            log.error("к удалению в облаке %d файлов, это больше max_upload_delete=%d; подтверди в веб-интерфейсе",
                      len(ready), cfg["max_upload_delete"])
            ready = []
        else:
            used_ok = bool(ready and self.ok_big_delete)
            if used_ok:
                self.held.clear()
            self.ok_big_delete = False
        # --- выполнение ---
        self.do_uploads(todo_up)
        if full and not eng.interrupt.is_set():
            dropped = eng.db.upq_keep_only({x[0] for x in new + mod})      # то, чего больше нет среди файлов к выгрузке, из очереди убираем
            if dropped:
                log.info("выгрузка: из очереди разрешённых убрано %d (их нет среди файлов к выгрузке)", dropped)
        self.do_deletes(ready)
        if used_ok and eng.interrupt.is_set():
            self.ok_big_delete = True      # прервали посреди удалений: подтверждение не теряем, докончим в следующем проходе

    # ---------- новые папки до первого полного обхода облака ----------
    MAX_META = 300                 # проверок «есть ли папка в облаке» за один проход

    def unindexed_due(self):
        return time.time() - getattr(self, "unindexed_last", 0.0) >= 120

    def run_unindexed(self):
        """Пока полный обход облака не закончился, индекс неполный и обычная выгрузка ждёт. Но папка, созданная
        на устройстве, которой в облаке нет (спросили у Яндекса напрямую), заведомо вся новая: выгружаем её сразу.
        Папки, которые в облаке есть, и любые файлы в уже существующих папках ждут полного обхода."""
        with self.run_lock:
            self.running = True
            try:
                self.unindexed_last = time.time()
                self._run_unindexed()
            except ScanAborted:
                log.info("поиск новых папок прерван")
            finally:
                self.running = False

    def _run_unindexed(self):
        eng, cfg = self.eng, self.eng.cfg
        if not os.path.isdir(eng.root):
            return
        self.new_dirs = {}
        noup = eng.db.noup_all()
        for p in [p for p in noup if not eng.offline(p) and not os.path.lexists(eng.local_path(p))]:
            eng.db.noup_del(p)                      # файл удалён руками: запись «не выгружать» больше ни к чему
            del noup[p]
        new: list = []
        budget = [self.MAX_META]

        def visit(d):
            lp = eng.root if d == "/" else eng.local_path(d)
            if eng.offline(d) or not os.path.isdir(lp):
                return
            if eng.interrupt.is_set():
                raise ScanAborted()
            names = {posixpath.basename(n["path"]) for n in eng.db.children(d, fresh=True)}
            rev = eng.cloud_rev(d, names)
            try:
                entries = list(os.scandir(lp))
            except OSError:
                return
            for e in entries:
                if skip_name(e.name):
                    continue
                try:
                    if not e.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                cname = rev.get(eng.rev_key(e.name), e.name)
                if cname != e.name and e.name in names:
                    cname = e.name                                 # точное имя есть в облаке (близнец по регистру): правка идёт в него
                p = posixpath.join(d, cname)
                if eng.sel.excluded(p):
                    continue
                if cname in names:
                    visit(p)                                   # папка есть в индексе облака: ищем новое глубже
                    continue
                if budget[0] <= 0:
                    return
                budget[0] -= 1
                if eng.api.meta(p) is None:                    # спросили облако напрямую: папки там нет, всё внутри новое
                    self._walk_new(p, e.path, noup, new, {}, sel_path=p)
                # иначе папка есть в облаке, просто индекс ещё не дошёл до неё: решит полный обход

        visit("/")
        if not new and not self.new_dirs:
            self.blocked_sets["new"] = set()
            return
        self.make_empty_dirs()
        self.pending_paths |= {n[0] for n in new} | set(self.new_dirs)
        self.pending_ver += 1
        all_new = new
        new = self.gate_upload(new, "new")
        if len(new) < len(all_new):
            self.pending_paths |= {n[0] for n in all_new}
        else:
            self.blocked_upload = 0
        if new:
            log.info("новые папки, которых нет в облаке: выгружаю %d файлов, не дожидаясь полного обхода облака", len(new))
        self.do_uploads(new)

    # ---------- поиск изменений ----------
    def scan_dirs(self, dirs):
        """Точечная проверка: только указанные папки (и всё удалённое под ними)."""
        eng = self.eng
        rows = {}
        for d in dirs:
            # только файлы самой папки: подкаталоги не обходим вглубь, а чтение всего поддерева корня
            # (сотни тысяч строк) держало базу занятой минутами
            for r in eng.db.local_in_dir(d):
                rows[r["path"]] = r
            # удалённую на устройстве подпапку целиком (дерево внутри неё) всё же читаем: из неё уйдут удаления в облако
            for sd in eng.db.local_subdirs(d):
                if not eng.offline(sd) and not os.path.lexists(eng.local_path(sd)):
                    for r in eng.db.local_in_subtree(sd):
                        rows[r["path"]] = r
        noup = eng.db.noup_all()
        new: list = []
        mod: list = []
        gone: list = []
        seen: set = set()
        for d in dirs:
            if not os.path.isdir(eng.root if d == "/" else eng.local_path(d)):
                continue
            if eng.wanted(d):
                self._walk(d, rows, noup, new, mod, seen, deep=False)
            else:
                self._walk_partial(d, noup, new, rows)
        for p, r in rows.items():
            if p in seen or not eng.wanted(p):
                continue
            if eng.offline(p):
                continue                                  # диск привязки отключён: файлы не «пропали», а недоступны
            if not os.path.lexists(eng.local_path(p)):
                if eng.db.q("SELECT 1 FROM nodes WHERE path=?", (p,), fresh=False):
                    gone.append((p, r))
                else:
                    eng.db.local_del(p)
        return new, mod, gone

    def scan_local(self, dirs=None):
        eng = self.eng
        if dirs is not None:
            return self.scan_dirs(dirs)
        rows = {r["path"]: r for r in eng.db.iter_local()}
        noup = eng.db.noup_all()
        new: list = []
        mod: list = []
        gone: list = []
        seen: set = set()
        roots = eng.roots()
        for root in roots:
            self._walk(root, rows, noup, new, mod, seen)
        # папки, выбранные не целиком: новое на NAS внутри них тоже уходит в облако (как у родного клиента)
        partial = set()
        for r in roots + [x for x in eng.pins]:
            d = posixpath.dirname(r)
            while True:
                partial.add(d or "/")
                if d in ("", "/"):
                    break
                d = posixpath.dirname(d)
        for d in sorted(partial):
            if not eng.wanted(d):
                self._walk_partial(d, noup, new, rows)
        for p, r in rows.items():
            if p in seen or not eng.wanted(p):
                continue
            if eng.offline(p):
                continue                                  # диск привязки отключён: файлы не «пропали», а недоступны
            if not os.path.lexists(eng.local_path(p)):
                if eng.db.q("SELECT 1 FROM nodes WHERE path=?", (p,), fresh=False):
                    gone.append((p, r))
                else:
                    eng.db.local_del(p)
        return new, mod, gone

    def _walk(self, rp, rows, noup, new, mod, seen, deep=True):
        eng = self.eng
        lp = eng.local_path(rp)
        if os.path.isfile(lp):
            self._file(rp, lp, rows, noup, new, mod, seen, node=None, check_node=True)
            return
        done: set = set()
        if os.path.isdir(lp):
            self._walk_dir(rp, lp, rows, noup, new, mod, seen, deep, done)
        # папки привязок лежат вне этого каталога на устройстве: заходим в них как в вложенные
        for child in eng.place_children(rp):
            if child not in done and eng.descend(child):
                self._walk(child, rows, noup, new, mod, seen, deep)

    def _walk_dir(self, rp, lp, rows, noup, new, mod, seen, deep, done):
        eng = self.eng
        names = {}
        for n in eng.db.children(rp, fresh=True):
            names[posixpath.basename(n["path"])] = n
        # локальное имя -> облачное (сокращённые длинные имена, суффиксы коллизий регистра, имена Windows)
        rev = eng.cloud_rev(rp, names)
        try:
            entries = list(os.scandir(lp))
        except OSError:
            return
        for e in entries:
            if eng.interrupt.is_set():
                raise ScanAborted()
            if skip_name(e.name):
                continue
            cname = rev.get(eng.rev_key(e.name), e.name)
            if cname != e.name and e.name in names:
                cname = e.name                                 # точное имя есть в облаке (близнец по регистру): правка идёт в него
            p = posixpath.join(rp, cname)
            try:
                if e.is_dir(follow_symlinks=False):
                    if cname not in names and not eng.sel.excluded(p) and dir_empty(e.path):
                        if eng.cfg.get("upload_empty_dirs"):
                            self.new_dirs[p] = p             # новая пустая папка: создать в облаке
                        continue
                    if eng.descend(p) and (deep or cname not in names):
                        done.add(p)
                        self._walk(p, rows, noup, new, mod, seen, deep)
                elif e.is_file(follow_symlinks=False) and eng.wanted(p):
                    self._file(p, e.path, rows, noup, new, mod, seen, node=names.get(cname))
            except OSError as ex:
                log.warning("выгрузка: %s: %s", p, ex)

    def _walk_partial(self, d, noup, new, rows):
        eng = self.eng
        lp = eng.local_path(d) if d != "/" else eng.root
        if not os.path.isdir(lp):
            return
        names = {posixpath.basename(n["path"]) for n in eng.db.children(d, fresh=True)}
        rev = eng.cloud_rev(d, names)
        try:
            entries = list(os.scandir(lp))
        except OSError:
            return
        for e in entries:
            if skip_name(e.name):
                continue
            cname = rev.get(eng.rev_key(e.name), e.name)
            if cname != e.name and e.name in names:
                cname = e.name                                 # точное имя есть в облаке (близнец по регистру): правка идёт в него
            p = posixpath.join(d, cname)
            if eng.wanted(p) or eng.maybe_below(p) or eng.sel.excluded(p):
                continue                                   # уже выбранное (обходится отдельно) или исключённое
            try:
                if e.is_dir(follow_symlinks=False):
                    # папка есть в облаке, но не выбрана: берём только то, чего там нет (проверка при выгрузке)
                    known = cname in names or eng.api.meta(p) is not None
                    self._walk_new(p, e.path, noup, new, rows, sel_path=None if known else p)
                elif e.is_file(follow_symlinks=False):
                    self._new_file(p, e.path, noup, new, rows, sel_path=p)
            except OSError as ex:
                log.warning("выгрузка: %s: %s", p, ex)

    def make_empty_dirs(self):
        """Новые пустые папки на NAS создаём в облаке (файлов для выгрузки в них нет, mkdir иначе не случился бы)."""
        eng = self.eng
        auto = set()
        for p, sel in list(self.new_dirs.items()):
            if p in self.made_dirs:
                continue
            try:
                if eng.api.meta(p) is not None:
                    self.made_dirs.add(p)                    # уже есть в облаке (не выбрана): не трогаем
                    continue
                eng.api.ensure_dirs(p, self.made_dirs)
            except ApiError as e:
                self.errors += 1
                log.error("выгрузка: папка %s: %s", p, e)
                if e.status in (401, 403):
                    eng.fatal = str(e)
                continue
            log.info("папка создана в облаке: %s", p)
            auto.add(sel or p)
        if auto:
            eng.sel.add_includes(auto)
            eng.request_cycle()

    def _walk_new(self, p, lp, noup, new, rows, sel_path):
        empty = True
        for e in os.scandir(lp):
            if skip_name(e.name):
                continue
            q = posixpath.join(p, e.name)
            if self.eng.sel.excluded(q):
                continue
            empty = False
            if e.is_dir(follow_symlinks=False):
                self._walk_new(q, e.path, noup, new, rows, sel_path)
            elif e.is_file(follow_symlinks=False):
                self._new_file(q, e.path, noup, new, rows, sel_path or q)
        if empty and self.eng.cfg.get("upload_empty_dirs"):
            self.new_dirs[p] = sel_path or p

    def _new_file(self, p, lp, noup, new, rows, sel_path):
        if p in self.eng.up_busy:                       # уже отправляется (например, «Загрузить файлы»): второй раз не берём
            return
        if p in rows:                                   # уже синхронизировался раньше (сняли выбор): разберётся очистка
            return
        st = os.stat(lp)
        n = noup.get(p)
        if n and n[0] == st.st_size and abs(n[1] - st.st_mtime) < 2:
            return
        new.append((p, lp, sel_path, True))

    def _file(self, p, lp, rows, noup, new, mod, seen, node, check_node=False):
        eng = self.eng
        if check_node:
            ns = eng.db.q("SELECT path,type,md5,size,modified FROM nodes WHERE path=?", (p,), fresh=False)
            node = ns[0] if ns else None
        seen.add(p)
        if p in eng.up_busy:                                # файл сейчас отправляется в облако: вторую отправку не начинаем
            return
        st = os.stat(lp)
        row = rows.get(p)
        if node is None:
            n = noup.get(p)
            if n and n[0] == st.st_size and abs(n[1] - st.st_mtime) < 2:
                return
            new.append((p, lp, None, False))
            return
        if node["type"] != "file" or row is None:
            return                                          # докачает reconcile
        if st.st_size == row["size"] and row["mtime"] is not None and abs(st.st_mtime - row["mtime"]) < 2:
            return
        if p in eng.active:
            return                                          # файл сейчас скачивается: это не правка на устройстве
        fresh = eng.db.local_get(p)                         # скачивание могло обновить запись после начала обхода
        if fresh is not None and (fresh["md5"] != row["md5"] or fresh["size"] != row["size"]
                                  or fresh["mtime"] != row["mtime"]):
            if st.st_size == fresh["size"] and fresh["mtime"] is not None and abs(st.st_mtime - fresh["mtime"]) < 2:
                return
            row = fresh
        from .engine import parse_ts
        if row["mtime"] is None and st.st_size == row["size"]:
            ts = parse_ts(node["modified"])
            if ts and abs(st.st_mtime - ts) < 2:
                eng.db.local_set_mtime(p, st.st_mtime)
                return
        if st.st_size == row["size"] and md5_file(lp) == row["md5"]:
            eng.db.local_set_mtime(p, st.st_mtime)          # только дата поменялась
            return
        mod.append((p, lp, node["md5"] == row["md5"], row["md5"], "mod"))

    # ---------- выполнение ----------
    def do_uploads(self, items):
        eng = self.eng
        if not items:
            return
        jobs = []
        sel_of = {}
        for it in items:
            if len(it) == 4:
                if it[2]:
                    sel_of[it[0]] = it[2]
                jobs.append((it[0], it[1], False, it[3]))
                continue
            if len(it) == 5:
                p, lp, cloud_same, row_md5, _ = it
                meta = eng.api.meta(p) if cloud_same else None
                if cloud_same:
                    # индекс облака мог устареть: перед перезаписью сверяем с живым облаком
                    if meta is not None and meta.get("md5") != row_md5:
                        cloud_same = False
                if not cloud_same:
                    if meta is None:
                        meta = eng.api.meta(p)
                    # изменён и там, и там: побеждает более новый, проигравший остаётся копией рядом
                    if self.newer_wins(lp, meta) and self.keep_cloud_copy(p, meta):
                        jobs.append((p, lp, True, False))
                        continue
                if not cloud_same:                           # облако новее (или неясно): облако остаётся, наша версия рядом
                    c = conflict_name(lp)
                    os.replace(lp, c)
                    eng.db.local_del(p)                      # reconcile скачает версию облака на старое место
                    log.warning("конфликт: %s изменён и на устройстве, и в облаке; локальная версия сохранена как %s",
                                p, os.path.basename(c))
                    eng.ev("конфликт", p, "локальная версия: " + os.path.basename(c))
                    cp = posixpath.join(posixpath.dirname(p), os.path.basename(c))
                    sel_of[cp] = cp                          # копия остаётся под наблюдением, иначе очистка уберёт её с диска
                    jobs.append((cp, c, False, False))
                    continue
                jobs.append((p, lp, True, False))
        # Мелкие файлы вперёд: иначе пара огромных файлов на медленном канале занимает всех воркеров на много часов,
        # а тысячи мелких стоят в очереди
        def _size(j):
            try:
                return os.path.getsize(j[1])
            except OSError:
                return 0
        jobs.sort(key=_size)
        eng.phase = "выгрузка"
        autosel = set()
        workers = max(1, int(eng.cfg["upload_workers"]))
        with cf.ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(self.upload_one, *j): j[0] for j in jobs}
            for f in cf.as_completed(futs):
                try:
                    r = f.result()
                    if r:
                        eng.db.upq_del([futs[f]])          # выгружено: из очереди разрешённых убираем
                    got = r if isinstance(r, str) else (sel_of[futs[f]] if r and futs[f] in sel_of else None)
                    if got:
                        autosel.add(got)
                        eng.sel.add_includes([got])        # сразу, а не в конце пачки: на долгой пачке значки папок и очистка видят выгруженное
                except ApiError as e:
                    self.errors += 1
                    eng.errors += 1
                    log.error("выгрузка: %s", e)
                    if e.status in (401, 403):
                        eng.fatal = str(e)
                except Exception as e:
                    self.errors += 1
                    eng.errors += 1
                    log.error("выгрузка: %s", e)
        if autosel:                                          # выгруженное остаётся под наблюдением
            eng.sel.add_includes(autosel)

    def newer_wins(self, lp, meta):
        """Правило conflict_rule=newer и файл на устройстве новее облачного."""
        return self.eng.cfg.get("conflict_rule", "newer") == "newer" and self.local_newer(lp, meta)

    @staticmethod
    def local_newer(lp, meta):
        """Файл на устройстве новее облачного (с запасом 2 с на округление дат)."""
        from .engine import parse_ts
        ts = parse_ts((meta or {}).get("modified"))
        try:
            return bool(ts) and os.stat(lp).st_mtime > ts + 2
        except OSError:
            return False

    def keep_cloud_copy(self, p, meta):
        """Перед перезаписью облачной версии оставляем её копией рядом (в облаке). True, если копия есть."""
        eng = self.eng
        d, n = posixpath.split(p)
        stem, ext = posixpath.splitext(n)
        day = datetime.date.today().isoformat()
        for i in range(1, 6):
            cp = posixpath.join(d, "%s (облако до замены %s%s)%s" % (stem, day, "" if i == 1 else " %d" % i, ext))
            try:
                eng.api.copy(p, cp)
            except ApiError as e:
                if e.status in (401, 403):
                    raise
                continue
            log.warning("%s: на устройстве новее, чем в облаке; облачная версия сохранена как %s", p, posixpath.basename(cp))
            eng.ev("конфликт: новее на устройстве", p, "облачная версия сохранена как " + posixpath.basename(cp))
            return True
        return False

    def _drop_already_in_cloud(self, new):
        """Новые на устройстве файлы, которые в облаке уже есть с тем же md5 (например, папку с фото скопировали
        сюда руками, а время файлов не совпадает), не выгружаем и не считаем в лимите max_upload: берём под синхронизацию.
        Облако читаем по папкам (один запрос на 1000 файлов), md5 считаем только у файлов с совпавшими именем и размером."""
        eng = self.eng
        from .engine import parse_ts
        by_dir: dict = {}
        for item in new:
            by_dir.setdefault(posixpath.dirname(item[0]) or "/", []).append(item)
        keep: list = []
        adopted = 0
        incl: list = []
        seen, read_b, t_log, total = 0, 0, time.time(), len(new)
        pend: list = []                                        # файлы, записанные в базу, но ещё не включённые в выбор
        try:
            return self._drop_already_in_cloud_loop(new, by_dir, keep, incl, pend, seen, read_b, t_log, total)
        finally:
            if pend:                                     # прервали или упали: не оставляем «скачанные, но не выбранные»
                try:
                    eng.sel.add_includes([x[1] for x in pend])
                except Exception:
                    log.exception("не удалось добавить принятые файлы в выбор")
                eng.adopt_pending.difference_update(x[0] for x in pend)

    def _drop_already_in_cloud_loop(self, new, by_dir, keep, incl, pend, seen, read_b, t_log, total):
        eng = self.eng
        from .engine import parse_ts
        adopted = 0
        miss: dict = {}                                  # причина промаха быстрой сверки -> [сколько, пример]
        for d, items in by_dir.items():
            if len(incl) >= 2000:
                eng.sel.add_includes(incl)               # пачками, а не по папке: запись в файл выбора дорогая
                eng.adopt_pending.difference_update(x[0] for x in pend)
                incl = []
                pend.clear()
            if eng.interrupt.is_set():
                keep += items
                continue
            try:
                listing = eng.api.list_dir(d)
            except ApiError as e:
                if e.status in (401, 403):
                    raise
                listing = None
            cloud = {}
            by_size: dict = {}
            for it in listing or []:
                if it.get("type") == "file" and not it.get("_self") and it.get("md5"):
                    cloud[it["name"]] = it
                    by_size.setdefault(it.get("size") or 0, []).append(it)
            for item in items:
                p, lp = item[0], item[1]
                c = cloud.get(posixpath.basename(p))
                if c is None and by_size and not eng.interrupt.is_set():
                    try:
                        if self._name_collision(p, lp, d, by_size):
                            continue                         # тот же файл уже есть в облаке под другим именем: не выгружаем
                    except OSError:
                        pass
                if c is None or eng.interrupt.is_set():
                    keep.append(item)
                    continue
                try:
                    st = os.stat(lp)
                    if st.st_size != (c.get("size") or 0):
                        keep.append(item)
                        continue
                    ct = parse_ts(c.get("modified")) if c.get("modified") else None
                    if eng.cfg.get("adopt_fast") and ct is not None and abs(st.st_mtime - ct) <= 2.0:
                        same = True                      # размер и время совпали: без чтения (как adopt_fast при скачивании)
                    else:
                        kind = self.miss_kind(st.st_mtime, ct)
                        m = miss.setdefault(kind, [0, None])
                        m[0] += 1
                        if m[1] is None:
                            m[1] = "%s (диск %s, облако %s)" % (p, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
                                                                c.get("modified"))
                        if eng.cfg.get("adopt_fast") and eng.adopt_fast_miss < 5:
                            eng.adopt_fast_miss += 1
                            log.info("быстрая сверка не подошла, читаю файл: %s (на диске %s, в облаке %s, разница %s с)", p,
                                     time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)), c.get("modified"),
                                     "?" if ct is None else "%.1f" % (st.st_mtime - ct))
                        same = self._md5(lp) == c["md5"]
                    seen += 1
                    read_b += st.st_size
                    if time.time() - t_log >= 30:
                        t_log = time.time()
                        log.info("выгрузка: сверка с облаком: проверено %d из %d новых, принято %d, прочитано %.1f ГБ",
                                 seen, total, adopted, read_b / 1e9)
                        self.log_miss(miss)
                    if not same:
                        keep.append(item)
                        continue
                    eng.db.node_put_now((p, d, "file", c["md5"], c.get("size"), c.get("modified")))
                    eng.adopt_pending.add(p)                 # до добавления в выбор очистка этот файл не трогает
                    eng.db.local_put(p, c["md5"], st.st_size, st.st_mtime)
                    incl.append(item[2] or p)
                    pend.append((p, item[2] or p))
                    adopted += 1
                except OSError:
                    keep.append(item)
        if incl:
            eng.sel.add_includes(incl)
            eng.adopt_pending.difference_update(x[0] for x in pend)
            pend.clear()
        if adopted:
            try:
                eng.compact_selection()
            except Exception:
                log.exception("сворачивание выбора")
            log.info("выгрузка: %d файлов уже есть в облаке с тем же содержимым, беру под синхронизацию без выгрузки", adopted)
            eng.ev("взяты под синхронизацию без выгрузки", "/", "%d файлов уже были в облаке" % adopted)
        self.log_miss(miss)
        return keep

    def _name_collision(self, p, lp, d, by_size):
        """Файл на устройстве, которого нет в облачной папке под этим именем, но там есть файл с тем же размером и md5.
        Такой файл не выгружаем: записываем пару в базу (список «Одинаковые файлы с разными именами») или, по настройке
        name_collision=keep_cloud, сразу убираем наш в архив. True, если совпадение найдено."""
        eng = self.eng
        st = os.stat(lp)
        base = posixpath.basename(p)
        cands = [it for it in by_size.get(st.st_size, ()) if it["name"] != base and self._has_local_copy(posixpath.join(d, it["name"]))]
        row = eng.db.namecol_get(p)
        if not cands:
            if row is not None:
                eng.db.namecol_del(p)
            return False
        md5 = row["md5"] if row is not None and row["size"] == st.st_size and abs((row["mtime"] or 0) - st.st_mtime) <= 2.0 else None
        if md5 is None:
            md5 = self._md5(lp)                              # читаем только файл-кандидат, и один раз: md5 запоминается
            if md5 is None:
                return False
        hit = next((it for it in cands if it.get("md5") == md5), None)
        cpath = posixpath.join(d, hit["name"]) if hit else ""
        if row is None or row["cpath"] != cpath or row["md5"] != md5:
            eng.db.namecol_put(p, cpath, md5, st.st_size, st.st_mtime)
        if not hit:
            return False
        if eng.cfg.get("name_collision", "ask") == "keep_cloud":
            self.namecol_resolve(p, "cloud")
        return True

    def _has_local_copy(self, cpath):
        """Облачный файл уже есть на устройстве (под своим или сокращённым именем). Если его нет (переименовали, не выбран),
        это не коллизия имён, а обычный новый файл: прячем его только когда на устройстве остаётся один из двух."""
        try:
            return os.path.isfile(self.eng.local_path(cpath))
        except (ValueError, OSError):
            return False

    def namecol_resolve(self, p, keep):
        """Решение по паре «одинаковые файлы с разными именами». keep=cloud: наш файл уходит в архив, облачный остаётся.
        keep=local: облачный уходит в корзину Диска, наш выгружается под своим именем (разрешение пишется в базу)."""
        eng = self.eng
        row = eng.db.namecol_get(p)
        if row is None or not row["cpath"]:
            return False
        if keep == "cloud":
            eng.dispose_local(p, "archive", "совпадает с облачным файлом " + row["cpath"])
            log.info("одинаковые файлы с разными именами: %s убран в архив, оставлен облачный %s", p, row["cpath"])
        elif keep == "local":
            eng.api.trash(row["cpath"])
            eng.db.upq_add([p])                               # выгрузка этого файла разрешена человеком, лимит max_upload не нужен
            self.kick = True
            log.info("одинаковые файлы с разными именами: облачный %s в корзину, наш %s будет выгружен", row["cpath"], p)
        else:
            raise ValueError("keep")
        eng.db.namecol_del(p)
        eng.ev("одинаковые файлы с разными именами", p, "оставлен " + ("облачный " + row["cpath"] if keep == "cloud" else "наш"))
        return True

    @staticmethod
    def miss_kind(mtime, ct):
        """Почему размер совпал, а быстрая сверка по времени не подошла (для сводки в журнале)."""
        if ct is None:
            return "нет времени в облаке"
        ad = abs(mtime - ct)
        if ad <= 2.0:
            return "время совпало (быстрая сверка выключена)"
        if ad <= 60:
            return "расхождение до минуты"
        r = ad % 3600
        if ad >= 1800 and min(r, 3600 - r) <= 2.0:
            return "расхождение кратно часу (часовой пояс?)"
        if ad <= 3600:
            return "расхождение до часа"
        if ad <= 86400:
            return "расхождение до суток"
        return "расхождение больше суток"

    @staticmethod
    def log_miss(miss):
        if miss:
            log.info("сверка по времени не подошла, по причинам: %s", "; ".join(
                "%s: %d (пример %s)" % (k, v[0], v[1]) for k, v in sorted(miss.items(), key=lambda kv: -kv[1][0])))

    def _md5(self, lp):
        """md5 с ограничением скорости чтения (adopt_hash_mbps, МБ/с); None, если остановили."""
        mbps = float(self.eng.cfg.get("adopt_hash_mbps", 0) or 0)
        if mbps <= 0:
            return md5_file(lp)
        h = hashlib.md5()
        with open(lp, "rb") as f:
            while True:
                t0 = time.time()
                b = f.read(1 << 20)
                if not b:
                    return h.hexdigest()
                h.update(b)
                if self.eng.interrupt.is_set():
                    return None
                need = len(b) / (mbps * 1048576.0) - (time.time() - t0)
                if need > 0:
                    time.sleep(need)

    def _exists_in_cloud(self, p, lp, st, md5):
        """Файл с таким именем уже есть в облаке (но не выбран).
        Тот же файл: просто берём под синхронизацию. Другое содержимое: облачный остаётся, наш уходит рядом
        как «конфликт NAS». Возвращает путь, который нужно добавить в выбор."""
        eng = self.eng
        meta = eng.api.meta(p)
        if meta and meta.get("md5") == md5:
            eng.db.node_put_now((p, posixpath.dirname(p) or "/", "file", md5, meta.get("size"), meta.get("modified")))
            eng.db.local_put(p, md5, st.st_size, st.st_mtime)
            log.info("файл уже есть в облаке и совпадает: беру под синхронизацию %s", p)
            return p
        if meta and self.newer_wins(lp, meta) and self.keep_cloud_copy(p, meta):
            # общей версии нет, но файл на устройстве заметно новее облачного: заменяем, облачная версия остаётся копией
            if not self._upload_one(p, lp, True):
                return False
            return p
        c = conflict_name(lp)
        os.replace(lp, c)
        cp = posixpath.join(posixpath.dirname(p), os.path.basename(c))
        log.warning("конфликт: %s на устройстве отличается от облачного; локальная версия сохранена как %s", p, os.path.basename(c))
        res = self.upload_one(cp, c, False)
        return cp if res else False

    def _adopt_cloud_twin(self, p, lp, md5, size, st):
        """В облаке в этой же папке уже есть файл с тем же размером и md5, которого на устройстве ещё нет, а нужен: значит lp и есть его
        локальная копия под другим именем. Выгружать второй экземпляр не надо."""
        eng = self.eng
        if size < ADOPT_MIN or eng.db.q("SELECT 1 FROM nodes WHERE path=?", (p,), fresh=False):
            return False
        for c in eng.db.children(posixpath.dirname(p) or "/", fresh=True):
            if c["type"] == "file" and c["md5"] == md5 and (c["size"] or 0) == size and c["path"] != p \
                    and eng.wanted(c["path"]) and not os.path.lexists(eng.local_path(c["path"])):
                eng.adopt_local_as(c["path"], os.path.basename(lp), md5, size, st.st_mtime)
                eng.up.cancel_paths.discard(p)
                return True
        return False

    def upload_one(self, p, lp, overwrite, partial=False, claimed=False):
        """claimed=True: вызывающий уже занял путь в eng.up_busy и сам его освободит («Загрузить файлы»)."""
        eng = self.eng
        if eng.interrupt.is_set():
            return
        with eng.stat_lock:
            if not claimed:
                if p in eng.up_busy:
                    log.info("выгрузка %s: уже отправляется, пропускаю", p)
                    return
                eng.up_busy.add(p)
        try:
            return self._upload_one(p, lp, overwrite, partial)
        finally:
            if not claimed:
                with eng.stat_lock:
                    eng.up_busy.discard(p)

    def _upload_one(self, p, lp, overwrite, partial=False):
        eng = self.eng
        st = os.stat(lp)
        size = st.st_size
        with eng.stat_lock:
            eng.active[p] = {"size": size, "done": 0, "t": time.time(), "up": True}
        try:
            md5 = md5_file(lp)
            if self._adopt_cloud_twin(p, lp, md5, size, st):
                return None
            eng.api.ensure_dirs(posixpath.dirname(p), self.made_dirs)
            href = eng.api.upload_href(p, overwrite)
            if href is None:
                return self._exists_in_cloud(p, lp, st, md5)
            act = eng.active.get(p)

            chk = [time.time()]

            def prog(n):
                if act is not None:
                    act["done"] = n
                if time.time() - chk[0] >= 2:
                    chk[0] = time.time()
                    if p in self.cancel_paths:
                        self.cancel_paths.discard(p)
                        log.info("выгрузка %s прервана: файл оказался локальной копией файла из облака", p)
                        raise Cancelled()
                    if not os.path.lexists(lp):
                        raise Cancelled()                    # файл удалили или унесли, пока он выгружался: дальше слать нечего
            try:
                resumed = self._put_with_resume(p, lp, size, href, act, prog, md5)
            except Cancelled:
                log.info("выгрузка %s прекращена: файла на устройстве больше нет", p)
                self.pending_paths.discard(p)
                self.pending_ver += 1
                return None

            def fetch_meta():
                m = None
                for _ in range(15):                          # Яндекс может принять файл асинхронно
                    m = eng.api.meta(p)
                    if m and m.get("md5"):
                        break
                    time.sleep(1)
                return m
            meta = fetch_meta()
            if resumed and (not meta or meta.get("md5") != md5):
                log.warning("докачка %s: md5 не сошёлся, отправляю заново", p)
                if act is not None:
                    act["done"] = 0
                eng.api.put_file(eng.api.upload_href(p, True) or href, lp, size, progress=prog)
                meta = fetch_meta()
            if not meta or meta.get("md5") != md5:
                raise RuntimeError("после выгрузки не сошёлся md5: " + p)
            eng.db.node_put_now((p, posixpath.dirname(p) or "/", "file", meta["md5"], meta.get("size"), meta.get("modified")))
            try:
                st2 = os.stat(lp)
            except FileNotFoundError:
                log.warning("файл %s удалён во время выгрузки; в облаке осталась его копия", p)
                eng.db.noup_del(p)
                self.protect.discard(p)
                self.pending_paths.discard(p)
                self.pending_ver += 1
                return None
            if st2.st_size == size and st2.st_mtime_ns == st.st_mtime_ns and getattr(st2, "st_ino", 0) == getattr(st, "st_ino", 0):
                from .engine import parse_ts
                ts = parse_ts(meta.get("modified"))
                if ts:
                    os.utime(lp, (ts, ts))
                eng.db.local_put(p, md5, size, os.stat(lp).st_mtime)
            else:
                eng.db.local_put(p, md5, size, None)         # менялся во время выгрузки: следующий проход перепроверит
            eng.db.noup_del(p)
            self.protect.discard(p)
            with eng.stat_lock:
                eng.up_files += 1
                eng.up_bytes += size
            log.info("выгружено: %s (%d байт)", p, size)
            eng.ev("выгружен на Диск", p, "%d байт" % size)
            self.pending_paths.discard(p)
            self.pending_ver += 1
            return True
        finally:
            with eng.stat_lock:
                eng.active.pop(p, None)

    def _in_cloud(self, p, md5, size, wait):
        """Файл уже лежит в облаке с тем же md5 (Яндекс принимает большие файлы асинхронно, ответ может прийти с большой задержкой).
        wait=True: ждём до 10 минут, пока он появится."""
        eng = self.eng
        end = time.time() + (600 if wait else 0)
        while True:
            try:
                m = eng.api.meta(p)
            except ApiError:
                m = None
            if m and m.get("md5") == md5 and (m.get("size") or 0) == size:
                return True
            if time.time() >= end or eng.interrupt.is_set():
                return False
            time.sleep(15)

    def _put_with_resume(self, p, lp, size, href, act, prog, md5=None):
        """Отправка файла: при обрыве крупного файла пробуем докачать (Content-Range), иначе заново.
        Возвращает True, если файл дошёл докачкой."""
        eng = self.eng
        resume_at, resumed, refused = None, False, 0
        for attempt in range(4):
            try:
                if resume_at is not None:
                    log.info("докачка выгрузки %s: с байта %d из %d", p, resume_at, size)
                    eng.api.put_resume(href, lp, size, resume_at, progress=prog)
                    log.info("докачка выгрузки %s: принята", p)
                    return True
                eng.api.put_file(href, lp, size, progress=prog)
                return resumed
            except Cancelled:
                raise
            except ResumeRefused as e:
                refused += 1
                log.warning("докачка выгрузки %s: сервер ответил %s, заголовки %s, тело %r; смещение из ответа: %s",
                            p, e.status, e.headers, e.body[:300], e.hint)
                if e.hint is not None and refused == 1 and 0 <= e.hint < size and e.hint != resume_at:
                    resume_at = e.hint
                    continue
                resume_at = None
                href = eng.api.upload_href(p, True) or href
                if act is not None:
                    act["done"] = 0
            except OSError as e:
                if attempt == 3:
                    raise
                sent = act["done"] if act is not None else 0
                log.warning("выгрузка %s: %s (попытка %d)", p, e, attempt + 1)
                if md5 and self._in_cloud(p, md5, size, wait=sent >= size and "timed out" in str(e).lower()):
                    log.info("выгрузка %s: файл уже в облаке (md5 совпал), отправлять заново не нужно", p)
                    return resumed
                time.sleep(2 ** attempt)
                if (eng.cfg.get("upload_resume") and size >= RESUME_MIN and sent > RESUME_MARGIN and not refused):
                    resume_at = max(0, (sent - RESUME_MARGIN) >> 20 << 20)     # ссылку не меняем: она ещё действует
                else:
                    resume_at = None
                    href = eng.api.upload_href(p, True) or href
        raise RuntimeError("не удалось выгрузить: " + p)

    def do_deletes(self, paths, urgent=False):
        """urgent: решение человека из списка, выполняется, даже если цикл как раз просят перезапустить."""
        eng = self.eng
        deleted: list = []
        try:
            self._do_deletes(paths, deleted, urgent)
        finally:
            if deleted and (urgent or not eng.interrupt.is_set()) and not eng.halted:
                self.drop_empty_cloud_dirs(deleted, urgent)

    def _cloud_dir_has_files(self, d, budget):
        """Живая проверка по облаку: есть ли в папке (в том числе вложенной) хоть один файл. Сомнение считаем «есть»."""
        if budget[0] <= 0:
            return True
        budget[0] -= 1
        try:
            items = self.eng.api.list_dir(d)
        except ApiError:
            return True
        for it in items or []:
            if it.get("_self"):
                continue
            if it.get("type") == "file":
                return True
            if it.get("type") == "dir" and self._cloud_dir_has_files(posixpath.join(d, it["name"]), budget):
                return True
        return False

    def drop_empty_cloud_dirs(self, deleted, urgent=False):
        """Удалили на устройстве все файлы папки (и саму папку): в облаке остаётся пустая папка. Убираем и её, чтобы не оставались
        и не мешали. Только если папки нет на устройстве и по живой проверке в ней в облаке нет ни одного файла (пустые подпапки не в счёт)."""
        eng = self.eng
        if not eng.cfg.get("upload_drop_empty_dirs", True):
            return
        cand = set()
        for p in deleted:
            d = posixpath.dirname(p)
            while d and d != "/":
                cand.add(d)
                d = posixpath.dirname(d)
        done: list = []
        for d in sorted(cand, key=lambda x: (x.count("/"), x)):
            if (eng.interrupt.is_set() and not urgent) or eng.halted:
                break
            if any(d == t or d.startswith(t + "/") for t in done):
                continue
            try:
                if os.path.lexists(eng.local_path(d)):
                    continue
            except (ValueError, OSError):
                continue
            if self._cloud_dir_has_files(d, [300]):
                continue
            try:
                eng.api.trash(d)
            except ApiError as e:
                log.warning("пустая папка в облаке %s не убрана: %s", d, e)
                if e.status in (401, 403):
                    eng.fatal = str(e)
                break
            eng.db.del_subtree(d)
            done.append(d)
            log.info("пустая папка в облаке убрана в корзину: %s", d)
            eng.ev("папка удалена на устройстве → в корзину Диска", d)

    def delete_selected(self, paths):
        """Из списка «пропали на устройстве»: отмеченные удалить в облаке (в корзину), остальные остаются ждать решения."""
        ps = sorted({p for p in paths if p in self.held})

        def work():
            with self.run_lock:
                self.do_deletes(ps, urgent=True)
                self.blocked_up_delete = len(self.held)
        threading.Thread(target=work, daemon=True, name="up-delete-selected").start()
        return len(ps)

    def restore_selected(self, paths):
        """Отмеченные не удалять в облаке: они будут скачаны обратно, остальные остаются ждать решения."""
        ps = [p for p in paths if p in self.held]
        for p in ps:
            self.held.discard(p)
            self.gone_first.pop(p, None)
            self.eng.db.local_del(p)            # «был у нас» больше не считаем: их скачает reconcile
        self.blocked_up_delete = len(self.held)
        if ps:
            self.eng.request_cycle()
        return len(ps)

    def _do_deletes(self, paths, deleted, urgent=False):
        eng = self.eng
        for p in paths:
            if (eng.interrupt.is_set() and not urgent) or eng.halted:
                break
            try:
                eng.api.trash(p)
            except ApiError as e:
                self.errors += 1
                eng.errors += 1
                log.error("удаление в облаке %s: %s", p, e)
                if e.status in (401, 403):
                    eng.fatal = str(e)
                break
            eng.db.del_subtree(p)
            eng.db.local_del(p)
            self.gone_first.pop(p, None)
            self.held.discard(p)
            deleted.append(p)
            log.info("отправлено в корзину облака: %s", p)
            eng.ev("удалён на устройстве → в корзину Диска", p)
