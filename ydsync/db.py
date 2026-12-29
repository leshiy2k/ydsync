from __future__ import annotations

import contextlib
import logging
import os
import re
import sqlite3
import threading
import time
from typing import Any, Optional

log = logging.getLogger("ydsync.db")

# Три файла базы. Основное соединение открывает облачный индекс (main), остальные подключаются через ATTACH
# под именами st и ev: неполные имена таблиц в запросах находятся сами, поэтому SQL остаётся прежним.
SCHEMA_CLOUD = """
CREATE TABLE IF NOT EXISTS nodes(
  path TEXT PRIMARY KEY, parent TEXT, type TEXT, md5 TEXT, size INTEGER, modified TEXT);
CREATE INDEX IF NOT EXISTS nodes_parent ON nodes(parent);
CREATE INDEX IF NOT EXISTS nodes_dirs ON nodes(path) WHERE type='dir';
-- Частичный индекс для суточной очистки копий «облако до замены»: без него LIKE '% …' читает всю таблицу (на 376 тыс. файлов ~11 с под блокировкой базы).
-- Условие должно совпадать с запросом в engine_archive.clean_conflict_copies дословно.
CREATE INDEX IF NOT EXISTS nodes_copies ON nodes(path) WHERE type='file' AND path LIKE '% (облако до замены %';
CREATE TABLE IF NOT EXISTS dirs(
  path TEXT PRIMARY KEY, scanned REAL DEFAULT 0, hot_until REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS links(path TEXT PRIMARY KEY, parent TEXT, url TEXT);
CREATE INDEX IF NOT EXISTS links_parent ON links(parent);
CREATE TABLE IF NOT EXISTS aidx(path TEXT PRIMARY KEY, parent TEXT, type TEXT, size INTEGER, mtime REAL);
CREATE INDEX IF NOT EXISTS aidx_parent ON aidx(parent);
CREATE TABLE IF NOT EXISTS aidx_dirs(path TEXT PRIMARY KEY, t REAL);
"""
SCHEMA_STATE = """
CREATE TABLE IF NOT EXISTS st.local(
  path TEXT PRIMARY KEY, md5 TEXT, size INTEGER, synced_at REAL, mtime REAL);
CREATE TABLE IF NOT EXISTS st.noup(path TEXT PRIMARY KEY, size INTEGER, mtime REAL);
CREATE TABLE IF NOT EXISTS st.upq(path TEXT PRIMARY KEY, t REAL);
CREATE TABLE IF NOT EXISTS st.namecol(path TEXT PRIMARY KEY, cpath TEXT, md5 TEXT, size INTEGER, mtime REAL);
CREATE TABLE IF NOT EXISTS st.pins(path TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS st.meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS st.fsnames(path TEXT PRIMARY KEY, name TEXT);
CREATE TABLE IF NOT EXISTS st.dlq(path TEXT PRIMARY KEY, md5 TEXT, size INTEGER, modified TEXT);
CREATE TABLE IF NOT EXISTS st.fails(path TEXT PRIMARY KEY, n INTEGER, last REAL, nxt REAL, err TEXT);
CREATE TABLE IF NOT EXISTS st.arch(apath TEXT PRIMARY KEY, path TEXT, md5 TEXT, size INTEGER, mtime REAL, t REAL);
CREATE INDEX IF NOT EXISTS st.arch_md5 ON arch(md5, size);
"""
SCHEMA_EVENTS = """
CREATE TABLE IF NOT EXISTS ev.events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, kind TEXT, path TEXT, info TEXT);
CREATE INDEX IF NOT EXISTS ev.events_path ON events(path);
CREATE INDEX IF NOT EXISTS ev.events_kind_ts ON events(kind,ts);
"""
STATE_TABLES = ("local", "noup", "upq", "namecol", "pins", "meta", "fsnames", "dlq", "fails", "arch")
EVENTS_TABLES = ("events",)
CLOUD_TABLES = ("nodes", "dirs", "links", "aidx", "aidx_dirs")

NODE_UPSERT = """INSERT INTO nodes(path,parent,type,md5,size,modified,lname) VALUES(?,?,?,?,?,?,?)
                 ON CONFLICT(path) DO UPDATE SET parent=excluded.parent, type=excluded.type,
                 md5=excluded.md5, size=excluded.size, modified=excluded.modified, lname=excluded.lname"""


def lname(path: str):
    """Имя элемента в нижнем регистре (для поиска подстроки без учёта регистра, в том числе кириллицы)."""
    return path.rsplit("/", 1)[-1].lower()
DIR_UPSERT = """INSERT INTO dirs(path,scanned,hot_until) VALUES(?,?,?)
                ON CONFLICT(path) DO UPDATE SET scanned=excluded.scanned,
                hot_until=MAX(dirs.hot_until, excluded.hot_until)"""


def sub_range(p: str):
    """Все потомки p лежат в диапазоне [p/, p0), потому что '0' идёт сразу после '/'."""
    return p.rstrip("/") + "/", p.rstrip("/") + "0"


_CLOUD_RE = re.compile(r"\b(nodes|dirs|links|aidx|aidx_dirs)\b")
_EV_RE = re.compile(r"\bevents\b")
_ST_RE = re.compile(r"\b(%s)\b" % "|".join(STATE_TABLES))


class _Store:
    """Одно соединение со своей блокировкой: запросы к разным файлам базы не ждут друг друга."""
    __slots__ = ("name", "c", "lock", "cur")

    def __init__(self, name: str, c):
        self.name = name
        self.c = c
        self.lock = threading.RLock()
        self.cur: Optional[tuple] = None                 # (поток, запрос, время): кто сейчас держит блокировку


def route(sql: str) -> str:
    """Какое соединение выполняет запрос: облачное видит все три файла (запросы с соединениями таблиц разных
    файлов идут через него), запросы только к состоянию или только к журналу не занимают облачную блокировку."""
    if _CLOUD_RE.search(sql):
        return "cloud"
    if _EV_RE.search(sql):
        return "ev"
    if _ST_RE.search(sql):
        return "st"
    return "cloud"


class DB:
    """Запись метаданных обхода идёт пачками: put_nodes/mark_scanned копят строки в памяти,
    flush() записывает всё одной транзакцией. Сброс происходит по размеру буфера, по времени
    и автоматически перед любым чтением, которому нужны свежие данные.

    Потоки и блокировки (инварианты):
    - Соединение SQLite одно (check_same_thread=False), все обращения к нему идут под `self.lock` (RLock) через `_op`;
      вне методов класса к `self.c` никто не обращается.
    - Буферы `_nodes` и `_dirs` меняются и сбрасываются только под тем же замком, поэтому flush() атомарен:
      при ошибке записи строки возвращаются в буфер, а транзакция откатывается.
    - Чтение, которому нужны свежие данные, само вызывает flush() (fresh=True). Чтение с fresh=False допустимо только
      там, где устаревший буфер безвреден (например, обход читает детей папки до записи собственных строк).
    - Запись узлов и папок идёт через UPSERT по PRIMARY KEY, поэтому повтор той же пачки безопасен.
    - Долгое ожидание замка (больше 3 с) и медленные запросы (больше 5 с) пишутся в журнал вместе с держателем.
    """

    BATCH_NODES = 5000
    BATCH_DIRS = 1000
    MAX_AGE = 15.0

    def __init__(self, path: str, cache_mb: int = 64, state_path: Optional[str] = None,
                 events_path: Optional[str] = None, legacy: Optional[str] = None):
        base = path[:-3] if path.endswith(".db") else path
        self.path = path
        self.state_path = state_path or base + ".state.db"
        self.events_path = events_path or base + ".events.db"
        self.cache_mb = cache_mb
        if legacy and os.path.exists(legacy) and not os.path.exists(path):
            self._migrate_legacy(legacy)
        self.c = self._open(False)
        self._cloud = _Store("cloud", self.c)
        self.lock = self._cloud.lock                     # общая блокировка облачного индекса (и всего, что идёт через него)
        self._stores = {"cloud": self._cloud,
                        "st": _Store("st", self._open(False)),
                        "ev": _Store("ev", self._open(False, cache_mb=16))}
        self._tl = threading.local()
        self._nodes: list = []
        self._dirs: list = []
        self._last_flush = time.monotonic()
        with self.lock:
            self.c.execute("PRAGMA journal_mode=WAL")
            self.c.execute("PRAGMA st.journal_mode=WAL")
            self.c.execute("PRAGMA ev.journal_mode=WAL")
            for st in self._stores.values():
                for sch in ("main", "st", "ev"):
                    st.c.execute("PRAGMA %s.synchronous=NORMAL" % sch)
                    st.c.execute("PRAGMA %s.journal_size_limit=268435456" % sch)   # после сброса журнал усекается до 256 МБ
                st.c.execute("PRAGMA wal_autocheckpoint=20000")   # ~80 МБ журнала между сбросами в файл
            self.c.executescript(SCHEMA_CLOUD)
            self.c.executescript(SCHEMA_STATE)
            self.c.executescript(SCHEMA_EVENTS)
            cols = [r[1] for r in self.c.execute("PRAGMA st.table_info(local)")]
            if "mtime" not in cols:                      # миграция: mtime локального файла на момент синхронизации
                self.c.execute("ALTER TABLE st.local ADD COLUMN mtime REAL")
            ncols = [r[1] for r in self.c.execute("PRAGMA table_info(nodes)")]
            if "lname" not in ncols:                     # миграция: имя в нижнем регистре для быстрого поиска
                self.c.execute("ALTER TABLE nodes ADD COLUMN lname TEXT")

    def _open(self, readonly: bool, timeout: float = 30.0, cache_mb: Optional[int] = None):
        """Соединение с тремя файлами: облачный индекс как main, состояние (st) и журнал (ev) через ATTACH."""
        c = sqlite3.connect(self.path, timeout=timeout, check_same_thread=False, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("ATTACH DATABASE ? AS st", (self.state_path,))
        c.execute("ATTACH DATABASE ? AS ev", (self.events_path,))
        c.execute("PRAGMA cache_size=-%d" % (max(16, int(cache_mb or self.cache_mb)) * 1024))   # кэш страниц (db_cache_mb)
        if readonly:
            c.execute("PRAGMA query_only=1")
        return c

    def _migrate_legacy(self, legacy: str) -> None:
        """Однократный переход со старого единого ydsync.db: облачные таблицы остаются копией файла,
        состояние и журнал переносятся в свои файлы. Старый файл не меняется и не удаляется.
        Всё готовится во временных файлах .part и переименовывается в конце, прерванный переход повторяется."""
        import shutil
        t0 = time.time()
        log.info("база: переход на раздельные файлы из %s (облако, состояние, журнал)", legacy)
        parts = [self.path + ".part", self.state_path + ".part", self.events_path + ".part"]
        for f in parts:
            for suf in ("", "-wal", "-shm"):
                with contextlib.suppress(OSError):
                    os.remove(f + suf)
        src = sqlite3.connect(legacy, timeout=60)
        snap = sqlite3.connect(parts[0])
        try:
            src.backup(snap)                  # согласованный снимок вместе с хвостом из -wal (копия файла его терять могла бы)
        finally:
            snap.close()
            src.close()
        c = sqlite3.connect(parts[0], isolation_level=None)
        try:
            c.execute("ATTACH DATABASE ? AS st", (parts[1],))
            c.execute("ATTACH DATABASE ? AS ev", (parts[2],))
            c.executescript(SCHEMA_STATE)
            c.executescript(SCHEMA_EVENTS)
            for name, dst in [(t, "st") for t in STATE_TABLES] + [(t, "ev") for t in EVENTS_TABLES]:
                if not c.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name=?", (name,)).fetchone():
                    continue
                have = {r[1] for r in c.execute("PRAGMA main.table_info(%s)" % name)}
                cols = [r[1] for r in c.execute("PRAGMA %s.table_info(%s)" % (dst, name)) if r[1] in have]
                cl = ",".join(cols)
                c.execute("BEGIN")
                c.execute("INSERT INTO %s.%s(%s) SELECT %s FROM main.%s" % (dst, name, cl, cl, name))
                c.execute("COMMIT")
                c.execute("DROP TABLE main.%s" % name)
            for t, n in (("st", "local"), ("ev", "events")):
                log.info("база: перенесено %s: %d строк", n, c.execute("SELECT COUNT(*) FROM %s.%s" % (t, n)).fetchone()[0])
            for sch in ("main", "st", "ev"):
                c.execute("PRAGMA %s.wal_checkpoint(TRUNCATE)" % sch)
        except Exception:
            c.close()
            for f in parts:
                for suf in ("", "-wal", "-shm"):
                    with contextlib.suppress(OSError):
                        os.remove(f + suf)
            raise
        c.close()
        os.replace(parts[1], self.state_path)
        os.replace(parts[2], self.events_path)
        os.replace(parts[0], self.path)               # облако переименовываем последним: по нему видно, что переход закончен
        log.info("база: переход закончен за %.0f с; старый файл %s оставлен как был", time.time() - t0, legacy)

    # ---------- буфер ----------
    def flush(self) -> None:
        with self._op("flush"):
            if not self._nodes and not self._dirs:
                self._last_flush = time.monotonic()
                return
            nodes, self._nodes = self._nodes, []
            dirs, self._dirs = self._dirs, []
            self.c.execute("BEGIN")
            try:
                if nodes:
                    self.c.executemany(NODE_UPSERT, [tuple(r[:6]) + (lname(r[0]),) for r in nodes])
                if dirs:
                    self.c.executemany(DIR_UPSERT, dirs)
                self.c.execute("COMMIT")
            except Exception:
                self.c.execute("ROLLBACK")
                self._nodes = nodes + self._nodes
                self._dirs = dirs + self._dirs
                raise
            self._last_flush = time.monotonic()

    def _maybe_flush(self):
        if (len(self._nodes) >= self.BATCH_NODES or len(self._dirs) >= self.BATCH_DIRS
                or time.monotonic() - self._last_flush > self.MAX_AGE):
            self.flush()

    # ---------- общие операции ----------
    @contextlib.contextmanager
    def _op(self, what: str, store: str = "cloud"):
        """Блокировка соединения с диагностикой: долгое ожидание (>3 с) или долгий запрос (>5 с) пишутся в журнал
        вместе с тем, кто держал блокировку."""
        st = self._stores[store] if hasattr(self, "_stores") else self._cloud
        t0 = time.monotonic()
        holder = st.cur
        with st.lock:
            t1 = time.monotonic()
            prev = st.cur
            st.cur = (threading.current_thread().name, what[:90], t1)
            try:
                yield st
            finally:
                st.cur = prev
                t2 = time.monotonic()
                if t1 - t0 > 3:
                    h = ("держал: поток %s, запрос %r, уже %.1f с" % (holder[0], holder[1], t1 - holder[2])) if holder else "держатель уже вышел"
                    log.warning("база: ожидание блокировки %.1f с для %r (%s)", t1 - t0, what[:90], h)
                if t2 - t1 > 5:
                    log.warning("база: медленный запрос %.1f с: %r (поток %s)", t2 - t1, what[:90], threading.current_thread())

    def q(self, sql: str, args: Any = (), fresh: bool = True) -> list[sqlite3.Row]:
        with self._op(sql, route(sql)) as st:
            if fresh and st is self._cloud:              # буфер хранит только узлы и папки облака
                self.flush()
            return st.c.execute(sql, args).fetchall()

    def x(self, sql: str, args: Any = ()) -> None:
        with self._op(sql, route(sql)) as st:
            st.c.execute(sql, args)

    def many(self, sql: str, rows: list) -> None:
        if not rows:
            return
        with self._op(sql, route(sql)) as st:
            st.c.execute("BEGIN")
            try:
                st.c.executemany(sql, rows)
                st.c.execute("COMMIT")
            except Exception:
                st.c.execute("ROLLBACK")
                raise

    def _iter(self, sql: str, args: Any = ()):
        """Ленивый обход большой таблицы отдельным соединением (WAL позволяет читать параллельно)."""
        self.flush()
        conn = self._open(True)
        try:
            cur = conn.execute(sql, args)
            for row in cur:
                yield row
        finally:
            conn.close()

    def qr(self, sql: str, args: Any = (), fresh: bool = True) -> list[sqlite3.Row]:
        """Чтение на отдельном соединении потока, без общей блокировки. Запросы, возвращающие много строк, при
        занятых Python-потоках медленны (на каждой строке уступается и заново берётся GIL), поэтому им не
        место под блокировкой, которую ждут все остальные."""
        if fresh:
            self.flush()
        c = getattr(self._tl, "c", None)
        if c is None:
            c = self._open(True)
            self._tl.c = c
        return c.execute(sql, args).fetchall()

    def rows_in(self, table: str, cols: str, key: str, keys: list, chunk: int = 400):
        """Строки таблицы по списку ключей пачками IN (...): {ключ: строка}. Заменяет тысячи одиночных запросов."""
        out = {}
        keys = list(keys)
        for i in range(0, len(keys), chunk):
            part = keys[i:i + chunk]
            sql = "SELECT %s FROM %s WHERE %s IN (%s)" % (cols, table, key, ",".join("?" * len(part)))
            for r in self.qr(sql, part, fresh=False):
                out[r[key]] = r
        return out

    def _paged(self, cols: str, rest: str, key: Optional[str] = None, args: tuple = (), page: int = 5000):
        """Обход большой выборки страницами по ключу (первая колонка cols): между страницами никакая
        транзакция чтения не висит (WAL сбрасывается), а база не блокируется на время чтения страницы."""
        last = None
        while True:
            if last is None:
                rows = self.qr("SELECT %s FROM %s ORDER BY %s LIMIT %d" % (cols, rest, key, page), args)
            else:
                rows = self.qr("SELECT %s FROM %s AND %s>? ORDER BY %s LIMIT %d" % (cols, rest, key, key, page),
                               tuple(args) + (last,), fresh=False)
            yield from rows
            if len(rows) < page:
                return
            last = rows[-1][0]

    def checkpoint(self, truncate_over: int = 256 << 20) -> Optional[tuple]:
        """Сбрасывает журнал WAL каждого из трёх файлов на отдельном соединении (запросы интерфейса не ждут).
        PASSIVE никого не блокирует; усечение файла (TRUNCATE) пробуем, только если журнал разросся.
        Возвращает результат для облачного индекса."""
        res = None
        for i, f in enumerate((self.path, self.state_path, self.events_path)):
            try:
                conn = sqlite3.connect(f, timeout=0)
                try:
                    r = tuple(conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone())
                    try:
                        big = os.path.getsize(f + "-wal") > truncate_over
                    except OSError:
                        big = False
                    if big:
                        r = tuple(conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
                finally:
                    conn.close()
                if i == 0:
                    res = r
            except Exception:
                pass
        return res

    def start_background(self) -> None:
        """Фоновые службы базы: периодический сброс WAL и разовое заполнение имён для поиска."""
        if getattr(self, "_bg", False):
            return
        self._bg = True

        def ckpt():
            time.sleep(60)
            while True:
                self.checkpoint()
                time.sleep(600)
        threading.Thread(target=ckpt, daemon=True, name="wal-checkpoint").start()
        threading.Thread(target=self._backup_loop, daemon=True, name="state-backup").start()
        if not self.meta_get("lname_ready"):
            threading.Thread(target=self.build_lname, daemon=True, name="lname-build").start()

    def backup_state(self, keep: int = 7) -> Optional[str]:
        """Копия файла состояния (то, что нельзя восстановить обходом облака) в подпапку backup рядом с базой.
        Облачный индекс не копируем: он пересоздаётся обходом."""
        import datetime
        d = os.path.join(os.path.dirname(self.state_path), "backup")
        try:
            os.makedirs(d, exist_ok=True)
            dst = os.path.join(d, "state-%s.db" % datetime.date.today().strftime("%Y%m%d"))
            if os.path.exists(dst):
                return dst
            tmp = dst + ".part"
            with contextlib.suppress(OSError):
                os.remove(tmp)
            conn = sqlite3.connect(self.state_path, timeout=60)
            try:
                conn.execute("VACUUM INTO ?", (tmp,))
            finally:
                conn.close()
            os.replace(tmp, dst)
            old = sorted(f for f in os.listdir(d) if f.startswith("state-") and f.endswith(".db"))
            for f in old[:-keep]:
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(d, f))
            return dst
        except Exception:
            log.exception("копия файла состояния не создана")
            return None

    def check_state(self) -> bool:
        """Быстрая проверка целостности файла состояния (его нельзя восстановить обходом облака): результат в лог."""
        try:
            conn = sqlite3.connect("file:%s?mode=ro" % self.state_path, uri=True, timeout=60)
            try:
                res = [r[0] for r in conn.execute("PRAGMA quick_check")]
            finally:
                conn.close()
        except sqlite3.Error as e:
            res = [str(e)]
        if res == ["ok"]:
            return True
        log.error("файл состояния %s повреждён (%s). Копии лежат в %s", self.state_path, "; ".join(res[:3]),
                  os.path.join(os.path.dirname(self.state_path), "backup"))
        return False

    def _backup_loop(self):
        time.sleep(300)
        self.check_state()
        while True:
            self.backup_state()
            time.sleep(6 * 3600)

    def build_lname(self, batch: int = 3000, pause: float = 0.2) -> None:
        """Разово заполняет nodes.lname у старых строк. Идём по rowid (каждая строка читается один раз),
        блокировку базы держим только на одну небольшую пачку, между пачками отдаём её запросам интерфейса."""
        last = -1
        while True:
            with self.lock:
                rows = self.c.execute("SELECT rowid, path FROM nodes WHERE rowid>? AND lname IS NULL "
                                      "ORDER BY rowid LIMIT ?", (last, batch)).fetchall()
                if not rows:
                    self.c.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('lname_ready','1')")
                    return
                self.c.execute("BEGIN")
                self.c.executemany("UPDATE nodes SET lname=? WHERE rowid=?", [(lname(r[1]), r[0]) for r in rows])
                self.c.execute("COMMIT")
                last = rows[-1][0]
            time.sleep(pause)

    # ---------- узлы удалённого дерева ----------
    def children(self, parent: str, fresh: bool = False) -> list[sqlite3.Row]:
        # По умолчанию без сброса буфера: во время обхода папка читается раньше, чем пишутся её дети.
        # Всем остальным (веб-список, выгрузчик) нужен fresh=True: иначе только что обойдённая папка, уже попавшая
        # в scanned, но ещё не записанная из буфера, выглядит пустой.
        # На своём соединении потока, без общей блокировки: у большой папки запрос идёт секунды и не должен держать остальных
        return self.qr("SELECT path,type,md5,size,modified FROM nodes WHERE parent=?", (parent,), fresh=fresh)

    def put_nodes(self, rows: list) -> None:
        if not rows:
            return
        with self.lock:
            self._nodes.extend(rows)
            self._maybe_flush()

    def del_subtree(self, p: str) -> None:
        lo, hi = sub_range(p)
        with self.lock:
            self.flush()
            self.c.execute("BEGIN")
            self.c.execute("DELETE FROM nodes WHERE path=? OR (path>=? AND path<?)", (p, lo, hi))
            self.c.execute("DELETE FROM dirs WHERE path=? OR (path>=? AND path<?)", (p, lo, hi))
            self.c.execute("DELETE FROM links WHERE path=? OR (path>=? AND path<?)", (p, lo, hi))
            self.c.execute("DELETE FROM fsnames WHERE path=? OR (path>=? AND path<?)", (p, lo, hi))
            self.c.execute("COMMIT")

    # ---------- имена на устройстве, отличающиеся от облачных (регистр, запрещённые символы Windows) ----------
    def fsnames_all(self) -> dict:
        return {r["path"]: r["name"] for r in self.q("SELECT path,name FROM fsnames", fresh=False)}

    def fsnames_del(self, path: str) -> None:
        with self._op("fsnames_del", "st") as st:
            st.c.execute("BEGIN")
            st.c.execute("DELETE FROM fsnames WHERE path=?", (path,))
            st.c.execute("COMMIT")

    def fsnames_put(self, rows: dict) -> None:
        if rows:
            self.many("INSERT OR REPLACE INTO fsnames(path,name) VALUES(?,?)", list(rows.items()))

    # ---------- журнал изменений ----------
    def event_add(self, kind: str, path: str, info: str = "") -> None:
        self.x("INSERT INTO events(ts,kind,path,info) VALUES(?,?,?,?)", (time.time(), kind, path, info))

    def events_count(self, kind: str, since: float):
        r = self.qr("SELECT COUNT(*) c FROM events WHERE kind=? AND ts>?", (kind, since), fresh=False)
        return r[0]["c"] if r else 0

    def events_for(self, p: str, limit: int = 300):
        lo, hi = sub_range(p) if p != "/" else ("/", "0")
        if p == "/":
            return self.q("SELECT ts,kind,path,info FROM events ORDER BY id DESC LIMIT ?", (limit,), fresh=False)
        return self.q("SELECT ts,kind,path,info FROM events WHERE path=? OR (path>=? AND path<?) "
                      "ORDER BY id DESC LIMIT ?", (p, lo, hi, limit), fresh=False)

    def events_prune(self, keep: int = 200000) -> None:
        self.x("DELETE FROM events WHERE id <= (SELECT COALESCE(MAX(id),0) FROM events) - ?", (keep,))

    # ---------- поиск по индексу ----------
    def search(self, text: str, limit: int = 1000):
        """Поиск по имени (без учёта регистра, в том числе кириллицы) среди известных облачных узлов."""
        t = text.lower()
        out: list = []
        truncated = False
        if self.meta_get("lname_ready"):
            rows = self.qr("SELECT path,type,md5,size,modified FROM nodes WHERE instr(lname,?)>0 LIMIT ?",
                           (t, limit + 1))
            return [dict(r) for r in rows[:limit]], len(rows) > limit
        for r in self._paged("path,type,md5,size,modified", "nodes WHERE 1=1", "path"):
            name = r["path"].rsplit("/", 1)[-1]
            if t in name.lower():
                if len(out) >= limit:
                    truncated = True
                    break
                out.append(dict(r))
        return out, truncated

    def unscanned_dirs(self):
        return [r["path"] for r in self.qr(
            "SELECT n.path FROM nodes n LEFT JOIN dirs d ON d.path=n.path "
            "WHERE n.type='dir' AND COALESCE(d.scanned,0)=0")]

    def unscanned_count(self) -> int:
        return self.qr("SELECT COUNT(*) c FROM nodes n LEFT JOIN dirs d ON d.path=n.path "
                       "WHERE n.type='dir' AND COALESCE(d.scanned,0)=0")[0]["c"]

    def has_unscanned(self) -> bool:
        return bool(self.qr("SELECT 1 FROM nodes n LEFT JOIN dirs d ON d.path=n.path "
                            "WHERE n.type='dir' AND COALESCE(d.scanned,0)=0 LIMIT 1"))

    def files_in_subtree(self, p: str):
        lo, hi = sub_range(p)
        return self.q("SELECT path,md5,size,modified FROM nodes WHERE type='file' AND (path=? OR (path>=? AND path<?))",
                      (p, lo, hi), fresh=False)

    def file_row(self, p: str):
        r = self.q("SELECT path,type,md5,size,modified FROM nodes WHERE path=?", (p,), fresh=False)
        return r[0] if r else None

    def iter_files_local(self):
        """Файлы индекса вместе с локальной записью одним запросом (для итогов в шапке)."""
        return self._paged("n.path, n.md5, n.size, l.md5 lm, l.size ls",
                           "nodes n LEFT JOIN local l ON l.path=n.path WHERE n.type='file'", "n.path")

    def iter_files(self):
        return self._paged("path,md5,size,modified", "nodes WHERE type='file'", "path")

    # ---------- публичные ссылки ----------
    def links_set(self, parent: str, found: dict) -> None:
        """found: {путь: ссылка} для детей папки parent; пишем только если что-то изменилось."""
        have = {r["path"]: r["url"] for r in self.q("SELECT path,url FROM links WHERE parent=?", (parent,), fresh=False)}
        if have == found:
            return
        with self.lock:
            self.c.execute("BEGIN")
            self.c.execute("DELETE FROM links WHERE parent=?", (parent,))
            self.c.executemany("INSERT OR REPLACE INTO links(path,parent,url) VALUES(?,?,?)",
                               [(p, parent, u) for p, u in found.items()])
            self.c.execute("COMMIT")

    def link_set(self, p: str, parent: str, url: str) -> None:
        self.x("INSERT OR REPLACE INTO links(path,parent,url) VALUES(?,?,?)", (p, parent, url))

    def link_get(self, p: str):
        r = self.q("SELECT url FROM links WHERE path=?", (p,), fresh=False)
        return r[0]["url"] if r else None

    def link_del(self, p: str) -> None:
        self.x("DELETE FROM links WHERE path=?", (p,))

    # ---------- очередь скачивания ----------
    def dlq_add(self, rows: list) -> None:
        self.many("INSERT OR REPLACE INTO dlq(path,md5,size,modified) VALUES(?,?,?,?)", rows)

    def dlq_has(self, p: str) -> bool:
        return bool(self.q("SELECT 1 FROM dlq WHERE path=? LIMIT 1", (p,), fresh=False))

    def dlq_next(self, pos: int, n: int):
        # отдельное соединение потока, без общей блокировки: каждый поток-скачиватель дёргает это постоянно, а при загруженном
        # обходе (GIL) даже 20 строк под общей блокировкой растягивались до 4 с и держали остальных
        return self.qr("SELECT rowid rid,path,md5,size,modified FROM dlq WHERE rowid>? ORDER BY rowid LIMIT ?",
                       (pos, n), fresh=False)

    def dlq_del(self, p: str) -> None:
        self.x("DELETE FROM dlq WHERE path=?", (p,))

    def dlq_del_subtree(self, p: str) -> None:
        lo, hi = sub_range(p)
        self.x("DELETE FROM dlq WHERE path=? OR (path>=? AND path<?)", (p, lo, hi))

    def dlq_front(self, paths) -> int:
        """Ставит указанные файлы очереди в её начало (в заданном порядке). Возвращает наименьший новый rowid (0, если нечего)."""
        low = int(self.qr("SELECT COALESCE(MIN(rowid),1) m FROM dlq", fresh=False)[0]["m"])
        rows = [p for p in paths if self.dlq_has(p)]
        if not rows:
            return 0
        start = min(low, 1) - len(rows)
        self.many("UPDATE dlq SET rowid=? WHERE path=?", [(start + i, p) for i, p in enumerate(rows)])
        return start

    def dlq_list(self, limit: int = 3000):
        """Очередь скачивания по порядку, с данными о неудачных попытках (если были)."""
        return self.q("SELECT d.path path, d.size size, d.modified modified, f.n n, f.nxt nxt, f.err err FROM dlq d "
                      "LEFT JOIN fails f ON f.path=d.path ORDER BY d.rowid LIMIT ?", (limit,), fresh=False)

    def dlq_stats(self):
        r = self.qr("SELECT COUNT(*) c, COALESCE(SUM(size),0) s FROM dlq", fresh=False)[0]
        return r["c"], r["s"]

    # ---------- файлы, которые не скачиваются ----------
    def fail_get(self, p: str):
        r = self.q("SELECT path,n,last,nxt,err FROM fails WHERE path=?", (p,), fresh=False)
        return r[0] if r else None

    def fail_put(self, p: str, n: int, last: float, nxt: float, err: str) -> None:
        self.x("INSERT OR REPLACE INTO fails(path,n,last,nxt,err) VALUES(?,?,?,?,?)", (p, n, last, nxt, err))

    def fail_del(self, p: str) -> None:
        self.x("DELETE FROM fails WHERE path=?", (p,))

    def fail_del_subtree(self, p: str) -> None:
        lo, hi = sub_range(p)
        self.x("DELETE FROM fails WHERE path=? OR (path>=? AND path<?)", (p, lo, hi))

    def fail_count(self, p: str, limit: int):
        """Файлов с исчерпанными попытками в поддереве p."""
        lo, hi = sub_range(p)
        return self.qr("SELECT COUNT(*) c FROM fails WHERE n>=? AND (path=? OR (path>=? AND path<?))",
                       (limit, p, lo, hi), fresh=False)[0]["c"]

    def fail_paths(self, p: str):
        lo, hi = sub_range(p)
        return [r["path"] for r in self.q("SELECT path FROM fails WHERE path=? OR (path>=? AND path<?)",
                                          (p, lo, hi), fresh=False)]

    # ---------- локальные копии ----------
    def local_get(self, p: str):
        r = self.q("SELECT path,md5,size,mtime FROM local WHERE path=?", (p,), fresh=False)
        return r[0] if r else None

    def local_put(self, p: str, md5: str, size: Optional[int], mtime: Optional[float] = None) -> None:
        self.x("INSERT OR REPLACE INTO local(path,md5,size,synced_at,mtime) VALUES(?,?,?,?,?)",
               (p, md5, size, time.time(), mtime))

    def local_set_mtime(self, p: str, mtime: Optional[float]) -> None:
        self.x("UPDATE local SET mtime=? WHERE path=?", (mtime, p))

    def noup_put(self, p: str, size: Optional[int], mtime: Optional[float]) -> None:
        self.x("INSERT OR REPLACE INTO noup(path,size,mtime) VALUES(?,?,?)", (p, size, mtime))

    def noup_all(self):
        return {r["path"]: (r["size"], r["mtime"]) for r in self.q("SELECT path,size,mtime FROM noup", fresh=False)}

    def noup_count(self) -> int:
        r = self.q("SELECT COUNT(*) AS n FROM noup", fresh=False)
        return int(r[0]["n"]) if r else 0

    def noup_list(self, limit: int):
        return self.q("SELECT path,size,mtime FROM noup ORDER BY path LIMIT ?", (limit,), fresh=False)

    def noup_del(self, p: str) -> None:
        self.x("DELETE FROM noup WHERE path=?", (p,))

    # ---- файлы, которые человек разрешил выгрузить (сверх лимита max_upload); стираются по мере выгрузки ----
    def upq_add(self, paths) -> None:
        now = time.time()
        self.many("INSERT OR IGNORE INTO upq(path,t) VALUES(?,?)", [(p, now) for p in paths])

    def upq_set(self) -> set:
        return {r["path"] for r in self.qr("SELECT path FROM upq", fresh=True)}

    def upq_count(self) -> int:
        r = self.q("SELECT COUNT(*) AS n FROM upq", fresh=False)
        return int(r[0]["n"]) if r else 0

    def upq_del(self, paths) -> None:
        self.many("DELETE FROM upq WHERE path=?", [(p,) for p in paths])

    def upq_keep_only(self, keep: set) -> int:
        """Убирает из очереди всё, чего больше нет среди файлов к выгрузке (выгружено, удалено, принято в облако)."""
        gone = [p for p in self.upq_set() if p not in keep]
        if gone:
            self.upq_del(gone)
        return len(gone)

    # ---- «одинаковые файлы с разными именами»: файл на устройстве, которого нет в облаке под этим именем, но в той же облачной
    # папке есть файл с тем же размером и md5. cpath пустой: проверяли, совпадения нет (md5 запомнен, второй раз файл не читаем) ----
    def namecol_put(self, p: str, cpath: str, md5: str, size: Optional[int], mtime: Optional[float]) -> None:
        self.x("INSERT OR REPLACE INTO namecol(path,cpath,md5,size,mtime) VALUES(?,?,?,?,?)", (p, cpath, md5, size, mtime))

    def namecol_get(self, p: str):
        rows = self.q("SELECT path,cpath,md5,size,mtime FROM namecol WHERE path=?", (p,), fresh=False)
        return rows[0] if rows else None

    def namecol_del(self, p: str) -> None:
        self.x("DELETE FROM namecol WHERE path=?", (p,))

    def namecol_list(self, limit: int = 20000):
        return self.q("SELECT path,cpath,md5,size,mtime FROM namecol WHERE cpath!='' ORDER BY path LIMIT ?", (limit,), fresh=False)

    def namecol_count(self) -> int:
        r = self.q("SELECT COUNT(*) AS n FROM namecol WHERE cpath!=''", fresh=False)
        return int(r[0]["n"]) if r else 0

    def node_put_now(self, row: tuple) -> None:
        self.put_nodes([row])
        self.flush()

    def arch_put(self, apath: str, path: str, md5: str, size: Optional[int], mtime: Optional[float]) -> None:
        self.x("INSERT OR REPLACE INTO arch(apath,path,md5,size,mtime,t) VALUES(?,?,?,?,?,?)",
               (apath, path, md5, size, mtime, time.time()))

    def arch_find(self, md5: str, size: Optional[int]):
        """Архивные копии с таким md5 и размером, новые первыми."""
        return self.q("SELECT apath,path,md5,size,mtime FROM arch WHERE md5=? AND size=? ORDER BY t DESC",
                      (md5, size), fresh=False)

    def arch_all(self):
        return {r["apath"]: (r["size"], r["mtime"] or 0) for r in self.qr("SELECT apath,size,mtime FROM arch", fresh=False)}

    def arch_get(self, apath: str):
        rows = self.q("SELECT path FROM arch WHERE apath=?", (apath,), fresh=False)
        return rows[0]["path"] if rows else None

    def arch_under(self, apath: str):
        """Облачный путь любой записи архива внутри папки apath или None."""
        lo, hi = sub_range(apath)
        rows = self.q("SELECT path FROM arch WHERE apath>=? AND apath<? LIMIT 1", (lo, hi), fresh=False)
        return rows[0]["path"] if rows else None

    def arch_del_prefix(self, prefix: str):
        lo, hi = sub_range(prefix)
        self.x("DELETE FROM arch WHERE apath>=? AND apath<?", (lo, hi))

    # ---- индекс содержимого архива (путь относительно archive_root; "" - корень) ----
    def aidx_scanned(self, rel: str):
        return bool(self.qr("SELECT 1 FROM aidx_dirs WHERE path=?", (rel,), fresh=False))

    def aidx_children(self, rel: str):
        return self.qr("SELECT path,type,size,mtime FROM aidx WHERE parent=?", (rel,), fresh=False)

    def aidx_scanned_dirs(self):
        return [r["path"] for r in self.qr("SELECT path FROM aidx_dirs ORDER BY path", fresh=False)]

    def aidx_set_dir(self, rel: str, entries: list) -> None:
        """Полное содержимое папки rel (entries: (path,type,size,mtime)); исчезнувшее удаляется вместе с поддеревом."""
        names = {e[0] for e in entries}
        with self._op("aidx_set_dir"):
            self.c.execute("BEGIN")
            try:
                for (p, t) in self.c.execute("SELECT path,type FROM aidx WHERE parent=?", (rel,)).fetchall():
                    if p not in names:
                        self._aidx_drop(p)
                self.c.executemany("INSERT OR REPLACE INTO aidx(path,parent,type,size,mtime) VALUES(?,?,?,?,?)",
                                   [(e[0], rel, e[1], e[2], e[3]) for e in entries])
                self.c.execute("INSERT OR REPLACE INTO aidx_dirs(path,t) VALUES(?,?)", (rel, time.time()))
                self.c.execute("COMMIT")
            except Exception:
                self.c.execute("ROLLBACK")
                raise

    def _aidx_drop(self, p: str):
        lo, hi = p + "/", p + "0"                      # "0" идёт сразу после "/"
        self.c.execute("DELETE FROM aidx WHERE path=? OR (path>=? AND path<?)", (p, lo, hi))
        self.c.execute("DELETE FROM aidx_dirs WHERE path=? OR (path>=? AND path<?)", (p, lo, hi))

    def aidx_forget(self, rel: str) -> None:
        with self._op("aidx_forget"):
            self.c.execute("BEGIN")
            try:
                self._aidx_drop(rel)
                self.c.execute("COMMIT")
            except Exception:
                self.c.execute("ROLLBACK")
                raise

    def arch_del(self, apath: str) -> None:
        self.x("DELETE FROM arch WHERE apath=?", (apath,))

    def local_del(self, p: str) -> None:
        self.x("DELETE FROM local WHERE path=?", (p,))

    def local_in_subtree(self, p: str):
        lo, hi = sub_range(p)
        return self.q("SELECT path,md5,size,mtime FROM local WHERE path=? OR (path>=? AND path<?)",
                      (p, lo, hi), fresh=False)

    def _local_level(self, p: str):
        """Один уровень под p: (файлы прямо в p, подпапки первого уровня). Идёт перескоками по индексу пути:
        каждая подпапка пропускается целиком одним запросом. Раньше перебиралась вся ветка таблицы local
        (для корня миллионы строк): запрос держал базу по 3-4 с и мешал остальным потокам."""
        lo, hi = sub_range(p)
        n = len(lo)
        files: list = []
        dirs: list = []
        cur = lo
        while True:
            r = self.q("SELECT path,md5,size,mtime FROM local WHERE path>=? AND path<? ORDER BY path LIMIT 1",
                       (cur, hi), fresh=False)
            if not r:
                return files, dirs
            path = r[0]["path"]
            i = path.find("/", n)
            if i < 0:
                files.append(r[0])
                cur = path + "\x00"                    # следующая строка после этого файла
            else:
                dirs.append(path[:i])
                cur = path[:i] + "0"                   # сразу за всей подпапкой: '0' идёт после '/'

    def local_in_dir(self, p: str):
        """Только файлы, лежащие прямо в папке p (без вложенных): для корня это не весь список local."""
        return self._local_level(p)[0]

    def local_subdirs(self, p: str):
        """Подпапки первого уровня под p, в которых есть записи local."""
        return self._local_level(p)[1]

    def iter_local(self):
        return self._paged("path,md5,size,mtime", "local WHERE 1=1", "path")

    def subtree_stats(self, p: str):
        lo, hi = sub_range(p)
        r = self.qr("SELECT COUNT(*) c, COALESCE(SUM(size),0) s FROM nodes "
                    "WHERE type='file' AND path>=? AND path<?", (lo, hi), fresh=False)[0]
        return r["c"], r["s"]

    def local_stats(self, p: str):
        lo, hi = sub_range(p)
        r = self.qr("SELECT COUNT(*) c, COALESCE(SUM(size),0) s FROM local "
                    "WHERE path>=? AND path<?", (lo, hi), fresh=False)[0]
        return r["c"], r["s"]

    # ---------- закрепления ----------
    def pins(self):
        return [r["path"] for r in self.q("SELECT path FROM pins", fresh=False)]

    def pin_add(self, p: str) -> None:
        self.x("INSERT OR IGNORE INTO pins(path) VALUES(?)", (p,))

    def pin_del(self, p: str) -> None:
        self.x("DELETE FROM pins WHERE path=?", (p,))

    # ---------- состояние обхода папок ----------
    def mark_scanned(self, p: str, hot_until: float = 0.0) -> None:
        with self.lock:
            self._dirs.append((p, time.time(), hot_until))
            self._maybe_flush()

    def scanned_set(self):
        return {r["path"] for r in self.q("SELECT path FROM dirs WHERE scanned>0")}

    def hot_dirs(self, now: float):
        return [r["path"] for r in self.q("SELECT path FROM dirs WHERE hot_until>?", (now,))]

    # ---------- служебное ----------
    def meta_get(self, k: str, default: Any = None):
        r = self.q("SELECT v FROM meta WHERE k=?", (k,), fresh=False)
        return r[0]["v"] if r else default

    def meta_set(self, k: str, v: str) -> None:
        self.x("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)", (k, str(v)))
