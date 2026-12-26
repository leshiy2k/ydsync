"""Engine: приоритетные папки и перечитывание каталогов."""
import os
import threading
import time

from .api import ApiError
from .enghelp import log
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engine_host import Host as _Base
else:
    _Base = object


class PriorityMixin(_Base):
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
            raise ValueError("корень диска целиком перечитывать нельзя: используйте «Синхронизировать сейчас»")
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
            now = time.time()                      # готовые задачи держим минуту; без этого плашка «готово» висела бы до следующей задачи
            for t in self.prio:
                if t["state"] == "готово":
                    t.setdefault("fin", now)
            self.prio = [t for t in self.prio if t["state"] != "готово" or (t.get("mode") != "reread" and now - t["fin"] < 60)]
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
