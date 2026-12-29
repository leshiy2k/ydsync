"""Веб-интерфейс ydsync. Встроен в демон, только стандартная библиотека.

Страница (webui.html) ходит в JSON API:
  GET  /api/tree?path=/папка     содержимое папки с состоянием выбора/закрепления/скачивания
  POST /api/dlq/purge            очередь скачивания → удалить совсем (корзина Диска, устройство, очередь), paths
  POST /api/noup_purge           «не выгружаются» → удалить везде (корзина Диска и устройство), paths
  GET  /api/status               состояние демона, скорость, итоги
  GET  /api/monitor              история скорости и очередей, ошибки по дням, размеры баз
  GET  /api/log                  строки журнала (?n=, level=all|warning|error, q=текст, quiet=1)
  POST /api/select  {path, selected}   поставить/снять синхронизацию (как галочка в клиенте Windows)
  POST /api/pin     {path, pinned}     закрепить («всегда скачано») / снять закрепление
  POST /api/rescan                     полный обход сейчас
  POST /api/held_remote                удалить с устройства (delete=true) или оставить файлы, удалённые в облаке и задержанные защитой
  GET  /api/archive?rel=               содержимое локального архива (archive_root)
  POST /api/archive/restore            вернуть файлы из архива на устройство (rels)
  GET  /api/trash_import               состояние сохранения корзины в архив
  POST /api/trash_import               action: scan | download | stop
  POST /api/archive/purge              удалить записи архива навсегда (rels)
  POST /api/trash/clear, /api/archive/clear  очистить всю корзину Диска / весь архив навсегда (confirm=ОЧИСТИТЬ); GET - состояние
  POST /api/archive/clean              удалить папки архива старше срока хранения сразу (dry: только список)
  POST /api/confirm_delete             разрешить массовое удаление, остановленное защитой max_delete
Все POST требуют заголовок X-YD (защита от запросов с чужих сайтов).
"""
from typing import Optional, Any
import base64
import collections
import hmac
import mimetypes
import uuid
from urllib.parse import quote
import json
import logging
import os
import shutil
import socket
import posixpath
import re
import sys
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import __version__
from .updater import Updater
from .monitor import Monitor
from . import reveal as _reveal
from . import config as cfgmod
from . import autostart
from . import mover
from .auth import AuthError
from .db import sub_range
from .selection import norm
from . import names as _names
from .api import Cancelled

log = logging.getLogger("ydsync.web")
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webui.html")
ACTIVE_TYPES = {"text/html", "image/svg+xml", "application/xhtml+xml", "application/xml", "text/xml", "application/x-shockwave-flash"}


AUTH_LOCK = threading.Lock()


BOOT = int(time.time())      # момент запуска процесса: по нему страница узнаёт, что демон перезапустился

class LogRing(logging.Handler):
    """Журнал в памяти: общий буфер и отдельный список предупреждений и ошибок, чтобы их не вытесняла статистика."""
    NOISE = ("загрузка: ", "429 по методам")      # периодические строки статистики (раз в 30 с)

    def __init__(self, n=5000, nerr=2000):
        super().__init__()
        self.buf: collections.deque = collections.deque(maxlen=n)          # строки
        self.errs: collections.deque = collections.deque(maxlen=nerr)      # строки уровня WARNING и выше
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))

    def emit(self, rec):
        try:
            line = self.format(rec)
            self.buf.append(line)
            if rec.levelno >= logging.WARNING:
                self.errs.append(line)
        except Exception:
            pass

    def query(self, n=400, level="all", q="", quiet=False):
        """Последние n строк: level all/warning/error, q - подстрока без учёта регистра (несколько слов: все сразу),
        quiet - скрыть периодическую статистику."""
        if level in ("warning", "error"):
            src = list(self.errs)
            if level == "error":
                src = [l for l in src if " ERROR " in l or " CRITICAL " in l]
        else:
            src = list(self.buf)
        if quiet:
            src = [l for l in src if not any(x in l for x in self.NOISE)]
        words = [w for w in (q or "").lower().split() if w]
        if words:
            src = [l for l in src if all(w in l.lower() for w in words)]
        return src[-n:]


JSON_MAX = 32 << 20                   # предел тела JSON-запроса (списки путей на сотни тысяч строк)


class App:
    CACHE_TTL = 300
    TOTALS_TTL = 30

    def __init__(self, cfg, eng, db, sel, api):
        self.cfg, self.eng, self.db, self.sel, self.api = cfg, eng, db, sel, api
        self.lock = threading.Lock()
        self.cache = {}
        self._dcache = {}
        self._dbusy = set()            # папки, у которых счётчики сейчас считает один из запросов
        self._wcache, self._wbusy = {}, set()
        self.ring = LogRing()
        logging.getLogger("ydsync").addHandler(self.ring)
        self._speed: collections.deque = collections.deque()
        self._tot: tuple = (0.0, None)
        self._tot_busy = False
        self.jobs = {}
        self.empty_state: dict = {"state": "idle", "items": []}
        self.empty_del: Optional[dict] = None             # ход фонового удаления пустых папок
        self.dupes_state: dict = {"state": "idle"}
        self.auth_state = {"state": "idle"}
        self._who = (0.0, "", None)
        self.restart_fn = lambda: autostart.restart_self()      # systemd / docker / launchd / WinSW перезапустят сами, в Windows без службы запускаем новый процесс
        self.upd = Updater(cfg, db, restart=lambda: self.restart_fn())
        self._pub_lock = threading.Lock()
        self.pub: dict = {"state": "idle", "items": [], "at": 0}
        # автообновление не перебивает перенос папки зеркала
        self.upd.auto_guard = lambda: not (self.eng.move_state and self.eng.move_state.get("state") == "running")
        self.config_path = cfg.get("_path") or cfgmod.default_config_path()
        self.mon = Monitor(self)

    # ---------- содержимое папки ----------
    def listing(self, path):
        """Элементы папки: из индекса, если папку уже обошёл демон, иначе из облака (с кэшем)."""
        if path in self.eng.scanned:
            items = [{"name": posixpath.basename(r["path"]), "type": r["type"], "md5": r["md5"],
                      "size": r["size"], "modified": r["modified"]} for r in self.db.children(path, fresh=True)]
            return items, "index"
        now = time.time()
        c = self.cache.get(path)
        if c and now - c[0] < self.CACHE_TTL:
            return c[1], "cloud"
        items = self.api.list_dir(path)
        if items is None:
            # облако говорит «нет такой папки», а дерево её ещё показывает (удалили в другом месте): сверяем родителя,
            # обход сам уберёт пропавшую папку из индекса по обычным правилам (с защитой от массового удаления)
            try:
                self.eng.refresh_dir(posixpath.dirname(path) or "/", min_gap=15)
            except Exception:
                log.exception("сверка родительской папки")
            if self._local_dir_exists(path):
                return [], "local"                  # папка создана на устройстве и ещё не выгружена: в облаке её нет
            raise KeyError(path)
        self.cache[path] = (now, items)
        self.db.links_set(path, {posixpath.join(path, it["name"]): it["public_url"]
                                 for it in items if it.get("public_url") and "/" not in it["name"]})
        if len(self.cache) > 300:
            for k in sorted(self.cache, key=lambda k: self.cache[k][0])[:100]:
                self.cache.pop(k, None)
        return items, "cloud"

    def pending_act(self, paths, action):
        """Решение по файлам, ждущим выгрузки: skip — не выгружать (пока файл не изменится), delete — убрать с устройства
        в архив (облако не трогаем: этих файлов там нет). Папки раскрываются в файлы. Возвращает {"done", "left"}."""
        import datetime
        if action not in ("skip", "delete"):
            raise ValueError("action")
        eng, up = self.eng, self.eng.up
        done = 0
        with self.lock:
            pend = set(up.pending_paths)
            for raw in paths[:20000]:
                p = norm(raw)
                if p not in pend:
                    continue
                lp = eng.local_path(p)
                files = []
                if os.path.isdir(lp):
                    for dp, _dn, fn in os.walk(lp):
                        files += [os.path.join(dp, f) for f in fn]
                elif os.path.isfile(lp):
                    files = [lp]
                if action == "skip":
                    base = lp
                    for f in files:
                        try:
                            st = os.stat(f)
                        except OSError:
                            continue
                        rel = os.path.relpath(f, base) if os.path.isdir(lp) else ""
                        fp = posixpath.join(p, *rel.split(os.sep)) if rel else p
                        eng.db.noup_put(fp, st.st_size, st.st_mtime)
                        up.pending_paths.discard(fp)
                        done += 1
                else:
                    if os.path.lexists(lp):
                        dest = os.path.join(eng.archive_root, datetime.date.today().isoformat(),
                                            *[_names.sanitize_win(x) if eng.fs_win else x for x in p.split("/") if x])
                        if os.path.lexists(dest):
                            dest += ".%d" % int(time.time())
                        try:
                            os.makedirs(os.path.dirname(dest), exist_ok=True)
                            shutil.move(lp, dest)
                            done += max(1, len(files))
                        except OSError as e:
                            log.warning("не убрал %s: %s", lp, e)
                            continue
                        eng.prune(os.path.dirname(lp))
                    for x in [x for x in up.pending_paths if x == p or x.startswith(p + "/")]:
                        up.pending_paths.discard(x)
                up.pending_paths.discard(p)
            up.pending_ver += 1
            if up.blocked_upload:
                up.blocked_upload = max(0, up.blocked_upload - done)
        self.cache.clear()
        eng.ev("список выгрузки: " + ("не выгружать" if action == "skip" else "убрано в архив"), "", "%d" % done)
        log.info("список выгрузки: %s, файлов %d", action, done)
        return {"done": done, "left": len(up.pending_paths)}

    def pending_up(self, limit=20000):
        """Файлы и папки на устройстве, ещё не выгруженные в облако (в том числе ждущие подтверждения max_upload)."""
        up = self.eng.up
        paths = sorted(up.pending_paths)
        folders: dict = {}
        for p in paths:
            d = posixpath.dirname(p) or "/"
            folders[d] = folders.get(d, 0) + 1
        return {"total": len(paths), "truncated": len(paths) > limit, "items": paths[:limit],
                "blocked_upload": up.blocked_upload, "folders": sorted(folders.items(), key=lambda kv: (-kv[1], kv[0]))[:300]}

    def namecol_list(self, limit=20000):
        """Пары «одинаковые файлы с разными именами»: наш файл на устройстве и облачный с тем же содержимым."""
        eng = self.eng
        items = []
        for r in self.db.namecol_list(limit):
            try:
                if not os.path.isfile(eng.local_path(r["path"])):
                    self.db.namecol_del(r["path"])          # нашего файла уже нет
                    continue
            except ValueError:
                continue
            items.append({"path": r["path"], "cpath": r["cpath"], "size": r["size"]})
        return {"total": len(items), "items": items, "policy": self.cfg.get("name_collision", "ask")}

    def namecol_act(self, items):
        """items: [{"path": ..., "keep": "cloud"|"local"}]. По каждой паре оставляется ровно один файл."""
        done = 0
        with self.lock:
            for it in items[:20000]:
                keep = it.get("keep")
                if keep not in ("cloud", "local"):
                    raise ValueError("keep")
                if self.eng.up.namecol_resolve(norm(it["path"]), keep):
                    done += 1
        self.cache.clear()
        return {"done": done, "left": self.db.namecol_count()}

    def blocked_list(self, limit=20000):
        """Файлы, снятые с выбора, удаление которых остановлено защитой max_delete: человек решает, какие убрать, какие оставить."""
        paths = sorted(self.eng.blocked_paths)
        items = []
        for p in paths[:limit]:
            r = self.db.local_get(p)
            items.append({"path": p, "size": r["size"] if r is not None else None})
        return {"total": len(paths), "truncated": len(paths) > limit, "items": items, "policy": self.cfg.get("on_unselect")}

    def up_delete_list(self, limit=20000):
        """Файлы, пропавшие на устройстве, удаление которых в облаке ждёт решения (больше max_upload_delete)."""
        paths = sorted(self.eng.up.held)
        items = []
        for p in paths[:limit]:
            r = self.db.local_get(p)
            items.append({"path": p, "size": r["size"] if r is not None else None})
        return {"total": len(paths), "truncated": len(paths) > limit, "items": items}

    def held_list(self, limit=20000):
        """Файлы, удалённые в облаке и оставленные на устройстве защитой max_delete."""
        paths = sorted(self.eng.held_remote())
        items = []
        for p in paths[:limit]:
            try:
                size = os.path.getsize(self.eng.local_path(p))
            except OSError:
                size = None
            items.append({"path": p, "size": size})
        return {"total": len(paths), "truncated": len(paths) > limit, "items": items}

    def blocked_act(self, paths, action):
        if action not in ("delete", "keep"):
            raise ValueError("неизвестное действие")
        n = self.eng.blocked_apply([norm(p) for p in paths][:5000], action)
        self.cache.clear()
        return {"done": n, "left": self.eng.blocked_delete}

    def dl_queue(self, limit=3000):
        """Очередь скачивания: что ждёт своей очереди и что уже пробовали, но не вышло."""
        files, size = self.db.dlq_stats()
        now = time.time()
        items = [{"path": r["path"], "size": r["size"], "tries": r["n"] or 0,
                  "wait": max(0, int((r["nxt"] or 0) - now)) if r["nxt"] else 0, "err": r["err"] or ""}
                 for r in self.db.dlq_list(limit)]
        return {"files": files, "bytes": size, "truncated": files > len(items), "items": items}

    def dl_front(self, paths):
        paths = [norm(p) for p in paths][:2000]
        n = self.eng.dl_front(paths)
        log.info("веб: в очереди скачивания вперёд: %d из %d", n, len(paths))
        return {"moved": n}

    def noup_prune(self):
        """Убирает из списка записи о файлах, которых на устройстве уже нет (их удалили руками): выгружать там нечего."""
        eng, n = self.eng, 0
        for p in list(eng.db.noup_all()):
            try:
                if eng.offline(p) or os.path.lexists(eng.local_path(p)):
                    continue
            except ValueError:
                continue
            eng.db.noup_del(p)
            n += 1
        return n

    def _purge(self, paths, why, forget):
        """Удалить везде: файл уходит в корзину Диска (если он там есть), стирается с устройства, записи о нём забываются
        (forget(p) убирает его из списка вызывающего окна). Если облако не ответило, файл и записи остаются: ничего не теряется
        наполовину. Папки, ставшие пустыми, тоже уходят в корзину, но только если Яндекс сам подтвердил, что они пусты."""
        eng, db = self.eng, self.eng.db
        done, fails, dirs = 0, [], set()
        with self.lock:
            for raw in paths[:20000]:
                p = norm(raw)
                if p == "/":
                    continue
                try:
                    eng.api.trash(p)                          # 404 (в облаке уже нет) — не ошибка
                except Exception as e:
                    fails.append({"path": p, "msg": str(e)})
                    continue
                lp = eng.local_path(p)
                try:
                    if os.path.lexists(lp):
                        os.remove(lp)
                except OSError as e:
                    fails.append({"path": p, "msg": "в облаке удалено, на устройстве не удалось: %s" % e})
                    continue
                forget(p)
                db.local_del(p)
                db.del_subtree(p)
                try:
                    eng.prune(os.path.dirname(lp))
                except OSError:
                    pass
                eng.ev("удалён везде", p, why)
                dirs.add(posixpath.dirname(p))
                done += 1
            cleaned = 0
            for d in sorted(dirs, key=len, reverse=True):     # сначала глубокие
                while d and d != "/":
                    try:
                        if eng.api.list_dir(d) != []:         # None (папки нет) и непустая: дальше вверх не идём
                            break
                        eng.api.trash(d)
                    except Exception as e:
                        log.warning("пустая папка %s не убрана: %s", d, e)
                        break
                    db.del_subtree(d)
                    eng.ev("удалена пустая папка", d, why)
                    cleaned += 1
                    d = posixpath.dirname(d)
        self.cache.clear()
        return {"done": done, "failed": fails[:50], "dirs": cleaned}

    def noup_purge(self, paths):
        """«Удалить везде» в списке «не выгружаются»."""
        r = self._purge(paths, "из списка «не выгружаются»", self.eng.db.noup_del)
        r["left"] = self.eng.db.noup_count()
        return r

    def dlq_purge(self, paths):
        """«Удалить совсем» в очереди скачивания."""
        return self._purge(paths, "из очереди скачивания", self.eng.db.dlq_del)

    def noup_list(self, limit=20000):
        """Файлы, которые не выгружаются в облако (отмечены «не выгружать» или оставлены на устройстве после удаления в облаке)."""
        self.noup_prune()
        rows = self.eng.db.noup_list(limit)
        return {"total": self.eng.db.noup_count(),
                "items": [{"path": r["path"], "size": r["size"], "mtime": r["mtime"]} for r in rows]}

    def noup_back(self, paths, everything=False):
        """Вернуть файлы к обычной выгрузке: убрать из списка «не выгружать». Выгрузка подхватит их при следующем проходе."""
        db, up = self.eng.db, self.eng.up
        if everything:
            paths = [r["path"] for r in db.noup_list(10 ** 7)]
        n = 0
        with self.lock:
            for raw in paths[:200000]:
                p = norm(raw)
                db.noup_del(p)
                n += 1
        up.last_scan = 0.0                          # ближайший цикл заново обойдёт устройство и увидит вернувшиеся файлы
        if self.cfg.get("upload_enabled"):
            self.eng.request_cycle()
        return {"done": n, "left": db.noup_count()}

    def _local_dir_exists(self, path):
        try:
            lp = self.eng.root if path == "/" else self.eng.local_path(path)
            return bool(lp) and os.path.isdir(lp) and not self.eng.offline(path)
        except Exception:
            return False

    def _up_count(self, p):
        import bisect
        pend = self._pend_sorted
        lo, hi = sub_range(p)
        n = bisect.bisect_left(pend, hi) - bisect.bisect_left(pend, lo)
        i = bisect.bisect_left(pend, p)
        return n + (1 if i < len(pend) and pend[i] == p else 0)

    WANT_TTL = 20.0
    WANT_WAIT = 1.0          # сколько ждём результат подсчёта в запросе: маленькие папки отвечают сразу, огромные — позже

    def _wanted_counts(self, p, sig):
        """(нужных файлов, ещё не скачано) для частично выбранной папки. Считается фоновым потоком постранично
        (блокировка базы между страницами свободна); пока считается, отдаём прошлое значение или None."""
        c = self._wcache.get(p)
        now = time.monotonic()
        if c and c[1] == sig and now - c[0] < self.WANT_TTL:
            return c[2]
        if p not in self._wbusy:
            self._wbusy.add(p)
            th = threading.Thread(target=self._wanted_job, args=(p, sig), daemon=True, name="wanted-stats")
            th.start()
            th.join(self.WANT_WAIT)
            c2 = self._wcache.get(p)
            if c2 and c2[1] == sig and not th.is_alive():
                return c2[2]
        return c[2] if c else None

    def _wanted_job(self, p, sig):
        eng = self.eng
        try:
            lo, hi = sub_range(p)
            w = left = 0
            for r in self.db._paged("n.path, n.md5, n.size, l.md5 lm, l.size ls",
                                    "nodes n LEFT JOIN local l ON l.path=n.path "
                                    "WHERE n.type='file' AND n.path>=? AND n.path<?", "n.path", args=(lo, hi)):
                if eng.wanted(r["path"]):
                    w += 1
                    if not (r["lm"] == r["md5"] and r["ls"] == r["size"]):
                        left += 1
            if len(self._wcache) > 500:
                self._wcache.clear()
            self._wcache[p] = (time.monotonic(), sig, (w, left))
        except Exception:
            log.exception("подсчёт нужных файлов %s", p)
        finally:
            self._wbusy.discard(p)

    def _dir_stats(self, p, selected, partial, pinned, scanned):
        """Тяжёлая часть строки папки (счётчики по поддереву). На больших деревьях считается секундами,
        поэтому результат кэшируется на время, пропорциональное стоимости расчёта (дешёвое остаётся «живым»)."""
        eng, sel = self.eng, self.sel
        key = (p, selected, partial, pinned, scanned, sel._sig, hash(frozenset(eng.pins)))
        now = time.monotonic()
        c = self._dcache.get(key)
        if c and now < c[0]:
            return c[1]
        if p in self._dbusy:
            # эту папку уже считает другой запрос: не запускать ту же тяжёлую выборку ещё раз (интерфейс опрашивает часто,
            # на большом дереве расчёт идёт минутами и потоки копились бы без конца); отдаём прошлое значение
            return c[1] if c else {}
        self._dbusy.add(p)
        try:
            return self._dir_stats_calc(p, selected, partial, pinned, scanned, key)
        finally:
            self._dbusy.discard(p)

    def _dir_stats_calc(self, p, selected, partial, pinned, scanned, key):
        eng, sel = self.eng, self.sel
        t0 = time.monotonic()
        e = {}
        if selected or partial or pinned:
            lo, hi = sub_range(p)
            un = 0 if (scanned or not eng.wanted(p)) else 1
            for r in self.db.qr("SELECT n.path FROM nodes n LEFT JOIN dirs d ON d.path=n.path "
                                "WHERE n.type='dir' AND n.path>=? AND n.path<? AND COALESCE(d.scanned,0)=0",
                                (lo, hi), fresh=False):
                if eng.wanted(r["path"]):
                    un += 1
            e["unscanned"] = un
        e["failed"] = self.db.fail_count(p, int(self.cfg["fail_attempts"]))
        if scanned:
            e["files"], e["bytes"] = self.db.subtree_stats(p)
            e["local_files"], e["local_bytes"] = self.db.local_stats(p)
            lo, hi = sub_range(p)                    # есть ли внутри непрочитанные папки: тогда размер неполный (≥)
            e["incomplete"] = bool(self.db.qr("SELECT 1 FROM nodes n LEFT JOIN dirs d ON d.path=n.path "
                                              "WHERE n.type='dir' AND n.path>=? AND n.path<? AND COALESCE(d.scanned,0)=0 LIMIT 1",
                                              (lo, hi), fresh=False))
        if partial:
            # папка выбрана частично: нужные файлы считаем отдельно (остальные скачивать не нужно);
            # на огромных поддеревьях это минуты, поэтому считаем в фоне и отдаём последнее известное значение
            wv = self._wanted_counts(p, key[5:])
            if wv is not None:
                e["wanted_files"], e["wanted_left"] = wv
                # выбраны по отдельности все файлы папки, а сама папка нет: при включённом «сворачивании» это то же,
                # что выбрана целиком (свернётся после полного прохода), значок как у полностью выбранной
                if scanned and self.cfg.get("selection_compact") and wv[0] and wv[0] == e.get("files"):
                    e["all_wanted"] = True
        dt = time.monotonic() - t0
        ttl = min(600.0, dt * 10) if dt > 0.05 else 0.0
        if partial and "wanted_files" not in e:
            ttl = 0.0                   # значение ещё считается в фоне: не запоминаем строку без него
        if ttl:
            if len(self._dcache) > 2000:
                self._dcache.clear()
            self._dcache[key] = (time.monotonic() + ttl, e)
        return e

    def _prefetch(self, paths):
        """Строки local/fails/links для списка путей несколькими запросами (вместо трёх на каждую строку)."""
        db = self.db
        return {"local": db.rows_in("local", "path,md5,size,mtime", "path", paths),
                "fail": db.rows_in("fails", "path,n,last,nxt,err", "path", paths),
                "link": db.rows_in("links", "path,url", "path", paths)}

    def entry(self, parent, it, light=False, pre=None):
        eng, sel = self.eng, self.sel
        if getattr(self, "_pend_ver", -1) != eng.up.pending_ver:
            self._pend_ver = eng.up.pending_ver
            self._pend_sorted = sorted(eng.up.pending_paths)
        p = posixpath.join(parent, it["name"])
        ex = sel._exact.get(p)
        rule = "" if ex is None else ("+" if ex else "-")
        selected = sel.selected(p)
        if it.get("local_only"):
            return {"name": it["name"], "path": p, "type": it["type"], "size": it.get("size") or 0,
                    "modified": it.get("modified"), "rule": "", "selected": False, "pinned": False,
                    "pin_own": False, "local_only": True, "scanned": False,
                    "empty": bool(it.get("empty"))}
        e = {"name": it["name"], "path": p, "type": it["type"], "size": it.get("size") or 0,
             "modified": it.get("modified"), "rule": rule, "selected": selected,
             "pinned": eng.pinned(p), "pin_own": p in eng.pins, "pend_up": self._up_count(p),
             "place": eng.places.get(p),
             "public": (p in pre["link"]) if pre else self.db.link_get(p) is not None}
        with eng.stat_lock:
            act = list(eng.active)
        pre0 = p + "/"
        e["downloading"] = any(a == p or a.startswith(pre0) for a in act)
        if it["type"] == "dir":
            prefix = p + "/"
            below_inc = sel.has_include_below(p) or any(x.startswith(prefix) for x in eng.pins)
            below_exc = any((not inc) and rp.startswith(prefix) for rp, inc in sel.rules)
            e["partial"] = (not selected and below_inc) or (selected and below_exc)
            e["scanned"] = p in eng.scanned
            if not light:
                e.update(self._dir_stats(p, selected, e["partial"], e["pinned"], e["scanned"]))
        else:
            loc = pre["local"].get(p) if pre else self.db.local_get(p)
            e["downloaded"] = bool(loc and loc["md5"] == it.get("md5") and loc["size"] == it.get("size"))
            f = pre["fail"].get(p) if pre else self.db.fail_get(p)
            if f and not e["downloaded"]:
                e["fail"] = {"n": f["n"], "err": f["err"], "next": f["nxt"],
                             "dead": f["n"] >= int(self.cfg["fail_attempts"])}
        return e

    def local_only(self, path, items):
        """Файлы и папки, которые есть только на NAS (ждут выгрузки в облако)."""
        from .uploader import skip_name
        eng = self.eng
        lp = eng.root if path == "/" else eng.local_path(path)
        known = {eng.rev_key(eng.local_comp(posixpath.join(path, it["name"]))) for it in items}
        out = []
        try:
            for e in os.scandir(lp):
                if eng.rev_key(e.name) in known or skip_name(e.name):
                    continue
                try:
                    if e.is_dir(follow_symlinks=False):
                        from .empty import local_dir_empty
                        out.append({"name": e.name, "type": "dir", "local_only": True,
                                    "empty": local_dir_empty(e.path)})
                    elif e.is_file(follow_symlinks=False):
                        st = e.stat()
                        out.append({"name": e.name, "type": "file", "size": st.st_size, "md5": None,
                                    "modified": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(st.st_mtime)),
                                    "local_only": True})
                except OSError:
                    pass
        except OSError:
            pass
        return out

    # ---------- пустые папки ----------
    def _empty_alive(self, items):
        """Без папок, уже удалённых во время поиска (и без всего, что лежало внутри них)."""
        gone = getattr(self, "empty_deleted", None)
        if not gone:
            return list(items)
        return [i for i in items if not any(i["path"] == g or i["path"].startswith(g + "/") for g in gone)]

    def empty_view(self):
        st = self.empty_state
        pg = st.get("progress")
        if st.get("state") == "running" and pg:
            pg["sec"] = int(time.time() - pg.get("t0", time.time()))
            from . import empty
            found = self._empty_alive(pg.get("items", ()))
            # найденное по ходу поиска (самые верхние папки; список может ещё дополниться и укрупниться)
            return {"state": "running", "items": empty.merge(found[:20000], [])[:3000], "found": len(found),
                    "progress": {k: v for k, v in pg.items() if k != "items"}, "deleting": self._del_view()}
        return dict(st, deleting=self._del_view())

    def _del_view(self):
        d = self.empty_del
        if not d:
            return None
        return {"state": d["state"], "total": d["total"], "done": d["done"], "ok": d["ok"], "cur": d["cur"],
                "stopped": d["stop"], "bad": d["bad"][:20], "badn": len(d["bad"]), "error": d.get("error", "")}

    def empty_delete_start(self, paths):
        """Удаление пустых папок в фоне: страница видит ход (сколько сделано и какая папка сейчас) и может остановить."""
        d = self.empty_del
        if d and d["state"] == "running":
            raise ValueError("удаление уже идёт")
        paths = list(paths)
        st: dict = {"state": "running", "total": len(paths), "done": 0, "ok": 0, "bad": [], "cur": "", "stop": False,
              "t0": time.time()}
        self.empty_del = st

        def job():
            try:
                for p in paths:
                    if st["stop"]:
                        break
                    st["cur"] = p
                    r = self.empty_delete([p])["results"][0]
                    st["done"] += 1
                    if r["ok"]:
                        st["ok"] += 1
                    else:
                        st["bad"].append({"path": r["path"], "msg": r["msg"]})
            except Exception as e:
                log.exception("удаление пустых папок")
                st["error"] = str(e)
            finally:
                st["cur"] = ""
                st["state"] = "done"
                log.info("удаление пустых папок: удалено %d из %d, не удалось %d%s", st["ok"], st["total"], len(st["bad"]),
                         " (остановлено)" if st["stop"] else "")
        threading.Thread(target=job, daemon=True, name="empty-delete").start()
        return {"started": True, "total": len(paths)}


    def empty_stop(self):
        """Остановить поиск сразу: показываем найденное к этому моменту, не дожидаясь, пока фоновый поток дочитает
        текущий запрос к облаку (он может долго ждать лимит запросов); его итог после остановки отбрасывается."""
        d = self.empty_del
        if d and d["state"] == "running":                 # идёт удаление: останавливаем его, поиск не трогаем
            d["stop"] = True
            return
        ev = getattr(self, "empty_stop_ev", None)
        if ev is None:
            return
        ev.set()
        st = self.empty_state
        if st.get("state") == "running":
            from . import empty
            found = self._empty_alive((st.get("progress") or {}).get("items") or [])
            self.empty_state = {"state": "done", "items": empty.merge(found, []), "at": time.time(), "partial": True}
            log.info("поиск пустых папок остановлен пользователем, найдено: %d", len(self.empty_state["items"]))

    def empty_scan(self, deep=False, excluded=False):
        if self.empty_state.get("state") == "running":
            return
        pg = {"phase": "старт", "n": 0, "t0": time.time()}
        self.empty_deleted = set()
        self.empty_state = {"state": "running", "items": [], "progress": pg}
        self.empty_stop_ev = stop = threading.Event()

        def job():
            from . import empty
            try:
                items = empty.find(self.eng, pg)
                partial = False
                if deep:
                    live, done = empty.find_live(self.eng, pg, stop, include_excluded=excluded)
                    items = empty.merge(items, live)
                    partial = not done
                if stop.is_set():
                    return                          # остановлено пользователем: итог уже выставлен в empty_stop
                self.empty_state = {"state": "done", "items": self._empty_alive(items), "at": time.time(),
                                    "partial": partial}
            except Exception as e:
                log.warning("поиск пустых папок: %s", e)
                if not stop.is_set():
                    self.empty_state = {"state": "error", "items": [], "error": str(e)}
        threading.Thread(target=job, daemon=True).start()

    def empty_delete(self, paths):
        from . import empty
        res = empty.delete(self.eng, paths)
        gone = {r["path"] for r in res if r["ok"]}
        st = self.empty_state
        if st.get("state") == "running":                 # удаление во время поиска: поиск не прерываем
            self.empty_deleted = getattr(self, "empty_deleted", set()) | gone
        st["items"] = [i for i in st.get("items", []) if i["path"] not in gone]
        self.cache.clear()
        return {"results": res}

    def dupes_scan(self, min_mb=1.0, same_name=False, only_selected=False, folder="", downloaded_only=False):
        if self.dupes_state.get("state") == "running":
            return
        try:
            min_size = int(float(min_mb) * (1 << 20))
        except (TypeError, ValueError):
            raise ValueError("min_mb")
        pg = {"phase": "старт", "n": 0, "t0": time.time()}
        folder = str(folder or "")
        folder = "/" + "/".join(x for x in folder.split("/") if x) if folder.strip("/") else ""
        params = {"min_mb": float(min_mb), "same_name": bool(same_name), "only_selected": bool(only_selected),
                  "folder": folder, "downloaded_only": bool(downloaded_only)}
        self.dupes_state = {"state": "running", "progress": pg, "params": params}

        def job():
            from . import dupes
            try:
                r = dupes.find(self.eng, min_size, bool(same_name), bool(only_selected), pg, folder or None, bool(downloaded_only))
                self.dupes_state = dict(r, state="done", at=time.time(), params=params)
            except Exception as e:
                log.warning("поиск дублей: %s", e)
                self.dupes_state = {"state": "error", "error": str(e), "params": params}
        threading.Thread(target=job, daemon=True).start()

    def public_refresh(self):
        """Читает с Диска список опубликованных объектов в фоне (страницами по 200)."""
        with self._pub_lock:
            if self.pub.get("state") == "running":
                return self.public_view()
            self.pub = {"state": "running", "items": self.pub.get("items", []), "n": 0, "at": self.pub.get("at", 0)}

        def work():
            items: list = []
            try:
                off = 0
                while off < 50000:
                    page = self.api.public_list(200, off)
                    for it in page:
                        pth = str(it.get("path") or "")
                        pth = pth[5:] if pth.startswith("disk:") else pth
                        items.append({"path": pth or "/", "name": it.get("name") or posixpath.basename(pth),
                                      "type": it.get("type") or "file", "size": it.get("size"),
                                      "modified": it.get("modified"), "url": it.get("public_url") or ""})
                    off += len(page)
                    self.pub["n"] = len(items)
                    if len(page) < 200:
                        break
                items.sort(key=lambda x: x["path"].lower())
                for it in items:
                    if it["url"]:
                        self.db.link_set(it["path"], posixpath.dirname(it["path"]) or "/", it["url"])
                self.cache.clear()
                self.pub = {"state": "done", "items": items, "n": len(items), "at": time.time()}
            except Exception as e:
                log.warning("публичные ссылки: %s", e)
                self.pub = {"state": "error", "error": str(e), "items": self.pub.get("items", []), "at": self.pub.get("at", 0)}
        threading.Thread(target=work, daemon=True, name="public-links").start()
        return self.public_view()

    def public_view(self):
        st = dict(self.pub)
        st.setdefault("items", [])
        return st

    def public_unlink(self, paths):
        r = self.unlink(paths)
        gone = set(r["done"])
        if gone:
            st = self.pub
            if st.get("items"):
                self.pub = dict(st, items=[x for x in st["items"] if x["path"] not in gone], n=len(st["items"]) - len(gone))
        return r

    def dupes_view(self):
        st = self.dupes_state
        if st.get("state") == "running":
            return {"state": "running", "progress": st.get("progress"), "params": st.get("params")}
        return st

    def dupes_delete(self, groups):
        from . import dupes, remove
        with self.lock:
            res = dupes.delete(self.eng, groups, lambda ps: remove.remove(self.eng, ps))
        gone = {r["path"] for r in res if r["ok"]}
        st = self.dupes_state
        if st.get("state") == "done" and gone:                  # убираем удалённое из показанного списка
            keep = []
            for g in st.get("groups", []):
                g["files"] = [f for f in g["files"] if f["path"] not in gone]
                if len(g["files"]) > 1:
                    keep.append(g)
            st["wasted"] = sum(g["size"] * (len(g["files"]) - 1) for g in keep)
            st["groups"] = keep
            st["total_groups"] = len(keep)
        self.cache.clear()
        return {"results": res}

    def remove(self, paths):
        from . import remove
        with self.lock:
            res = remove.remove(self.eng, paths)
        self.cache.clear()
        return {"results": res}

    def tree(self, path):
        items, src = self.listing(path)
        try:
            self.eng.refresh_dir(path)          # в фоне: интерфейс сам подхватит изменения при следующем опросе
        except Exception:
            log.exception("обновление папки")
        lo = self.local_only(path, items)
        if lo and self.cfg.get("upload_enabled"):
            # новое на устройстве замечено сразу при чтении папки: родителям значок «ждёт выгрузки» не дожидаясь прохода выгрузки
            up = self.eng.up
            add = {posixpath.join(path, it["name"]) for it in lo} - up.pending_paths
            if add:
                up.pending_paths |= add
                up.pending_ver += 1
        items = items + lo
        pre = self._prefetch([posixpath.join(path, it["name"]) for it in items])
        out = [self.entry(path, it, pre=pre) for it in items]
        out = [e for e in out if e["name"] not in ("", ".", "..") and "/" not in e["name"] and norm(e["path"]) != norm(path)]       # пустое имя/"." давало путь самой папки и зацикливало дерево
        out.sort(key=lambda e: (e["type"] != "dir", e["name"].casefold()))
        return {"path": path, "source": src, "items": out}

    # ---------- действия ----------
    def select(self, path, want):
        p = norm(path)
        if p == "/":
            raise ValueError("корень диска целиком выбрать нельзя: выбирай папки")
        pre = p + "/"
        with self.lock:
            self.sel.forget_subtree(p)          # правила внутри перекрываются новым выбором (одной перезаписью файла)
            if self.sel.selected(p) != bool(want):
                self.sel.set_rule(p, bool(want))
        if want:
            self.db.fail_del_subtree(p)             # «Сохранить на компьютере» = новые попытки для ❌-файлов
        log.info("веб: %s %s", "выбрано" if want else "снят выбор", p)
        if not want:
            def _free():
                try:
                    self.eng.cleanup_now(p)
                    self.cache.clear()
                except Exception:
                    log.exception("очистка после снятия выбора")
            threading.Thread(target=_free, daemon=True, name="unselect").start()
        self.eng.request_cycle()

    def link(self, path):
        p = norm(path)
        if p == "/":
            raise ValueError("для корня диска ссылку не делаю")
        url = self.api.public_link(p)
        self.db.link_set(p, posixpath.dirname(p) or "/", url)
        self.cache.pop(posixpath.dirname(p) or "/", None)
        log.info("веб: открыт доступ по ссылке: %s", p)
        return {"url": url}

    def unlink(self, paths):
        """Закрывает доступ по ссылке у объектов (unpublish)."""
        done, errors = [], []
        for path in paths:
            p = norm(path)
            try:
                self.api.unpublish(p)
                self.db.link_del(p)
                self.cache.pop(posixpath.dirname(p) or "/", None)
                self.eng.ev("ссылка удалена", p)
                done.append(p)
            except Exception as e:
                errors.append("%s: %s" % (p, e))
        log.info("веб: удалено ссылок: %d", len(done))
        return {"done": done, "errors": errors}

    def search(self, text):
        text = text.strip()
        if len(text) < 2:
            raise ValueError("введите хотя бы 2 символа")
        t0 = time.monotonic()
        rows, truncated = self.db.search(text)
        t1 = time.monotonic()
        items, dirs = [], 0
        pre = self._prefetch([r["path"] for r in rows])
        t2 = time.monotonic()
        for r in rows:
            parent = posixpath.dirname(r["path"]) or "/"
            if r["type"] == "dir":
                dirs += 1                 # счётчики по поддереву дороги: считаем их только для первых 100 найденных папок
            e = self.entry(parent, {"name": posixpath.basename(r["path"]), "type": r["type"], "size": r["size"],
                                    "modified": r["modified"], "md5": r["md5"]}, light=dirs > 100, pre=pre)
            e["folder"] = parent
            items.append(e)
        t3 = time.monotonic()
        un = self.db.unscanned_count() + (0 if "/" in self.eng.scanned else 1)
        t4 = time.monotonic()
        if t4 - t0 > 1.5:
            log.info("поиск %r: %d строк, всего %.1f с (база %.1f, локальные записи %.1f, строки %.1f, счёт необойдённых %.1f)",
                     text, len(rows), t4 - t0, t1 - t0, t2 - t1, t3 - t2, t4 - t3)
        return {"items": items, "truncated": truncated, "unscanned": un,
                "index_state": self.eng.index_state, "dirs_known": len(self.eng.scanned)}

    def index_info(self):
        """Чтение всего диска (для поиска и точных значков папок): сколько папок ещё не прочитано и что делает демон."""
        return {"state": self.eng.index_state, "left": self.db.unscanned_count() + (0 if "/" in self.eng.scanned else 1),
                "known": len(self.eng.scanned)}

    def history(self, path):
        rows = self.db.events_for(norm(path))
        return {"items": [{"ts": r["ts"], "kind": r["kind"], "path": r["path"], "info": r["info"]} for r in rows]}

    def trash_list(self, path="trash:/", origin="", offset=0):
        """Страница содержимого корзины (верхний уровень или папка внутри): по 100 записей, total и next для «Ещё».
        У файлов arch - путь копии в нашем архиве или None."""
        from . import trashsync
        if not path.startswith("trash:/"):
            raise ValueError("path")
        top = path == "trash:/"
        items, total = self.api.trash_page(path, max(0, int(offset)), 100)
        out = []
        for it in items:
            if top:
                o = it.get("origin_path") or ""
                o = o[5:] if o.startswith("disk:") else o
            else:
                o = origin.rstrip("/") + "/" + (it.get("name") or "")
            row = {"id": it.get("path"), "name": it.get("name"), "type": it.get("type"), "origin": o,
                   "size": it.get("size") or 0, "modified": it.get("modified"), "deleted": it.get("deleted"), "top": top}
            if it.get("type") == "file":
                row["arch"] = trashsync.archive_copy(self.eng, it.get("md5"), int(it.get("size") or 0))
            out.append(row)
        nxt = int(offset) + len(items)
        return {"items": out, "path": path, "origin": origin, "total": total, "offset": int(offset),
                "next": nxt if nxt < total and items else None}

    def bg_start(self, name, fn):
        """Долгая операция в фоне (очистка корзины/архива): состояние в self.bg[name]."""
        st = self.__dict__.setdefault("bg", {})
        cur = st.get(name)
        if cur and cur.get("state") == "идёт":
            return False
        st[name] = {"state": "идёт", "msg": "", "ts": time.time()}

        def run():
            try:
                st[name]["msg"] = fn() or ""
                st[name]["state"] = "готово"
            except Exception as e:
                st[name]["state"] = "ошибка"
                st[name]["msg"] = str(e)
            self.cache.clear()
        threading.Thread(target=run, daemon=True, name="bg-" + name).start()
        return True

    def bg_state(self, name):
        return dict(self.__dict__.get("bg", {}).get(name) or {"state": "", "msg": ""})

    def trash_clear_all(self):
        def job():
            self.api.trash_clear()
            self.eng.ev("корзина Диска очищена навсегда", "trash:/")
            return "корзина очищена"
        return self.bg_start("trash_clear", job)

    def archive_clear_all(self):
        def job():
            from . import archive
            r = archive.purge_all(self.eng)
            return "удалено файлов: %d%s" % (r["purged"], ("; ошибок: %d (%s)" % (len(r["errors"]), r["errors"][0])) if r["errors"] else "")
        return self.bg_start("archive_clear", job)

    def trash_act(self, what, ids):
        res = []
        for tid in ids:
            r = {"id": tid, "ok": False, "msg": ""}
            res.append(r)
            if not str(tid).startswith("trash:/"):
                r["msg"] = "неверный путь"
                continue
            try:
                (self.api.trash_restore if what == "restore" else self.api.trash_purge)(tid)
                r["ok"] = True
                self.eng.ev("восстановлен из корзины Диска" if what == "restore" else "удалён из корзины навсегда", tid)
            except Exception as e:
                r["msg"] = str(e)
        if what == "restore":
            self.cache.clear()
            self.eng.request_cycle(full=True)
        return {"results": res}

    def mkdir(self, parent, name):
        from . import fileops
        with self.lock:
            p = fileops.make_dir(self.eng, parent, name)
        self.cache.clear()
        return {"path": p, "on_nas": os.path.isdir(self.eng.local_path(p))}

    def upload(self, folder, name, read, length):
        from . import fileops
        res = fileops.receive_upload(self.eng, folder, name, read, length)
        self.cache.clear()
        return res

    TLS_MAX = 256 * 1024

    def tls_upload(self, kind, data):
        """Сертификат или ключ HTTPS, выбранный в браузере: проверяем, что это PEM, кладём в <state_dir>/tls/ (ключ с правами
        только для владельца) и возвращаем путь, который интерфейс подставит в настройку. В настройки путь пишет «Сохранить»."""
        if kind not in ("cert", "key"):
            raise ValueError("kind")
        if not data or len(data) > self.TLS_MAX:
            raise ValueError("файл пустой или слишком большой")
        text = data.decode("utf-8", "replace")
        if kind == "cert" and "-----BEGIN CERTIFICATE-----" not in text:
            raise ValueError("это не сертификат в формате PEM (нет строки BEGIN CERTIFICATE)")
        if kind == "key" and not re.search(r"-----BEGIN [A-Z ]*PRIVATE KEY-----", text):
            raise ValueError("это не закрытый ключ в формате PEM (нет строки BEGIN PRIVATE KEY)")
        d = os.path.join(self.cfg["state_dir"], "tls")
        os.makedirs(d, exist_ok=True)
        dest = os.path.join(d, "web.crt" if kind == "cert" else "web.key")
        tmp = dest + ".new"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
        try:
            os.chmod(dest, 0o600 if kind == "key" else 0o644)
        except OSError:
            pass
        other = os.path.join(d, "web.key" if kind == "cert" else "web.crt")
        check = ""
        if os.path.exists(other):
            try:
                ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(
                    dest if kind == "cert" else other, other if kind == "cert" else dest)
            except (ssl.SSLError, OSError) as e:
                check = "сертификат и ключ пока не подходят друг к другу (%s): загрузи и вторую часть" % e
        log.info("веб: загружен файл HTTPS (%s): %s", kind, dest)
        return {"path": dest, "check": check}

    def rename(self, path, name):
        from . import fileops
        with self.lock:
            p = fileops.rename(self.eng, path, name)
        self.cache.clear()
        return {"path": p}

    def paste(self, mode, paths, dest):
        from . import fileops
        if mode not in ("cut", "copy"):
            raise ValueError("mode")
        with self.lock:
            res = fileops.paste(self.eng, mode, paths, dest)
        self.cache.clear()
        return {"results": res}

    def download(self, paths):
        out = []
        for raw in paths:
            self.eng.add_priority(raw)
            out.append(norm(raw))
        log.info("веб: приоритетная загрузка: %s", ", ".join(out))
        self.cache.clear()
        return {"queued": out}

    def threads(self):
        """Диагностика: чем сейчас занят каждый поток демона (для поиска потока, который грузит процессор)."""
        import sys
        import traceback
        names = {t.ident: t.name for t in threading.enumerate()}
        out = []
        for tid, fr in sys._current_frames().items():
            st = traceback.extract_stack(fr)[-6:]
            out.append({"name": names.get(tid, str(tid)),
                        "stack": ["%s:%s %s" % (os.path.basename(f.filename), f.lineno, f.name) for f in st]})
        return {"threads": out}

    def reread(self, path):
        self.eng.add_reread(path)
        log.info("веб: перечитать папку: %s", norm(path))
        self.cache.clear()
        return {"queued": norm(path)}

    def failed_list(self):
        """Файлы с исчерпанными попытками: путь, ошибка, попыток, когда следующий повтор (до 500 строк)."""
        lim = int(self.cfg["fail_attempts"])
        rows = self.db.q("SELECT path,n,last,nxt,err FROM fails WHERE n>=? ORDER BY path LIMIT 500", (lim,), fresh=False)
        total = self.db.fail_count("/", lim)
        return {"total": total, "items": [{"path": r["path"], "n": r["n"], "last": r["last"], "next": r["nxt"],
                                           "err": r["err"] or ""} for r in rows]}

    def retry(self, paths):
        n = sum(self.eng.retry_failed(norm(x)) for x in paths)
        log.info("веб: повтор скачивания, файлов: %d", n)
        self.cache.clear()
        return {"retry": n}

    def pin(self, path, on):
        p = norm(path)
        if p == "/":
            raise ValueError("корень закреплять нельзя")
        with self.lock:
            (self.db.pin_add if on else self.db.pin_del)(p)
            self.eng.reload_pins()
        log.info("веб: %s %s", "закреплено" if on else "снято закрепление", p)
        self.eng.request_cycle()

    # ---------- выбор папки на машине, где работает демон ----------
    DRIVES = "::drives"

    def fs_drives(self):
        """Windows: список дисков (виртуальный корень обзора папок)."""
        import string
        dirs = [c + ":\\" for c in string.ascii_uppercase if os.path.isdir(c + ":\\")]
        return {"path": "Компьютер", "parent": None, "dirs": dirs, "abs": True, "windows": True,
                "home": os.path.expanduser("~"), "writable": False}

    def fs_list(self, path):
        win = os.name == "nt"
        if win and path in (self.DRIVES, "Компьютер"):
            return self.fs_drives()
        p = os.path.abspath(os.path.expanduser(path or "~"))
        while not os.path.isdir(p):
            up = os.path.dirname(p)
            if up == p:                                  # дошли до корня (несуществующий диск и т.п.)
                if win:
                    return self.fs_drives()
                break
            p = up
        dirs = []
        try:
            for e in os.scandir(p):
                try:
                    if e.is_dir() and not e.name.startswith("."):
                        dirs.append(e.name)
                except OSError:
                    pass
        except OSError:
            pass
        dirs.sort(key=str.lower)
        up = os.path.dirname(p)
        parent = up if up != p else (self.DRIVES if win else None)      # корень диска Windows -> список дисков
        return {"path": p, "parent": parent, "dirs": dirs, "windows": win,
                "home": os.path.expanduser("~"), "writable": os.access(p, os.W_OK)}

    def fs_mkdir(self, parent, name):
        name = name.strip()
        if not name or "/" in name or "\\" in name or name in (".", "..") or (os.name == "nt" and any(c in name for c in ':*?"<>|')):
            raise ValueError("недопустимое имя папки")
        p = os.path.join(os.path.abspath(os.path.expanduser(parent)), name)
        os.makedirs(p, exist_ok=True)
        return self.fs_list(p)

    # ---------- настройки ----------
    LIVE_LIMITER = ("rps_max",)

    # Группы страницы настроек: порядок групп и порядок полей внутри группы. Не названное здесь попадает в «Прочее».
    SETTING_GROUPS = (
        ("Папки и место", ("mirror_root", "archive_root", "min_free_gb", "win_long_paths")),
        ("Скачивание и обход облака", ("download_workers", "scan_workers", "rps_max", "poll_seconds", "full_scan_hours",
                                       "fast_recent", "fail_attempts", "fail_retry_hours")),
        ("Выбор папок и удаления", ("selection_compact", "on_unselect", "on_remote_delete", "max_delete")),
        ("Архив удалённого", ("archive_scan", "archive_hash_mbps", "archive_warn_files", "archive_keep_days")),
        ("Файлы, уже лежащие на устройстве", ("adopt_fast", "adopt_local", "adopt_local_hours", "adopt_hash_mbps")),
        ("Выгрузка на Диск", ("upload_enabled", "upload_instant", "upload_empty_dirs", "upload_drop_empty_dirs", "conflict_rule", "name_collision", "cloud_copies_keep_days", "upload_resume", "max_upload",
                              "max_upload_delete", "trash_poll_minutes")),
        ("Вход в Яндекс", ("oauth_use_secret",)),
        ("Обновление", ("update_check", "update_check_minutes", "update_auto")),
        ("Обновление через Portainer (Docker)", ("update_portainer_url", "update_portainer_token", "update_portainer_stack",
                                                 "update_portainer_ca", "update_portainer_insecure", "update_webhook")),
        ("Веб-интерфейс", ("web_host", "web_port", "web_user", "web_password")),
        ("Веб-интерфейс: HTTPS", ("web_tls_cert", "web_tls_key", "web_require_tls")),
    )

    NO_CYCLE_SETTINGS = frozenset(k for g, keys in SETTING_GROUPS
                                  if g.startswith(("Обновление", "Веб-интерфейс")) for k in keys)

    def settings(self):
        docker = os.path.exists("/.dockerenv")
        env = [k for k, *_ in cfgmod.EDITABLE if os.environ.get("YDSYNC_" + k.upper())]
        meta = []
        for key, kind, label, restart, hint in cfgmod.EDITABLE:
            locked = docker and key in ("mirror_root", "archive_root")
            m = {"key": key, "kind": kind, "label": label, "restart": restart, "hint": hint,
                 "value": "" if kind == "secret" else self.cfg[key]}
            if kind == "secret":
                m["set"] = bool(self.cfg[key])
            if locked:
                m["locked"] = ("Контейнер Docker: путь внутри контейнера, место на NAS задаётся ключом -v "
                               "в docker run.")
            if kind == "path" and not locked:
                m["pick"] = True
            if key in ("web_tls_cert", "web_tls_key"):
                m["tls"] = "cert" if key == "web_tls_cert" else "key"
            if key in env:
                m["locked"] = "Задано переменной окружения YDSYNC_" + key.upper()
            meta.append(m)
        where = {k: (gi, fi) for gi, (_, keys) in enumerate(self.SETTING_GROUPS) for fi, k in enumerate(keys)}
        for m in meta:
            gi, fi = where.get(str(m["key"]), (len(self.SETTING_GROUPS), 0))
            m["group"] = self.SETTING_GROUPS[gi][0] if gi < len(self.SETTING_GROUPS) else "Прочее"
            m["_o"] = (gi, fi)
        meta.sort(key=lambda m: m.pop("_o"))
        return {"config_path": self.config_path, "fields": meta,
                "writable": os.access(self.config_path, os.W_OK) or
                            (not os.path.exists(self.config_path) and
                             os.access(os.path.dirname(self.config_path) or ".", os.W_OK))}

    def save_settings(self, values, mirror_action=None):
        kinds = {k: (kind, restart) for k, kind, _, restart, _ in cfgmod.EDITABLE}
        changes, restart = {}, []
        for k, v in values.items():
            if k not in kinds:
                raise ValueError("неизвестный параметр " + k)
            kind, needs = kinds[k]
            if kind == "secret" and v == "":
                continue
            v = cfgmod.coerce(kind, v)
            if v != self.cfg.get(k):
                changes[k] = v
                if needs:
                    restart.append(k)
        if not changes:
            return {"changed": [], "restart_required": []}
        moving = False
        if "mirror_root" in changes:
            if mirror_action not in ("move", "keep"):
                raise ValueError("для смены папки зеркала нужен выбор: перенести содержимое или нет (mirror_action)")
            if mirror_action == "move":
                mover.check(self.cfg["mirror_root"], changes["mirror_root"])     # ошибки до любых изменений
                moving = True
        new_mirror = changes.pop("mirror_root") if moving else None
        if new_mirror:
            restart.remove("mirror_root")
        if changes:
            cfgmod.update_file(self.config_path, changes)
        for k, v in changes.items():
            if k not in restart:
                self.cfg[k] = v
        if "rps_max" in changes:
            self.api.limiter.hi = changes["rps_max"]
            self.api.limiter.rate = min(self.api.limiter.rate, changes["rps_max"])
        log.info("веб: изменены настройки: %s", ", ".join(sorted(changes)))
        if moving:
            self.start_move(new_mirror)
        elif any(k not in self.NO_CYCLE_SETTINGS for k in changes):
            self.eng.request_cycle()                # на синхронизацию не влияют только обновление и веб-интерфейс
        return {"changed": sorted(list(changes) + (["mirror_root"] if moving else [])),
                "restart_required": sorted(restart), "moving": moving}

    # ---------- перенос папки зеркала ----------
    def start_move(self, new):
        eng = self.eng
        if eng.move_state and eng.move_state.get("state") == "running":
            raise ValueError("перенос уже идёт")
        eng.move_state = {"state": "running", "done": 0, "total": 0, "mode": "", "msg": "", "to": new}
        threading.Thread(target=self._move_job, args=(self.cfg["mirror_root"], new), daemon=True,
                         name="move").start()

    def _move_job(self, old, new):
        eng, st = self.eng, self.eng.move_state
        eng.paused = True
        eng.request_cycle()
        deadline = time.time() + 900
        while eng.in_cycle and time.time() < deadline:
            time.sleep(0.2)
        try:
            log.info("перенос папки зеркала: %s -> %s", old, new)
            mover.move(old, new, st, self.cfg["min_free_gb"] * (1 << 30))
            cfgmod.update_file(self.config_path, {"mirror_root": new})
            st["state"] = "done"
            log.warning("перенос завершён (%s), перезапуск демона", st.get("mode"))
            threading.Timer(1.0, self.restart_fn).start()
        except Exception as e:
            st["state"], st["msg"] = "error", str(e)
            log.error("перенос не удался: %s", e)
            eng.paused = False
            eng.wake.set()

    # ---------- привязки: облачная папка хранится в другом месте на устройстве ----------
    def places_view(self):
        eng = self.eng
        out = []
        for k, v in sorted(eng.places.items()):
            out.append({"path": k, "dir": v, "online": os.path.isdir(v)})
        return {"items": out, "state": eng.places_state}

    def _check_place(self, path, d, cur=None):
        eng = self.eng
        d = (d or "").strip()
        if not d or not os.path.isabs(d):
            raise ValueError("нужен полный путь к существующей папке")
        d = os.path.abspath(d)
        if not os.path.isdir(d):
            raise ValueError("папки нет: %s (программа сама её не создаёт, создай и смонтируй заранее)" % d)
        nd = os.path.normcase(d)                                  # Windows: регистр не важен

        def overlap(other):
            no = os.path.normcase(other)
            return nd == no or nd.startswith(no + os.sep) or no.startswith(nd + os.sep)
        for name, other in (("зеркала", eng.root), ("архива", eng.archive_root)):
            if overlap(other):
                raise ValueError("папка не должна пересекаться с папкой %s (%s)" % (name, other))
        for k, v in eng.places.items():
            if k != cur and overlap(v):
                raise ValueError("папка пересекается с привязкой «%s» (%s)" % (k, v))
        probe = os.path.join(d, ".ydsync-write-test.%d.%d" % (os.getpid(), threading.get_ident()))
        try:
            try:
                with open(probe, "w") as f:
                    f.write("x")
            finally:
                try:
                    os.remove(probe)
                except OSError:
                    pass
        except OSError as e:
            raise ValueError("в папку нельзя писать: %s" % e)
        return d

    def places_set(self, path, d, move=True):
        eng = self.eng
        p = norm(path)
        if p == "/":
            raise ValueError("корень нельзя привязать: для него есть «Папка зеркала» в настройках")
        node = eng.node(p)
        if not node or node["type"] != "dir":
            raise ValueError("в облаке нет такой папки")
        d = self._check_place(p, d, cur=p)
        old = eng.places.get(p)
        if old == d:
            raise ValueError("уже привязана к этой папке")
        self._places_job("set", p, d, move)

    def places_remove(self, path, move=True):
        p = norm(path)
        if p not in self.eng.places:
            raise ValueError("такой привязки нет")
        self._places_job("remove", p, None, move)

    def _places_job(self, action, p, d, move):
        eng = self.eng
        if eng.places_state and eng.places_state.get("state") == "running":
            raise ValueError("идёт перенос файлов привязки, дождись окончания")
        eng.places_state = {"state": "running", "action": action, "path": p, "dir": d, "done": 0, "total": 0, "mode": "",
                            "msg": ""}
        threading.Thread(target=self._places_run, args=(action, p, d, move), daemon=True, name="places").start()

    def _places_run(self, action, p, d, move):
        eng, st = self.eng, self.eng.places_state
        eng.paused = True
        eng.interrupt.set()
        eng.request_cycle()
        deadline = time.time() + 900
        while eng.in_cycle and time.time() < deadline:
            time.sleep(0.2)
        try:
            src = eng.local_path(p)                                        # где папка лежит сейчас (привязка или зеркало)
            min_free = self.cfg["min_free_gb"] * (1 << 30)
            if action == "set":
                if move and os.path.isdir(src):
                    log.info("привязка %s: перенос %s -> %s", p, src, d)
                    mover.move_contents(src, d, st, min_free)
                    if src not in eng.local_roots():
                        try:
                            os.rmdir(src)                                  # пустая прежняя папка в зеркале
                            eng.prune(os.path.dirname(src))
                        except OSError:
                            pass
            elif move:                                                     # вернуть в зеркало (или в охватывающую привязку)
                saved = eng.places
                eng._set_places({k: v for k, v in saved.items() if k != p})
                try:
                    back = eng.local_path(p)
                finally:
                    eng._set_places(saved)
                os.makedirs(back, exist_ok=True)
                log.info("привязка %s снята: перенос %s -> %s", p, src, back)
                mover.move_contents(src, back, st, min_free)
            places = dict(eng.places)
            if action == "set":
                places[p] = d
            else:
                places.pop(p, None)
            eng.set_places(places)
            eng.scanned.discard(p)
            eng.restart_watch()
            st["state"] = "done"
            log.warning("привязки: %s %s", "задана" if action == "set" else "снята", p)
        except Exception as e:
            st["state"], st["msg"] = "error", str(e)
            log.error("привязка %s не удалась: %s", p, e)
        finally:
            eng.paused = False
            eng.interrupt.clear()
            eng.request_cycle(full=True)
            eng.wake.set()

    # ---------- открытие файлов (двойной клик) ----------
    def open_start(self, path):
        p = norm(path)
        if p == "/":
            raise ValueError("нужен путь к файлу")
        with self.lock:
            now = time.time()
            for k in [k for k, j in self.jobs.items() if j["state"] != "running" and now - j["t"] > 3600]:
                self.jobs.pop(k)
            for j in self.jobs.values():
                if j["path"] == p and j["state"] == "running":
                    return j["id"]
            if sum(1 for j in self.jobs.values() if j["state"] == "running") >= 3:
                raise ValueError("уже идёт 3 скачивания, дождись или отмени")
            job = {"id": uuid.uuid4().hex[:8], "path": p, "name": posixpath.basename(p), "state": "running",
                   "size": 0, "done": 0, "error": "", "local": None, "t": now, "cancel": threading.Event()}
            self.jobs[job["id"]] = job
        threading.Thread(target=self._open_job, args=(job,), daemon=True, name="open").start()
        return job["id"]

    def _open_job(self, job):
        try:
            job["local"] = self.eng.fetch_for_open(job["path"], job)
            job["state"] = "done"
        except Cancelled:
            job["state"] = "cancelled"
        except Exception as e:
            job["state"], job["error"] = "error", str(e)
            log.warning("открытие %s: %s", job["path"], e)
        job["t"] = time.time()

    def jobs_view(self):
        return [{k: v for k, v in j.items() if k != "cancel"} for j in self.jobs.values()]

    def job_cancel(self, jid):
        j = self.jobs.get(jid)
        if not j:
            raise KeyError(jid)
        j["cancel"].set()

    # ---------- вход в Яндекс ----------
    def whoami(self):
        now = time.time()
        tok = self.api.token
        if self._who[1] == tok and now - self._who[0] < 120:
            return self._who[2]
        login = None
        if tok:
            try:
                login = self.api._get_json(self.api.base + "?fields=user.login")["user"]["login"]
            except Exception:
                login = None
        self._who = (now, tok, login)
        return login

    def auth_info(self):
        i = self.api.store.info()
        i["login"] = self.whoami() if i["source"] != "none" else None
        i["flow"] = self.auth_state
        i.pop("expires_at", None) if not i.get("expires_at") else None
        return i

    def auth_start(self):
        store = self.api.store
        try:
            if not store.app()[1]:                  # без пароля приложения Яндекс не даёт вход по коду устройства
                raise AuthError("нет пароля приложения")
            js = store.device_start()               # как в родном клиенте: ссылка + код на странице Яндекса
        except AuthError as e:
            if "нужен ClientID" in str(e):
                raise
            log.warning("вход по коду устройства не вышел (%s), пробую ссылку с кодом подтверждения", e)
            url, self._verifier = store.pkce_start()
            self.auth_state = {"state": "pending", "mode": "code", "url": url}
            return self.auth_state
        self.auth_state = {"state": "pending", "mode": "device", "user_code": js["user_code"],
                           "url": js.get("verification_url", "https://oauth.yandex.ru/device"),
                           "expires_in": js.get("expires_in", 300)}
        threading.Thread(target=self._auth_job, args=(js,), daemon=True, name="auth").start()
        return self.auth_state

    def auth_code(self, code):
        if not getattr(self, "_verifier", None):
            raise ValueError("сначала нажми «Войти»")
        try:
            self.api.store.pkce_finish(code, self._verifier)
        except AuthError as e:
            self.auth_state = {"state": "error", "msg": str(e)}
            raise
        self._verifier = None
        self._who = (0.0, "", None)
        self.eng.fatal = None
        self.eng.request_cycle()
        self.auth_state = {"state": "ok"}
        log.info("вход в Яндекс выполнен")

    def _auth_job(self, js):
        store = self.api.store
        interval = max(2, int(js.get("interval", 5)))
        deadline = time.time() + int(js.get("expires_in", 300))
        fails = 0
        while time.time() < deadline:
            time.sleep(interval)
            try:
                state, msg = store.device_poll(js["device_code"])
                fails = 0
            except AuthError as e:
                fails += 1
                state, msg = ("pending", "") if fails < 4 else ("error", str(e))
            if state == "ok":
                self._who = (0.0, "", None)
                self.eng.fatal = None
                self.eng.request_cycle()
                self.auth_state = {"state": "ok"}
                log.info("вход в Яндекс выполнен")
                return
            if state == "slow":
                interval += 5
            elif state == "error":
                self.auth_state = {"state": "error", "msg": msg}
                return
        self.auth_state = {"state": "error", "msg": "время ожидания вышло, запроси код заново (последний ответ Яндекса: %s)" % getattr(store, "last_poll_error", "-")}

    # ---------- состояние ----------
    def totals(self):
        now = time.time()
        if now - self._tot[0] > self.TOTALS_TTL and not self._tot_busy:
            self._tot_busy = True

            def work():
                try:
                    f0, b0 = self.eng.files_done, self.eng.bytes_done
                    st = self.eng.status()
                    self._tot = (time.time(), {
                        "f0": f0, "b0": b0,
                        "sel_files": st["выбрано файлов"], "sel_bytes": st["выбрано байт"],
                        "done_files": st["скачано файлов"], "done_bytes": st["скачано байт"],
                        "index_files": st["в индексе файлов"], "last_full": st["последний полный обход"]})
                except Exception:
                    log.exception("не удалось посчитать итоги")
                finally:
                    self._tot_busy = False
            threading.Thread(target=work, daemon=True).start()
        return self._tot[1]

    def cloud_space(self):
        """Занято/всего на Яндекс Диске. Обновляется в фоне не чаще раза в 10 минут, чтобы не задерживать ответ о состоянии."""
        now = time.time()
        if not getattr(self, "_cs_busy", False) and now - getattr(self, "_cs_at", 0.0) > 600:
            self._cs_busy = True
            self._cs_at = now

            def work():
                try:
                    d = self.api.disk_space()
                    self._cs = {"total": int(d.get("total_space") or 0), "used": int(d.get("used_space") or 0),
                                "trash": int(d.get("trash_size") or 0)}
                except Exception as e:
                    log.warning("место на Диске: %s", e)
                    self._cs_at = now - 540            # повтор через минуту
                finally:
                    self._cs_busy = False
            threading.Thread(target=work, daemon=True, name="cloud-space").start()
        return getattr(self, "_cs", None)

    def _disk_info(self):
        """Свободное место на разделах зеркала и архива (один раздел показывается один раз)."""
        out: list = []
        seen: dict = {}
        for key, path in ([("mirror", self.cfg.get("mirror_root")), ("archive", self.cfg.get("archive_root"))]
                          + [("place:" + k, v) for k, v in sorted(self.eng.places.items())]):
            if not path:
                continue
            r = _disk_free(path)
            if r is None:
                continue
            free, total, dev = r
            if dev in seen:
                seen[dev]["roles"].append(key)
                continue
            seen[dev] = {"roles": [key], "path": path, "free": free, "total": total}
            out.append(seen[dev])
        return {"items": out, "min_free": int(float(self.cfg.get("min_free_gb") or 0) * (1 << 30))}

    def _live_totals(self):
        """Итоги считаются раз в TTL; между пересчётами добавляем то, что скачано с момента снимка."""
        t = self.totals()
        if not t:
            return t
        t = dict(t)
        df = max(0, self.eng.files_done - t.pop("f0", 0))
        db_ = max(0, self.eng.bytes_done - t.pop("b0", 0))
        t["done_files"] = min(t["sel_files"], t["done_files"] + df)
        t["done_bytes"] = min(t["sel_bytes"], t["done_bytes"] + db_)
        return t

    def disk_version(self):
        """Версия, установленная на диске (после обновления пакета демон может ещё работать на старой)."""
        t, v = getattr(self, "_dv", (0.0, __version__))
        if time.time() - t > 30:
            try:
                with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "__init__.py"), encoding="utf-8") as f:
                    m = re.search(r'__version__\s*=\s*"([^"]+)"', f.read())
                v = m.group(1) if m else __version__
            except OSError:
                v = __version__
            self._dv = (time.time(), v)
        return v

    def reveal(self, path):
        """Показать файл или папку в файловом менеджере этого компьютера: папка пути берётся из зеркала, а для открытых из облака файлов из их кэша."""
        p = norm(path)
        if p == "/":
            lp = self.eng.local_path("/")
        else:
            lp = self.eng.local_path(p)
            if not os.path.lexists(lp):
                cp = self.eng.cache_path(p)
                lp = cp if os.path.lexists(cp) else lp
        err = _reveal.show(lp)
        if err:
            raise ValueError(err)

    def status(self):
        eng = self.eng
        now = time.time()
        sp = self._speed
        if sp and now - sp[-1][0] > 20:
            sp.clear()
        sp.append((now, eng.bytes_done, eng.files_done))
        while len(sp) > 2 and now - sp[1][0] > 15:
            sp.popleft()
        t0, b0, f0 = sp[0]
        dt = max(now - t0, 1e-6)
        with eng.stat_lock:
            items = [(k, v["size"], v["done"], v["t"], bool(v.get("up"))) for k, v in list(eng.active.items())]
        spd = self.__dict__.setdefault("_fspd", {})        # путь -> (время, байт, сглаженная скорость)
        active = []
        for k, size, done, t, up in items:
            tp, dp, sp_ = spd.get(k, (now, done, 0.0))
            if now - tp >= 1.0:
                inst = max(done - dp, 0) / (now - tp)
                sp_ = inst if sp_ == 0.0 else 0.6 * sp_ + 0.4 * inst
                spd[k] = (now, done, sp_)
            elif k not in spd:
                spd[k] = (now, done, 0.0)
            active.append({"path": k, "size": size, "done": done, "age": round(now - t, 1), "up": up,
                           "speed": int(sp_)})
        for k in [k for k in spd if k not in {a["path"] for a in active}]:
            del spd[k]
        active.sort(key=lambda a: -a["age"])
        st = self.api.stats
        return {
            "version": __version__, "boot": BOOT, "disk_version": self.disk_version(), "phase": eng.phase, "halted": eng.halted,
            "speed_bps": (eng.bytes_done - b0) / dt if len(sp) > 1 else 0.0,
            "files_per_s": (eng.files_done - f0) / dt if len(sp) > 1 else 0.0,
            "limit_rps": round(self.api.limiter.rate, 1),
            "errors_api": {"429": st["429"], "5xx": st["5xx"], "net": st["net"]},
            "errors": eng.errors, "on_unselect": self.cfg.get("on_unselect"), "fatal": eng.fatal, "blocked_delete": eng.blocked_delete, "held_remote": len(eng.held_remote()),
            "archive_alert": (lambda a: {"n": a[0], "limit": a[1], "keep_days": int(self.cfg.get("archive_keep_days") or 0)} if a else None)(eng.archive_alert()),
            "noup": self.db.noup_count(),
            "upload": {"enabled": bool(self.cfg.get("upload_enabled")), "pending": eng.up.pending,
                       "blocked_upload": eng.up.blocked_upload, "blocked_delete": eng.up.blocked_up_delete,
                       "confirming": eng.up.confirming, "namecol": self.db.namecol_count(),
                       "files": eng.up_files, "bytes": eng.up_bytes,
                       "watch": {"active": bool(eng.watcher and eng.watcher.active),
                                 "dirs": len(eng.watcher.wd) if eng.watcher else 0,
                                 "limit_hit": bool(eng.watcher and eng.watcher.limit_hit)}},
            "active": active[:60], "active_n": len(active), "prio": eng.prio_status(),
            "index_state": eng.index_state, "trash_busy": eng.trash_busy,
            "queue": dict(zip(("files", "bytes"), self.db.dlq_stats())),
            "failed": self.db.fail_count("/", int(self.cfg["fail_attempts"])),
            "scan_dirs": sorted(eng.scan_cur.values())[:6], "dirs_done": eng.dirs_done, "scan_files": eng.scan_files,
            "scan_left": (eng.scan_q.qsize() if eng.scan_q is not None else 0),
            "totals": self._live_totals(), "rules": len(self.sel.rules), "pins": len(eng.pins),
            "session_files": eng.files_done, "session_bytes": eng.bytes_done,
            "disk": self._disk_info(), "cloud": self.cloud_space(), "update": self.upd.view(),
            "move": eng.move_state, "places_state": eng.places_state, "no_login": self.api.store.info()["source"] == "none",
        }


def _disk_free(path):
    """(свободно, всего, устройство) раздела, на котором лежит path или ближайшая существующая папка выше."""
    p = os.path.abspath(path)
    for _ in range(64):
        if os.path.isdir(p):
            break
        up = os.path.dirname(p)
        if up == p:
            break
        p = up
    try:
        du = shutil.disk_usage(p)
        return du.free, du.total, os.stat(p).st_dev
    except OSError:
        return None


def make_handler(app, user, password):
    want = None
    if password:
        want = "Basic " + base64.b64encode(("%s:%s" % (user, password)).encode("utf-8")).decode()

    class H(BaseHTTPRequestHandler):
        server_version = "ydsync"
        timeout = 120            # без этого медленный или «зависший» клиент держит поток бесконечно (таймаут на каждую операцию чтения и записи)

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
            if not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _auth(self):
            if want is None:
                return True
            got = self.headers.get("Authorization", "")
            if hmac.compare_digest(got.encode("utf-8"), want.encode("utf-8")):
                return True
            if got:
                with AUTH_LOCK:         # одна общая очередь: параллельные попытки перебора не обходят паузу
                    time.sleep(1.0)     # неверный пароль: замедляем перебор
            self._send(401, {"error": "нужен вход"}, extra={"WWW-Authenticate": 'Basic realm="ydsync"'})
            return False

        def _file(self, p, attach):
            lp = app.eng.locate(p)
            if not lp:
                return self._send(404, {"error": "файла нет на диске: сначала открой его (двойной клик)"})
            return self._serve(lp, posixpath.basename(p), attach)

        def _trash_open(self, tpath):
            """Файл из корзины Диска: берём свежую ссылку и отдаём содержимое потоком (с диска он не читается)."""
            import urllib.request
            if not tpath.startswith("trash:/") or ".." in tpath.split("/"):
                return self._send(400, {"error": "path"})
            it = app.api.trash_find(tpath)
            if not it or it.get("type") != "file" or not it.get("file"):
                return self._send(404, {"error": "нет такого файла в корзине"})
            name = it.get("name") or "file"
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            attach = ctype in ACTIVE_TYPES or ctype.endswith(("+xml", "javascript"))
            try:
                r = urllib.request.urlopen(urllib.request.Request(it["file"]), timeout=60)
            except Exception as e:
                return self._send(502, {"error": "Яндекс не отдал файл: %s" % e})
            with r:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                if r.headers.get("Content-Length"):
                    self.send_header("Content-Length", r.headers["Content-Length"])
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Disposition", "%s; filename*=UTF-8''%s" % (
                    "attachment" if (attach or self.path.endswith("dl=1")) else "inline", quote(name)))
                self.end_headers()
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return

        def _serve(self, lp, name, attach):
            size = os.path.getsize(lp)
            start, end, code = 0, size - 1, 200
            rng = self.headers.get("Range", "")
            if rng.startswith("bytes=") and "," not in rng:
                a, _, b = rng[6:].partition("-")
                try:
                    if a == "":
                        start = max(0, size - int(b))
                    else:
                        start = int(a)
                        end = min(int(b), size - 1) if b else size - 1
                    if start > end or start >= size:
                        return self._send(416, {"error": "диапазон"}, extra={"Content-Range": "bytes */%d" % size})
                    code = 206
                except ValueError:
                    start, end, code = 0, size - 1, 200
            ctype = mimetypes.guess_type(lp)[0] or "application/octet-stream"
            if ctype in ACTIVE_TYPES or ctype.endswith(("+xml", "javascript")):
                attach = True           # активное содержимое (html, svg, js) не показываем в origin интерфейса
            name = quote(name)
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("X-Content-Type-Options", "nosniff")
            if code == 206:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            self.send_header("Content-Disposition",
                             "%s; filename*=UTF-8''%s" % ("attachment" if attach else "inline", name))
            self.end_headers()
            with open(lp, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(1 << 20, left))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    left -= len(chunk)

        def do_GET(self):
            app.api.limiter.tl.prio = True      # запросы из веб-интерфейса идут вне очереди фоновой загрузки
            if not self._auth():
                return
            u = urlparse(self.path)
            q = parse_qs(u.query)
            try:
                if u.path in ("/", "/index.html"):
                    with open(PAGE, "rb") as f:
                        return self._send(200, f.read(), "text/html; charset=utf-8")
                if u.path == "/api/tree":
                    return self._send(200, app.tree(norm(q.get("path", ["/"])[0])))
                if u.path == "/api/threads":
                    return self._send(200, app.threads())
                if u.path == "/api/failed":
                    return self._send(200, app.failed_list())
                if u.path == "/api/update":
                    return self._send(200, app.upd.view())
                if u.path == "/api/index_info":
                    return self._send(200, app.index_info())
                if u.path == "/api/status":
                    st = app.status()
                    st["reveal"] = _reveal.available() and self.client_address[0] in _reveal.LOCAL
                    return self._send(200, st)
                if u.path == "/api/monitor":
                    return self._send(200, app.mon.view())
                if u.path == "/api/settings":
                    return self._send(200, app.settings())
                if u.path == "/api/jobs":
                    return self._send(200, {"jobs": app.jobs_view()})
                if u.path == "/api/file":
                    return self._file(norm(q.get("path", ["/"])[0]), q.get("dl", ["0"])[0] == "1")
                if u.path == "/api/auth":
                    return self._send(200, app.auth_info())
                if u.path == "/api/empty":
                    return self._send(200, app.empty_view())
                if u.path == "/api/dupes":
                    return self._send(200, app.dupes_view())
                if u.path == "/api/public":
                    return self._send(200, app.public_view())
                if u.path == "/api/search":
                    return self._send(200, app.search(q.get("q", [""])[0]))
                if u.path == "/api/fs":
                    return self._send(200, app.fs_list(q.get("path", [""])[0]))
                if u.path == "/api/history":
                    return self._send(200, app.history(q.get("path", ["/"])[0]))
                if u.path == "/api/archive":
                    from . import archive
                    try:
                        d = archive.list_dir(app.eng, q.get("rel", [""])[0], fresh=q.get("fresh", [""])[0] == "1")
                        sc = app.eng.arch_scan
                        if sc:
                            d["scan"] = {k: sc.get(k) for k in ("state", "dirs", "files", "hashed", "cur")}
                        return self._send(200, d)
                    except ValueError as e:
                        return self._send(400, {"error": str(e)})
                if u.path == "/api/places":
                    return self._send(200, app.places_view())
                if u.path == "/api/trash":
                    return self._send(200, app.trash_list(q.get("path", ["trash:/"])[0], q.get("origin", [""])[0], int(q.get("offset", ["0"])[0] or 0)))
                if u.path == "/api/trash/open":
                    return self._trash_open(q.get("path", [""])[0])
                if u.path == "/api/archive/file":
                    from . import archive
                    try:
                        ap, parts = archive.safe_abs(app.eng, q.get("rel", [""])[0])
                    except ValueError as e:
                        return self._send(400, {"error": str(e)})
                    if len(parts) < 2 or not os.path.isfile(ap):
                        return self._send(404, {"error": "нет такого файла в архиве"})
                    return self._serve(ap, parts[-1], q.get("dl", ["0"])[0] == "1")
                if u.path in ("/api/trash/clear", "/api/archive/clear"):
                    return self._send(200, app.bg_state("trash_clear" if "trash" in u.path else "archive_clear"))
                if u.path == "/api/up_delete_list":
                    return self._send(200, app.up_delete_list())
                if u.path == "/api/held_remote_list":
                    return self._send(200, app.held_list())
                if u.path == "/api/blocked_delete":
                    return self._send(200, app.blocked_list())
                if u.path == "/api/namecol":
                    return self._send(200, app.namecol_list())
                if u.path == "/api/dlq":
                    return self._send(200, app.dl_queue())
                if u.path == "/api/pending_up":
                    return self._send(200, app.pending_up())
                if u.path == "/api/noup":
                    return self._send(200, app.noup_list())
                if u.path == "/api/trash_import":
                    return self._send(200, dict(app.eng.trash_imp))
                if u.path == "/api/log":
                    n = max(1, min(int(q.get("n", ["300"])[0]), 5000))
                    lines = app.ring.query(n, q.get("level", ["all"])[0], q.get("q", [""])[0][:200],
                                           q.get("quiet", ["0"])[0] == "1")
                    return self._send(200, {"lines": lines, "total": len(app.ring.buf), "errors": len(app.ring.errs)})
                self._send(404, {"error": "не найдено"})
            except KeyError:
                self._send(404, {"error": "папки нет в облаке"})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return                      # браузер закрыл соединение, не дождавшись ответа (перезагрузка страницы, смена вкладки)
            except Exception as e:
                if not app.eng.api.store.token():
                    return self._send(502, {"error": "нужен вход в Яндекс (вкладка «Аккаунт»)"})
                log.warning("веб GET %s: %s", self.path, e)
                self._send(502, {"error": str(e)})

        def do_POST(self):
            app.api.limiter.tl.prio = True
            if not self._auth():
                return
            if self.headers.get("X-YD") != "1":
                return self._send(403, {"error": "нет заголовка X-YD"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                path = urlparse(self.path).path
                if path == "/api/upload":                 # тело запроса: сами байты файла
                    qs = parse_qs(urlparse(self.path).query)
                    return self._send(200, app.upload(qs.get("path", ["/"])[0], qs.get("name", [""])[0],
                                                      self.rfile.read, n))
                if path == "/api/tls_upload":
                    qs = parse_qs(urlparse(self.path).query)
                    return self._send(200, app.tls_upload(qs.get("kind", [""])[0], self.rfile.read(min(n, app.TLS_MAX + 1))))
                if n > JSON_MAX:
                    self.rfile.read(min(n, 1 << 20))
                    return self._send(413, {"error": "запрос слишком большой (%d МБ): выбери меньше строк" % (n >> 20)})
                # весь запрос целиком: списки на тысячи путей (одинаковые файлы, выгрузка, удаление) раньше обрезались на 64 КБ
                # и падали с «Unterminated string»
                body = json.loads(self.rfile.read(n) or b"{}")
                if path == "/api/select":
                    app.select(body["path"], body["selected"])
                elif path == "/api/namecol_act":
                    if not isinstance(body.get("items"), list):
                        raise ValueError("items")
                    return self._send(200, app.namecol_act(body["items"]))
                elif path == "/api/up_delete_act":
                    up = app.eng.up
                    paths = [norm(x) for x in body["paths"]][:20000]
                    if body["action"] == "delete":
                        n = up.delete_selected(paths)
                    elif body["action"] == "restore":
                        n = up.restore_selected(paths)
                    else:
                        raise ValueError("action")
                    app.cache.clear()
                    return self._send(200, {"done": n})
                elif path == "/api/blocked_act":
                    return self._send(200, app.blocked_act(body["paths"], body["action"]))
                elif path == "/api/dlq/front":
                    return self._send(200, app.dl_front(body["paths"]))
                elif path == "/api/pin":
                    app.pin(body["path"], body["pinned"])
                elif path == "/api/rescan":
                    app.eng.request_cycle(full=True)
                elif path == "/api/settings":
                    return self._send(200, app.save_settings(body["values"], body.get("mirror_action")))
                elif path == "/api/reveal":
                    if not (_reveal.available() and self.client_address[0] in _reveal.LOCAL):
                        return self._send(403, {"error": "проводник можно открыть только на компьютере, где работает демон, из его окна"})
                    app.reveal(body["path"])
                elif path == "/api/open":
                    return self._send(200, {"id": app.open_start(body["path"])})
                elif path == "/api/jobs/cancel":
                    app.job_cancel(body["id"])
                elif path == "/api/auth/app":
                    app.api.store.set_app(body["client_id"], body.get("client_secret", ""))
                elif path == "/api/auth/code":
                    app.auth_code(body["code"])
                elif path == "/api/auth/start":
                    return self._send(200, app.auth_start())
                elif path == "/api/auth/logout":
                    app.api.store.logout()
                    app._who = (0.0, "", None)
                elif path == "/api/update/check":
                    return self._send(200, app.upd.check())
                elif path == "/api/update/install":
                    ok, msg = app.upd.install()
                    return self._send(200 if ok else 400, {"ok": ok, "msg": msg})
                elif path == "/api/places/set":
                    app.places_set(body["path"], body["dir"], bool(body.get("move", True)))
                elif path == "/api/places/remove":
                    app.places_remove(body["path"], bool(body.get("move", True)))
                elif path == "/api/dlq/purge":
                    return self._send(200, app.dlq_purge(body.get("paths") or []))
                elif path == "/api/noup_purge":
                    return self._send(200, app.noup_purge(body.get("paths") or []))
                elif path == "/api/noup_back":
                    self._send(200, app.noup_back(body.get("paths") or [], bool(body.get("all"))))
                    return
                elif path == "/api/halt":
                    app.eng.halt(True)
                elif path == "/api/resume":
                    app.eng.halt(False)
                elif path == "/api/restart":
                    self._send(200, {"ok": True})
                    log.warning("веб: перезапуск по запросу")
                    threading.Timer(0.5, app.restart_fn).start()
                    return
                elif path == "/api/confirm_delete":
                    app.eng.allow_big_delete()
                elif path == "/api/archive_ack":
                    app.eng.archive_ack()
                elif path == "/api/held_remote":
                    self._send(200, {"ok": True, "n": app.eng.apply_held_remote(
                        bool(body.get("delete")), [norm(x) for x in body["paths"][:5000]] if body.get("paths") is not None else None)})
                    return
                elif path == "/api/empty/scan":
                    app.empty_scan(bool(body.get("deep")), bool(body.get("excluded")))
                elif path == "/api/empty/stop":
                    app.empty_stop()
                elif path == "/api/public/refresh":
                    return self._send(200, app.public_refresh())
                elif path == "/api/public/unlink":
                    paths = body.get("paths")
                    if not isinstance(paths, list) or not paths:
                        raise ValueError("paths")
                    return self._send(200, app.public_unlink(paths[:200]))
                elif path == "/api/dupes/scan":
                    app.dupes_scan(body.get("min_mb", 1), bool(body.get("same_name")), bool(body.get("only_selected")),
                                   str(body.get("folder") or ""), bool(body.get("downloaded_only")))
                elif path == "/api/dupes/delete":
                    groups = body.get("groups")
                    if not isinstance(groups, list) or not groups or not all(isinstance(g, dict) for g in groups):
                        raise ValueError("groups")
                    return self._send(200, app.dupes_delete(groups[:3000]))
                elif path == "/api/empty/delete_start":
                    paths = body.get("paths")
                    if not isinstance(paths, list) or not paths:
                        raise ValueError("paths")
                    return self._send(200, app.empty_delete_start(paths[:5000]))
                elif path == "/api/empty/delete":
                    paths = body.get("paths")
                    if not isinstance(paths, list) or not paths:
                        raise ValueError("paths")
                    return self._send(200, app.empty_delete(paths[:2000]))
                elif path == "/api/index_all":
                    if body.get("stop"):
                        app.eng.stop_index_all()
                    else:
                        app.eng.request_index_all()
                elif path == "/api/archive/restore" or path == "/api/archive/purge":
                    from . import archive
                    rels = body.get("rels")
                    if not isinstance(rels, list) or not rels:
                        raise ValueError("rels")
                    rels = [str(x) for x in rels[:500]]
                    if path.endswith("restore"):
                        res = archive.restore(app.eng, rels)
                        app.cache.clear()
                    else:
                        res = archive.purge(app.eng, rels)
                    return self._send(200, res)
                elif path == "/api/archive/clean":
                    eng = app.eng
                    days = int(app.cfg.get("archive_keep_days") or 0)
                    if body.get("dry"):
                        return self._send(200, {"days": days, "folders": [n for n, _ in eng.archive_expired()]})
                    n = eng.clean_archive(force=True)
                    app.cache.clear()
                    return self._send(200, {"days": days, "removed": n, "empty": eng.pruned_empty})
                elif path == "/api/trash_import":
                    from . import trashsync
                    act = str(body.get("action", ""))
                    if act == "stop":
                        trashsync.stop(app.eng)
                        return self._send(200, {"ok": True})
                    if act not in ("scan", "download"):
                        raise ValueError("action")
                    return self._send(200, {"ok": trashsync.start(app.eng, act)})
                elif path == "/api/trash/clear" or path == "/api/archive/clear":
                    if body.get("confirm") != "ОЧИСТИТЬ":
                        raise ValueError("confirm")
                    ok = app.trash_clear_all() if path.startswith("/api/trash") else app.archive_clear_all()
                    return self._send(200, {"ok": ok})
                elif path == "/api/trash/restore" or path == "/api/trash/purge":
                    ids = body.get("ids")
                    if not isinstance(ids, list) or not ids:
                        raise ValueError("ids")
                    return self._send(200, app.trash_act(path.rsplit("/", 1)[1], ids[:200]))
                elif path == "/api/fs/mkdir":
                    if want is None and self.client_address[0] not in ("127.0.0.1", "::1"):
                        return self._send(403, {"error": "без пароля создавать папки можно только с этого компьютера"})
                    return self._send(200, app.fs_mkdir(str(body.get("parent", "")), str(body.get("name", ""))))
                elif path == "/api/unlink":
                    paths = body.get("paths")
                    if not isinstance(paths, list) or not paths:
                        raise ValueError("paths")
                    return self._send(200, app.unlink([str(x) for x in paths[:200]]))
                elif path == "/api/mkdir":
                    return self._send(200, app.mkdir(str(body.get("parent", "/")), str(body.get("name", ""))))
                elif path == "/api/rename":
                    return self._send(200, app.rename(str(body.get("path", "")), str(body.get("name", ""))))
                elif path == "/api/paste":
                    paths = body.get("paths")
                    if not isinstance(paths, list) or not paths:
                        raise ValueError("paths")
                    return self._send(200, app.paste(str(body.get("mode", "")), paths[:200], str(body.get("dest", "/"))))
                elif path == "/api/link":
                    return self._send(200, app.link(str(body.get("path", ""))))
                elif path == "/api/retry":
                    paths = body.get("paths")
                    if not isinstance(paths, list) or not paths:
                        raise ValueError("paths")
                    return self._send(200, app.retry(paths[:200]))
                elif path == "/api/reread":
                    return self._send(200, app.reread(str(body.get("path", ""))))
                elif path == "/api/download":
                    paths = body.get("paths")
                    if not isinstance(paths, list) or not paths:
                        raise ValueError("paths")
                    return self._send(200, app.download(paths[:200]))
                elif path == "/api/remove":
                    paths = body.get("paths")
                    if not isinstance(paths, list) or not paths:
                        raise ValueError("paths")
                    return self._send(200, app.remove(paths[:200]))
                elif path == "/api/pending_act":
                    paths = body.get("paths")
                    if not isinstance(paths, list) or not paths:
                        raise ValueError("paths")
                    return self._send(200, app.pending_act([str(x) for x in paths], body.get("action")))
                elif path == "/api/up_confirm":
                    what = body.get("what")
                    if what == "upload":
                        app.eng.up.confirm_upload()
                    elif what == "delete":
                        app.eng.up.confirm_delete()
                    elif what == "restore":
                        app.eng.up.restore_held()
                    else:
                        raise ValueError("what")
                else:
                    return self._send(404, {"error": "не найдено"})
                self._send(200, {"ok": True})
            except AuthError as e:
                self._send(400, {"error": str(e)})
            except (KeyError, ValueError) as e:
                self._send(400, {"error": "неверный запрос: %s" % e})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
            except Exception as e:
                log.warning("веб POST %s: %s", self.path, e)
                self._send(500, {"error": str(e)})

    return H


class _Limited(ThreadingHTTPServer):
    """Не больше max_conn одновременных соединений (поток на соединение): остальные ждут до 5 с, потом получают 503."""
    max_conn = 128
    queue_wait = 5.0

    def process_request(self, request, client_address):
        slots = self.__dict__.setdefault("_slots", threading.BoundedSemaphore(int(self.max_conn)))
        if not slots.acquire(timeout=self.queue_wait):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nRetry-After: 5\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.__dict__["_slots"].release()


class _TlsServer(_Limited):
    """HTTPS: рукопожатие делается в потоке запроса (медленный или битый клиент не задерживает приём остальных)."""
    ctx: Any = None

    def finish_request(self, request, client_address):
        try:
            request.settimeout(15)
            if request.recv(1, socket.MSG_PEEK) not in (b"\x16", b""):       # не TLS (не ClientHello): открыли по http://
                self._redirect_to_https(request)  # type: ignore[attr-defined]
                return
            tls = self.ctx.wrap_socket(request, server_side=True)
            tls.settimeout(None)
        except (ssl.SSLError, OSError):
            return
        try:
            super().finish_request(tls, client_address)
        finally:
            try:
                tls.close()
            except OSError:
                pass


def _redirect_to_https(self, sock):
    """Обычный HTTP-запрос на порт HTTPS: отвечаем перенаправлением на тот же адрес по https://."""
    data = b""
    while b"\r\n\r\n" not in data and len(data) < 16384:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    head = data.split(b"\r\n\r\n", 1)[0].decode("latin-1")
    lines = head.split("\r\n")
    parts = lines[0].split(" ")
    method, target = (parts[0], parts[1]) if len(parts) >= 2 else ("GET", "/")
    host = ""
    for ln in lines[1:]:
        if ln.lower().startswith("host:"):
            host = ln[5:].strip()
    if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]{1,255}", host):
        host = "%s:%d" % (self.server_address[0] if self.server_address[0] not in ("0.0.0.0", "::") else "localhost",
                          self.server_address[1])
    if not target.startswith("/") or any(c in target for c in "\r\n \x00"):
        target = "/"
    code = "301 Moved Permanently" if method in ("GET", "HEAD") else "308 Permanent Redirect"
    sock.sendall(("HTTP/1.1 %s\r\nLocation: https://%s%s\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                  % (code, host, target)).encode("latin-1"))


setattr(_TlsServer, "_redirect_to_https", _redirect_to_https)


def _tls_context(cfg):
    """Контекст HTTPS из web_tls_cert/web_tls_key; None, если не задан. Ошибка файлов — исключение."""
    cert, key = str(cfg.get("web_tls_cert") or ""), str(cfg.get("web_tls_key") or "")
    if not cert and not key:
        return None
    if not (cert and key):
        raise ValueError("для HTTPS нужны оба параметра: web_tls_cert и web_tls_key")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx


def start(cfg, eng, db, sel, api):
    sys.setswitchinterval(0.001)       # меньше ожидание GIL у потоков, которых много и которые часто засыпают на вводе-выводе
    app = App(cfg, eng, db, sel, api)
    app.mon.start()
    host, port = cfg["web_host"], int(cfg["web_port"])
    pw = cfg["web_password"]
    if host not in ("127.0.0.1", "localhost", "::1") and not pw:
        log.warning("веб-интерфейс открыт в сеть (%s) без пароля: задай web_password в config.toml", host)
    scheme, cls, ctx = "http", _Limited, None
    try:
        ctx = _tls_context(cfg)
    except (OSError, ssl.SSLError, ValueError) as e:
        # без HTTPS пароль пошёл бы открытым текстом: в сеть не открываемся, остаётся только эта машина
        log.error("HTTPS не включён (%s): веб-интерфейс только на 127.0.0.1 по http", e)
        host = "127.0.0.1"
    if not ctx and host not in ("127.0.0.1", "localhost", "::1"):
        if cfg.get("web_require_tls"):
            log.error("web_require_tls: HTTPS не настроен, веб-интерфейс только на 127.0.0.1 (сетевой http запрещён настройкой)")
            host = "127.0.0.1"
        else:
            log.warning("веб-интерфейс в сети (%s) по http: пароль идёт открытым текстом. Настрой HTTPS (web_tls_cert, web_tls_key) "
                        "или включи web_require_tls", host)
    if ctx:
        scheme, cls = "https", _TlsServer
    srv = cls((host, port), make_handler(app, cfg["web_user"], pw))
    srv.max_conn = int(cfg.get("web_max_connections") or 128)
    if ctx:
        setattr(srv, "ctx", ctx)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True, name="web").start()
    log.info("веб-интерфейс: %s://%s:%d/", scheme, host, port)
    return srv, app
