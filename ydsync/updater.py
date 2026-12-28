"""Проверка и установка обновлений.

Раз в update_check_minutes минут (по умолчанию сутки) и по кнопке читает последний выпуск на GitHub.
С update_auto найденное обновление ставится само (Docker, Windows, macOS). Установка зависит от того, как поставлен ydsync:
- Windows (установщик): скачивает ydsync-<версия>-windows-setup.exe и запускает его тихо, он сам заменяет файлы и перезапускает демон;
- Linux (deb, rpm): скачивает пакет и ставит через pkexec (запрос пароля администратора в графическом сеансе);
  не вышло — показывает команду для терминала;
- Docker: вызывает вебхук стека в Portainer (контейнер сам себя заменить не может);
- macOS: даёт ссылку на образ .dmg.
"""
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

from . import __version__

log = logging.getLogger("ydsync")
REPO = "leshiy2k/ydsync"
API = "https://api.github.com/repos/%s/releases/latest" % REPO
PAGE = "https://github.com/%s/releases" % REPO
DAY = 24 * 3600
AUTO_KINDS = ("docker", "windows", "macos", "adm")      # deb и rpm просят пароль администратора: без человека не поставить
AUTO_RETRY = 6 * 3600                            # пауза между автоматическими попытками одной версии
AUTO_TRIES = 3                                   # и их число: сломанный установщик не должен крутиться вечно


def parse_version(v):
    m = re.match(r"^v?(\d+(?:\.\d+)*)", str(v or "").strip())
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def is_newer(latest, current):
    a, b = parse_version(latest), parse_version(current)
    return bool(a) and bool(b) and a > b


def adm_root():
    """Папка пакета Asustor ADM (/usr/local/AppCentral/ydsync), если мы запущены из неё, иначе пустая строка."""
    here = os.path.abspath(__file__)
    m = re.match(r"^(/usr/local/AppCentral/[^/]+)/lib/ydsync/", here)
    return m.group(1) if m else ""


def install_kind():
    """docker | windows | macos | deb | rpm | other"""
    if os.path.exists("/.dockerenv"):
        return "docker"
    if os.name == "nt":
        return "windows" if getattr(sys, "frozen", False) else "other"
    if sys.platform == "darwin":
        return "macos"
    if adm_root():
        return "adm"
    if os.path.isdir("/usr/lib/ydsync/ydsync") and os.path.abspath(__file__).startswith("/usr/lib/ydsync/"):   # поставлен пакетом
        if shutil.which("dpkg"):
            return "deb"
        if shutil.which("rpm"):
            return "rpm"
    return "other"


def mac_app_path():
    """Путь к ydsync.app, из которого запущен демон (только собранное приложение), иначе ''."""
    if sys.platform != "darwin" or not getattr(sys, "frozen", False):
        return ""
    p = os.path.abspath(sys.executable)
    while p and p != "/":
        if p.endswith(".app"):
            return p
        p = os.path.dirname(p)
    return ""


def pick_asset(assets, kind):
    pat = {"windows": r"-windows-setup\.exe$", "macos": r"-macos\.dmg$", "deb": r"\.deb$", "rpm": r"\.rpm$", "adm": r"_x86-64\.apk$"}.get(kind)
    if not pat:
        return None
    for a in assets or []:
        if re.search(pat, a.get("name", "")):
            return a
    return None


def _get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": "ydsync/" + __version__, "Accept": "application/vnd.github+json"})
    from .tls import github_context
    return urllib.request.urlopen(req, timeout=timeout, context=github_context())


def _member_safe(dest, n, m):
    """Элемент пакета не должен писать за пределы dest: ни через свою ссылку, ни через ссылку-родителя, уже распакованную ранее."""
    if m.issym():
        tgt = os.path.normpath(os.path.join(os.path.dirname(n), m.linkname))
        if os.path.isabs(m.linkname) or tgt.startswith("..") or os.path.isabs(tgt):
            return False
    cur = os.path.realpath(dest)
    parent = os.path.dirname(n)
    for x in [p for p in parent.split(os.sep) if p and p != "."]:
        cur = os.path.join(cur, x)
        if os.path.islink(cur):
            return False
    return True


class Updater:
    def __init__(self, cfg, db, restart=None):
        self.cfg, self.db = cfg, db
        self.restart = restart or (lambda: os._exit(3))
        self.lock = threading.Lock()
        self.state: dict = {"latest": "", "url": PAGE, "notes": "", "checked": 0.0, "error": "", "asset": None}
        self.busy = ""          # что делаем сейчас (для интерфейса)
        self.msg = ""           # последнее сообщение об установке
        self.cmd = ""           # команда для ручной установки, если автоматически не вышло
        self.auto_guard = lambda: True      # False: сейчас обновляться нельзя (например, идёт перенос папки зеркала)
        try:
            self.auto_state = json.loads(self.db.meta_get("update_auto_state") or "{}")   # версия -> {"n": попыток, "t": когда}
        except Exception:
            self.auto_state = {}
        try:
            raw = self.db.meta_get("update_state")
            if raw:
                self.state.update(json.loads(raw))
        except Exception:
            pass
        self._stop = threading.Event()

    # ---------- проверка ----------
    def check(self):
        try:
            with _get(API) as r:
                j = json.loads(r.read().decode("utf-8"))
            tag = j.get("tag_name", "")
            asset = pick_asset(j.get("assets"), install_kind())
            st = {"latest": tag.lstrip("v"), "url": j.get("html_url") or PAGE, "notes": (j.get("body") or "")[:1500],
                  "checked": time.time(), "error": "",
                  "asset": {k: asset.get(k) for k in ("name", "browser_download_url", "size", "digest")} if asset else None}
        except Exception as e:
            st = dict(self.state, checked=time.time(), error=str(e)[:200])
            log.warning("проверка обновлений: %s", e)
        with self.lock:
            self.state.update(st)
        try:
            self.db.meta_set("update_state", json.dumps(self.state))
        except Exception:
            pass
        return self.view()

    def view(self):
        with self.lock:
            s = dict(self.state)
        kind = install_kind()
        newer = is_newer(s.get("latest"), __version__)
        can = newer and (kind in ("windows", "deb", "rpm", "adm") and bool(s.get("asset")) or
                         kind == "macos" and bool(s.get("asset")) and bool(mac_app_path()) or
                         kind == "docker" and bool(self.cfg.get("update_webhook") or self._portainer_ok()))
        return {"available": newer, "latest": s.get("latest", ""), "current": __version__, "kind": kind, "url": s.get("url", PAGE),
                "notes": s.get("notes", ""), "checked": s.get("checked", 0), "error": s.get("error", ""),
                "can_install": bool(can), "asset": (s.get("asset") or {}).get("name"),
                "dl_url": (s.get("asset") or {}).get("browser_download_url") if kind == "macos" else "",
                "busy": self.busy, "msg": self.msg, "cmd": self.cmd,
                "auto": bool(self.cfg.get("update_auto")), "auto_ok": kind in AUTO_KINDS,
                "interval_min": self.interval() // 60,
                "webhook_set": bool(self.cfg.get("update_webhook") or self._portainer_ok())}

    def _portainer_ok(self):
        return bool(self.cfg.get("update_portainer_url") and self.cfg.get("update_portainer_token"))

    def _portainer_update(self):
        """Portainer CE: через его API пересоздаём стек с подтягиванием образа (вебхуки стеков есть только в Business)."""
        import ssl
        base = str(self.cfg["update_portainer_url"]).rstrip("/")
        hdr = {"X-API-Key": str(self.cfg["update_portainer_token"]), "User-Agent": "ydsync/" + __version__}
        ctx = None
        ca = str(self.cfg.get("update_portainer_ca") or "")
        if ca and base.startswith("https"):
            ctx = ssl.create_default_context(cafile=ca)             # проверка по своему CA, в том числе имени в сертификате
        elif self.cfg.get("update_portainer_insecure", True) and base.startswith("https"):
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE

        def call(path, data=None, method="GET", timeout=30):
            h = dict(hdr)
            body = None
            if data is not None:
                body = json.dumps(data).encode("utf-8")
                h["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=body, method=method, headers=h)
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                return json.loads(r.read().decode("utf-8") or "null")

        name = str(self.cfg.get("update_portainer_stack") or "ydsync")
        st = next((x for x in call("/api/stacks") or [] if x.get("Name") == name), None)
        if not st:
            raise RuntimeError("в Portainer нет стека «%s»" % name)
        sid, eid = st["Id"], st["EndpointId"]
        content = call("/api/stacks/%d/file" % sid).get("StackFileContent")
        if not content:
            raise RuntimeError("не удалось прочитать файл стека")
        body = {"stackFileContent": content, "env": st.get("Env") or [], "prune": False, "pullImage": True}
        self.busy = "Portainer пересоздаёт стек"
        try:
            call("/api/stacks/%d?endpointId=%d" % (sid, eid), body, "PUT", timeout=20)
        except (TimeoutError, ConnectionError, OSError) as e:
            # контейнер с ydsync заменяется посреди запроса: обрыв связи здесь ожидаем
            if isinstance(e, urllib.error.HTTPError):
                raise
            log.info("Portainer: связь оборвалась при пересоздании стека (%s), это нормально", e)

    def interval(self):
        """Секунд между проверками: update_check_minutes, но не чаще раза в 10 минут."""
        try:
            m = int(self.cfg.get("update_check_minutes") or 1440)
        except (TypeError, ValueError):
            m = 1440
        return max(10, m) * 60

    def tick(self, now=None):
        """Один шаг фонового потока: проверить, если подошёл срок (после ошибки сети повтор раньше), затем при update_auto поставить."""
        now = now or time.time()
        if self.cfg.get("update_check", True):
            wait = min(self.interval(), 1800) if self.state.get("error") else self.interval()
            if now - float(self.state.get("checked") or 0) >= wait - 5:
                self.check()
        self.auto_install(now)

    def auto_install(self, now=None):
        """update_auto: ставит найденную версию сама. Только Docker, Windows, macOS; файл обязан иметь контрольную сумму;
        не больше AUTO_TRIES попыток на версию с паузой AUTO_RETRY; не во время переноса зеркала."""
        now = now or time.time()
        if not self.cfg.get("update_auto") or self.busy:
            return False
        v = self.view()
        if not (v["available"] and v["can_install"] and v["kind"] in AUTO_KINDS):
            return False
        if v["kind"] != "docker" and not str(((self.state.get("asset") or {}).get("digest")) or "").startswith("sha256:"):
            log.warning("автообновление: у файла %s нет контрольной суммы, сам не ставлю (кнопка «Обновить» работает)", v["asset"])
            return False
        if not self.auto_guard():
            return False
        rec = self.auto_state.get(v["latest"]) or {"n": 0, "t": 0}
        if rec["n"] >= AUTO_TRIES or now - rec["t"] < AUTO_RETRY:
            return False
        self.auto_state = {v["latest"]: {"n": rec["n"] + 1, "t": now}}       # старые версии не копим
        try:
            self.db.meta_set("update_auto_state", json.dumps(self.auto_state))
        except Exception:
            pass
        log.info("автообновление: %s → %s (попытка %d из %d)", __version__, v["latest"], rec["n"] + 1, AUTO_TRIES)
        ok, msg = self.install()
        if not ok:
            log.warning("автообновление: %s", msg)
        return ok

    def loop(self):
        """Фоновый поток: первая проверка через минуту после запуска, дальше раз в минуту смотрит, не подошёл ли срок
        (интервал и галки читаются из настроек на ходу, перезапуск не нужен)."""
        if self._stop.wait(60):
            return
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("обновление")
            if self._stop.wait(60):
                return

    def start(self):
        threading.Thread(target=self.loop, daemon=True, name="updater").start()

    def stop(self):
        self._stop.set()

    # ---------- установка ----------
    def install(self):
        """Запускает установку в фоне. Возвращает (ok, сообщение)."""
        if self.busy:
            return False, "уже идёт: " + self.busy
        v = self.view()
        if not v["available"]:
            return False, "новой версии нет"
        if not v["can_install"]:
            return False, "на этой установке автоматическое обновление недоступно"
        self.msg = self.cmd = ""
        threading.Thread(target=self._install, args=(v["kind"],), daemon=True, name="update-install").start()
        return True, "обновление запущено"

    def _download(self, asset):
        d = tempfile.mkdtemp(prefix="ydsync-update-")
        dest = os.path.join(d, re.sub(r"[^\w.\-]", "_", asset["name"]))
        h = hashlib.sha256()
        total = int(asset.get("size") or 0)
        done = 0
        with _get(asset["browser_download_url"], timeout=60) as r, open(dest, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                done += len(chunk)
                self.busy = "скачиваю %s: %d%%" % (asset["name"], done * 100 // total) if total else "скачиваю " + asset["name"]
        dig = str(asset.get("digest") or "")
        if not dig.startswith("sha256:"):
            os.remove(dest)
            raise RuntimeError("у файла обновления нет контрольной суммы SHA-256: не устанавливаю")
        if dig[7:].lower() != h.hexdigest():
            os.remove(dest)
            raise RuntimeError("контрольная сумма не совпала")
        if total and done != total:
            raise RuntimeError("скачано %d из %d байт" % (done, total))
        return dest

    def _install_mac(self, dmg):
        """Монтирует .dmg и запускает отдельный сценарий: он останавливает демон и значок, заменяет приложение и запускает его."""
        dest = mac_app_path()
        if not dest:
            raise RuntimeError("не определён путь к ydsync.app")
        self.busy = "открываю образ"
        mnt = tempfile.mkdtemp(prefix="ydsync-mnt-")
        r = subprocess.run(["hdiutil", "attach", "-nobrowse", "-readonly", "-noverify", "-mountpoint", mnt, dmg],
                           capture_output=True, text=True, timeout=300)
        if r.returncode != 0:
            raise RuntimeError("не удалось открыть образ: " + ((r.stderr or r.stdout).strip().splitlines() or ["код %d" % r.returncode])[-1][:150])
        src = os.path.join(mnt, "ydsync.app")
        script = os.path.join(src, "Contents", "Resources", "mac-install.sh")
        if not os.path.isfile(script):
            subprocess.run(["hdiutil", "detach", mnt, "-force"], capture_output=True)
            raise RuntimeError("в образе нет сценария установки")
        tmp = os.path.join(tempfile.gettempdir(), "ydsync-mac-install.sh")
        shutil.copyfile(script, tmp)
        self.busy = "перезапуск"
        self.msg = "заменяю приложение; ydsync запустится сам (журнал: ~/Library/Logs/ydsync-install.log)"
        subprocess.Popen(["/bin/bash", tmp, src, dest, mnt], start_new_session=True, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _install_adm(self, apk):
        """Обновление пакета ADM на месте: из .apk (ZIP с data.tar.gz) файлы приложения раскладываются рядом и подменяют
        папку пакета целиком (CONTROL тоже обновляется). Работающий процесс держит старые файлы открытыми, до перезапуска это безопасно.
        Запись в App Central остаётся прежней версии, это только ярлык."""
        import tarfile
        import zipfile
        root = adm_root()
        if not root:
            raise RuntimeError("не определена папка пакета")
        new, old = root + ".new", root + ".old"
        for d in (new, old):
            shutil.rmtree(d, ignore_errors=True)
        os.makedirs(new)
        try:
            with zipfile.ZipFile(apk) as z:
                for member, dest in (("data.tar.gz", new), ("control.tar.gz", os.path.join(new, "CONTROL"))):
                    os.makedirs(dest, exist_ok=True)
                    with tarfile.open(fileobj=z.open(member), mode="r|gz") as t:
                        for m in t:
                            n = os.path.normpath(m.name)
                            if n.startswith(("/", "..")) or not (m.isreg() or m.isdir() or m.issym()):
                                continue
                            if not _member_safe(dest, n, m):
                                log.warning("пакет: элемент %r пропущен (путь или ссылка выходят за каталог пакета)", m.name)
                                continue
                            m.uid = m.gid = 0
                            m.uname = m.gname = ""
                            t.extract(m, dest)
            if not os.path.isfile(os.path.join(new, "bin", "ydsync-run")):
                raise RuntimeError("в пакете нет bin/ydsync-run")
            os.rename(root, old)
            try:
                os.rename(new, root)
            except OSError:
                os.rename(old, root)
                raise
        finally:
            shutil.rmtree(new, ignore_errors=True)
        shutil.rmtree(old, ignore_errors=True)

    def _restart_adm(self):
        """Перезапуск через скрипт пакета в отдельном сеансе: он остановит этот процесс и запустит новый."""
        ss = os.path.join(adm_root(), "CONTROL", "start-stop.sh")
        if os.path.exists(ss):
            subprocess.Popen(["/bin/sh", ss, "restart"], start_new_session=True, close_fds=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            self.restart()

    def _install(self, kind):
        try:
            if kind == "docker" and not self.cfg.get("update_webhook"):
                self.busy = "обращаюсь к Portainer"
                self._portainer_update()
                self.msg = "Portainer получил запрос: подтянет образ и пересоздаст контейнер (1–2 минуты), страница перезагрузится сама"
                return
            if kind == "docker":
                self.busy = "вызываю вебхук Portainer"
                req = urllib.request.Request(str(self.cfg["update_webhook"]), data=b"", method="POST",
                                             headers={"User-Agent": "ydsync/" + __version__})
                urllib.request.urlopen(req, timeout=60).read()
                self.msg = "Portainer получил запрос: обновит образ и пересоздаст контейнер (1–2 минуты), страница перезагрузится сама"
                return
            with self.lock:
                asset = dict(self.state["asset"])
            path = self._download(asset)
            if kind == "windows":
                self.busy = "запускаю установщик"
                args = [path, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS", "/FORCECLOSEAPPLICATIONS",
                        "/LOG=" + os.path.join(tempfile.gettempdir(), "ydsync-update.log")]
                flags = 0x00000008 | 0x00000200            # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
                try:
                    subprocess.Popen(args, creationflags=flags | 0x01000000, close_fds=True)   # + CREATE_BREAKAWAY_FROM_JOB
                except OSError:
                    subprocess.Popen(args, creationflags=flags, close_fds=True)
                self.msg = "установщик запущен; ydsync перезапустится сам"
                return
            if kind == "macos":
                self._install_mac(path)
                return
            if kind == "adm":
                self.busy = "заменяю файлы пакета"
                self._install_adm(path)
                self.msg = "пакет обновлён, перезапускаюсь"
                self.busy = "перезапуск"
                time.sleep(1.5)
                self._restart_adm()
                return
            if kind == "deb":
                cmd, manual = ["pkexec", "dpkg", "-i", path], "sudo apt install %s" % path
            else:
                cmd, manual = ["pkexec", "rpm", "-U", "--replacepkgs", path], "sudo dnf install %s" % path
            self.busy = "устанавливаю пакет (появится запрос пароля администратора)"
            if not shutil.which("pkexec"):
                self.cmd = manual
                self.msg = "нет pkexec: пакет скачан, поставь в терминале"
                return
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
            if r.returncode != 0:
                self.cmd = manual
                self.msg = "не удалось поставить из программы (%s): поставь в терминале" % (
                    (r.stderr or r.stdout or "код %d" % r.returncode).strip().splitlines()[-1][:120] if (r.stderr or r.stdout) else "код %d" % r.returncode)
                return
            self.msg = "пакет установлен, перезапускаюсь"
            self.busy = "перезапуск"
            time.sleep(1.5)
            self.restart()
        except Exception as e:
            log.warning("обновление: %s", e)
            self.msg = "ошибка: %s" % str(e)[:200]
        finally:
            if self.busy and self.busy != "перезапуск":
                self.busy = ""
