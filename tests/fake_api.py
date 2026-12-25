"""Имитация нужных методов API Диска для тестов (без сети)."""
import hashlib
import http.server
import json
import posixpath
import threading
import urllib.parse


class Fake:
    def __init__(self):
        self.files = {}      # путь -> bytes
        self.dirs = {"/"}
        self.rev = 1000
        self.fail_5xx = 0    # сколько ближайших запросов к resources вернуть 503
        self.fail_429 = 0    # сколько ближайших запросов к resources вернуть 429
        self.requests = 0
        self.recent = []
        self.lu_calls = 0
        self.mtime = "2026-12-01T10:00:00+00:00"
        self.srv = None
        self.reject_token = None
        self.trash_items = []
        self.public = {}
        self.deny_write = False
        self.uploads = []
        self.partial, self.resumed, self.cut_at, self.range_hint, self.reject_resume = {}, [], None, False, False
        self.trashed = []

    def _mkdirs(self, p):
        while p not in self.dirs:
            self.dirs.add(p)
            p = posixpath.dirname(p)

    def put(self, path, data, recent=False):
        if recent:
            self.recent.append(path)
        self._mkdirs(posixpath.dirname(path))
        self.files[path] = data
        self.rev += 1

    def mkdir(self, path):
        self._mkdirs(path)
        self.rev += 1

    def delete(self, path):
        self.files = {p: d for p, d in self.files.items() if p != path and not p.startswith(path + "/")}
        self.dirs = {d for d in self.dirs if d != path and not d.startswith(path + "/")} | {"/"}
        self.rev += 1

    def trash_delete(self, path):
        """Удаление в корзину: объект пропадает, в корзине появляется запись с origin_path."""
        snap_f = {p: d for p, d in self.files.items() if p == path or p.startswith(path + "/")}
        snap_d = {d for d in self.dirs if d == path or d.startswith(path + "/")}
        self.trash_items.append({"path": "trash:/%s_%d" % (posixpath.basename(path), len(self.trash_items) + 1),
                                 "name": posixpath.basename(path), "type": "dir" if path in self.dirs else "file",
                                 "origin_path": "disk:" + path, "size": sum(len(d) for d in snap_f.values()),
                                 "deleted": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
                                 "_f": snap_f, "_d": snap_d, "_o": path})
        if path in snap_f:
            self.trash_items[-1].update({"md5": hashlib.md5(snap_f[path]).hexdigest(), "size": len(snap_f[path]),
                                         "file": "@TRASHDL@" + path})
        self.delete(path)

    def children(self, path):
        out = []
        for d in sorted(self.dirs):
            if d != "/" and posixpath.dirname(d) == path:
                out.append({"name": posixpath.basename(d), "type": "dir", "modified": self.mtime})
                if d in self.public:
                    out[-1]["public_url"] = self.public[d]
        for f, data in sorted(self.files.items()):
            if posixpath.dirname(f) == path:
                out.append({"name": posixpath.basename(f), "type": "file", "modified": self.mtime,
                            "size": len(data), "md5": hashlib.md5(data).hexdigest()})
                if f in self.public:
                    out[-1]["public_url"] = self.public[f]
        return out

    def start(self):
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                u = urllib.parse.urlparse(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                if u.path.startswith("/dl/"):
                    return self.dl(urllib.parse.unquote(u.path[3:]))
                if u.path.startswith("/trashdl/"):
                    fp = urllib.parse.unquote(u.path[len("/trashdl"):])
                    for it in fake.trash_items:
                        if fp in it["_f"]:
                            data = it["_f"][fp]
                            self.send_response(200)
                            self.send_header("Content-Length", str(len(data)))
                            self.end_headers()
                            self.wfile.write(data)
                            return
                    return self._json(404, {"error": "no"})
                if self.headers.get("Authorization", "")[6:] not in ("test", "AT1", "AT2") or \
                        self.headers.get("Authorization", "")[6:] == fake.reject_token:
                    return self._json(401, {"error": "Unauthorized"})
                fake.requests += 1
                if fake.fail_5xx > 0 and u.path.endswith("/resources"):
                    fake.fail_5xx -= 1
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if fake.fail_429 > 0 and u.path.endswith("/resources"):
                    fake.fail_429 -= 1
                    self.send_response(429)
                    self.send_header("Retry-After", "0")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if u.path == "/v1/disk":
                    return self._json(200, {"revision": fake.rev, "user": {"login": "tester"},
                                            "total_space": 1100000000000, "used_space": 990000000000, "trash_size": 5000000000})
                if u.path == "/v1/disk/resources/public":
                    allp = sorted(fake.public)
                    lim, off = int(q.get("limit", 20)), int(q.get("offset", 0))
                    items = [{"path": "disk:" + x, "name": posixpath.basename(x), "type": "dir" if x in fake.dirs else "file",
                              "size": len(fake.files.get(x, b"")), "modified": fake.mtime, "public_url": fake.public[x]}
                             for x in allp[off:off + lim]]
                    return self._json(200, {"items": items, "limit": lim, "offset": off})
                if u.path == "/v1/disk/resources":
                    p = q["path"][5:]
                    p = p if p == "/" else p.rstrip("/")
                    if p in fake.files:       # как у настоящего API: у файла метаданные без _embedded
                        data = fake.files[p]
                        r = {"name": posixpath.basename(p), "type": "file", "modified": fake.mtime,
                             "size": len(data), "md5": hashlib.md5(data).hexdigest()}
                        if p in fake.public:
                            r["public_url"] = fake.public[p]
                        return self._json(200, r)
                    if p not in fake.dirs:
                        return self._json(404, {"error": "DiskNotFoundError"})
                    items = fake.children(p)
                    off, lim = int(q.get("offset", 0)), int(q.get("limit", 20))
                    r = {"_embedded": {"total": len(items), "items": items[off:off + lim]}}
                    if p in fake.public:
                        r["public_url"] = fake.public[p]
                    return self._json(200, r)
                if u.path == "/v1/disk/resources/last-uploaded":
                    fake.lu_calls += 1
                    return self._json(200, {"items": [{"path": "disk:" + p, "modified": fake.mtime}
                                                      for p in fake.recent[-int(q.get("limit", 20)):]]})
                if u.path == "/v1/disk/trash/resources" and q.get("path", "trash:/") != "trash:/":
                    top = next((i for i in fake.trash_items
                                if q["path"] == i["path"] or q["path"].startswith(i["path"] + "/")), None)
                    if top is None:
                        return self._json(404, {"error": "DiskNotFoundError"})
                    cloud = top["_o"] + q["path"][len(top["path"]):]
                    out = []
                    for d in sorted(top["_d"]):
                        if d != cloud and posixpath.dirname(d) == cloud:
                            out.append({"name": posixpath.basename(d), "type": "dir", "path": q["path"] + "/" + posixpath.basename(d)})
                    for f, data in sorted(top["_f"].items()):
                        if posixpath.dirname(f) == cloud and f != top["_o"]:
                            out.append({"name": posixpath.basename(f), "type": "file", "size": len(data),
                                        "md5": hashlib.md5(data).hexdigest(), "modified": fake.mtime,
                                        "path": q["path"] + "/" + posixpath.basename(f),
                                        "file": "http://127.0.0.1:%d/trashdl%s" % (fake.srv.server_address[1], urllib.parse.quote(f))})
                    off, lim = int(q.get("offset", 0)), int(q.get("limit", 20))
                    return self._json(200, {"_embedded": {"items": out[off:off + lim], "total": len(out)}})
                if u.path == "/v1/disk/trash/resources":
                    off, lim = int(q.get("offset", 0)), int(q.get("limit", 20))
                    page = fake.trash_items[off:off + lim]
                    page = [dict(i, file=i["file"].replace("@TRASHDL@", "http://127.0.0.1:%d/trashdl" % fake.srv.server_address[1])
                                 + "") if "file" in i else i for i in page]
                    page = [{k: v for k, v in i.items() if not k.startswith("_")} for i in page]
                    return self._json(200, {"_embedded": {"items": page, "total": len(fake.trash_items),
                                                          "offset": off, "limit": lim}, "type": "dir"})
                if u.path == "/v1/disk/resources/upload":
                    p = q["path"][5:]
                    if p in fake.files and q.get("overwrite") != "true":
                        return self._json(409, {"error": "DiskResourceAlreadyExistsError"})
                    if fake.deny_write:
                        return self._json(403, {"error": "DiskForbiddenError"})
                    if posixpath.dirname(p) not in fake.dirs:
                        return self._json(409, {"error": "DiskPathDoesntExistsError"})
                    href = "http://127.0.0.1:%d/up%s" % (fake.srv.server_address[1], urllib.parse.quote(p))
                    return self._json(200, {"href": href, "method": "PUT"})
                if u.path == "/v1/disk/resources/download":
                    p = q["path"][5:]
                    if p not in fake.files:
                        return self._json(404, {"error": "DiskNotFoundError"})
                    href = "http://127.0.0.1:%d/dl%s" % (fake.srv.server_address[1],
                                                         urllib.parse.quote(p))
                    return self._json(200, {"href": href, "method": "GET"})
                return self._json(404, {"error": "no route"})

            def do_POST(self):
                u = urllib.parse.urlparse(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                if u.path in ("/v1/disk/resources/move", "/v1/disk/resources/copy"):
                    src, dst = q["from"][5:].rstrip("/"), q["path"][5:].rstrip("/")
                    if src not in fake.files and src not in fake.dirs:
                        return self._json(404, {"error": "DiskNotFoundError"})
                    if dst in fake.files or dst in fake.dirs or posixpath.dirname(dst) not in fake.dirs:
                        return self._json(409, {"error": "DiskPathPointsToExistingDirectoryError"})
                    mv = u.path.endswith("/move")
                    for f, data in list(fake.files.items()):
                        if f == src or f.startswith(src + "/"):
                            fake.files[dst + f[len(src):]] = data
                            if mv:
                                del fake.files[f]
                    for d in list(fake.dirs):
                        if d == src or d.startswith(src + "/"):
                            fake.dirs.add(dst + d[len(src):])
                            if mv:
                                fake.dirs.discard(d)
                    fake._mkdirs(posixpath.dirname(dst))
                    fake.rev += 1
                    return self._json(201, {"href": "x", "method": "GET"})
                self._json(404, {"error": "no route"})

            def do_PUT(self):
                u = urllib.parse.urlparse(self.path)
                if u.path.startswith("/up/"):
                    n = int(self.headers.get("Content-Length") or 0)
                    key = urllib.parse.unquote(u.path[3:])
                    cr = self.headers.get("Content-Range")
                    if cr:
                        start = int(cr.split()[1].split("-")[0])
                        part = fake.partial.get(key, b"")
                        if start != len(part) or fake.reject_resume:
                            self.rfile.read(n)
                            self.send_response(412)
                            if fake.range_hint:
                                self.send_header("Range", "bytes=0-%d" % (len(part) - 1))
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        fake.resumed.append(key)
                        data = part + self.rfile.read(n)
                        fake.partial.pop(key, None)
                    elif fake.cut_at is not None and n > fake.cut_at:
                        fake.partial[key] = self.rfile.read(fake.cut_at)
                        fake.cut_at = None
                        self.connection.close()                  # обрыв посреди передачи
                        return
                    else:
                        data = self.rfile.read(n)
                    fake.files[urllib.parse.unquote(u.path[3:])] = data
                    fake.rev += 1
                    fake.uploads.append(urllib.parse.unquote(u.path[3:]))
                    self.send_response(201)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                if u.path == "/v1/disk/resources":
                    if fake.deny_write:
                        return self._json(403, {"error": "DiskForbiddenError"})
                    p = q["path"][5:].rstrip("/")
                    if p in fake.dirs:
                        return self._json(409, {"error": "DiskPathPointsToExistingDirectoryError"})
                    if posixpath.dirname(p) not in fake.dirs:
                        return self._json(409, {"error": "DiskPathDoesntExistsError"})
                    fake.mkdir(p)
                    return self._json(201, {"href": "x"})
                if u.path == "/v1/disk/trash/resources/restore":
                    it = next((i for i in fake.trash_items if i["path"] == q["path"]), None)
                    if it is None:
                        return self._json(404, {"error": "DiskNotFoundError"})
                    origin = it["origin_path"][5:]
                    if origin in fake.files or origin in fake.dirs or posixpath.dirname(origin) not in fake.dirs:
                        return self._json(409, {"error": "conflict"})
                    for d in sorted(it["_d"]):
                        fake.dirs.add(d)
                    for f, data in it["_f"].items():
                        fake.files[f] = data
                    fake.trash_items.remove(it)
                    fake.rev += 1
                    return self._json(201, {"href": "x", "method": "GET"})
                if u.path == "/v1/disk/resources/unpublish":
                    p = q["path"][5:].rstrip("/")
                    if p not in fake.files and p not in fake.dirs:
                        return self._json(404, {"error": "DiskNotFoundError"})
                    fake.public.pop(p, None)
                    return self._json(200, {"href": "x", "method": "GET"})
                if u.path == "/v1/disk/resources/publish":
                    p = q["path"][5:].rstrip("/")
                    if p not in fake.files and p not in fake.dirs:
                        return self._json(404, {"error": "DiskNotFoundError"})
                    fake.public[p] = "https://yadi.sk/d/fake%d" % (len(fake.public) + 1)
                    return self._json(200, {"href": "x", "method": "GET"})
                self._json(404, {"error": "no route"})

            def do_DELETE(self):
                u = urllib.parse.urlparse(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                if u.path == "/v1/disk/trash/resources":
                    it = next((i for i in fake.trash_items if i["path"] == q.get("path")), None)
                    if it is None:
                        return self._json(404, {"error": "DiskNotFoundError"})
                    fake.trash_items.remove(it)
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if u.path == "/v1/disk/resources":
                    p = q["path"][5:].rstrip("/")
                    if p not in fake.files and p not in fake.dirs:
                        return self._json(404, {"error": "DiskNotFoundError"})
                    fake.trashed.append((p, q.get("permanently")))
                    fake.delete(p)
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._json(404, {"error": "no route"})

            def dl(self, p):
                data = fake.files.get(p)
                if data is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                rng = self.headers.get("Range")
                start = 0
                code = 200
                if rng and rng.startswith("bytes="):
                    start = int(rng[6:].split("-")[0])
                    code = 206
                body = data[start:]
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return "http://127.0.0.1:%d/v1/disk" % self.srv.server_address[1]

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()
