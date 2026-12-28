"""Вход в Яндекс через OAuth своего приложения (device flow: код вводится на странице Яндекса).

Нужно приложение, которое владелец сам зарегистрировал на https://oauth.yandex.ru (ClientID и пароль).
Токены лежат в <state_dir>/oauth.json с правами 600. Если входа через oauth.json не было,
используется старый файл token_file."""
import base64
import contextlib
import hashlib
import json
import os
import secrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

REFRESH_BEFORE = 14 * 86400      # обновлять токен за 14 дней до конца срока


class AuthError(Exception):
    pass


def _post(url, data, timeout=15):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise AuthError("нет связи с сервером авторизации: %s" % getattr(e, "reason", e))


class TokenStore:
    def __init__(self, cfg):
        self.base = str(cfg.get("oauth_base", "https://oauth.yandex.ru")).rstrip("/")
        self.path = os.path.join(cfg["state_dir"], "oauth.json")
        self.token_file = cfg["token_file"]
        self.default_client_id = str(cfg.get("oauth_client_id", "") or "")
        # пароль приложения: oauth.json > config.toml (oauth_client_secret) > вшитый при сборке (_secret.py)
        try:
            from . import _secret  # type: ignore[attr-defined]
            built = str(getattr(_secret, "CLIENT_SECRET", "") or "")
        except ImportError:
            built = ""
        self.default_client_secret = str(cfg.get("oauth_client_secret", "") or "") or built
        self.use_secret = bool(cfg.get("oauth_use_secret", True))
        self.lock = threading.RLock()
        self._refresh_lock = threading.Lock()       # одно обновление токена за раз: потоки с 401 не гонят его параллельно
        self._mtime = None
        self.d = {}
        self._last_refresh_try = 0.0
        self._reload()

    # ---------- файл ----------
    def _reload(self):
        try:
            m = os.stat(self.path).st_mtime_ns
        except OSError:
            self.d, self._mtime = {}, None
            return
        if m != self._mtime:
            try:
                with open(self.path, encoding="utf-8") as f:
                    self.d = json.load(f)
            except (OSError, ValueError):
                self.d = {}
            self._mtime = m

    def _write(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = "%s.%d.%d.tmp" % (self.path, os.getpid(), threading.get_ident())     # у каждого процесса и потока свой временный файл
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                with contextlib.suppress(OSError):
                    os.remove(tmp)
        self._mtime = os.stat(self.path).st_mtime_ns

    # ---------- состояние ----------
    def token(self):
        with self.lock:
            self._reload()
            t = self.d.get("access_token")
            if t:
                return t
        try:
            with open(self.token_file, encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""

    def info(self):
        with self.lock:
            self._reload()
            src = "oauth" if self.d.get("access_token") else ("token_file" if self.token() else "none")
            cid, sec = self.app()
            return {"source": src, "app_configured": bool(cid), "has_secret": bool(sec), "client_id": cid,
                    "has_refresh": bool(self.d.get("refresh_token")),
                    "expires_at": self.d.get("expires_at")}

    def app(self):
        with self.lock:
            self._reload()
            cid = self.d.get("client_id") or self.default_client_id
            if not self.use_secret:
                return cid, ""
            sec = self.d.get("client_secret", "")
            if not sec and cid == self.default_client_id:
                sec = self.default_client_secret      # вшитый пароль подходит только к вшитому ClientID
            return cid, sec

    def set_app(self, client_id, client_secret=""):
        """ClientID своего приложения обязателен, пароль (secret) нет: без него вход идёт через PKCE."""
        client_id, client_secret = client_id.strip(), (client_secret or "").strip()
        if not client_id:
            raise AuthError("нужен ClientID приложения")
        with self.lock:
            self._reload()
            self.d["client_id"] = client_id
            if client_secret:
                self.d["client_secret"] = client_secret
            self._write()

    def logout(self):
        with self.lock:
            self._reload()
            for k in ("access_token", "refresh_token", "expires_at"):
                self.d.pop(k, None)
            self._write()

    def _save_token(self, js):
        if "access_token" not in js:
            raise AuthError("в ответе нет access_token")
        with self.lock:
            self.d["access_token"] = js["access_token"]
            if js.get("refresh_token"):
                self.d["refresh_token"] = js["refresh_token"]
            if js.get("expires_in"):
                self.d["expires_at"] = time.time() + float(js["expires_in"])
            self._write()

    # ---------- device flow ----------
    def device_start(self):
        cid, _ = self.app()
        if not cid:
            raise AuthError("нужен ClientID приложения")
        dev = self._device_id()
        st, js = _post(self.base + "/device/code", {
            "client_id": cid, "device_id": dev, "device_name": ("ydsync " + socket.gethostname())[:100]})
        if st != 200 or "device_code" not in js:
            raise AuthError("Яндекс отклонил запрос кода: %s %s" % (st, js.get("error_description") or js.get("error") or ""))
        return js

    def _device_id(self):
        with self.lock:
            self._reload()
            if not self.d.get("device_id"):
                self.d["device_id"] = uuid.uuid4().hex
                self._write()
            return self.d["device_id"]

    # ---------- вход со ссылкой и кодом подтверждения (PKCE, без пароля приложения) ----------
    def pkce_start(self):
        cid, _ = self.app()
        if not cid:
            raise AuthError("сначала задай ClientID приложения")
        verifier = secrets.token_urlsafe(64)[:96]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        q = urllib.parse.urlencode({
            "response_type": "code", "client_id": cid, "code_challenge": challenge,
            "code_challenge_method": "S256", "device_id": self._device_id(),
            "device_name": ("ydsync " + socket.gethostname())[:100]})
        return self.base + "/authorize?" + q, verifier

    def pkce_finish(self, code, verifier):
        cid, sec = self.app()
        data = {"grant_type": "authorization_code", "code": code.strip(), "client_id": cid,
                "code_verifier": verifier}
        if sec:
            data["client_secret"] = sec
        st, js = _post(self.base + "/token", data)
        if st != 200:
            raise AuthError("Яндекс не принял код: %s" % (js.get("error_description") or js.get("error") or st))
        self._save_token(js)

    def device_poll(self, device_code):
        """('pending'|'slow'|'ok'|'error', сообщение)"""
        cid, sec = self.app()
        data = {"grant_type": "device_code", "code": device_code, "client_id": cid}
        if sec:
            data["client_secret"] = sec
        st, js = _post(self.base + "/token", data)
        if st == 200:
            self._save_token(js)
            return "ok", ""
        err = js.get("error", "")
        if err == "authorization_pending":
            return "pending", ""
        if err == "slow_down":
            return "slow", ""
        if err in ("invalid_client", "unauthorized_client") and not sec:
            return "error", ("Яндекс требует пароль приложения для этого входа. Задай его (ydsync auth app, "
                             "вкладка «Аккаунт») или используй вход через ссылку и код подтверждения (ydsync auth login --code)")
        self.last_poll_error = "%s %s" % (st, js.get("error_description") or err or "")
        if err in ("access_denied", "expired_token", "invalid_client", "unauthorized_client"):
            return "error", js.get("error_description") or err
        # всё остальное (в т.ч. нестандартные ответы Яндекса «ещё не подтверждено») считаем ожиданием
        return "pending", ""

    def login_blocking(self, on_code, sleep=time.sleep):
        """Для консоли: показывает код через on_code(js) и ждёт подтверждения."""
        js = self.device_start()
        on_code(js)
        interval = max(2, int(js.get("interval", 5)))
        deadline = time.time() + int(js.get("expires_in", 300))
        fails = 0
        while time.time() < deadline:
            sleep(interval)
            try:
                state, msg = self.device_poll(js["device_code"])
                fails = 0
            except AuthError as e:
                fails += 1
                if fails >= 4:
                    raise
                continue
            if state == "ok":
                return
            if state == "slow":
                interval += 5
            elif state == "error":
                raise AuthError(msg)
        raise AuthError("время ожидания вышло, запроси код заново (последний ответ Яндекса: %s)" % getattr(self, "last_poll_error", "-"))

    # ---------- обновление ----------
    def refresh(self):
        cid, sec = self.app()
        with self.lock:
            self._reload()
            rt = self.d.get("refresh_token")
        if not (rt and cid):
            return False
        data = {"grant_type": "refresh_token", "refresh_token": rt, "client_id": cid}
        if sec:
            data["client_secret"] = sec
        st, js = _post(self.base + "/token", data)
        if st != 200:
            raise AuthError("не удалось обновить токен: %s %s" % (st, js.get("error_description") or js.get("error") or ""))
        self._save_token(js)
        return True

    def refresh_report(self):
        """Для `auth refresh`: принудительное обновление, ответ без токенов."""
        cid, sec = self.app()
        with self.lock:
            self._reload()
            rt = self.d.get("refresh_token")
        if not rt:
            return False, "refresh_token не выдан (войди заново)"
        data = {"grant_type": "refresh_token", "refresh_token": rt, "client_id": cid}
        if sec:
            data["client_secret"] = sec
        st, js = _post(self.base + "/token", data)
        how = "с паролем приложения" if sec else "без пароля приложения"
        if st != 200 or "access_token" not in js:
            return False, "%s: HTTP %s %s" % (how, st, js.get("error_description") or js.get("error") or "")
        self._save_token(js)
        return True, "%s: обновлено, новый срок %s сек" % (how, js.get("expires_in", "?"))

    def try_refresh(self, used=None):
        """Не чаще раза в минуту; True, если токен обновлён. used: токен, с которым получили 401: если он уже сменился,
        другой поток обновил его только что, и повторять не нужно."""
        with self._refresh_lock:
            if used and self.token() != used:
                return True
            if time.time() - self._last_refresh_try < 60:
                return False
            self._last_refresh_try = time.time()
            try:
                return self.refresh()
            except AuthError:
                return False

    def maybe_refresh(self):
        with self.lock:
            self._reload()
            ea = self.d.get("expires_at")
        if ea and ea - time.time() < REFRESH_BEFORE:
            self.try_refresh()
