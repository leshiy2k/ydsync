"""Engine: скачивание: очередь, потоки, повторы неудавшихся, сверка с диском."""
import concurrent.futures as cf
import errno
import hashlib
import os
import posixpath
import shutil
import threading
import time
import urllib.error
from .api import Cancelled
from .enghelp import ADOPT_MIN, FOREIGN_SERVICE, GIB, WIN_PATH_MAX, DiskFull, log, md5_file, parse_ts, path_too_long
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engine_host import Host as _Base
else:
    _Base = object


class _Halted:
    """Для api.fetch(cancel=…): «Остановить демон!» обрывает и крупный файл, не дожидаясь конца (смена выбора скачивание не рвёт)."""
    def __init__(self, eng):
        self.eng = eng

    def is_set(self):
        return bool(self.eng.halted)


class DownloadMixin(_Base):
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
        self.dl_pos = -(1 << 62)                              # rowid ниже нуля бывают у файлов, переставленных вперёд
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
                if not self.wanted(p) or self.up.skip_download(p) or self.deleted_on_device(r) or self.is_synced(r):
                    self.db.dlq_del(p)
                elif self.fail_wait(p):
                    self.db.dlq_del(p)                  # отдыхает после неудач, вернётся по сроку
                else:
                    ok = self.download_one((p, it["md5"], it["size"], it["modified"]))
                    if ok or self.is_synced(r):
                        self.db.dlq_del(p)
                        self.db.fail_del(p)
                    elif self.local_changed(p, self.local_path(p)):
                        self.db.dlq_del(p)              # изменён на устройстве: качать нельзя, решит выгрузка; в очереди не висит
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

    def dl_front(self, paths):
        """Файлы из очереди скачивания: качать в первую очередь. Возвращает, сколько файлов передвинуто."""
        lock = getattr(self, "dlq_lock", None)
        paths = list(paths)
        if lock is None:
            low = self.db.dlq_front(paths)
        else:
            with lock:
                low = self.db.dlq_front(paths)
                if low and self.dl_pos >= low:
                    self.dl_pos = low - 1
        if low:
            self.ensure_workers()
        return len([p for p in paths if self.db.dlq_has(p)]) if low else 0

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
    def deleted_on_device(self, r):
        """Файл раньше был у нас на устройстве (запись «local» с тем же содержимым, что сейчас в облаке), а теперь его там нет:
        значит, его убрали руками уже после прохода выгрузки. Скачивать заново нельзя. Ставим пометку «удалён»: дальше удаление
        в облаке пройдёт обычным порядком (выдержка, лимит max_upload_delete). Только когда выгрузка включена и зеркало на месте."""
        if not self.cfg.get("upload_enabled") or self.dry:
            return False
        p = r["path"]
        if p in self.fsn:                       # имя на устройстве отличается от правила (длинное, регистр): путь мог только что смениться
            return False
        loc = self.db.local_get(p)
        if loc is None or not r["md5"] or loc["md5"] != r["md5"]:
            return False
        try:
            lp = self.local_path(p)
            if os.path.lexists(lp) or not os.path.isdir(self.place_of(p)[1]):
                return False
        except (ValueError, OSError):
            return False
        self.up.gone_first.setdefault(p, time.time())
        return True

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
        if path_too_long(lp, self.fs_win):
            # не качаем зря: файл целиком скачался бы во временную папку и упал бы при переименовании на место
            self.note_fail(p, "путь длиннее %d знаков (%d), это ограничение Windows. Включи длинные пути "
                              "(LongPathsEnabled) или выбери папку зеркала покороче" % (WIN_PATH_MAX, len(lp)), gone=True)
            return False
        if self.local_changed(p, lp):                        # до регистрации в active, чтобы не мешать выгрузке
            self.ev("не скачан: изменён на устройстве", p, "решит выгрузка")
            return False
        if self.up.running and not os.path.lexists(lp) and self.db.local_get(p) is not None:
            return False        # пока идёт обход для выгрузки, удалённое на устройстве не воскрешаем: решит выгрузка
        if not os.path.lexists(lp) and md5 and self.restore_from_archive(p, md5, size, modified, lp):
            return True
        if md5 and size >= ADOPT_MIN and not os.path.lexists(lp) and self.adopt_twin_on_disk(p, md5, size):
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

    def adopt_twin_on_disk(self, p, md5, size):
        """Перед скачиванием: в той же папке на устройстве лежит чужой для облака файл (имя не совпало ни с одним облачным,
        например родной клиент заменил « на -) с тем же размером и md5. Скачивать его второй раз не нужно: запоминаем
        соответствие имени и берём этот файл за локальную копию. Вернёт True, если усыновили."""
        lp = self.local_path(p)
        par = os.path.dirname(lp)
        if not os.path.isdir(par):
            return False
        known = {self.rev_key(self.local_comp(c["path"])) for c in self.db.children(posixpath.dirname(p) or "/", fresh=True)}
        try:
            cands = [e for e in os.scandir(par) if e.is_file(follow_symlinks=False) and self.rev_key(e.name) not in known
                     and e.stat().st_size == size and e.name.lower() not in FOREIGN_SERVICE]
        except OSError:
            return False
        for e in cands:
            if self.interrupt.is_set():
                return False
            try:
                if md5_file(e.path) != md5:
                    continue
                st = os.stat(e.path)
            except OSError:
                continue
            self.adopt_local_as(p, e.name, md5, size, st.st_mtime)
            return True
        return False

    def adopt_local_as(self, p, name, md5, size, mtime):
        """Файл на устройстве с именем name — локальная копия облачного p: соответствие имён в базу, выгрузку этого файла отменить."""
        folder = posixpath.dirname(p) or "/"
        guess = posixpath.join(folder, name)                 # облачный путь, под которым выгрузка считала бы файл новым
        self.fsn[p] = name
        self.db.fsnames_put({p: name})
        self.db.local_put(p, md5, size, mtime)
        self.db.noup_del(guess)
        self.up.cancel_paths.add(guess)
        self.up.pending_paths.discard(guess)
        self.up.pending_ver += 1
        log.info("файл на устройстве %s — это %s (совпали размер и md5): скачивать и выгружать не нужно", name, p)
        self.ev("усыновлён файл на устройстве", p, "имя на диске: " + name)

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
                got = self.api.fetch(href, tmp, size, progress=prog, cancel=_Halted(self))
            except Cancelled:
                log.info("скачивание прервано остановкой демона, продолжу с этого места: %s", p)
                return False
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                if getattr(e, "errno", None) in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
                    # диск заполнился во время записи: повторы бессмысленны, недокачанное остаётся для продолжения
                    raise DiskFull("нет места на диске при скачивании: " + p)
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
                if self.up.skip_download(p) or self.deleted_on_device(r):
                    self.db.dlq_del(p)              # качать нельзя: изменён или удалён на устройстве, решит выгрузка; в очереди не держим
                    continue
                if not self.wanted(p) or self.is_synced(r) or self.fail_wait(p):
                    continue                        # ❌-файл ждёт своего срока повтора, а не пробуется при каждом проходе
                if self.local_changed(p, self.local_path(p)):
                    self.db.dlq_del(p)              # изменён на устройстве: поверх не качаем, решит выгрузка
                    continue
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
