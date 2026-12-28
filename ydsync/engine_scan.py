"""Engine: обход облака: чтение папок, исчезнувшее в облаке, отложенное удаление."""
import collections
import itertools
import json
import os
import posixpath
import queue
import threading
import time
from .api import ApiError
from .enghelp import log
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engine_host import Host as _Base
else:
    _Base = object


class ScanMixin(_Base):
    # ---------- обход облака ----------
    def remote_removed(self, p):
        self.remote_removed_many([p])

    def remote_removed_many(self, paths):
        """Объекты удалены в облаке: убираем с устройства по политике on_remote_delete.
        При политике delete и числе файлов больше max_delete файлы остаются на устройстве до решения в веб-интерфейсе."""
        rows = []
        if paths:
            self.rules_dirty = True
        gone = set(paths)
        twins = []
        for p in paths:
            self.ev("удалён в облаке", p)
            t = self.twin_survivor(p, gone)
            if t:
                # на диске этим файлом пользуется оставшаяся запись облака (отличается только регистром): файл не удаляем
                self.db.local_del(p)
                twins.append(t)
                rows += [r for r in self.db.local_in_subtree(p) if r["path"] != p]
            else:
                rows += self.db.local_in_subtree(p)
            self.db.del_subtree(p)
            self.db.dlq_del_subtree(p)
            self.db.fail_del_subtree(p)
        for t in twins:
            self.adopt_twin_name(t)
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

    def apply_held_remote(self, delete, paths=None):
        """Решение по файлам, удалённым в облаке и оставленным защитой: delete=True — удалить с устройства, False — оставить.
        paths: только эти файлы (остальные продолжают ждать решения); None — все."""
        held = self.held_remote()
        chosen = held if paths is None else held & set(paths)
        n = 0
        if delete:
            for p in sorted(chosen):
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
        self.db.meta_set("held_remote", json.dumps(sorted(held - chosen), ensure_ascii=False))
        log.info("удалено в облаке, решение: %s (%d файлов), ждут решения: %d", "удалить с устройства" if delete else "оставить",
                 n if delete else len(chosen), len(held - chosen))
        return n if delete else len(chosen)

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
        self.assign_names(path, [(r[0].rsplit("/", 1)[-1], r[2], r[3]) for r in rows])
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
        self.scan_files += 1
        return []

    def scan(self, targets):
        """targets: список (путь, full). Обход параллельный, скорость задаёт общий RateLimiter."""
        if not targets:
            return
        # Очередь с приоритетом: сначала папки, которые уже есть на устройстве (там идёт синхронизация), потом остальные.
        # Лимит запросов к API общий и на огромном Диске полный обход идёт десятки часов, поэтому порядок важен.
        q: queue.PriorityQueue = queue.PriorityQueue()
        self.scan_q = q
        seq = itertools.count()

        def prio(path):
            try:
                return 0 if os.path.isdir(self.local_path(path)) else 1
            except (ValueError, OSError):
                return 1

        for t in targets:
            q.put((0, next(seq), t))                      # явно запрошенное идёт как пришло, до подпапок

        def work():
            while True:
                _, _, t = q.get()
                if t is None:
                    q.task_done()
                    return
                try:
                    if not self.fatal and not self.interrupt.is_set() and not self.index_cancel.is_set():
                        self.scan_cur[threading.get_ident()] = t[0]
                        for sub in self.scan_dir(*t):
                            q.put((prio(sub), next(seq), (sub, True)))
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
            q.put((9, next(seq), None))
        for th in ths:
            th.join()
        self.scan_q = None
        self.db.flush()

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

    def walk_begin(self):
        """Полный обход можно прервать и продолжить: папки, прочитанные после walk_start, повторно не читаются."""
        now = time.time()
        start = float(self.db.meta_get("walk_start", 0) or 0)
        ttl = max(2 * self.cfg["full_scan_hours"], 48) * 3600
        if not start or now - start > ttl:
            start = now
            self.db.meta_set("walk_start", start)
            self.db.meta_set("recheck", "")          # новый обход сам прочитает всё: старая перепроверка не нужна
            self._recheck = None
            self.walk_done = set()
            return
        self.walk_done = {r["path"] for r in self.db.q("SELECT path FROM dirs WHERE scanned>=?", (start,))}
        log.info("полный обход: продолжаю, уже прочитано папок: %d", len(self.walk_done))

    # ---------- перепроверка папок после долгого обхода ----------
    def recheck_arm(self, walk_start: float):
        """Обход закончен. Если он шёл дольше walk_recheck_hours, папки, прочитанные раньше этого срока, за время обхода
        могли измениться в облаке (удаления и переименования быстрый путь не видит): их надо прочитать ещё раз.
        Запоминаем только границы времени: прочитанная повторно папка получает новую метку и из выборки уходит сама."""
        hours = int(self.cfg.get("walk_recheck_hours") or 0)
        now = time.time()
        if hours <= 0 or not walk_start or now - walk_start <= hours * 3600:
            return
        self.db.meta_set("recheck", json.dumps([walk_start, now - hours * 3600]))
        self._recheck = None
        log.info("перепроверка: обход шёл дольше %d ч, папки, прочитанные раньше, будут прочитаны ещё раз", hours)

    def recheck_step(self, budget: float = 240.0):
        """Читает порцию папок из очереди перепроверки (сначала те, что есть на устройстве), не дольше budget секунд."""
        raw = self.db.meta_get("recheck", "")
        if not raw or self.dry or self.fatal or self.interrupt.is_set():
            return
        try:
            lo, hi = json.loads(raw)
        except (ValueError, TypeError):
            self.db.meta_set("recheck", "")
            return
        if self._recheck is None:
            rows = self.db.q("SELECT d.path FROM dirs d JOIN nodes n ON n.path=d.path AND n.type='dir' "
                             "WHERE d.scanned>=? AND d.scanned<?", (lo, hi))
            paths = [r["path"] for r in rows if self.descend(r["path"])]

            def key(p):
                try:
                    local = os.path.isdir(self.local_path(p))
                except (ValueError, OSError):
                    local = False
                return (0 if local else 1, p)
            paths.sort(key=key)
            self._recheck = collections.deque(paths)
            self._recheck_total = len(paths)
            log.info("перепроверка: папок к повторному чтению %d", len(paths))
        self.phase = "перепроверка папок"
        t0 = time.time()
        while self._recheck and time.time() - t0 < budget and not self.interrupt.is_set() and not self.fatal:
            batch = [self._recheck.popleft() for _ in range(min(100, len(self._recheck)))]
            errs = self.errors
            self.scan([(p, False) for p in batch])
            if self.interrupt.is_set() or self.fatal or self.errors > errs:
                self._recheck.extendleft(reversed(batch))      # не дочитали: вернём в очередь
                break
        if not self._recheck and not self.interrupt.is_set() and not self.fatal:
            self.db.meta_set("recheck", "")
            self._recheck = None
            log.info("перепроверка папок завершена")
