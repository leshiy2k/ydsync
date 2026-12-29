"""Панель мониторинга: история скорости и очередей, ошибки по дням, размеры баз. Данные только в памяти (с запуска демона)."""
import collections
import json
import logging
import os
import threading
import time
import weakref

STEP = 60           # секунд между замерами
KEEP = 1440         # замеров в памяти (сутки)
DAYS = 14           # дней со счётчиком ошибок


class _Counter(logging.Handler):
    """Считает предупреждения и ошибки по местным суткам."""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.days: collections.OrderedDict = collections.OrderedDict()      # "ГГГГ-ММ-ДД" -> [предупреждений, ошибок]
        self.last: collections.deque = collections.deque(maxlen=15)         # последние предупреждения и ошибки с текстом
        self.lk = threading.Lock()

    def emit(self, rec):
        try:
            d = time.strftime("%Y-%m-%d", time.localtime(rec.created))
            with self.lk:
                v = self.days.setdefault(d, [0, 0])
                v[1 if rec.levelno >= logging.ERROR else 0] += 1
                self.last.append({"t": int(rec.created), "lvl": "ошибка" if rec.levelno >= logging.ERROR else "предупр.",
                                  "msg": rec.getMessage()[:300]})
                while len(self.days) > DAYS:
                    self.days.popitem(last=False)
        except Exception:
            pass


class Monitor:
    def __init__(self, app):
        self._app = weakref.ref(app)        # поток замеров не должен держать приложение (и открытые базы) живым
        self.samples: collections.deque = collections.deque(maxlen=KEEP)
        self.counter = _Counter()
        self.started = time.time()
        self._last = None
        self._stop = threading.Event()
        logging.getLogger("ydsync").addHandler(self.counter)

    @property
    def app(self):
        a = self._app()
        if a is None:
            raise ReferenceError("приложение закрыто")
        return a

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="monitor").start()

    def stop(self):
        self._stop.set()
        logging.getLogger("ydsync").removeHandler(self.counter)

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.sample()
            except ReferenceError:
                self.stop()
                return
            except Exception:
                logging.getLogger("ydsync").debug("замер мониторинга не удался", exc_info=True)
            self._stop.wait(STEP)

    def sample(self, now=None):
        """Один замер: скорости считаются по приращению счётчиков с прошлого замера."""
        eng = self.app.eng
        now = now or time.time()
        with eng.stat_lock:
            dl = eng.bytes_done + sum(a.get("done", 0) for a in eng.active.values() if not a.get("up"))
            up = eng.up_bytes
        free = [d["free"] for d in self.app._disk_info()["items"]]
        q = self.app.db.dlq_stats()
        prev = self._last
        self._last = (now, dl, up)
        if prev is None or now <= prev[0]:
            return None
        dt = now - prev[0]
        s = {"t": int(now), "dl": max(0.0, (dl - prev[1]) / dt), "up": max(0.0, (up - prev[2]) / dt),
             "qf": q[0], "qb": q[1], "upq": sum(eng.up.pending.values()), "free": min(free) if free else None}
        self.samples.append(s)
        return s

    def view(self):
        app, eng = self.app, self.app.eng
        with self.counter.lk:
            days = [{"day": k, "warn": v[0], "err": v[1]} for k, v in reversed(self.counter.days.items())]
            recent = list(reversed(self.counter.last))
        files = []
        for nm, p in (("cloud.db", app.db.path), ("state.db", app.db.state_path), ("events.db", app.db.events_path)):
            row = {"name": nm, "size": 0, "wal": 0}
            try:
                row["size"] = os.path.getsize(p)
            except OSError:
                pass
            try:
                row["wal"] = os.path.getsize(p + "-wal")
            except OSError:
                pass
            files.append(row)
        try:
            lf = float(app.db.meta_get("last_full", 0) or 0)
        except (TypeError, ValueError):
            lf = 0.0
        cfg = app.cfg
        try:
            attempts = list(reversed(json.loads(app.db.meta_get("full_attempts") or "[]")))
        except (TypeError, ValueError):
            attempts = []
        return {"recent": recent, "full_attempts": attempts, "samples": list(self.samples), "step": STEP, "since": int(self.started), "errors_by_day": days,
                "db": files, "disk": app._disk_info(),
                "scan": {"last_full": lf, "every_h": int(cfg.get("full_scan_hours") or 0), "phase": eng.phase,
                         "dirs_done": eng.dirs_done, "scan_files": eng.scan_files},
                "failed": app.db.fail_count("/", int(cfg["fail_attempts"])),
                "api": dict(app.api.stats), "limit_rps": round(app.api.limiter.rate, 1)}
