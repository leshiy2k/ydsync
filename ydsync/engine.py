import collections
from typing import Any, Optional
import json
import os
import posixpath
import threading
import time

from . import names as _names
from .enghelp import GIB, DiskFull, fs_name, log, md5_file, parse_ts  # noqa: F401 (реэкспорт)
from .engine_rules import RulesMixin
from .engine_prio import PriorityMixin
from .engine_places import PlacesMixin
from .engine_archive import ArchiveMixin
from .engine_open import OpenMixin
from .engine_trash import TrashMixin
from .engine_scan import ScanMixin
from .engine_dl import DownloadMixin
from .engine_run import RunMixin
from .uploader import Uploader


# временные файлы других клиентов, которые остаются в облаке при оборванной закачке (родной клиент пишет `имя.filepart`):
# Яндекс считает их готовыми файлами, но содержимое неполное, поэтому не скачиваем (бывают десятки гигабайт)
REMOTE_TEMP = (".filepart",)

class Engine(RulesMixin, PriorityMixin, PlacesMixin, ArchiveMixin, OpenMixin, TrashMixin, ScanMixin, DownloadMixin, RunMixin):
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
        try:
            self.migrate_colon_names()
        except Exception:
            log.exception("перенос имён с двоеточием")
        self.scanned = db.scanned_set()
        self.walk_done = None
        self.rule_paths = set()         # пути из правил и закреплений текущего цикла
        self.alive = set()              # из них те, что в этом цикле нашлись в облаке (повторный запрос не нужен)
        self.rules_dirty = True         # в облаке что-то пропало: пора проверить правила выбора и закрепления
        self.rules_checked = 0.0
        self._compact_at = 0.0
        self._recheck: Optional[collections.deque] = None   # папки, ждущие перепроверки после долгого обхода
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
        self.scan_files = 0            # отдельных выбранных файлов прочитано за этот обход (папки считает dirs_done)
        self.scan_q: Optional[Any] = None             # очередь текущего обхода: по её длине видно, сколько ещё осталось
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
        self.adopt_fast_miss = 0                            # сколько раз показали в журнале, почему быстрая сверка не сработала
        self.blocked_paths: list = []                       # файлы, снятые с выбора, удаление которых ждёт решения человека
        self.blocked_hold: set = set()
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
        self.cycle_active = False          # идёт cycle() в потоке демона: в это время точечную выгрузку ведёт вспомогательный поток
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
        self.index_cancel = threading.Event()      # «Остановить» чтение всего диска: обход выходит, не трогая остальную работу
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
        return (self.sel.selected(p) or self.pinned(p)) and not p.lower().endswith(REMOTE_TEMP)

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
        by_parent: dict = {}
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

    def migrate_colon_names(self):
        """Один раз: в Windows двоеточие в имени теперь заменяется на «-» (раньше на «_»). Файлы и папки, которые уже лежат
        на диске под старым именем, закрепляются в таблице имён как есть, чтобы не стать «чужими» (скачивание заново под
        новым именем и выгрузка старого в облако). Новые имена получают «-». Если зеркала нет (диск не подключён),
        перенос откладывается до следующего запуска."""
        if not self.fs_win or self.db.meta_get("colon_names") == "1":
            return
        if not os.path.isdir(self.root):
            return
        pref = set()
        for r in self.db.q("SELECT path FROM nodes WHERE instr(path, ':')>0", fresh=False):
            acc = ""
            for c in r["path"].split("/")[1:]:
                acc += "/" + c
                if ":" in c:
                    pref.add(acc)
        new = {}
        for pth in sorted(pref, key=lambda x: (x.count("/"), x)):
            if pth in self.fsn:
                continue
            ldir, acc = self.root, ""
            for c in posixpath.dirname(pth).split("/")[1:]:
                acc += "/" + c
                ldir = os.path.join(ldir, self.local_comp(acc))
            old = _names.sanitize_win(fs_name(posixpath.basename(pth)), colon="_")
            if old != self.plain_comp(posixpath.basename(pth)) and os.path.lexists(os.path.join(ldir, old)):
                new[pth] = old
                self.fsn[pth] = old                 # дальше идём по закреплённому имени: вложенное лежит внутри него
        if new:
            self.db.fsnames_put(new)
            for pth, local in new.items():
                self.fsn_by_parent.setdefault(posixpath.dirname(pth) or "/", {})[posixpath.basename(pth)] = local
            log.info("имена с двоеточием: %d уже лежат на диске с «_», оставлены как есть (новые получают «-»)", len(new))
        self.db.meta_set("colon_names", "1")

    def local_comp(self, cloud_path):
        """Последний компонент облачного пути на устройстве (с учётом таблицы коллизий регистра)."""
        return self.fsn.get(cloud_path) or self.plain_comp(posixpath.basename(cloud_path))

    def rev_key(self, local_name):
        """Ключ сравнения имён на устройстве (без учёта регистра, если файловая система его не различает)."""
        return _names.fold(local_name) if self.fs_ci else local_name

    def twin_survivor(self, p, removing=()):
        """Файл p удаляется в облаке. Если рядом в облаке остаётся файл, у которого то же имя на устройстве (две записи,
        различающиеся только регистром, с одним содержимым делят файл на диске), возвращает его облачный путь, иначе None."""
        if not (self.fs_ci or self.fs_win):
            return None
        lp = self.local_path(p)
        par = posixpath.dirname(p) or "/"
        for n in self.db.children(par, fresh=True):
            q = n["path"]
            if q == p or q in removing or n["type"] != "file":
                continue
            if self.local_path(q) == lp:
                return q
        return None

    def adopt_twin_name(self, t):
        """Файл на диске делился с удалённой записью облака. Оставшейся записи t возвращаем её собственное имя
        (A.JPG вместо a.jpg): закрепление снимается, файл переименовывается."""
        old = self.local_path(t)
        par = posixpath.dirname(t) or "/"
        self.db.fsnames_del(t)
        self.fsn.pop(t, None)
        self.fsn_by_parent.get(par, {}).pop(posixpath.basename(t), None)
        new = self.local_path(t)
        if new == old or not os.path.lexists(old):
            return
        try:
            if os.path.lexists(new) and not os.path.samefile(old, new):
                return                                          # по новому имени уже лежит другой файл: не трогаем
            os.rename(old, new)
            log.info("имя на устройстве приведено к облачному: %s -> %s", os.path.basename(old), os.path.basename(new))
        except OSError as e:
            log.warning("не переименовал %s в %s: %s", old, new, e)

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


