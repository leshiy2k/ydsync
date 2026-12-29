"""Engine: рабочие циклы: чтение всего диска, цикл синхронизации, слежение, демон, отчёт о состоянии."""
import json
import os
import threading
import time
from .api import ApiError
from .enghelp import log
from .watcher import Watcher
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engine_host import Host as _Base
else:
    _Base = object


class RunMixin(_Base):
    def stop_index_all(self):
        """Остановить чтение всего диска: уже прочитанное остаётся, непрочитанное можно дочитать позже."""
        if self.index_state in ("pending", "running"):
            self.index_cancel.set()
            if self.index_state == "pending":
                self.index_state = "idle"
                self.index_cancel.clear()
        self.index_tries = 0

    def request_index_all(self):
        self.index_cancel.clear()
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
        if self.index_cancel.is_set():
            self.index_cancel.clear()
            self.index_state, self.index_tries = "idle", 0
            log.info("чтение всего диска остановлено пользователем")
            return
        if self.interrupt.is_set() or self.fatal or self.errors or self.db.has_unscanned() or "/" not in self.scanned:
            self.index_state = "pending" if self.index_tries < 5 else "idle"     # не зацикливаться на недоступных папках
            return
        self.index_tries = 0
        self.index_state = "done"
        log.info("весь диск прочитан: индекс готов для поиска")

    # ---------- циклы ----------
    def note_full(self, result, started):
        """Журнал попыток полного обхода (последние 20, переживает перезапуск): когда начат, сколько шёл, чем кончился."""
        try:
            rows = json.loads(self.db.meta_get("full_attempts") or "[]")
        except (TypeError, ValueError):
            rows = []
        now = time.time()
        rows.append({"start": int(started), "end": int(now), "result": result, "errors": self.errors,
                     "dirs": self.dirs_done, "files": self.scan_files})
        try:
            self.db.meta_set("full_attempts", json.dumps(rows[-20:]))
        except Exception:
            log.debug("не записал журнал попыток обхода", exc_info=True)

    def cycle(self, full=False, force=False):
        full_started = time.time()
        self.errors = 0
        self.fatal = None
        self.pending_files = self.pending_bytes = 0
        self.dirs_done = 0
        self.scan_files = 0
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
                  and not self.interrupt.is_set() and (self.up.unindexed_due() or self.up.kick)):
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
            walk_started = float(self.db.meta_get("walk_start", 0) or 0)
            self.db.meta_set("walk_start", 0)               # проход завершён целиком
            self.recheck_arm(walk_started)
            log.info("полный обход облака завершён")
            self.note_full("завершён", full_started)
        elif full:
            why = ("прерван" if self.interrupt.is_set() else "критическая ошибка: %s" % self.fatal if self.fatal
                   else "ошибки (%d)" % self.errors)
            self.note_full(why, full_started)
            log.info("полный обход не завершён (ошибок: %d, прерван: %s, критическая ошибка: %s): отметка не ставится, продолжу",
                     self.errors, self.interrupt.is_set(), bool(self.fatal))
        if not self.dry and not self.interrupt.is_set() and (full or time.time() - self._compact_at >= 600):
            # условия сворачивания проверяются по каждой папке отдельно (обход её подпапок завершён, все файлы выбраны,
            # исключений нет), поэтому ошибка в другом месте или незавершённый общий обход ему не мешают
            self._compact_at = time.time()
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
        if not full and not self.errors:
            self.recheck_step()
        if self.index_state in ("pending", "running") and not self.interrupt.is_set() and not self.fatal:
            self.run_index_all()
        self.phase = "очистка"
        self.cleanup(force)
        self.phase = "ожидание"
        return not self.errors and not self.interrupt.is_set()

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

    def instant_pass(self, during_cycle=False):
        """Точечная выгрузка по событиям inotify и по истёкшей выдержке удалений.
        during_cycle: вызов из вспомогательного потока, пока идёт долгий цикл (полный обход облака занимает часы):
        без него удалённое на устройстве скачивание возвращало бы раньше, чем выгрузка это заметит."""
        if (self.watcher is None and not self.up.gone_first) or self.paused or self.fatal or not self.cfg.get("upload_enabled"):
            return
        if during_cycle and (self.up.running or self.interrupt.is_set() or self.dry
                             or not float(self.db.meta_get("last_full", 0) or 0)):
            return                      # уже идёт обход выгрузки; либо индекс облака ещё неполный (первый обход)
        dirs = set()
        if self.watcher is not None:
            for ld in self.watcher.take_ready():
                if os.path.isdir(ld):
                    dirs.add(self.up.remote_of(ld))
        dirs |= set(self.up.grace_dirs())
        if not dirs:
            return
        if not during_cycle:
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
            if not during_cycle:
                self.in_cycle = False
                self.phase = "ожидание"

    def _instant_during_cycle(self, period=2.0):
        """Вспомогательный поток на время одного cycle(): точечная выгрузка не ждёт конца цикла."""
        while self.cycle_active:
            time.sleep(period)
            if not self.cycle_active:
                break
            try:
                self.instant_pass(during_cycle=True)
            except Exception:
                log.exception("точечная выгрузка во время цикла")

    PROBE_PREFIXES = (".ydsync-case-probe", ".ydsync-write-test", ".ydsync-mnt-test")

    def clean_probes(self, min_age=600):
        """Забытые пробные файлы (процесс оборвался во время проверки): убираем из корня зеркала, архива, временной папки
        и папок привязок. Свежие (моложе min_age секунд) не трогаем: их может создавать параллельная проверка."""
        dirs = [self.root, self.archive_root, self.tmpdir] + list(self.places.values())
        limit = time.time() - min_age
        n = 0
        for d in dirs:
            try:
                names = os.listdir(d)
            except OSError:
                continue
            for name in names:
                if not name.lower().startswith(self.PROBE_PREFIXES):
                    continue
                fp = os.path.join(d, name)
                try:
                    if os.path.isfile(fp) and os.path.getmtime(fp) < limit:
                        os.remove(fp)
                        n += 1
                except OSError:
                    pass
        if n:
            log.info("убрано забытых пробных файлов: %d", n)
        return n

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
            self.clean_probes()
        except Exception:
            log.exception("уборка пробных файлов")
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
            full_due, full_started_at = False, time.time()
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
                    full_started_at = time.time()
                    log.info("цикл: %s", "полный" if full_due else "быстрый")
                    self.in_cycle = True
                    self.cycle_active = True
                    threading.Thread(target=self._instant_during_cycle, daemon=True, name="instant").start()
                    try:
                        ok = self.cycle(full=full_due)
                    finally:
                        self.cycle_active = False
                        self.in_cycle = False
                    retry = not ok
                    if ok:
                        self.db.meta_set("revision", rev)
                        self.db.meta_set("sig", sig)
            except ApiError as e:
                log.error("%s", e)
                retry = True
                if full_due:
                    self.note_full("сбой: %s" % e, full_started_at)
            except Exception as e:
                log.exception("ошибка цикла")
                retry = True
                if full_due:
                    self.note_full("сбой: %s: %s" % (type(e).__name__, e), full_started_at)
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
            try:
                self.clean_conflict_copies()
            except Exception:
                log.exception("очистка копий «облако до замены»")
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
