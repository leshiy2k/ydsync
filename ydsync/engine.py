import concurrent.futures as cf
import datetime
import hashlib
import json
import logging
import os
import posixpath
import queue
import shutil
import threading
import time
import urllib.error

from . import names as _names
from .api import ApiError, Cancelled
from .db import sub_range
from .uploader import Uploader
from .watcher import Watcher

log = logging.getLogger("ydsync")
GIB = 1 << 30


class DiskFull(Exception):
    pass


def parse_ts(s):
    try:
        return datetime.datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                return h.hexdigest()
            h.update(b)



def fs_name(name, limit=230):
    """Имя файла для локальной ФС: в Яндексе имя до 255 символов, а на Btrfs/ext4 до 255 БАЙТ (кириллица 2 байта).
    Длинное имя режется по границе символа, в конец добавляется ~хеш, расширение сохраняется."""
    if len(name.encode("utf-8")) <= limit:
        return name
    stem, dot, ext = name.rpartition(".")
    if not dot or len(ext.encode("utf-8")) > 16:
        stem, ext = name, ""
    else:
        ext = "." + ext
    tag = "~" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
    room = limit - len(tag.encode()) - len(ext.encode("utf-8"))
    cut = stem.encode("utf-8")[:room].decode("utf-8", "ignore")
    return cut + tag + ext

class Engine:
    def __init__(self, cfg, db, api, sel, dry=False):
        self.cfg = cfg
        self.db = db
        self.api = api
        self.sel = sel
        self.dry = dry
        self.root = os.path.abspath(cfg["mirror_root"])
        self.tmpdir = os.path.join(self.root, ".ydsync-tmp")
        self.places = {}                                 # облачная папка -> другая папка на устройстве («привязки»)
        self._places_sorted = []
        self._off_logged = {}
        self.places_state = None                         # перенос файлов при смене привязки (web.py)
        self.archive_root = os.path.abspath(cfg["archive_root"])
        if not dry:                                     # папки есть сразу, «Показать в проводнике» не падает
            for d in (self.root, self.archive_root):
                try:
                    os.makedirs(d, exist_ok=True)
                except OSError as e:
                    log.warning("не удалось создать %s: %s", d, e)
        # имена на устройстве: Windows и macOS не различают регистр, Windows запрещает часть имён (см. names.py);
        # fs_names: auto (по системе и пробному файлу), on (всё включено, в том числе для проверки), off
        mode = str(cfg.get("fs_names", "auto")).lower()
        self.fs_win = mode == "on" or (mode == "auto" and os.name == "nt")
        self.fs_ci = mode == "on" or (mode == "auto" and (os.name == "nt" or _names.case_insensitive(self.root)))
        try:
            self._set_places(json.loads(db.meta_get("places") or "{}"))
        except Exception as e:
            log.warning("привязки папок: не прочитал (%s)", e)
        self.fsn = db.fsnames_all()                      # облачный путь -> имя на устройстве, только отличающиеся от правила
        self.fsn_by_parent = {}
        for _p, _n in self.fsn.items():
            self.fsn_by_parent.setdefault(posixpath.dirname(_p) or "/", {})[posixpath.basename(_p)] = _n
        self.scanned = db.scanned_set()
        self.walk_done = None
        self.rule_paths = set()         # пути из правил и закреплений текущего цикла
        self.alive = set()              # из них те, что в этом цикле нашлись в облаке (повторный запрос не нужен)
        self.rules_dirty = True         # в облаке что-то пропало: пора проверить правила выбора и закрепления
        self.rules_checked = 0.0
        self.need_login = False
        self.lu_seen = set()
        self.lu_fail = 0
        self.lu_off_until = 0.0
        self._aidx_dirty = set()       # папки архива, чей список в индексе устарел (см. archive.py)
        self._aidx_lock = threading.Lock()
        self.pruned_empty = 0
        self.trash_imp = {}            # состояние сохранения корзины в архив (trashsync)
        self.arch_scan = {}            # состояние фонового прохода по архиву (archive.scan_all)
        self.lu_carry = set()          # папки, найденные контрольным опросом last-uploaded, ждут быстрого цикла
        self.recheck_at = 0.0          # когда повторно спросить last-uploaded после смены revision
        self.recheck_left = 0
        self.pins = db.pins()
        self.errors = 0
        self.fatal = None
        self.pending_files = 0
        self.pending_bytes = 0
        self.dirs_done = 0
        self.stat_lock = threading.Lock()
        self.files_done = 0
        self.bytes_done = 0
        self.t_href = 0.0
        self.t_fetch = 0.0
        # управление извне (веб-интерфейс): прервать пакет и начать новый цикл сразу
        self.wake = threading.Event()
        self.interrupt = threading.Event()
        self._ev_pruned = 0.0
        self._adopt = [0, 0, 0, time.time()]      # проверено, принято, байт прочитано, время последней строки
        self.adopt_pending = set()     # файлы, принятые с диска, но ещё не добавленные в выбор: очистка их не трогает
        self.dl_feed = False           # идёт потоковая загрузка во время обхода
        self.scan_cur = {}             # поток обхода -> папка, которую он читает
        self.dl_threads = []
        self.trash_busy = False        # корзину читает фоновый поток
        self.trash_ready = []          # найденные в корзине пути, ждут применения между циклами
        self.inflight = set()
        self.full_requested = False
        self.force_once = False
        self.blocked_delete = 0
        self.phase = "старт"
        self.active = {}
        self.up_busy = set()            # пути, которые прямо сейчас отправляются в облако (чтобы не начать вторую отправку)
        self.paused = False
        self.halted = False            # аварийная остановка («Остановить демон!»): ничего не удаляем, не качаем, не выгружаем
        try:
            self.halted = self.db.meta_get("halted") == "1"
        except Exception:
            pass
        self.in_cycle = False
        self.move_state = None
        self.up_files = 0
        self.up_bytes = 0
        self.up = Uploader(self)
        self.watcher = None
        self._watch_failed = False
        self.trash_seen = set()
        self.last_trash = time.time() - cfg.get("trash_poll_minutes", 60) * 60 + 120   # первый раз через пару минут
        self.trash_removed = 0
        self.index_mode = False        # при чтении всего диска заходим и в невыбранные папки
        self.index_state = "idle"      # idle / pending / running / done: чтение всех папок диска для поиска
        self.prio = []                 # приоритетные задачи на скачивание (кнопка «Скачать»)
        self.prio_lock = threading.Lock()
        self._rf_lock = threading.Lock()
        self._rf_busy = set()
        self.f403 = 0                   # подряд отказов 403 без единого успеха (30+ = нет прав вообще, а не один файл)
        self._rf_last = {}

    def ev(self, kind, path, info=""):
        """Запись в журнал изменений (на сбой не реагируем: журнал вспомогательный)."""
        try:
            self.db.event_add(kind, path, info)
        except Exception:
            pass

    def request_index_all(self):
        self.index_tries = 0
        if self.index_state not in ("pending", "running"):
            self.index_state = "pending"
        self.request_cycle()

    def run_index_all(self):
        """Дочитывает все ещё не прочитанные папки диска (без скачивания): нужно для поиска по всему диску."""
        self.index_state = "running"
        self.index_tries = getattr(self, "index_tries", 0) + 1
        self.phase = "чтение всего диска для поиска"
        targets = [(p, True) for p in self.db.unscanned_dirs()]
        if "/" not in self.scanned:
            targets.insert(0, ("/", True))
        self.index_mode = True
        try:
            self.scan(targets)
        finally:
            self.index_mode = False
        if self.interrupt.is_set() or self.fatal or self.errors or self.db.has_unscanned() or "/" not in self.scanned:
            self.index_state = "pending" if self.index_tries < 5 else "idle"     # не зацикливаться на недоступных папках
            return
        self.index_tries = 0
        self.index_state = "done"
        log.info("весь диск прочитан: индекс готов для поиска")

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
            dead = []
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
        dead = []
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

    def add_priority(self, p):
        """Скачать файл/папку вне очереди: выбираем её для синхронизации и качаем первой."""
        p = "/" + "/".join(x for x in str(p).split("/") if x)
        if p == "/":
            raise ValueError("корень диска целиком скачивать нельзя")
        self.sel.add_includes([p])
        self.db.fail_del_subtree(p)                 # ручной запрос = новые попытки
        with self.prio_lock:
            if not any(t["path"] == p for t in self.prio):
                self.prio.append({"path": p, "state": "в очереди", "files": 0, "bytes": 0, "done": 0, "added": time.time()})
        self.request_cycle()

    def add_reread(self, p):
        """«Перечитать» папку: заново прочитать её в облаке и сразу сверить с тем, что лежит на диске. Файлы, уже лежащие
        на устройстве с тем же содержимым (например, скачанные другой программой), принимаются под синхронизацию, выбранные
        недостающие скачиваются первыми. Саму папку выбранной это не делает."""
        p = "/" + "/".join(x for x in str(p).split("/") if x)
        if p == "/":
            raise ValueError("корень диска целиком перечитывать нельзя: используйте «Обновить сейчас»")
        with self.prio_lock:
            if not any(t["path"] == p and t.get("mode") == "reread" and t["state"] != "готово" for t in self.prio):
                self.prio.append({"path": p, "mode": "reread", "state": "в очереди", "files": 0, "bytes": 0,
                                  "done": 0, "added": time.time()})
        self.request_cycle()

    def _reread_task(self, task):
        p = task["path"]
        task["state"] = "читаю облако"
        self.phase = "перечитывание папки"
        self.index_mode = True                      # читаем и невыбранные подпапки: сверять с диском надо всё поддерево
        try:
            self.scan([(p, True)])
        finally:
            self.index_mode = False
        if self.interrupt.is_set() or self.fatal:
            task["state"] = "в очереди"
            return
        task["state"] = "сверяю с диском"
        rows = self.db.files_in_subtree(p)
        task["files"], task["bytes"] = len(rows), sum((r["size"] or 0) for r in rows)
        adopted, todo = [], []
        for i, r in enumerate(rows):
            if self.interrupt.is_set() or self.fatal:
                task["state"] = "в очереди"
                return
            task["done"] = i
            q = r["path"]
            if self.wanted(q):
                if not self.is_synced(r) and not self.fail_wait(q):
                    todo.append((q, r["md5"], r["size"], r["modified"]))
                continue
            if self.db.local_get(q) is not None:
                continue
            try:
                st = os.stat(self.local_path(q))
            except OSError:
                continue
            if st.st_size == (r["size"] or 0) and self.is_synced(r):
                adopted.append(q)
        if adopted:
            self.sel.add_includes(adopted)
            log.info("перечитывание %s: принято файлов, уже лежавших на диске: %d", p, len(adopted))
            self.ev("приняты файлы с диска", p, "%d файлов" % len(adopted))
        if todo:
            task["state"] = "качается"
            for i in range(0, len(todo), 200):
                if self.interrupt.is_set() or self.fatal:
                    task["state"] = "в очереди"
                    return
                self.download_batch(todo[i:i + 200])
        task["done"] = task["files"]
        task["state"] = "готово"
        log.info("перечитывание завершено: %s (файлов %d, принято %d, докачано %d)", p, task["files"], len(adopted), len(todo))
        self.request_cycle()

    def prio_status(self):
        with self.prio_lock:
            return [dict(t) for t in self.prio]

    def run_priority(self):
        """Приоритетные задачи: обходим их поддерево и качаем до всего остального."""
        while not self.fatal and not self.interrupt.is_set():
            with self.prio_lock:
                task = next((t for t in self.prio if t["state"] != "готово"), None)
            if task is None:
                break
            p = task["path"]
            if task.get("mode") == "reread":
                self._reread_task(task)
                if task["state"] != "готово":
                    break
                continue
            task["state"] = "читаю облако"
            self.phase = "приоритетная загрузка"
            self.scan([(p, p not in self.scanned)])
            if self.interrupt.is_set() or self.fatal:
                task["state"] = "в очереди"
                break
            todo = [(r["path"], r["md5"], r["size"], r["modified"]) for r in self.db.files_in_subtree(p)
                    if not self.is_synced(r) and not self.fail_wait(r["path"])]
            total = self.db.files_in_subtree(p)
            task["files"] = len(total)
            task["bytes"] = sum((r["size"] or 0) for r in total)
            task["state"] = "качается"
            err0 = self.errors
            for i in range(0, len(todo), 200):
                if self.interrupt.is_set() or self.fatal:
                    break
                self.download_batch(todo[i:i + 200])
                task["done"] = sum(1 for r in total if self.is_synced(r))
            left = [r for r in self.db.files_in_subtree(p)
                    if not self.is_synced(r) and self.db.fail_get(r["path"]) is None]   # ❌-файлы не держат задачу
            if self.interrupt.is_set() or self.fatal or self.errors > err0 or left:
                task["state"] = "в очереди"
                if not self.interrupt.is_set():
                    task["state"] = "ошибка, повторю"
                    break
                break
            task["done"] = task["files"]
            task["state"] = "готово"
            log.info("приоритетная загрузка завершена: %s (%d файлов)", p, task["files"])
        with self.prio_lock:                       # завершённые держим минуту для отчёта в интерфейсе
            now = time.time()
            self.prio = [t for t in self.prio if t["state"] != "готово" or (t.get("mode") != "reread" and now - t.get("fin", now) < 60)]
            for t in self.prio:
                if t["state"] == "готово":
                    t.setdefault("fin", now)

    def refresh_dir(self, path, min_gap=30):
        """Папку открыли в интерфейсе: перечитываем её из облака (не чаще раза в min_gap с), новое и изменённое
        в нужных папках сразу встаёт в очередь скачивания. Идущий цикл не прерываем."""
        if self.dry or self.fatal or not (path in self.scanned or self.wanted(path)):
            return False
        with self._rf_lock:
            if path in self._rf_busy or time.time() - self._rf_last.get(path, 0.0) < min_gap:
                return False
            self._rf_busy.add(path)
        threading.Thread(target=self._refresh_job, args=(path,), daemon=True, name="refresh").start()
        return True

    def _refresh_job(self, path):
        try:
            todo, n, dirs = [path], 0, []
            while todo and n < 300 and not self.fatal:
                d = todo.pop(0)
                n += 1
                dirs.append(d)
                for sub in self.scan_dir(d, False, force=True):
                    if sub not in todo and (self.index_mode or self.descend(sub)):
                        todo.append(sub)
            self.db.flush()
            need = []
            for d in dirs:
                for r in self.db.children(d):
                    if r["type"] == "file" and self.wanted(r["path"]) and not self._cheap_synced(
                            (r["path"], None, None, r["md5"], r["size"], r["modified"])):
                        pp = r["path"]
                        if pp in self.active or self.fail_wait(pp) or self.db.dlq_has(pp):
                            continue                # уже качается, в очереди или ждёт повтора: не ставим второй раз
                        need.append((pp, r["md5"], r["size"], r["modified"]))
            self._refresh_upload(dirs)
            if need:
                self.db.dlq_add(need)
                log.info("папка %s: найдено к скачиванию файлов: %d", path, len(need))
                self.ensure_workers()
                if not self.dl_feed and self.phase == "ожидание":
                    self.request_cycle()        # цикл не идёт: пусть скачает (в идущем цикле очередь подхватит их сама)
        except Exception as e:
            log.warning("обновление папки %s: %s", path, e)
        finally:
            with self._rf_lock:
                self._rf_busy.discard(path)
                self._rf_last[path] = time.time()

    def _refresh_upload(self, dirs):
        """Папку открыли: заодно проверяем её на устройстве (новое/изменённое/удалённое) и отправляем в выгрузку."""
        if not self.cfg.get("upload_enabled") or self.paused or self.halted or self.fatal or self.interrupt.is_set():
            return
        if not self.up.run_lock.acquire(False):
            return                                      # выгрузка уже идёт: эту папку проверит она сама
        try:
            self.up.run(dirs[:50])
        except ApiError as e:
            log.error("выгрузка: %s", e)
        except Exception:
            log.exception("проверка папки на устройстве")
        finally:
            self.up.run_lock.release()

    def halt(self, on=True):
        """Аварийная остановка: прервать текущий цикл и до команды «Продолжить» ничего не менять (флаг хранится в базе,
        поэтому остановка переживает перезапуск демона)."""
        self.halted = bool(on)
        self.db.meta_set("halted", "1" if on else "0")
        log.warning("демон %s по команде пользователя", "ОСТАНОВЛЕН" if on else "продолжает работу")
        self.interrupt.set()
        self.wake.set()

    def request_cycle(self, full=False):
        """Попросить демон немедленно начать новый цикл (после смены выбора, закрепления и т.п.)."""
        if full:
            self.full_requested = True
        self.interrupt.set()
        self.wake.set()

    def allow_big_delete(self):
        self.force_once = True
        self.request_cycle()

    # ---------- что нужно ----------
    def reload_pins(self):
        self.pins = self.db.pins()

    @property
    def pins(self):
        return self._pins

    @pins.setter
    def pins(self, value):
        self._pins = value
        keys, anc = set(), set()
        for x in value:
            k = x.rstrip("/") or "/"
            keys.add(k)
            d = x
            while d not in ("", "/"):
                d = d.rsplit("/", 1)[0] or "/"
                anc.add(d)
        self._pin_keys, self._pin_anc = keys, anc

    def pinned(self, p):
        keys = self._pin_keys
        if not keys:
            return False
        d = p
        while True:
            if d in keys:
                return True
            if d in ("", "/"):
                return False
            d = d.rsplit("/", 1)[0] or "/"

    def wanted(self, p):
        return self.sel.selected(p) or self.pinned(p)

    def maybe_below(self, p):
        return self.sel.has_include_below(p) or p.rstrip("/") in self._pin_anc or (p == "/" and bool(self._pins))

    def descend(self, p):
        return self.wanted(p) or self.maybe_below(p)

    def candidates(self):
        c = set(self.sel.includes()) | set(self.pins)
        return sorted(p for p in c if self.wanted(p))

    def roots(self):
        c = self.candidates()
        cs = set(c)
        out = []
        for p in c:                                     # корень = кандидат, у которого среди предков нет другого кандидата
            d, covered = p, False
            while d != "/" and d:
                d = d.rsplit("/", 1)[0] or "/"
                if d in cs:
                    covered = True
                    break
            if not covered:
                out.append(p)
        return out

    def group_file_roots(self, roots):
        """Отдельно выбранные файлы: на каждый уходит свой запрос к API. Если в одной папке их несколько и дешевле
        прочитать саму папку (по 1000 записей на страницу), заменяем их папкой."""
        if len(roots) < 2:
            return roots
        types = self.db.rows_in("nodes", "path,type,parent", "path", roots)
        by_parent = {}
        for p in roots:
            r = types.get(p)
            if r is not None and r["type"] == "file":
                by_parent.setdefault(r["parent"], []).append(p)
        drop, add = set(), set()
        for parent, files in by_parent.items():
            if len(files) < 2:
                continue
            n = self.db.q("SELECT COUNT(*) c FROM nodes WHERE parent=?", (parent,), fresh=False)[0]["c"]
            if len(files) > max(1, -(-n // 1000)):
                drop.update(files)
                add.add(parent)
        if not drop:
            return roots
        log.info("обход: %d отдельных файлов заменены чтением %d папок", len(drop), len(add))
        out = [p for p in roots if p not in drop]
        out.extend(p for p in sorted(add) if p not in out)
        return out

    def signature(self):
        return self.sel.signature() + "|" + ",".join(sorted(self.pins))

    # ---------- локальные пути ----------
    def plain_comp(self, name):
        """Имя на устройстве по правилу без состояния: сокращение длинного (и запрещённых имён Windows)."""
        n = fs_name(name)
        return _names.sanitize_win(n) if self.fs_win else n

    def local_comp(self, cloud_path):
        """Последний компонент облачного пути на устройстве (с учётом таблицы коллизий регистра)."""
        return self.fsn.get(cloud_path) or self.plain_comp(posixpath.basename(cloud_path))

    def rev_key(self, local_name):
        """Ключ сравнения имён на устройстве (без учёта регистра, если файловая система его не различает)."""
        return _names.fold(local_name) if self.fs_ci else local_name

    def cloud_rev(self, parent, cloud_names):
        """{ключ имени на устройстве: облачное имя} для детей папки parent."""
        return {self.rev_key(self.local_comp(posixpath.join(parent, k))): k for k in cloud_names}

    def assign_names(self, parent, items):
        """items: [(облачное имя, 'file'|'dir')] папки parent. Назначает имена на устройстве, если у устройства
        есть ограничения; запоминает те, что отличаются от правила без состояния."""
        if not (self.fs_ci or self.fs_win) or not items:
            return
        cur = self.fsn_by_parent.get(parent, {})
        got = _names.assign(items, cur, self.plain_comp, self.fs_ci)
        new = {}
        for name, local in got.items():
            if local != self.plain_comp(name) and cur.get(name) != local:
                new[posixpath.join(parent, name)] = local
        if new:
            self.db.fsnames_put(new)
            for pth, local in new.items():
                self.fsn[pth] = local
                self.fsn_by_parent.setdefault(parent, {})[posixpath.basename(pth)] = local
            log.info("имена на устройстве: %d в %s различаются по регистру или недопустимы (получили суффикс)", len(new), parent)

    # ---------- привязки: облачная папка хранится не в зеркале, а в другой папке на устройстве ----------
    def _set_places(self, places):
        out = {}
        for k, v in (places or {}).items():
            k = "/" + "/".join(x for x in str(k).split("/") if x)
            if k != "/" and v:
                out[k] = os.path.abspath(str(v))
        self.places = out
        self._places_sorted = sorted(out.items(), key=lambda kv: -len(kv[0]))     # длинные пути вперёд

    def set_places(self, places):
        self._set_places(places)
        self.db.meta_set("places", json.dumps(self.places, ensure_ascii=False))

    def place_of(self, p):
        """(облачный путь привязки, папка на устройстве) для облачного пути p; без привязки ("/", зеркало)."""
        for k, v in self._places_sorted:
            if p == k or p.startswith(k + "/"):
                return k, v
        return "/", self.root

    def base_for(self, p):
        return self.place_of(p)[1]

    def note_offline(self, p):
        k, base = self.place_of(p)
        if time.time() - self._off_logged.get(k, 0) > 600:
            self._off_logged[k] = time.time()
            log.warning("папка привязки недоступна, пропускаю: %s (%s)", k, base)

    def offline(self, p):
        """Папка привязки недоступна (диск отключён, том не смонтирован): ничего в ней не создаём и не удаляем.
        Саму папку привязки программа не создаёт никогда, иначе при отсутствии тома файлы ушли бы на системный диск."""
        k, base = self.place_of(p)
        return k != "/" and not os.path.isdir(base)

    def tmp_for(self, p):
        """Папка временных файлов на том же томе, что и целевой файл (иначе переименование превращается в копирование)."""
        k, base = self.place_of(p)
        return self.tmpdir if k == "/" else os.path.join(base, ".ydsync-tmp")

    def cloud_of_local(self, lp):
        """Облачный путь по локальному (без учёта сокращённых имён): привязка или зеркало."""
        k, base = self.place_by_local(lp)
        rel = os.path.relpath(lp, base)
        if rel == ".":
            return k
        return (k if k != "/" else "") + "/" + rel.replace(os.sep, "/")

    def place_children(self, rp):
        """Облачные папки, которые лежат на устройстве вне каталога rp, но в облаке находятся прямо под ним
        (первая часть пути привязки ниже rp)."""
        out = set()
        pre = "/" if rp == "/" else rp + "/"
        for k in self.places:
            if k.startswith(pre):
                out.add(pre + k[len(pre):].split("/")[0])
        return sorted(out)

    def local_roots(self):
        return [self.root] + [v for _k, v in self._places_sorted]

    def place_by_local(self, lp):
        """Для локального пути: (облачный путь привязки, папка привязки) самой глубокой привязки, внутри которой он лежит."""
        best = ("/", self.root)
        for k, v in self.places.items():
            if (lp == v or lp.startswith(v + os.sep)) and (best[0] == "/" or len(v) > len(best[1])):
                best = (k, v)
        return best

    def local_path(self, p):
        names = [x for x in p.split("/") if x]
        if any(x in (".", "..") for x in names):
            raise ValueError("небезопасный путь: %r" % p)
        k, base = self.place_of(p)
        skip = len([x for x in k.split("/") if x])
        if self.fsn:
            parts, cur = [], ""
            for i, x in enumerate(names):
                cur += "/" + x
                if i >= skip:
                    parts.append(self.local_comp(cur))
        else:
            parts = [self.plain_comp(x) for x in names[skip:]]
        lp = os.path.join(base, *parts)
        if not lp.startswith(base + os.sep) and not (k != "/" and lp == base):
            raise ValueError("путь вне зеркала: %r" % p)
        return lp

    def prune(self, d):
        roots = self.local_roots()
        while any(d.startswith(r + os.sep) for r in roots):      # саму папку зеркала или привязки не убираем
            try:
                os.rmdir(d)
            except OSError:
                return
            d = os.path.dirname(d)

    def dispose_local(self, p, policy, reason):
        """Убрать локальную копию файла по политике delete / archive / keep."""
        if self.dry:
            log.info("[dry-run] %s: %s (%s)", policy, p, reason)
            return
        if self.halted or self.offline(p):
            return
        lp = self.local_path(p)
        if policy == "keep" and os.path.isfile(lp):
            st = os.stat(lp)                       # оставленный файл не должен вернуться в облако выгрузкой
            self.db.noup_put(p, st.st_size, st.st_mtime)
        if os.path.lexists(lp) and policy != "keep":
            if policy == "archive":
                day = datetime.date.today().isoformat()
                dest = os.path.join(self.archive_root, day, *[_names.sanitize_win(x) if self.fs_win else x
                                                              for x in p.split("/") if x])
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if os.path.lexists(dest):
                    dest += ".%d" % int(time.time())
                row = self.db.local_get(p)
                shutil.move(lp, dest)
                from . import archive as _ar
                _ar.mark_dirty(self, os.path.dirname(dest))
                try:                                    # запоминаем, чтобы восстановленный в облаке файл вернуть отсюда, а не качать
                    if row is not None and row["md5"] and os.path.isfile(dest):
                        self.db.arch_put(dest, p, row["md5"], row["size"], os.stat(dest).st_mtime)
                except Exception as e:
                    log.warning("архив: не записал сведения о %s: %s", dest, e)
            else:
                os.remove(lp)
            log.info("%s: %s (%s)", policy, p, reason)
            self.ev("убран с устройства (%s)" % policy, p, reason)
        self.db.local_del(p)
        self.prune(os.path.dirname(lp))

    # ---------- обход облака ----------
    def remote_removed(self, p):
        self.remote_removed_many([p])

    def remote_removed_many(self, paths):
        """Объекты удалены в облаке: убираем с устройства по политике on_remote_delete.
        При политике delete и числе файлов больше max_delete файлы остаются на устройстве до решения в веб-интерфейсе."""
        rows = []
        if paths:
            self.rules_dirty = True
        for p in paths:
            self.ev("удалён в облаке", p)
            rows += self.db.local_in_subtree(p)
            self.db.del_subtree(p)
            self.db.dlq_del_subtree(p)
            self.db.fail_del_subtree(p)
        self.drop_rules_now(paths)
        policy = self.cfg["on_remote_delete"]
        if policy == "delete" and len(rows) > self.cfg["max_delete"] and not self.dry:
            held = self.held_remote()
            for r in rows:
                self.dispose_local(r["path"], "keep", "удалено в облаке: жду подтверждения")
                held.add(r["path"])
            self.db.meta_set("held_remote", json.dumps(sorted(held), ensure_ascii=False))
            log.warning("в облаке удалено %d файлов (больше max_delete=%d): оставил на устройстве, жду решения в веб-интерфейсе",
                        len(rows), self.cfg["max_delete"])
            return
        for r in rows:
            self.dispose_local(r["path"], policy, "удалено в облаке")

    def held_remote(self):
        try:
            return set(json.loads(self.db.meta_get("held_remote", "[]")))
        except ValueError:
            return set()

    def apply_held_remote(self, delete):
        """Решение по файлам, удалённым в облаке и оставленным защитой: delete=True — удалить с устройства, False — оставить."""
        held = self.held_remote()
        n = 0
        if delete:
            for p in sorted(held):
                lp = self.local_path(p)
                if os.path.isfile(lp):
                    try:
                        os.remove(lp)
                        n += 1
                    except OSError as e:
                        log.warning("не удалил %s: %s", lp, e)
                self.db.noup_del(p)
                self.prune(os.path.dirname(lp))
                self.ev("удалён с устройства (подтверждено)", p, "удалено в облаке")
        self.db.meta_set("held_remote", "[]")
        log.info("удалено в облаке, решение: %s (%d файлов)", "удалить с устройства" if delete else "оставить", n if delete else len(held))
        return n if delete else len(held)

    def scan_dir(self, path, full, force=False):
        """Сверяет одну папку с базой. Возвращает подпапки, которые надо обойти дальше."""
        if not force and self.walk_done is not None and path in self.walk_done:
            # продолжение прерванного полного обхода: эту папку уже читали, берём подпапки из базы
            return [r["path"] for r in self.db.children(path)
                    if r["type"] == "dir" and (self.index_mode or self.descend(r["path"]))]
        items = self.api.list_dir(path)
        if items is None:
            if path != "/":
                self.remote_removed(path)
            return []
        if path in self.rule_paths:
            self.alive.add(path)
        if items and items[0].get("_self"):
            return self.scan_file(path, items[0])
        existing = {r["path"]: r for r in self.db.children(path)}
        seen = set()
        rows = []
        subs = []
        changed = False
        for it in items:
            name = it["name"]
            if "/" in name or name in (".", ".."):
                log.warning("пропущено странное имя в %s: %r", path, name)
                continue
            p = posixpath.join(path, name)
            seen.add(p)
            if p in self.rule_paths:
                self.alive.add(p)
            t = it["type"]
            old = existing.get(p)
            row = (p, path, t, it.get("md5"), it.get("size"), it.get("modified"))
            if old is not None and old["type"] != t:
                self.remote_removed(p)
                old = None
            if old is None or (t == "file" and
                               (old["md5"], old["size"], old["modified"]) != (row[3], row[4], row[5])):
                changed = True
            rows.append(row)
            if t == "dir" and (self.index_mode or self.descend(p)) and (full or old is None or p not in self.scanned):
                subs.append(p)
        gone = [p for p in existing if p not in seen]
        if len(gone) >= 20:
            # много «пропавших» разом: убеждаемся вторым чтением, что список не оказался усечённым или меняющимся
            again = self.api.list_dir(path)
            if again is None or {it["name"] for it in again} != {it["name"] for it in items}:
                raise ApiError("список папки %s изменился при чтении, проверю заново" % path)
        if gone:
            changed = True
            self.remote_removed_many(gone)
        self.assign_names(path, [(r[0].rsplit("/", 1)[-1], r[2]) for r in rows])
        self.db.put_nodes(rows)
        self.db.links_set(path, {posixpath.join(path, it["name"]): it["public_url"]
                                 for it in items if it.get("public_url") and "/" not in it["name"]})
        if self.dl_feed:
            need = [(r[0], r[3], r[4], r[5]) for r in rows
                    if r[2] == "file" and self.wanted(r[0]) and not self._cheap_synced(r)]
            if need:
                self.db.dlq_add(need)
        was_scanned = path in self.scanned
        hot = time.time() + self.cfg["hot_days"] * 86400 if (changed and was_scanned) else 0.0
        self.db.mark_scanned(path, hot)
        self.scanned.add(path)
        self.dirs_done += 1
        if self.dirs_done % 500 == 0:
            log.info("обход: прочитано папок %d", self.dirs_done)
        return subs

    def scan_file(self, p, it):
        """Выбран отдельный файл (а не папка): запоминаем его запись, родителя не обходим."""
        parent = posixpath.dirname(p) or "/"
        self.db.put_nodes([(p, parent, "file", it.get("md5"), it.get("size"), it.get("modified"))])
        if it.get("public_url"):
            self.db.link_set(p, parent, it["public_url"])
        else:
            self.db.link_del(p)
        self.db.mark_scanned(p, 0.0)
        self.scanned.add(p)
        return []

    def scan(self, targets):
        """targets: список (путь, full). Обход параллельный, скорость задаёт общий RateLimiter."""
        if not targets:
            return
        q = queue.Queue()
        for t in targets:
            q.put(t)

        def work():
            while True:
                t = q.get()
                if t is None:
                    q.task_done()
                    return
                try:
                    if not self.fatal and not self.interrupt.is_set():
                        self.scan_cur[threading.get_ident()] = t[0]
                        for sub in self.scan_dir(*t):
                            q.put((sub, True))
                except Exception as e:
                    self.errors += 1
                    log.error("обход %s: %s", t[0], e)
                    if isinstance(e, ApiError) and e.status in (401, 403):
                        self.fatal = str(e)
                finally:
                    self.scan_cur.pop(threading.get_ident(), None)
                    q.task_done()

        n = max(1, int(self.cfg["scan_workers"]))
        ths = [threading.Thread(target=work, daemon=True) for _ in range(n)]
        for th in ths:
            th.start()
        q.join()
        for _ in ths:
            q.put(None)
        for th in ths:
            th.join()
        self.db.flush()

    # ---------- скачивание параллельно с обходом ----------
    def _cheap_synced(self, row):
        """Быстрая проверка без хэширования: файл уже скачан и совпадает с записью облака."""
        p = row[0]
        try:
            st = os.stat(self.local_path(p))
        except OSError:
            return False
        if st.st_size != (row[4] or 0):
            return False
        loc = self.db.local_get(p)
        return loc is not None and loc["md5"] == row[3] and loc["size"] == row[4]

    def start_stream(self):
        """Очередь скачивания (таблица dlq): пополняется из индекса и при обходе, качается параллельно с обходом."""
        if self.dry:
            return
        self.dl_feed = True
        self._arch_idx = None
        self.dl_pos = 0
        self.dlq_lock = threading.Lock()
        self.dl_stop = threading.Event()
        self.dl_rep = threading.Event()
        threading.Thread(target=self._reporter, args=(self.dl_rep,), daemon=True).start()
        self.dl_seed = threading.Thread(target=self._seed_queue, daemon=True)
        self.dl_seed.start()
        n = max(1, int(self.cfg["download_workers"]))
        self.dl_threads = [threading.Thread(target=self._stream_worker, daemon=True) for _ in range(n)]
        for th in self.dl_threads:
            th.start()

    def _seed_queue(self):
        """Файлы, которые уже известны из индекса, но не скачаны: в очередь, не дожидаясь их папок в обходе."""
        batch = []
        try:
            for r in self.db.iter_files():
                if self.fatal or self.interrupt.is_set():
                    return
                row = (r["path"], None, None, r["md5"], r["size"], r["modified"])
                if self.wanted(r["path"]) and not self._cheap_synced(row):
                    batch.append((r["path"], r["md5"], r["size"], r["modified"]))
                    if len(batch) >= 500:
                        self.db.dlq_add(batch)
                        batch = []
            if batch:
                self.db.dlq_add(batch)
        except Exception as e:
            log.error("очередь скачивания: %s", e)

    def _dlq_pop(self):
        with self.dlq_lock:
            while True:
                rows = self.db.dlq_next(self.dl_pos, 20)
                if not rows:
                    return None
                for r in rows:
                    self.dl_pos = r["rid"]
                    with self.stat_lock:
                        if r["path"] in self.inflight:
                            continue
                        self.inflight.add(r["path"])
                    return r

    def _stream_worker(self):
        while True:
            if self.fatal or self.interrupt.is_set():
                return                                      # очередь в базе остаётся до следующего цикла
            it = self._dlq_pop()
            if it is None:
                if self.dl_stop.is_set():
                    return
                time.sleep(0.5)
                continue
            p = it["path"]
            try:
                r = {"path": p, "md5": it["md5"], "size": it["size"], "modified": it["modified"]}
                if not self.wanted(p) or self.up.skip_download(p) or self.is_synced(r):
                    self.db.dlq_del(p)
                elif self.fail_wait(p):
                    self.db.dlq_del(p)                  # отдыхает после неудач, вернётся по сроку
                else:
                    ok = self.download_one((p, it["md5"], it["size"], it["modified"]))
                    if ok or self.is_synced(r):
                        self.db.dlq_del(p)
                        self.db.fail_del(p)
            except DiskFull as e:
                self.fatal = str(e)
            except Exception as e:
                self._dl_error(p, e)
            finally:
                with self.stat_lock:
                    self.inflight.discard(p)

    def ensure_workers(self):
        """Поток скачивания уже закрывается (очередь опустела, один поток ещё качает большой файл),
        а в очередь добавили новые файлы: запускаем недостающие потоки, чтобы они не ждали."""
        if not getattr(self, "dl_feed", False) or self.fatal or self.interrupt.is_set() or not hasattr(self, "dlq_lock"):
            return 0
        with self.dlq_lock:
            alive = [t for t in self.dl_threads if t.is_alive()]
            n = max(1, int(self.cfg["download_workers"])) - len(alive)
            new = [threading.Thread(target=self._stream_worker, daemon=True) for _ in range(max(0, n))]
            for th in new:
                th.start()
            self.dl_threads.extend(new)
        return len(new)

    def stop_stream(self):
        """Ждёт, пока потоковая загрузка доберёт очередь (или прервётся)."""
        if not self.dl_feed:
            return
        self.dl_seed.join()
        self.dl_stop.set()
        for th in self.dl_threads:
            th.join()
        self.dl_feed = False
        self.dl_rep.set()

    # ---------- файлы, которые не скачиваются ----------
    def note_fail(self, p, err, gone=False):
        """Неудача скачивания: после fail_attempts попыток файл помечается ❌ и пробуется раз в fail_retry_hours.
        gone: файла в облаке нет (404), повторять сразу незачем, ❌ ставится с первой попытки."""
        old = self.db.fail_get(p)
        lim = int(self.cfg["fail_attempts"])
        n = (old["n"] if old else 0) + 1
        if gone:
            n = max(n, lim)
        now = time.time()
        nxt = now + (int(self.cfg["fail_retry_hours"]) * 3600 if n >= lim else 600)
        self.db.fail_put(p, n, now, nxt, str(err)[:300])
        self.db.dlq_del(p)
        if n == lim:
            log.warning("не скачивается (%d попыток), пометил ❌, следующая попытка через %d ч: %s: %s",
                        n, int(self.cfg["fail_retry_hours"]), p, err)
            self.ev("не скачивается", p, str(err)[:200])
        elif n > lim:
            log.warning("не скачан (повтор после ❌, всего попыток %d): %s: %s", n, p, err)
        else:
            log.warning("не скачан (%d из %d): %s: %s", n, lim, p, err)

    def _dl_error(self, p, e):
        """Ошибка скачивания одного файла: 401 (вход) и массовый 403 (нет прав) идут в ошибки цикла, остальное — ❌ по файлу."""
        st = getattr(e, "status", None)
        if st == 403:
            self.f403 += 1
        if st == 401 or (st == 403 and self.f403 >= 30):
            self.errors += 1
            log.error("%s", e)
            return
        self.note_fail(p, e, gone=(st == 404))

    def fail_wait(self, p):
        """True, если файл сейчас отдыхает после неудач (повтор ещё не подошёл)."""
        f = self.db.fail_get(p)
        return bool(f and f["nxt"] > time.time())

    def retry_failed(self, p):
        """Ручной повтор: снимаем пометки в поддереве p и возвращаем файлы в очередь."""
        paths = self.db.fail_paths(p)
        self.db.fail_del_subtree(p)
        add = []
        for q in paths:
            r = self.db.file_row(q)
            if r is not None and r["type"] == "file" and self.wanted(q):
                add.append((q, r["md5"], r["size"], r["modified"]))
        if add:
            self.db.dlq_add(add)
        self.request_cycle()
        return len(paths)

    # ---------- скачивание ----------
    def is_synced(self, r):
        p = r["path"]
        lp = self.local_path(p)
        try:
            st = os.stat(lp)
        except FileNotFoundError:
            return False
        if st.st_size != (r["size"] or 0):
            return False
        loc = self.db.local_get(p)
        if loc is not None:
            return loc["md5"] == r["md5"] and loc["size"] == r["size"]
        if self.cfg["adopt_existing"] and r["md5"] and not self.dry:
            if self.cfg.get("adopt_fast"):
                ct = parse_ts(r["modified"]) if r["modified"] else None
                if ct is not None and abs(st.st_mtime - ct) <= 2.0:
                    self.db.local_put(p, r["md5"], r["size"], st.st_mtime)
                    self._adopt_tick(0, True)
                    return True
            ok = md5_file(lp) == r["md5"]
            self._adopt_tick(r["size"] or 0, ok)
            if ok:
                self.db.local_put(p, r["md5"], r["size"], os.stat(lp).st_mtime)
                return True
        return False

    def _adopt_tick(self, nbytes, ok):
        """Прогресс принятия существующих файлов: строка в журнал не чаще раза в 30 с."""
        with self.stat_lock:
            a = self._adopt
            a[0] += 1
            a[1] += 1 if ok else 0
            a[2] += nbytes
            now = time.time()
            if now - a[3] < 30:
                return
            a[3] = now
            n, ok_n, b = a[0], a[1], a[2]
        log.info("принятие существующих файлов: проверено %d, принято %d, прочитано %.1f ГБ", n, ok_n, b / 1e9)

    def download_one(self, item):
        p, md5, size, modified = item
        if self.interrupt.is_set():     # пришёл сигнал (смена выбора): очередь пакета не качаем
            return False
        size = size or 0
        if self.offline(p):                                  # диск привязки отключён: не создаём папок на другом томе
            self.note_offline(p)
            return False
        base = self.base_for(p)
        if base == self.root:
            os.makedirs(self.root, exist_ok=True)
        if shutil.disk_usage(base).free - size < self.cfg["min_free_gb"] * GIB:
            raise DiskFull("мало места: останавливаюсь")
        lp = self.local_path(p)
        if self.local_changed(p, lp):                        # до регистрации в active, чтобы не мешать выгрузке
            self.ev("не скачан: изменён на устройстве", p, "решит выгрузка")
            return False
        if self.up.running and not os.path.lexists(lp) and self.db.local_get(p) is not None:
            return False        # пока идёт обход для выгрузки, удалённое на устройстве не воскрешаем: решит выгрузка
        if not os.path.lexists(lp) and md5 and self.restore_from_archive(p, md5, size, modified, lp):
            return True
        tmpd = self.tmp_for(p)
        os.makedirs(tmpd, exist_ok=True)
        tmp = os.path.join(tmpd, hashlib.sha1(p.encode()).hexdigest() + ".part")
        with self.stat_lock:
            self.active[p] = {"size": size, "done": 0, "t": time.time()}
        try:
            return self._download_one(p, md5, size, modified, lp, tmp)
        finally:
            with self.stat_lock:
                self.active.pop(p, None)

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

    def prune_archive(self, d):
        while d.startswith(self.archive_root + os.sep):
            try:
                os.rmdir(d)
            except OSError:
                return
            from . import archive as _ar
            _ar.mark_dirty(self, os.path.dirname(d))
            d = os.path.dirname(d)

    def local_changed(self, p, lp):
        """Файл на устройстве правили после последней синхронизации: качать поверх нельзя (решит выгрузка)."""
        try:
            st = os.stat(lp)
        except OSError:
            return False
        row = self.db.local_get(p)
        if row is None:
            return False
        if st.st_size != row["size"]:
            return True
        return row["mtime"] is not None and abs(st.st_mtime - row["mtime"]) >= 2

    def _download_one(self, p, md5, size, modified, lp, tmp):
        for attempt in range(4):
            t0 = time.monotonic()
            href = self.api.download_href(p)
            if href is None:
                raise RuntimeError("файл не найден в облаке (404)")
            t1 = time.monotonic()
            try:
                st = self.active.get(p)

                def prog(n, st=st):
                    if st is not None:
                        st["done"] = n
                got = self.api.fetch(href, tmp, size, progress=prog)
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                log.warning("загрузка %s: %s (попытка %d)", p, e, attempt + 1)
                time.sleep(2 ** attempt)
                continue
            if os.path.getsize(tmp) != size or (md5 and got != md5):
                os.remove(tmp)
                m = self.api.meta(p)
                if m is None or m.get("type") != "file":
                    raise RuntimeError("файл исчез из облака")
                if (m.get("md5"), m.get("size") or 0) != (md5, size):
                    # индекс устарел: файл успели изменить в облаке (например, открытый .pst) — берём свежие данные
                    md5, size, modified = m.get("md5"), m.get("size") or 0, m.get("modified")
                    self.db.put_nodes([(p, posixpath.dirname(p) or "/", "file", md5, size, modified)])
                    log.info("индекс устарел, файл изменён в облаке: %s", p)
                else:
                    log.warning("не сошлась проверка %s, качаю заново", p)
                continue
            os.makedirs(os.path.dirname(lp), exist_ok=True)
            ts = parse_ts(modified)
            if ts:
                os.utime(tmp, (ts, ts))
            if self.local_changed(p, lp):                    # правка появилась, пока качали
                os.remove(tmp)
                self.ev("не скачан: изменён на устройстве", p, "решит выгрузка")
                return False
            os.replace(tmp, lp)
            self.db.local_put(p, md5, size, os.stat(lp).st_mtime)
            self.ev("скачан", p, "%d байт" % size)
            self.db.fail_del(p)
            self.f403 = 0
            with self.stat_lock:
                self.files_done += 1
                self.bytes_done += size
                self.t_href += t1 - t0
                self.t_fetch += time.monotonic() - t1
            return True
        raise RuntimeError("не удалось скачать: " + p)

    def download_batch(self, batch):
        if self.dry:
            self.pending_files += len(batch)
            self.pending_bytes += sum((b[2] or 0) for b in batch)
            return
        with cf.ThreadPoolExecutor(max_workers=max(1, int(self.cfg["download_workers"]))) as ex:
            futs = {ex.submit(self.download_one, b): b for b in batch}
            for f in cf.as_completed(futs):
                try:
                    f.result()
                except DiskFull as e:
                    self.fatal = str(e)
                except Exception as e:
                    self._dl_error(futs[f][0], e)

    def _reporter(self, stop):
        """Раз в 30 с пишет в лог скорость загрузки и состояние лимитера (диагностика)."""
        lb, lf, lt = self.bytes_done, self.files_done, time.monotonic()
        last_err = dict(self.api.byerr)
        while not stop.wait(30):
            now = time.monotonic()
            with self.stat_lock:
                b, f, th, tf = self.bytes_done, self.files_done, self.t_href, self.t_fetch
                b += sum(a.get("done", 0) for a in self.active.values())     # и недокачанные файлы
            dt = max(now - lt, 1e-6)
            st = self.api.stats
            log.info("загрузка: %.1f МБ/с, %.1f файлов/с, всего %d файлов (%.2f ГБ); в среднем на файл: "
                     "ссылка %.2f с, передача %.2f с; лимит %.1f запр/с; 429=%d 5xx=%d сеть=%d",
                     (b - lb) / dt / 1e6, (f - lf) / dt, f, b / 1e9,
                     th / max(f, 1), tf / max(f, 1), self.api.limiter.rate,
                     st["429"], st["5xx"], st["net"])
            if st["429"]:
                log.info("429 по методам: %s", ", ".join("%s=%d" % kv for kv in sorted(
                    self.api.by429.items(), key=lambda kv: -kv[1])[:5]))
            cur = dict(self.api.byerr)
            d = {k: v - last_err.get(k, 0) for k, v in cur.items() if v - last_err.get(k, 0) > 0}
            last_err = cur
            if d:
                log.warning("ошибки Яндекса за 30 с: %s", ", ".join("%s=%d" % kv for kv in sorted(
                    d.items(), key=lambda kv: -kv[1])[:6]))
            lb, lf, lt = b, f, now

    def reconcile(self):
        batch = []
        done = 0
        stop = threading.Event()
        if not self.dry:
            threading.Thread(target=self._reporter, args=(stop,), daemon=True).start()
        try:
            for r in self.db.iter_files():
                if self.fatal or self.interrupt.is_set():
                    break
                p = r["path"]
                if not self.wanted(p) or self.up.skip_download(p) or self.is_synced(r) or self.fail_wait(p):
                    continue                        # ❌-файл ждёт своего срока повтора, а не пробуется при каждом проходе
                batch.append((p, r["md5"], r["size"], r["modified"]))
                if len(batch) >= 500:
                    self.download_batch(batch)
                    done += len(batch)
                    log.info("обработано файлов к загрузке: %d", done)
                    batch = []
            if batch and not self.fatal and not self.interrupt.is_set():
                self.download_batch(batch)
        finally:
            stop.set()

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
        if len(victims) > self.cfg["max_delete"] and not force:
            log.error("к удалению %d файлов, это больше max_delete=%d; подтверди в веб-интерфейсе "
                      "или запусти sync --force", len(victims), self.cfg["max_delete"])
            self.blocked_delete = len(victims)
            self.errors += 1
            return 0
        self.force_once = False
        for p in victims:
            if self.halted:
                break
            self.dispose_local(p, self.cfg["on_unselect"], "снят выбор")
        return len(victims)

    # ---------- циклы ----------
    def cycle(self, full=False, force=False):
        self.errors = 0
        self.fatal = None
        self.pending_files = self.pending_bytes = 0
        self.dirs_done = 0
        self.reload_pins()
        self.rule_paths = {rp for rp, inc in self.sel.rules} | set(self.pins)
        self.alive = set()
        if self.prio and not self.dry:
            self.run_priority()
        self.phase = "обход облака"
        roots = self.group_file_roots(self.roots())
        targets = {}
        self.walk_done = None
        if full:
            self.walk_begin()
            for p in roots:
                targets[p] = True
        else:
            rd = self.recent_dirs()
            for p in rd:
                targets.setdefault(p, False)
            if not rd and self.cfg.get("fast_recent", True) and not self.dry:
                # Яндекс может обновить список last-uploaded с задержкой после смены revision:
                # через 45 с и ещё раз через 45 с спросим повторно, не дожидаясь полного обхода
                self.recheck_at = time.time() + 45
                self.recheck_left = 2
            for p in self.candidates():
                if p not in self.scanned:
                    targets[p] = True
            for p in roots:
                targets.setdefault(p, False)
            for p in self.db.hot_dirs(time.time()):
                if self.descend(p):
                    targets.setdefault(p, False)
        # скачивание идёт сразу, параллельно с локальным обходом для выгрузки (канал позволяет оба направления);
        # изменённые на устройстве файлы скачивание не трогает (local_changed), их решает выгрузка.
        # Пока ни один полный обход облака не завершён, индекс неполный: файлы, которых в нём ещё нет,
        # выглядели бы «новыми на устройстве», поэтому выгрузку откладываем.
        first_walk_done = bool(float(self.db.meta_get("last_full", 0) or 0))
        adopt_only = bool(self.cfg.get("adopt_local") and not self.cfg.get("upload_enabled"))
        will_up = bool((self.cfg.get("upload_enabled") or adopt_only) and not self.dry and not self.fatal
                       and not self.interrupt.is_set() and first_walk_done
                       and (self.up.should_run() if self.cfg.get("upload_enabled") else self.up.adopt_due()))
        if will_up:
            self.up.running = True      # до старта очереди: удалённое на устройстве скачивание не воскресит
        self.start_stream()
        try:
            if will_up:
                self.phase = "поиск изменений на устройстве"
                try:
                    self.up.run()
                except ApiError as e:
                    self.errors += 1
                    log.error("выгрузка: %s", e)
                finally:
                    self.up.running = False
            elif (self.cfg.get("upload_enabled") and not first_walk_done and not self.dry and not self.fatal
                  and not self.interrupt.is_set() and (self.up.unindexed_due() or self.up.ok_big_upload)):
                # индекс облака ещё неполный, обычная выгрузка ждёт; новые папки, которых в облаке заведомо нет, идут сразу
                self.phase = "выгрузка новых папок"
                self.up.running = True
                try:
                    self.up.run_unindexed()
                except ApiError as e:
                    self.errors += 1
                    log.error("выгрузка новых папок: %s", e)
                finally:
                    self.up.running = False
            self.phase = "обход облака"
            self.scan(list(targets.items()))
        finally:
            self.stop_stream()
        if full and not self.errors and not self.interrupt.is_set() and not self.fatal:
            self.db.meta_set("last_full", time.time())
            self.db.meta_set("walk_start", 0)               # проход завершён целиком
            try:
                self.compact_selection()
            except Exception:
                log.exception("сворачивание выбора")
        self.walk_done = None
        if (not self.dry and not self.fatal and not self.errors and not self.interrupt.is_set()
                and (full or (self.rules_dirty and time.time() - self.rules_checked >= 600)
                     or time.time() - self.rules_checked >= 6 * 3600)):
            try:
                self.prune_dead_rules()
            except Exception:
                log.exception("проверка правил выбора")
        self.phase = "загрузка"
        self.reconcile()
        if self.index_state in ("pending", "running") and not self.interrupt.is_set() and not self.fatal:
            self.run_index_all()
        self.phase = "очистка"
        self.cleanup(force)
        self.phase = "ожидание"
        return not self.errors and not self.interrupt.is_set()

    def walk_begin(self):
        """Полный обход можно прервать и продолжить: папки, прочитанные после walk_start, повторно не читаются."""
        now = time.time()
        start = float(self.db.meta_get("walk_start", 0) or 0)
        ttl = max(2 * self.cfg["full_scan_hours"], 48) * 3600
        if not start or now - start > ttl:
            start = now
            self.db.meta_set("walk_start", start)
            self.walk_done = set()
            return
        self.walk_done = {r["path"] for r in self.db.q("SELECT path FROM dirs WHERE scanned>=?", (start,))}
        log.info("полный обход: продолжаю, уже прочитано папок: %d", len(self.walk_done))

    def recent_dirs(self):
        """Быстрый путь: по списку последних загрузок находим папки с новыми файлами (без полного обхода)."""
        if self.dry or not self.cfg.get("fast_recent", True):
            return []
        if time.time() < self.lu_off_until:
            return []
        t0 = time.time()
        try:
            items = self.api.last_uploaded(20)
            self.lu_fail = 0
            log.info("last-uploaded ответил за %.1f с, записей: %d", time.time() - t0, len(items))
            if len(items) >= 20 and all((it.get("path"), it.get("modified") or it.get("created")) not in self.lu_seen
                                        for it in items):
                # все 20 записей новые: загрузили больше, чем влезло в окно. Один раз просим окно пошире
                try:
                    items = self.api.last_uploaded(100)
                    log.info("last-uploaded: окно расширено до 100, записей: %d", len(items))
                except ApiError as e2:
                    log.warning("last-uploaded с окном 100 не ответил (%s), остаюсь с первыми 20", e2)
        except ApiError as e:
            el = time.time() - t0
            # для сравнения: обычный лёгкий запрос сразу после неудачи (отвечает ли сам API)
            t1 = time.time()
            try:
                self.api.revision()
                probe = "GET /v1/disk ответил за %.1f с" % (time.time() - t1)
            except Exception as e2:
                probe = "GET /v1/disk тоже не ответил за %.1f с (%s)" % (time.time() - t1, e2)
            log.warning("last-uploaded: ошибка через %.1f с; для сравнения: %s", el, probe)
            # на огромном Диске метод может не отвечать: одна попытка, дальше пауза всё длиннее (до суток)
            if "429" in str(e):
                pause = 120                    # лимит запросов, а не поломка метода: короткая пауза без нарастания
            else:
                self.lu_fail += 1
                pause = min(900 * 2 ** (self.lu_fail - 1), 86400)
            self.lu_off_until = time.time() + pause
            log.warning("last-uploaded не отвечает (%s), быстрый путь отключён на %s", e,
                        "%d мин" % (pause // 60))
            return []
        out = set()
        for it in items:
            key = (it.get("path"), it.get("modified") or it.get("created"))
            if key in self.lu_seen or not key[0] or not key[0].startswith("disk:"):
                continue
            self.lu_seen.add(key)
            c = posixpath.dirname("/" + "/".join(x for x in key[0][5:].split("/") if x)) or "/"
            if not (self.index_mode or self.descend(c)):
                continue
            while c != "/" and c not in self.scanned:
                c = posixpath.dirname(c) or "/"
            out.add(c)
        if len(self.lu_seen) > 5000:
            self.lu_seen = {(it.get("path"), it.get("modified") or it.get("created")) for it in items}
        out |= self.lu_carry
        self.lu_carry = set()
        if out:
            log.info("быстрый путь: новых файлов в папках: %d", len(out))
        return sorted(out)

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

    def restart_watch(self):
        """Привязки изменились: слежение нужно перестроить (новые папки на другом томе)."""
        if self.watcher is not None:
            self.watcher.stop()
            self.watcher = None
        self._watch_failed = False
        self.maybe_watch()

    def maybe_watch(self):
        """Включает/выключает inotify-наблюдателя по настройкам (меняются на лету)."""
        want = bool(self.cfg.get("upload_enabled") and self.cfg.get("upload_instant")) and not self.dry
        if want and self.watcher is None and not self._watch_failed:
            w = Watcher(self)
            if w.start():
                self.watcher = w
            else:
                self._watch_failed = True
        elif not want and self.watcher is not None:
            self.watcher.stop()
            self.watcher = None

    def instant_pass(self):
        """Точечная выгрузка по событиям inotify и по истёкшей выдержке удалений."""
        if (self.watcher is None and not self.up.gone_first) or self.paused or self.fatal or not self.cfg.get("upload_enabled"):
            return
        dirs = set()
        if self.watcher is not None:
            for ld in self.watcher.take_ready():
                if os.path.isdir(ld):
                    dirs.add(self.up.remote_of(ld))
        dirs |= set(self.up.grace_dirs())
        if not dirs:
            return
        self.in_cycle = True
        self.phase = "выгрузка"
        try:
            self.up.run(sorted(dirs))
        except ApiError as e:
            self.errors += 1
            log.error("выгрузка: %s", e)
        except Exception:
            log.exception("точечная выгрузка")
        finally:
            self.in_cycle = False
            self.phase = "ожидание"

    def check_same_mount(self):
        """Архив и зеркало в разных точках монтирования (в Docker — два отдельных -v): rename между ними даёт EXDEV,
        и перенос в архив превращается в копирование с удалением. Проверяем пробным переименованием и предупреждаем."""
        import errno
        a = os.path.join(self.archive_root, ".ydsync-mnt-test")
        b = os.path.join(self.tmpdir, ".ydsync-mnt-test")
        try:
            os.makedirs(self.archive_root, exist_ok=True)
            os.makedirs(self.tmpdir, exist_ok=True)
            open(a, "w").close()
            try:
                os.rename(a, b)
                os.remove(b)
                return True
            except OSError as e:
                if e.errno == errno.EXDEV:
                    log.warning("архив (%s) и зеркало (%s) лежат в разных точках монтирования: перенос в архив и "
                                "возврат из него будут копировать данные, а не переименовывать. В Docker смонтируй "
                                "общую родительскую папку одним -v (например, -v /volume2/YDsync:/data)",
                                self.archive_root, self.root)
                    return False
                raise
            finally:
                for x in (a, b):
                    try:
                        os.remove(x)
                    except OSError:
                        pass
        except OSError as e:
            log.debug("проверка точек монтирования: %s", e)
            return None

    def daemon(self):
        poll = self.cfg["poll_seconds"]
        self.db.start_background()
        from . import archive as _ar
        threading.Thread(target=_ar.worker, args=(self,), daemon=True, name="aidx").start()
        try:
            self.check_same_mount()
        except Exception:
            log.exception("проверка точек монтирования")
        try:
            self.clean_open_cache()
        except Exception:
            log.exception("очистка кэша открытых файлов")
        retry = True
        while True:
            self.wake.clear()
            self.interrupt.clear()
            while self.paused or self.halted:   # перенос папки зеркала или аварийная остановка
                self.phase = "ОСТАНОВЛЕН пользователем" if self.halted else "перенос папки"
                self.wake.wait(1)
                self.wake.clear()
            self.phase = "проверка"
            try:
                if not self.api.store.token():
                    # токена нет (первый запуск): не долбим API, ждём входа через веб-интерфейс
                    if not self.need_login:
                        log.info("нужен вход в Яндекс: открой веб-интерфейс и нажми «Войти»")
                    self.need_login = True
                    self.phase = "нужен вход в Яндекс"
                    self.wake.wait(5)
                    self.wake.clear()
                    continue
                self.need_login = False
                self.api.store.maybe_refresh()
                self.sel.reload_if_changed()
                sig = self.signature()
                last_full = float(self.db.meta_get("last_full", 0))
                rev = str(self.api.revision())
                full_due = (time.time() - last_full > self.cfg["full_scan_hours"] * 3600
                            or self.full_requested)
                self.full_requested = False
                recheck = False
                if self.recheck_at and time.time() >= self.recheck_at:
                    self.recheck_left -= 1
                    self.recheck_at = time.time() + 45 if self.recheck_left > 0 else 0.0
                    try:
                        found = self.recent_dirs()
                    except Exception:
                        found = []
                    if found:
                        self.lu_carry |= set(found)
                        self.recheck_at, recheck = 0.0, True
                changed = (recheck or rev != self.db.meta_get("revision") or sig != self.db.meta_get("sig")
                           or self.index_state == "pending"
                           or any(t["state"] != "готово" for t in self.prio)
                           or (self.cfg.get("upload_enabled") and self.up.should_run()))
                if full_due or changed or retry:
                    log.info("цикл: %s", "полный" if full_due else "быстрый")
                    self.in_cycle = True
                    try:
                        ok = self.cycle(full=full_due)
                    finally:
                        self.in_cycle = False
                    retry = not ok
                    if ok:
                        self.db.meta_set("revision", rev)
                        self.db.meta_set("sig", sig)
            except ApiError as e:
                log.error("%s", e)
                retry = True
            except Exception:
                log.exception("ошибка цикла")
                retry = True
            self.phase = "ожидание"
            try:
                self.maybe_watch()
            except Exception:
                log.exception("inotify")
            self.maybe_trash()
            try:
                self.clean_archive()
            except Exception:
                log.exception("очистка архива")
            if time.time() - self._ev_pruned > 86400:
                self._ev_pruned = time.time()
                try:
                    self.db.events_prune()
                except Exception:
                    log.exception("очистка журнала событий")
            deadline = time.time() + poll
            while not self.wake.is_set() and time.time() < deadline:
                self.wake.wait(min(1.0, max(0.05, deadline - time.time())))
                if not self.wake.is_set():
                    self.instant_pass()

    # ---------- отчёт ----------
    def status(self):
        sel_n = sel_b = ok_n = ok_b = 0
        for r in self.db.iter_files_local():
            if not self.wanted(r["path"]):
                continue
            sel_n += 1
            sel_b += r["size"] or 0
            if r["lm"] is not None and r["lm"] == r["md5"] and r["ls"] == r["size"]:
                ok_n += 1
                ok_b += r["size"] or 0
        total = self.db.qr("SELECT COUNT(*) c FROM nodes WHERE type='file'")[0]["c"]
        lf = self.db.meta_get("last_full")
        try:
            lf = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(lf)))
        except (TypeError, ValueError):
            lf = "ещё не было"
        return {"в индексе файлов": total, "выбрано файлов": sel_n, "выбрано байт": sel_b,
                "скачано файлов": ok_n, "скачано байт": ok_b,
                "последний полный обход": lf}
