from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

from .auth import TokenStore

log = logging.getLogger("ydsync.api")

FIELDS = ("name,type,md5,size,modified,_embedded.total,_embedded.items.name,_embedded.items.type,"
          "_embedded.items.md5,_embedded.items.size,_embedded.items.modified,_embedded.items.public_url,public_url")


class Cancelled(Exception):
    pass


class ResumeRefused(Exception):
    """Сервер не принял докачку выгрузки; hint — смещение, которое он, возможно, назвал в ответе."""
    def __init__(self, status, body, headers, hint=None):
        super().__init__("HTTP %s: %s" % (status, body[:200]))
        self.status, self.body, self.headers, self.hint = status, body, headers, hint


class NotFound(Exception):
    pass


class ApiError(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


class RateLimiter:
    """Общий для всех потоков ограничитель: равномерные интервалы, при 429 скорость падает, потом растёт."""

    def __init__(self, start, lo, hi):
        self.rate = start
        self.lo = lo
        self.hi = hi
        self._next = 0.0
        self._ok = 0
        self._last_cut = -1e9
        self._lock = threading.Lock()
        self.tl = threading.local()      # tl.prio = True у потоков веб-интерфейса: их запросы идут вне очереди загрузки

    def acquire(self):
        with self._lock:
            now = time.monotonic()
            if getattr(self.tl, "prio", False):
                t = now                                    # не стоим за очередью фоновых запросов, но занимаем слот
                self._next = max(self._next, now) + 1.0 / self.rate
            else:
                t = max(self._next, now)
                self._next = t + 1.0 / self.rate
        d = t - now
        if d > 0:
            time.sleep(d)

    def ok(self):
        with self._lock:
            self._ok += 1
            if self._ok >= 20:
                self._ok = 0
                self.rate = min(self.hi, self.rate * 1.05)

    def throttled(self, retry_after=None):
        """Один 429 снижает скорость на 15%. Ответы 429 на запросы, уже бывшие в полёте,
        в течение 3 секунд после снижения повторно скорость не режут."""
        with self._lock:
            now = time.monotonic()
            self._ok = 0
            if now - self._last_cut >= 3.0:
                self.rate = max(self.lo, self.rate * 0.85)
                self._last_cut = now
            if retry_after:
                self._next = max(self._next, now + retry_after)


class Api:
    def __init__(self, cfg, limiter=None):
        self.base = cfg["api_base"].rstrip("/")
        self.store = TokenStore(cfg)
        self.limiter = limiter or RateLimiter(cfg["rps_start"], cfg["rps_min"], cfg["rps_max"])
        self.stats = {"429": 0, "5xx": 0, "net": 0}
        self.by429 = {}
        self.byerr = {}      # 5xx и сетевые ошибки: ключ «5xx resources» / «сеть TimeoutError resources»

    @property
    def token(self):
        return self.store.token()

    def _tally429(self, url):
        """Какие методы получают 429: ключ - путь запроса без параметров и без папки Диска."""
        try:
            key = urllib.parse.urlparse(url).path.replace("/v1/disk", "", 1).strip("/") or "disk"
        except Exception:
            key = "?"
        self.by429[key] = self.by429.get(key, 0) + 1

    def _tallyerr(self, kind, url):
        try:
            key = urllib.parse.urlparse(url).path.replace("/v1/disk", "", 1).strip("/") or "disk"
        except Exception:
            key = "?"
        k = kind + " " + key
        self.byerr[k] = self.byerr.get(k, 0) + 1

    def _get_json(self, url: str, tries: int = 8, timeout: float = 30) -> dict:
        last = "нет ответа"
        for attempt in range(tries):
            self.limiter.acquire()
            req = urllib.request.Request(url, headers={"Authorization": "OAuth " + self.token})
            wait = min(2 ** attempt, 60)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    data = json.load(r)
                self.limiter.ok()
                return data
            except urllib.error.HTTPError as e:
                last = "HTTP %d" % e.code
                if e.code == 404:
                    raise NotFound(url)
                if e.code == 401 and self.store.try_refresh(req.get_header("Authorization", "")[6:]):
                    continue
                desc = ""
                try:
                    desc = str((json.load(e) or {}).get("description") or "")[:200]
                except Exception:
                    pass
                if e.code in (401, 403):
                    raise ApiError("HTTP %d: %s" % (e.code, desc or "токен недействителен или не хватает прав"), e.code)
                if 400 <= e.code < 500 and e.code not in (408, 429):
                    # отказ по конкретному файлу или запросу (заблокирован, занят, нет такого и т. п.): повторять бесполезно
                    raise ApiError("HTTP %d: %s" % (e.code, desc or "запрос отклонён"), e.code)
                ra = None
                if e.code == 429:
                    self.stats["429"] += 1
                    self._tally429(url)
                    try:
                        ra = float(e.headers.get("Retry-After", ""))
                    except ValueError:
                        ra = None
                    self.limiter.throttled(ra)
                    wait = ra or wait
                else:
                    self.stats["5xx"] += 1
                    self._tallyerr("5xx", url)
                log.debug("HTTP %d, попытка %d", e.code, attempt + 1)
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError,
                    json.JSONDecodeError) as e:
                self.stats["net"] += 1
                self._tallyerr("сеть " + type(e).__name__, url)
                last = type(e).__name__ + (" (таймаут %d с)" % timeout if isinstance(e, (socket.timeout, TimeoutError)) else "")
                log.debug("сеть: %s, попытка %d", type(e).__name__, attempt + 1)
            if attempt + 1 < tries:
                time.sleep(wait + random.random())
        raise ApiError("не удалось выполнить запрос после повторов; последняя ошибка: " + last)

    def _call(self, method, url, tolerate=(), retried=None):
        """Запрос с изменением состояния (PUT/DELETE/GET с кодами 409 и т.п.). Возвращает (код, json).
        Повторы только на 429/5xx/сети; коды из tolerate возвращаются как есть.
        retried: список; в него добавляется элемент, если запрос повторялся после неясного исхода (сеть, 5xx): первая попытка могла пройти."""
        for attempt in range(6):
            self.limiter.acquire()
            req = urllib.request.Request(url, method=method, headers={"Authorization": "OAuth " + self.token})
            wait = min(2 ** attempt, 30)
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    body = r.read()
                self.limiter.ok()
                return r.status, (json.loads(body) if body else {})
            except urllib.error.HTTPError as e:
                if e.code in tolerate:
                    try:
                        return e.code, json.loads(e.read() or b"{}")
                    except ValueError:
                        return e.code, {}
                if e.code == 401 and self.store.try_refresh(req.get_header("Authorization", "")[6:]):
                    continue
                if e.code in (401, 403):
                    raise ApiError("HTTP %d: токен недействителен или нет права записи на Диск "
                                   "(в приложении на oauth.yandex.ru нужно право cloud_api:disk.write, затем войти заново)"
                                   % e.code, e.code)
                if e.code == 429:
                    self.stats["429"] += 1
                    self._tally429(url)
                    try:
                        ra = float(e.headers.get("Retry-After", ""))
                    except ValueError:
                        ra = None
                    self.limiter.throttled(ra)
                    wait = ra or wait
                elif e.code >= 500:
                    self.stats["5xx"] += 1
                    self._tallyerr("5xx", url)
                    if retried is not None:
                        retried.append(e.code)
                else:
                    raise ApiError("HTTP %d: %s" % (e.code, url.split("?")[0]), e.code)
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
                self.stats["net"] += 1
                self._tallyerr("сеть " + type(e).__name__, url)
                if retried is not None:
                    retried.append(type(e).__name__)
            if attempt < 5:
                time.sleep(wait + random.random())
        raise ApiError("не удалось выполнить запрос после повторов")

    @staticmethod
    def _q(path, **kw):
        d = {"path": "disk:" + path}
        d.update({k: v for k, v in kw.items() if v is not None})
        return urllib.parse.urlencode(d)

    def disk_space(self) -> dict:
        """Место на Диске: total_space, used_space, trash_size (байты); GET /v1/disk."""
        return self._get_json(self.base + "?fields=total_space,used_space,trash_size", tries=2, timeout=15)

    def meta(self, path: str) -> Optional[dict]:
        """Метаданные файла/папки или None, если нет."""
        try:
            return self._get_json(self.base + "/resources?" + self._q(path, fields="name,type,md5,size,modified"))
        except NotFound:
            return None

    def _op_wait(self, js, timeout=600):
        """Копирование/перемещение папок асинхронно (202 + href операции): ждём результата."""
        href = (js or {}).get("href", "")
        if "/operations" not in href:
            return
        end = time.time() + timeout
        while time.time() < end:
            d = self._get_json(href)
            st = d.get("status")
            if st == "success":
                return
            if st in ("failed", "error"):
                raise ApiError("операция на Диске не удалась")
            time.sleep(1)
        raise ApiError("операция на Диске не завершилась за %d с" % timeout)

    def _transfer(self, what, src, dst):
        q = urllib.parse.urlencode({"from": "disk:" + src, "path": "disk:" + dst, "overwrite": "false"})
        retried: list = []
        code, js = self._call("POST", self.base + "/resources/" + what + "?" + q, tolerate=(409, 404), retried=retried)
        if code in (404, 409) and retried:
            # ответ на первую попытку потерялся, а повтор упёрся в уже сделанное: сверяем фактическое состояние облака
            if self.meta(dst) is not None and (what == "copy" or self.meta(src) is None):
                log.info("%s %s -> %s: первая попытка прошла, ответ потерялся", what, src, dst)
                return
        if code == 404:
            raise ApiError("HTTP 404: %s (источник не найден)" % src, 404)
        if code == 409:
            raise ApiError("%s: назначение уже существует или родитель не найден (%s)" % (dst, (js or {}).get("description", "")))
        self._op_wait(js)

    def move(self, src: str, dst: str) -> None:
        self._transfer("move", src, dst)

    def copy(self, src: str, dst: str) -> None:
        self._transfer("copy", src, dst)

    def trash_restore(self, tpath: str):
        """Восстановить из корзины Диска на прежнее место (tpath вида trash:/имя_метка)."""
        q = urllib.parse.urlencode({"path": tpath, "overwrite": "false"})
        code, js = self._call("PUT", self.base + "/trash/resources/restore?" + q, tolerate=(409,))
        if code == 409:
            raise ApiError("на прежнем месте уже есть объект с таким именем или нет родительской папки")
        self._op_wait(js)

    def trash_purge(self, tpath: str):
        """Удалить из корзины навсегда один объект."""
        q = urllib.parse.urlencode({"path": tpath})
        code, js = self._call("DELETE", self.base + "/trash/resources?" + q, tolerate=(404,))
        self._op_wait(js)

    def trash_clear(self, timeout=3600):
        """Очистить всю корзину Диска навсегда (DELETE /trash/resources без path), ждёт завершения операции."""
        code, js = self._call("DELETE", self.base + "/trash/resources", tolerate=(404,))
        self._op_wait(js, timeout=timeout)

    def public_link(self, path: str):
        """Открывает доступ по ссылке (publish) и возвращает публичную ссылку."""
        self._call("PUT", self.base + "/resources/publish?" + self._q(path))
        d = self._get_json(self.base + "/resources?" + self._q(path, fields="public_url"))
        url = d.get("public_url")
        if not url:
            raise ApiError("Яндекс не вернул публичную ссылку для " + path)
        return url

    def public_list(self, limit: int = 200, offset: int = 0) -> list:
        """Опубликованные объекты (GET /resources/public): список {path, name, type, size, modified, public_url}."""
        q = urllib.parse.urlencode({"limit": limit, "offset": offset,
                                    "fields": "items.path,items.name,items.type,items.size,items.modified,items.public_url"})
        return self._get_json(self.base + "/resources/public?" + q).get("items") or []

    def unpublish(self, path: str):
        """Закрывает доступ по ссылке (unpublish): публичная ссылка перестаёт работать."""
        self._call("PUT", self.base + "/resources/unpublish?" + self._q(path))

    def last_uploaded(self, limit: int = 20):
        """Последние загруженные файлы Диска (новые и изменённые; без удалений и переименований)."""
        # Без параметра fields: с ним Яндекс отвечает таймаутом или HTTP 500 (проверено curl-ом вручную),
        # а запрос без fields работает. limit=20 это значение по умолчанию, поэтому его не передаём.
        q = "" if limit == 20 else "?" + urllib.parse.urlencode({"limit": limit})
        try:
            d = self._get_json(self.base + "/resources/last-uploaded" + q, tries=1, timeout=150)
        except NotFound:
            return []
        return d.get("items", [])

    def list_trash(self, since=None):
        """Всё содержимое корзины верхнего уровня (path, name, type, origin_path, size, modified, md5, deleted).
        Читаем крупными страницами и только нужными полями: на 100 тыс. записей это ~100 запросов, а не ~1000.
        since: если задано, возвращаем только записи с deleted позже этой отметки."""
        out, offset = [], 0
        while True:
            items, total = self.trash_page("trash:/", offset, 1000, brief=True)
            page = items
            offset += len(items)
            if since:
                items = [it for it in items if (it.get("deleted") or "9") > since]
            out.extend(items)
            if not page or offset >= total:
                return out

    def trash_find(self, tpath):
        """Запись корзины по пути (со свежей ссылкой file) или None: ищем в списке родителя."""
        parent = tpath.rsplit("/", 1)[0] if "/" in tpath[len("trash:/"):] else "trash:/"
        offset = 0
        while True:
            items, total = self.trash_page(parent, offset, 100)
            for it in items:
                if it.get("path") == tpath:
                    return it
            offset += len(items)
            if not items or offset >= total:
                return None

    def trash_page(self, path, offset=0, limit=100, brief=False):
        """Страница содержимого корзины (trash:/ или папка внутри неё): (записи, всего). У файлов есть md5, size
        и прямая ссылка file; deleted и origin_path приходят у объектов верхнего уровня."""
        fields = ("_embedded.total,_embedded.items.path,_embedded.items.origin_path,_embedded.items.deleted"
                  if brief else
                  "_embedded.total,_embedded.items.path,_embedded.items.name,"
                  "_embedded.items.type,_embedded.items.origin_path,"
                  "_embedded.items.deleted,_embedded.items.size,"
                  "_embedded.items.md5,_embedded.items.file,_embedded.items.modified")
        q = urllib.parse.urlencode({"path": path, "limit": limit, "offset": offset, "fields": fields})
        try:
            d = self._get_json(self.base + "/trash/resources?" + q)
        except NotFound:
            return [], 0
        e = d.get("_embedded") or {}
        return e.get("items", []), int(e.get("total") or 0)

    def mkdir(self, path: str):
        code, _ = self._call("PUT", self.base + "/resources?" + self._q(path), tolerate=(409,))
        return code

    def ensure_dirs(self, path, made):
        """Создаёт папки пути сверху вниз; made: множество уже созданных/проверенных."""
        cur = ""
        for part in [x for x in path.split("/") if x]:
            cur += "/" + part
            if cur in made:
                continue
            self.mkdir(cur)
            made.add(cur)

    def upload_href(self, path: str, overwrite: bool):
        code, js = self._call("GET", self.base + "/resources/upload?" + self._q(path, overwrite="true" if overwrite else "false"),
                              tolerate=(409,))
        if code == 409:
            return None
        return js["href"]

    @staticmethod
    def put_file(href, lp, size, progress=None, cancel=None):
        class Body:
            def __init__(self, f):
                self.f, self.n = f, 0

            def read(self, k=-1):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                b = self.f.read(k if k and k > 0 else 1 << 20)
                self.n += len(b)
                if progress:
                    progress(self.n)
                return b
        with open(lp, "rb") as f:
            req = urllib.request.Request(href, data=Body(f), method="PUT",
                                         headers={"Content-Length": str(size), "Content-Type": "application/octet-stream"})
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.status

    @staticmethod
    def put_resume(href, lp, size, start, progress=None, cancel=None):
        """Эксперимент: досылает файл с байта start (Content-Range). Не принял — ResumeRefused с ответом сервера."""
        class Body:
            def __init__(self, f):
                self.f, self.n = f, start

            def read(self, k=-1):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                b = self.f.read(k if k and k > 0 else 1 << 20)
                self.n += len(b)
                if progress:
                    progress(self.n)
                return b
        with open(lp, "rb") as f:
            f.seek(start)
            req = urllib.request.Request(href, data=Body(f), method="PUT", headers={
                "Content-Length": str(size - start), "Content-Type": "application/octet-stream",
                "Content-Range": "bytes %d-%d/%d" % (start, size - 1, size)})
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                try:
                    body = e.read().decode("utf-8", "replace")
                except Exception:
                    body = ""
                hdrs = dict(e.headers.items()) if e.headers else {}
                hint = None
                for k, v in list(hdrs.items()) + [("body", body)]:
                    if k.lower() in ("range", "content-range", "x-uploaded", "body"):
                        m = re.search(r"(\d+)\s*-\s*(\d+)", v) or re.search(r"bytes[ =](\d+)/", v)
                        if m:
                            hint = int(m.group(2)) + 1 if m.lastindex == 2 else int(m.group(1))
                            break
                raise ResumeRefused(e.code, body, hdrs, hint)

    def trash(self, path: str):
        """Удаляет в корзину Диска (не навсегда). 404 считается успехом."""
        code, js = self._call("DELETE", self.base + "/resources?" + self._q(path, permanently="false"), tolerate=(404,))
        return code

    def revision(self):
        return self._get_json(self.base + "?fields=revision")["revision"]

    def list_dir(self, path: str) -> Optional[list]:
        """Все элементы папки (список словарей) или None, если папки нет."""
        out = []
        offset = 0
        while True:
            q = urllib.parse.urlencode({"path": "disk:" + path, "limit": 1000,
                                        "offset": offset, "fields": FIELDS})
            try:
                d = self._get_json(self.base + "/resources?" + q)
            except NotFound:
                return None
            if d.get("type") == "file":      # путь указывает на файл, а не на папку
                return [{"name": d.get("name"), "type": "file", "md5": d.get("md5"), "size": d.get("size"),
                         "modified": d.get("modified"), "public_url": d.get("public_url"), "_self": True}]
            emb = d.get("_embedded") or {}
            items = emb.get("items", [])
            out += items
            offset += 1000
            total = emb.get("total", 0)
            if not items or offset >= total:
                if len(out) < total:
                    # пустая страница раньше времени или список изменился во время чтения: неполный список нельзя
                    # принимать, иначе недостающие файлы сочтут удалёнными в облаке
                    raise ApiError("список папки %s неполный (получено %d из %d), повторю позже" % (path, len(out), total))
                return out

    def download_href(self, path: str) -> Optional[str]:
        q = urllib.parse.urlencode({"path": "disk:" + path})
        try:
            return self._get_json(self.base + "/resources/download?" + q)["href"]
        except NotFound:
            return None

    @staticmethod
    def fetch(href, tmp, size, progress=None, cancel=None):
        """Докачивает href в файл tmp, возвращает md5 всего содержимого.
        progress(байт_получено) вызывается по ходу; если cancel.is_set(), бросает Cancelled."""
        h = hashlib.md5()
        have = 0
        if os.path.exists(tmp):
            have = os.path.getsize(tmp)
            if have > size:
                os.remove(tmp)
                have = 0
            else:
                with open(tmp, "rb") as f:
                    while True:
                        b = f.read(1 << 20)
                        if not b:
                            break
                        h.update(b)
        if progress:
            progress(have)
        if have and have == size:
            return h.hexdigest()
        headers = {"Range": "bytes=%d-" % have} if have else {}
        r = urllib.request.urlopen(urllib.request.Request(href, headers=headers), timeout=60)
        with r:
            mode = "ab"
            if have and r.status != 206:
                have = 0
                h = hashlib.md5()
                mode = "wb"
            with open(tmp, mode) as f:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    b = r.read(1 << 18)
                    if not b:
                        break
                    f.write(b)
                    h.update(b)
                    have += len(b)
                    if progress:
                        progress(have)
        return h.hexdigest()
