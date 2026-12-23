"""Мгновенное обнаружение изменений в зеркале: inotify на Linux (без внешних пакетов, ctypes),
на Windows и macOS пакет watchdog (ReadDirectoryChangesW, FSEvents).

Наблюдатель вешается на все папки зеркала. События копятся по папкам; когда в папке тихо
(quiet секунд) или с первого события прошло max_wait, папка отдаётся выгрузчику для точечной проверки.
Если лимит inotify исчерпан или очередь переполнилась, остаётся обычный периодический обход.
"""
import ctypes
import ctypes.util
import errno
import logging
import os
import select
import struct
import sys
import threading
import time

from .uploader import skip_name

log = logging.getLogger("ydsync.watch")

IN_MODIFY, IN_ATTRIB = 0x2, 0x4
IN_CLOSE_WRITE = 0x8
IN_MOVED_FROM, IN_MOVED_TO, IN_CREATE, IN_DELETE = 0x40, 0x80, 0x100, 0x200
IN_DELETE_SELF, IN_MOVE_SELF = 0x400, 0x800
IN_Q_OVERFLOW, IN_IGNORED, IN_ISDIR = 0x4000, 0x8000, 0x40000000
IN_ONLYDIR, IN_EXCL_UNLINK = 0x01000000, 0x04000000
MASK = (IN_CLOSE_WRITE | IN_MOVED_FROM | IN_MOVED_TO | IN_CREATE | IN_DELETE |
        IN_DELETE_SELF | IN_MOVE_SELF | IN_ONLYDIR | IN_EXCL_UNLINK)
HDR = struct.Struct("iIII")


class Watcher:
    def __init__(self, eng, quiet=5.0, max_wait=60.0):
        self.eng = eng
        self.quiet, self.max_wait = quiet, max_wait
        self.fd = -1
        self.wd = {}                      # wd -> локальный путь папки
        self.dirty = {}                   # локальная папка -> (первое событие, последнее событие)
        self.lock = threading.Lock()
        self.stop_ev = threading.Event()
        self.thread = None
        self.limit_hit = False
        self.active = False
        self.observer = None

    # ---------- watchdog (Windows, macOS) ----------
    def _start_watchdog(self):
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except ImportError:
            log.warning("пакет watchdog не установлен: слежение за папками выключено, остаётся обход раз в %d мин "
                        "(pip install watchdog)", self.eng.cfg["upload_scan_minutes"])
            return False
        w = self

        def make_handler(root):
            class H(FileSystemEventHandler):
                def on_any_event(self, ev):
                    if ev.event_type == "opened" or ev.event_type == "closed_no_write":
                        return
                    paths = [ev.src_path] + ([ev.dest_path] if getattr(ev, "dest_path", "") else [])
                    for pth in paths:
                        pth = os.fsdecode(pth)
                        rel = os.path.relpath(pth, root)
                        if rel.startswith("..") or any(skip_name(x) for x in rel.split(os.sep) if x != "."):
                            continue
                        d = os.path.dirname(pth)
                        w.mark(d)
                        if ev.is_directory and ev.event_type in ("created", "moved"):
                            w.mark(pth)           # новая папка: её содержимое тоже проверить
            return H()

        root = self.eng.root
        try:
            self.observer = Observer()
            for r in self.eng.local_roots():          # зеркало и папки привязок
                if os.path.isdir(r):
                    self.observer.schedule(make_handler(r), r, recursive=True)
            self.observer.daemon = True
            self.observer.start()
        except Exception as e:
            log.warning("watchdog не запустился (%s): остаётся обычный обход", e)
            self.observer = None
            return False
        self.active = True
        log.info("watchdog: слежу за зеркалом %s", root)
        return True

    # ---------- жизненный цикл ----------
    def start(self):
        if not sys.platform.startswith("linux"):
            return self._start_watchdog()
        try:
            libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
            self.libc = libc
            self.fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        except (OSError, AttributeError) as e:
            log.warning("inotify недоступен (%s): остаётся обход раз в %d мин", e, self.eng.cfg["upload_scan_minutes"])
            return False
        if self.fd < 0:
            log.warning("inotify_init не удался (errno %d): остаётся обычный обход", ctypes.get_errno())
            return False
        self.stop_ev.clear()
        self.thread = threading.Thread(target=self.run, name="inotify", daemon=True)
        self.thread.start()
        return True

    def stop(self):
        self.stop_ev.set()
        self.active = False
        if self.observer is not None:
            try:
                self.observer.stop()
                self.observer.join(3)
            except Exception:
                pass
            self.observer = None
        if self.thread:
            self.thread.join(3)
        if self.fd >= 0:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = -1
        self.wd.clear()

    # ---------- наблюдение ----------
    def add_tree(self, path, mark=False):
        """Вешает наблюдателей на папку и все вложенные. Возвращает число добавленных."""
        n = 0
        stack = [path]
        while stack:
            d = stack.pop()
            if self.stop_ev.is_set():
                break
            # сначала наблюдатель, потом чтение содержимого: папка, созданная между этими шагами, не потеряется
            wd = self.libc.inotify_add_watch(self.fd, d.encode("utf-8", "surrogateescape"), MASK)
            if wd < 0:
                err = ctypes.get_errno()
                if err == errno.ENOSPC:
                    if not self.limit_hit:
                        log.error("исчерпан лимит inotify (fs.inotify.max_user_watches): часть папок "
                                  "проверяется только обходом раз в %d мин", self.eng.cfg["upload_scan_minutes"])
                    self.limit_hit = True
                    break
                continue                                    # папка исчезла или нет доступа
            self.wd[wd] = d
            n += 1
            if mark:
                self.mark(d)                                # файлы могли появиться до установки наблюдателя
            try:
                with os.scandir(d) as it:
                    for e in it:
                        if not skip_name(e.name) and e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
            except OSError:
                pass
        return n

    def mark(self, d):
        now = time.time()
        with self.lock:
            first = self.dirty.get(d, (now, now))[0]
            self.dirty[d] = (first, now)

    def take_ready(self):
        """Папки, в которых давно тихо (или события тянутся слишком долго)."""
        now = time.time()
        out = []
        with self.lock:
            for d, (first, last) in list(self.dirty.items()):
                if now - last >= self.quiet or now - first >= self.max_wait:
                    out.append(d)
                    del self.dirty[d]
        return out

    def has_pending(self):
        with self.lock:
            return bool(self.dirty)

    def run(self):
        t0 = time.time()
        n = sum(self.add_tree(r) for r in self.eng.local_roots() if os.path.isdir(r))     # зеркало и папки привязок
        self.active = True
        log.info("inotify: слежу за %d папками (%.1f с)%s", n, time.time() - t0,
                 ", лимит исчерпан" if self.limit_hit else "")
        poller = select.poll()
        poller.register(self.fd, select.POLLIN)
        while not self.stop_ev.is_set():
            if not poller.poll(1000):
                continue
            try:
                buf = os.read(self.fd, 1 << 16)
            except BlockingIOError:
                continue
            except OSError:
                break
            off = 0
            while off + HDR.size <= len(buf):
                wd, mask, _, ln = HDR.unpack_from(buf, off)
                name = buf[off + HDR.size: off + HDR.size + ln].split(b"\0", 1)[0].decode("utf-8", "surrogateescape")
                off += HDR.size + ln
                if mask & IN_Q_OVERFLOW:
                    log.warning("inotify: очередь переполнилась, нужен полный обход")
                    self.eng.up.last_scan = 0.0
                    self.eng.wake.set()
                    continue
                d = self.wd.get(wd)
                if mask & IN_IGNORED:
                    self.wd.pop(wd, None)
                    continue
                if d is None or (name and skip_name(name)):
                    continue
                self.mark(d)
                if mask & IN_ISDIR and mask & (IN_CREATE | IN_MOVED_TO):
                    sub = os.path.join(d, name)
                    self.add_tree(sub, mark=True)
        self.active = False
