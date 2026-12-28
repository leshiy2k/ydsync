"""Приложение ydsync для рабочего стола (Linux, Windows, macOS): значок в трее, окно со статусом, кнопка «Настройки».

Это клиент веб-API демона: работает и с демоном на этой же машине, и с демоном на NAS
(адрес задаётся в «Настройки → Подключение»). Нужен PyQt5 (Ubuntu: python3-pyqt5).
Запуск: ydsync-tray (Windows и macOS: python -m ydsync.tray)
"""
import base64
import getpass
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from PyQt5 import QtCore, QtGui, QtWidgets
except ImportError:
    sys.stderr.write("Нужен PyQt5. Ubuntu: sudo apt install python3-pyqt5. "
                     "RedOS: sudo dnf install python3-qt5 (имя пакета проверь через dnf search qt5).\n")
    raise SystemExit(2)

def app_dir():
    """Папка настроек трея: ~/.config/ydsync, %APPDATA%\\ydsync, ~/Library/Application Support/ydsync."""
    if os.name == "nt":
        return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "ydsync")
    if sys.platform == "darwin":
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support", "ydsync")
    return os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "ydsync")


CONF = os.path.join(app_dir(), "tray.json")
DISK_URL = "https://disk.yandex.ru/client/disk"
# snap-chromium (Ubuntu) не может работать с профилем в ~/.config и сразу закрывается, поэтому он последний
CHROMIUM_LIKE = ("google-chrome", "google-chrome-stable", "yandex-browser", "yandex-browser-stable",
                 "microsoft-edge", "brave-browser", "chromium", "chromium-browser")


def _is_snap(exe):
    try:
        if os.path.realpath(exe).startswith("/snap/") or exe.startswith("/snap/"):
            return True
        with open(exe, "rb") as f:
            head = f.read(4096)
        return head[:2] == b"#!" and b"snap" in head
    except OSError:
        return False


def _browser_candidates():
    """Chromium-подобные браузеры для окна --app: (путь, снап ли)."""
    out = []
    if os.name == "nt":
        env = os.environ
        roots = [env.get(k) for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA") if env.get(k)]
        rel = ("Google\\Chrome\\Application\\chrome.exe", "Yandex\\YandexBrowser\\Application\\browser.exe",
               "Microsoft\\Edge\\Application\\msedge.exe", "BraveSoftware\\Brave-Browser\\Application\\brave.exe")
        for r in rel:                                   # порядок: по браузеру, потом по папкам
            for root in roots:
                out.append(os.path.join(root, r))
    elif sys.platform == "darwin":
        for app, exe in (("Google Chrome", "Google Chrome"), ("Yandex", "Yandex"), ("Microsoft Edge", "Microsoft Edge"),
                         ("Brave Browser", "Brave Browser"), ("Chromium", "Chromium")):
            out.append("/Applications/%s.app/Contents/MacOS/%s" % (app, exe))
            out.append(os.path.expanduser("~/Applications/%s.app/Contents/MacOS/%s" % (app, exe)))
    else:
        for name in CHROMIUM_LIKE:
            exe = shutil.which(name)
            if exe and not _is_snap(exe):
                out.append(exe)
    return [e for e in out if os.path.isfile(e)]


def open_app_window(url):
    """Веб-интерфейс открывается в браузере, выбранном у пользователя по умолчанию. Если он на Chromium
    (Chrome, Яндекс Браузер, Edge, Brave…), то отдельным окном без вкладок (--app); иначе обычной вкладкой.
    Браузер по умолчанию определить не удалось — берём первый найденный Chromium-подобный."""
    from . import browser
    default = browser.default_browser()
    if default:
        if os.path.isfile(default) and browser.is_chromium_like(default) and not browser.is_snap(default):
            cands = [default]
        else:
            return QtGui.QDesktopServices.openUrl(QtCore.QUrl(url))        # Firefox, Safari, snap-Chromium…
    else:
        cands = _browser_candidates()
    for exe in cands:
        prof = os.path.join(app_dir(), "app-profile")
        try:
            os.makedirs(prof, exist_ok=True)
            args = [exe, "--app=" + url, "--user-data-dir=" + prof, "--no-first-run", "--no-default-browser-check"]
            kw = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
            if os.name == "nt":
                kw["creationflags"] = 0x00000200          # CREATE_NEW_PROCESS_GROUP
            else:
                kw["start_new_session"] = True
                if sys.platform.startswith("linux"):
                    args.append("--class=ydsync")
            p = subprocess.Popen(args, **kw)
            try:
                if p.wait(timeout=1.5) != 0:          # закрылся сразу с ошибкой — пробуем следующий
                    continue
            except subprocess.TimeoutExpired:
                pass
            return True
        except OSError:
            continue
    return QtGui.QDesktopServices.openUrl(QtCore.QUrl(url))


def tlog(msg):
    """Журнал трея (app_dir()/tray.log) для диагностики на машинах без консоли."""
    try:
        os.makedirs(app_dir(), exist_ok=True)
        lp = os.path.join(app_dir(), "tray.log")
        if os.path.exists(lp) and os.path.getsize(lp) > 200000:
            os.replace(lp, lp + ".1")
        with open(lp, "a", encoding="utf-8") as f:
            f.write("%s pid=%d %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(), msg))
    except OSError:
        pass


DEFAULT = {"url": "http://127.0.0.1:8384", "user": "admin", "password": ""}


def load_conf():
    c = dict(DEFAULT)
    try:
        with open(CONF, encoding="utf-8") as f:
            c.update(json.load(f))
    except (OSError, ValueError):
        pass
    return c


def save_conf(c):
    os.makedirs(os.path.dirname(CONF), exist_ok=True)
    fd = os.open(CONF, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)     # в файле может быть пароль
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=1)


class Client:
    def __init__(self, conf):
        self.conf = conf

    def call(self, path, body=None, timeout=5):
        req = urllib.request.Request(self.conf["url"].rstrip("/") + path,
                                     data=None if body is None else json.dumps(body).encode(),
                                     method="GET" if body is None else "POST")
        if body is not None:
            req.add_header("X-YD", "1")
            req.add_header("Content-Type", "application/json")
        if self.conf.get("password"):
            tok = base64.b64encode(("%s:%s" % (self.conf["user"], self.conf["password"])).encode()).decode()
            req.add_header("Authorization", "Basic " + tok)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("error", "")
            except Exception:
                msg = ""
            raise RuntimeError("%s %s" % (e.code, msg or e.reason))
        except (urllib.error.URLError, OSError) as e:
            raise RuntimeError("нет связи с демоном: %s" % getattr(e, "reason", e))

    def is_local(self):
        return any(h in self.conf["url"] for h in ("//127.0.0.1", "//localhost", "//[::1]"))


def fmt(n):
    n = float(n or 0)
    for u in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if n < 1024 or u == "ТБ":
            return ("%.0f %s" if u in ("Б", "КБ") else "%.1f %s") % (n, u)
        n /= 1024


def make_icon(color):
    """Значок: облако с кольцом синхронизации на плашке цвета состояния (свой, не логотип Яндекса).
    Рисуется в нескольких размерах (меню macOS берёт 22 и 44 пикселя)."""
    big = _make_pixmap(color, 64)
    ic = QtGui.QIcon()
    for n in (16, 22, 24, 32, 44, 48, 64):
        ic.addPixmap(big.scaled(n, n, QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation))
    return ic


def _make_pixmap(color, size):
    """Рисунок значка размером size×size."""
    pm = QtGui.QPixmap(64, 64)
    pm.fill(QtCore.Qt.transparent)
    p = QtGui.QPainter(pm)
    p.setRenderHint(QtGui.QPainter.Antialiasing)
    c = QtGui.QColor(color)
    p.setPen(QtCore.Qt.NoPen)
    p.setBrush(c)
    p.drawRoundedRect(2, 2, 60, 60, 14, 14)
    p.setBrush(QtGui.QColor("white"))
    p.drawEllipse(QtCore.QPointF(21, 37), 9, 9)
    p.drawEllipse(QtCore.QPointF(32, 29), 12, 12)
    p.drawEllipse(QtCore.QPointF(44, 37), 8, 8)
    p.drawRect(21, 37, 23, 9)
    pen = QtGui.QPen(c, 3)
    pen.setCapStyle(QtCore.Qt.RoundCap)
    p.setPen(pen)
    p.setBrush(QtCore.Qt.NoBrush)
    # дуги: центр (32.5, 37.5), радиус 6.5; углы в 1/16 градуса
    r = QtCore.QRectF(26, 31, 13, 13)
    p.drawArc(r, 20 * 16, 150 * 16)
    p.drawArc(r, 200 * 16, 150 * 16)
    p.setPen(QtCore.Qt.NoPen)
    p.setBrush(c)
    p.drawPolygon(QtGui.QPolygonF([QtCore.QPointF(40.6, 29.6), QtCore.QPointF(41, 36), QtCore.QPointF(34.8, 34.4)]))
    p.drawPolygon(QtGui.QPolygonF([QtCore.QPointF(24.4, 46.4), QtCore.QPointF(24, 40), QtCore.QPointF(30.2, 41.6)]))
    p.end()
    return pm


class Poller(QtCore.QThread):
    got = QtCore.pyqtSignal(object, str)

    def __init__(self, client):
        super().__init__()
        self.client = client
        self._stop = threading.Event()

    def run(self):
        while not self._stop.is_set():
            try:
                self.got.emit(self.client.call("/api/status", timeout=4), "")
            except Exception as e:
                self.got.emit(None, str(e))
            self._stop.wait(3)

    def stop(self):
        self._stop.set()


class Task(QtCore.QThread):
    """Выполняет блокирующий вызов в потоке и отдаёт результат сигналом (чтобы окно не зависало)."""
    done = QtCore.pyqtSignal(object, str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self.fn = fn

    def run(self):
        try:
            self.done.emit(self.fn(), "")
        except Exception as e:
            self.done.emit(None, str(e))


class Copier(QtCore.QThread):
    """Копирует файл с демона на NAS (если демон не на этой машине) в ~/.cache/ydsync/open."""
    progress = QtCore.pyqtSignal(int, int)
    finished_ok = QtCore.pyqtSignal(str)
    failed = QtCore.pyqtSignal(str)

    def __init__(self, client, path, dest, parent=None):
        super().__init__(parent)
        self.client, self.path, self.dest = client, path, dest
        self.cancel = threading.Event()

    def run(self):
        try:
            c = self.client.conf
            url = c["url"].rstrip("/") + "/api/file?dl=1&path=" + urllib.parse.quote(self.path)
            req = urllib.request.Request(url)
            if c.get("password"):
                req.add_header("Authorization", "Basic " + base64.b64encode(
                    ("%s:%s" % (c["user"], c["password"])).encode()).decode())
            os.makedirs(os.path.dirname(self.dest), exist_ok=True)
            tmp = self.dest + ".part"
            with urllib.request.urlopen(req, timeout=30) as r, open(tmp, "wb") as f:
                total, got = int(r.headers.get("Content-Length") or 0), 0
                while True:
                    if self.cancel.is_set():
                        break
                    b = r.read(1 << 18)
                    if not b:
                        break
                    f.write(b)
                    got += len(b)
                    self.progress.emit(got, total)
            if self.cancel.is_set():
                os.remove(tmp)
                self.failed.emit("отменено")
                return
            os.replace(tmp, self.dest)
            self.finished_ok.emit(self.dest)
        except Exception as e:
            self.failed.emit(str(e))


class OpenDialog(QtWidgets.QDialog):
    """Окно «скачать и открыть»: прогресс и кнопка «Отмена»."""

    def __init__(self, client, path, parent=None):
        super().__init__(parent)
        self.client, self.path, self.jid = client, path, None
        self.copier = None
        self.setWindowTitle("Скачивание")
        self.setModal(False)
        self.resize(420, 130)
        lay = QtWidgets.QVBoxLayout(self)
        self.l_name = QtWidgets.QLabel(path.rsplit("/", 1)[-1])
        f = self.l_name.font()
        f.setBold(True)
        self.l_name.setFont(f)
        self.bar = QtWidgets.QProgressBar()
        self.bar.setRange(0, 1000)
        self.l_info = QtWidgets.QLabel("Запрашиваю ссылку…")
        self.btn = QtWidgets.QPushButton("Отмена")
        for w in (self.l_name, self.bar, self.l_info, self.btn):
            lay.addWidget(w)
        self.btn.clicked.connect(self.cancel)
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.poll)
        self.finished_flag = False
        self.cancel_early = False
        self.t = Task(lambda: client.call("/api/open", {"path": path}), self)
        self.t.done.connect(self.started)
        self.t.start()

    def started(self, r, err):
        if err:
            return self.fail(err)
        self.jid = r["id"]
        if self.cancel_early:
            return self.cancel()
        self.timer.start(300)

    def poll(self):
        if self.finished_flag or getattr(self, "_busy", False):
            return
        self._busy = True
        t = Task(lambda: self.client.call("/api/jobs", timeout=3), self)
        t.done.connect(self.got_jobs)
        t.start()

    def got_jobs(self, r, err):
        self._busy = False
        if err or self.finished_flag:
            return
        job = next((j for j in r["jobs"] if j["id"] == self.jid), None)
        if not job:
            return
        if job["state"] == "running":
            size = job["size"] or 1
            self.bar.setValue(int(min(1.0, job["done"] / size) * 1000))
            self.l_info.setText("Скачиваю из облака: %s из %s" % (fmt(job["done"]), fmt(job["size"])))
        elif job["state"] == "done":
            self.timer.stop()
            self.bar.setValue(1000)
            if self.client.is_local() and job.get("local"):
                self.finish(job["local"])
            else:
                dest = os.path.join(os.path.expanduser("~/.cache/ydsync/open"), *[x for x in self.path.split("/") if x])
                self.l_info.setText("Копирую с NAS…")
                self.bar.setValue(0)
                self.copier = Copier(self.client, self.path, dest, self)
                self.copier.progress.connect(lambda g, t_: (self.bar.setValue(int(min(1.0, g / max(t_, 1)) * 1000)),
                                                             self.l_info.setText("Копирую с NAS: %s из %s" % (fmt(g), fmt(t_)))))
                self.copier.finished_ok.connect(self.finish)
                self.copier.failed.connect(self.fail)
                self.copier.start()
        elif job["state"] == "cancelled":
            self.close_now()
        else:
            self.fail(job.get("error") or "ошибка")

    def cancel(self):
        if self.copier and self.copier.isRunning():
            self.copier.cancel.set()
        elif self.jid:
            threading.Thread(target=lambda: self._quiet(lambda: self.client.call("/api/jobs/cancel", {"id": self.jid})),
                             daemon=True).start()
            self.l_info.setText("Отменяю…")
        else:
            self.cancel_early = True       # задание ещё создаётся: отменим сразу после старта
            self.l_info.setText("Отменяю…")

    @staticmethod
    def _quiet(fn):
        try:
            fn()
        except Exception:
            pass

    def finish(self, local_path):
        self.finished_flag = True
        self.timer.stop()
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(local_path))      # xdg-open
        self.close_now()

    def fail(self, msg):
        self.finished_flag = True
        self.timer.stop()
        if msg != "отменено":
            QtWidgets.QMessageBox.warning(self, "ydsync", "Не удалось скачать: %s" % msg)
        self.close_now()

    def close_now(self):
        self.finished_flag = True
        self.timer.stop()
        self.accept()

    def reject(self):          # Esc / крестик = отмена
        self.cancel()


class Browser(QtWidgets.QWidget):
    """Обзор диска: галочки синхронизации, закрепление, двойной клик по файлу: скачать и открыть."""

    def __init__(self, client):
        super().__init__()
        self.client, self.cur, self.busy, self.items = client, "/", False, {}
        self.dialogs = []
        self.setWindowTitle("ydsync: папки и файлы")
        self.resize(760, 520)
        lay = QtWidgets.QVBoxLayout(self)
        top = QtWidgets.QHBoxLayout()
        self.b_up = QtWidgets.QPushButton("↑ Вверх")
        self.b_ref = QtWidgets.QPushButton("Обновить")
        self.l_path = QtWidgets.QLabel("/")
        top.addWidget(self.b_up)
        top.addWidget(self.l_path, 1)
        top.addWidget(self.b_ref)
        lay.addLayout(top)
        self.tree = QtWidgets.QTreeWidget()
        self.tree.setColumnCount(3)
        self.tree.setHeaderLabels(["Имя (галочка: синхронизировать)", "Размер", "Состояние"])
        self.tree.setRootIsDecorated(False)
        self.tree.setColumnWidth(0, 380)
        self.tree.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        lay.addWidget(self.tree, 1)
        self.l_hint = QtWidgets.QLabel("Двойной клик: папка открывается, файл скачивается и открывается связанной программой. "
                                       "Правая кнопка: закрепить.")
        self.l_hint.setWordWrap(True)
        lay.addWidget(self.l_hint)
        self.b_up.clicked.connect(self.up)
        self.b_ref.clicked.connect(lambda: self.load(True))
        self.tree.itemDoubleClicked.connect(self.dbl)
        self.tree.itemChanged.connect(self.changed)
        self.tree.customContextMenuRequested.connect(self.menu)
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(lambda: self.isVisible() and self.load(False))
        self.timer.start(8000)

    def showEvent(self, ev):
        super().showEvent(ev)
        self.load(True)

    def go(self, p):
        self.cur = p
        self.load(True)

    def up(self):
        if self.cur != "/":
            self.go(self.cur.rsplit("/", 1)[0] or "/")

    def load(self, force):
        if self.busy:
            return
        self.busy = True
        path = self.cur
        t = Task(lambda: self.client.call("/api/tree?path=" + urllib.parse.quote(path), timeout=60), self)
        t.done.connect(lambda r, err, p=path: self.loaded(r, err, p))
        t.start()

    def loaded(self, r, err, path):
        self.busy = False
        if path != self.cur:
            return self.load(True)
        self.l_path.setText(self.cur if not err else "%s: %s" % (self.cur, err))
        if err or not r:
            return
        self.tree.blockSignals(True)
        self.tree.clear()
        self.items = {}
        for e in r["items"]:
            it = QtWidgets.QTreeWidgetItem([("📁 " if e["type"] == "dir" else "📄 ") + e["name"],
                                            "" if e["type"] == "dir" else fmt(e["size"]), self.state_text(e)])
            flags = it.flags() | QtCore.Qt.ItemIsUserCheckable
            it.setFlags(flags)
            cs = QtCore.Qt.Checked if e["selected"] else (QtCore.Qt.PartiallyChecked if e.get("partial") else QtCore.Qt.Unchecked)
            it.setCheckState(0, cs)
            if e["pinned"]:
                it.setText(0, it.text(0) + "  📌")
            it.setData(0, QtCore.Qt.UserRole, e["path"])
            self.items[e["path"]] = e
            self.tree.addTopLevelItem(it)
        self.tree.blockSignals(False)

    @staticmethod
    def state_text(e):
        if e.get("local_only"):
            return "Пустая (только на устройстве)" if e.get("empty") else "↑ только на устройстве, ожидает выгрузки"
        if e["type"] == "file":
            return "скачан" if e.get("downloaded") else ("в очереди" if e["selected"] or e["pinned"] else "")
        if e.get("scanned"):
            s = "%d файлов, %s" % (e["files"], fmt(e["bytes"]))
            if e["selected"] or e["pinned"] or e.get("partial"):
                s += "; скачано %d" % e["local_files"]
            return s
        return "ещё читается…" if e["selected"] else "не прочитано"

    def dbl(self, it, col):
        e = self.items.get(it.data(0, QtCore.Qt.UserRole))
        if not e:
            return
        if e["type"] == "dir":
            self.go(e["path"])
        else:
            self.open_file(e["path"])

    def open_file(self, path):
        d = OpenDialog(self.client, path, self)
        self.dialogs.append(d)
        d.finished.connect(lambda _=0, x=d: self.dialogs.remove(x) if x in self.dialogs else None)
        d.show()

    def changed(self, it, col):
        e = self.items.get(it.data(0, QtCore.Qt.UserRole))
        if not e or col != 0:
            return
        want = it.checkState(0) == QtCore.Qt.Checked
        if not want and (e.get("local_files") or e.get("downloaded")):
            n = e.get("local_files") or 1
            if QtWidgets.QMessageBox.question(
                    self, "ydsync", "Снять синхронизацию с «%s»?\nСкачанные файлы (%d) будут удалены с диска. "
                    "В облаке они останутся. Закреплённые останутся." % (e["name"], n)) != QtWidgets.QMessageBox.Yes:
                self.load(True)
                return
        t = Task(lambda: self.client.call("/api/select", {"path": e["path"], "selected": want}), self)
        t.done.connect(lambda r, err: (QtWidgets.QMessageBox.warning(self, "ydsync", err) if err else None, self.load(True)))
        t.start()

    def menu(self, pos):
        it = self.tree.itemAt(pos)
        e = self.items.get(it.data(0, QtCore.Qt.UserRole)) if it else None
        if not e:
            return
        m = QtWidgets.QMenu(self)
        a_open = m.addAction("Скачать и открыть") if e["type"] == "file" else m.addAction("Открыть папку")
        a_pin = m.addAction("Снять закрепление" if e["pin_own"] else "Закрепить (всегда скачано)")
        a_pin.setEnabled(e["pin_own"] or not e["pinned"])
        r = m.exec_(self.tree.viewport().mapToGlobal(pos))
        if r == a_open:
            self.dbl(it, 0)
        elif r == a_pin:
            t = Task(lambda: self.client.call("/api/pin", {"path": e["path"], "pinned": not e["pin_own"]}), self)
            t.done.connect(lambda r, err: self.load(True))
            t.start()



class SettingsDialog(QtWidgets.QDialog):
    def __init__(self, client, parent=None):
        super().__init__(parent)
        self.client = client
        self.setWindowTitle("ydsync: подключение и аккаунт")
        self.resize(560, 560)
        self.edits = {}
        self.restart_needed = []
        lay = QtWidgets.QVBoxLayout(self)
        self.tabs = QtWidgets.QTabWidget()
        lay.addWidget(self.tabs)

        # --- вкладка «Подключение» (настройки самого приложения) ---
        w = QtWidgets.QWidget()
        f = QtWidgets.QFormLayout(w)
        self.url = QtWidgets.QLineEdit(client.conf["url"])
        self.user = QtWidgets.QLineEdit(client.conf["user"])
        self.pw = QtWidgets.QLineEdit(client.conf["password"])
        self.pw.setEchoMode(QtWidgets.QLineEdit.Password)
        f.addRow("Адрес демона:", self.url)
        f.addRow("Логин:", self.user)
        f.addRow("Пароль:", self.pw)
        f.addRow(QtWidgets.QLabel("Демон на этом компьютере: http://127.0.0.1:8384.\n"
                                  "Демон на NAS: http://адрес-NAS:8384."))
        self.tabs.addTab(w, "Подключение")

        # --- вкладка «Аккаунт» (вход в Яндекс по коду) ---
        acc = QtWidgets.QWidget()
        av = QtWidgets.QVBoxLayout(acc)
        self.l_acc = QtWidgets.QLabel("…")
        self.l_acc.setWordWrap(True)
        self.l_flow = QtWidgets.QLabel("")
        self.l_flow.setOpenExternalLinks(True)
        self.l_flow.setWordWrap(True)
        self.cid = QtWidgets.QLineEdit()
        self.csec = QtWidgets.QLineEdit()
        self.csec.setEchoMode(QtWidgets.QLineEdit.Password)
        self.csec.setPlaceholderText("не обязателен")
        self.code = QtWidgets.QLineEdit()
        self.code.setPlaceholderText("код подтверждения с страницы Яндекса")
        self.b_code = QtWidgets.QPushButton("Подтвердить код")
        self.code.hide()
        self.b_code.hide()
        self.b_code.clicked.connect(self.send_code)
        self.b_app = QtWidgets.QPushButton("Сохранить данные приложения")
        self.b_in = QtWidgets.QPushButton("Войти")
        self.b_out = QtWidgets.QPushButton("Выйти")
        fa = QtWidgets.QFormLayout()
        fa.addRow("ClientID своего приложения:", self.cid)
        fa.addRow("Пароль приложения:", self.csec)
        av.addWidget(self.l_acc)
        av.addWidget(self.l_flow)
        av.addWidget(self.code)
        av.addWidget(self.b_code)
        rb = QtWidgets.QHBoxLayout()
        rb.addWidget(self.b_in)
        rb.addWidget(self.b_out)
        av.addLayout(rb)
        av.addLayout(fa)
        av.addWidget(self.b_app)
        hint = QtWidgets.QLabel("Приложение регистрируется один раз на oauth.yandex.ru/client/new "
                                "(платформа «Веб-сервисы», права Яндекс.Диска на чтение). "
                                "Вход по коду: нажми «Войти», открой ссылку на любом устройстве и введи код.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: gray;")
        av.addWidget(hint)
        av.addStretch(1)
        self.tabs.addTab(acc, "Аккаунт")
        self.acc_timer = QtCore.QTimer(self)
        self.acc_timer.timeout.connect(self.load_acc)
        self.b_app.clicked.connect(self.save_app)
        self.b_in.clicked.connect(self.login)
        self.b_out.clicked.connect(self.logout)

        # настройки синхронизации живут в веб-интерфейсе (вкладка «Настройки»), здесь только подключение и вход
        self.writable = False
        self.msg = QtWidgets.QLabel("Подключение к демону и вход в Яндекс. Остальные настройки: окно ydsync, вкладка «Настройки».")
        self.msg.setWordWrap(True)
        lay.addWidget(self.msg)
        row = QtWidgets.QHBoxLayout()
        self.b_save = QtWidgets.QPushButton("Сохранить")
        self.b_restart = QtWidgets.QPushButton("Перезапустить демон")
        self.b_close = QtWidgets.QPushButton("Закрыть")
        for b in (self.b_save, self.b_restart, self.b_close):
            row.addWidget(b)
        lay.addLayout(row)
        self.b_save.clicked.connect(self.save)
        self.b_restart.clicked.connect(self.restart)
        self.b_close.clicked.connect(self.accept)
        self.load_acc()
        self.tabs.setCurrentIndex(0)

    def load(self):
        return

    def _load_unused(self):
        body = QtWidgets.QWidget()
        form = QtWidgets.QFormLayout(body)
        self.edits = {}
        try:
            data = self.client.call("/api/settings")
        except Exception as e:
            form.addRow(QtWidgets.QLabel("Не удалось получить настройки демона:\n%s" % e))
            self.daemon_tab.setWidget(body)
            self.tabs.setCurrentIndex(self.tabs.count() - 1)
            return
        self.writable = data["writable"]
        for fl in data["fields"]:
            kind = fl["kind"]
            if kind == "bool":
                ed = QtWidgets.QCheckBox()
                ed.setChecked(str(fl["value"]).lower() == "true")
            elif kind.startswith("enum:"):
                ed = QtWidgets.QComboBox()
                ed.addItems(kind.split(":")[1:])
                ed.setCurrentText(str(fl["value"]))
            else:
                ed = QtWidgets.QLineEdit("" if kind == "secret" else str(fl["value"]))
                if kind == "secret":
                    ed.setEchoMode(QtWidgets.QLineEdit.Password)
                    ed.setPlaceholderText("задан, пусто: не менять" if fl.get("set") else "не задан")
            ed.setEnabled(not fl.get("locked") and self.writable)
            label = fl["label"] + (" ⟳" if fl["restart"] else "")
            cell = QtWidgets.QWidget()
            h = QtWidgets.QHBoxLayout(cell)
            h.setContentsMargins(0, 0, 0, 0)
            h.addWidget(ed)
            if kind == "path" and self.client.is_local() and not fl.get("locked"):
                b = QtWidgets.QPushButton("Обзор…")
                b.clicked.connect(lambda _=False, ed=ed, k=fl["key"]: self.browse(ed, k == "mirror_root"))
                h.addWidget(b)
            tip = fl.get("locked") or fl.get("hint") or ""
            if tip:
                ed.setToolTip(tip)
                cell2 = QtWidgets.QWidget()
                v = QtWidgets.QVBoxLayout(cell2)
                v.setContentsMargins(0, 0, 0, 0)
                v.setSpacing(0)
                v.addWidget(cell)
                lb = QtWidgets.QLabel(tip)
                lb.setWordWrap(True)
                lb.setStyleSheet("color: gray; font-size: 11px;")
                v.addWidget(lb)
                cell = cell2
            form.addRow(label + ":", cell)
            self.edits[fl["key"]] = (fl, ed)
        self.daemon_tab.setWidget(body)
        self.msg.setText("Файл: %s%s. ⟳ = применяется после перезапуска демона." %
                         (data["config_path"], "" if self.writable else " (только чтение)"))

    def load_acc(self):
        try:
            i = self.client.call("/api/auth")
        except Exception as e:
            self.l_acc.setText("Нет связи с демоном: %s" % e)
            return
        src = {"oauth": "вход через OAuth", "token_file": "токен из файла", "none": "нет"}[i["source"]]
        self.l_acc.setText("Не выполнен вход в Яндекс" if i["source"] == "none" else
                           "Аккаунт: %s (%s%s)" % (i.get("login") or "не удалось проверить", src,
                                                   ", токен обновляется сам" if i.get("has_refresh") else ""))
        if not self.cid.text():
            self.cid.setText(i.get("client_id", ""))
        self.b_in.setEnabled(i["app_configured"])
        f = i["flow"]
        coding = f["state"] == "pending" and f.get("mode") == "code"
        self.code.setVisible(coding)
        self.b_code.setVisible(coding)
        if coding:
            self.acc_timer.stop()
            self.l_flow.setText("Подтверди доступ на открывшейся странице Яндекса (или открой ссылку на другом "
                                'устройстве: <a href="%s">ссылка</a>) и введи код подтверждения:' % f["url"])
        elif f["state"] == "pending":
            self.l_flow.setText('Открой <a href="%s">%s</a> и введи код: <b style="font-size:20px">%s</b><br>Жду подтверждения…'
                                % (f["url"], f["url"], f["user_code"]))
            if not self.acc_timer.isActive():
                self.acc_timer.start(2000)
        else:
            self.acc_timer.stop()
            self.l_flow.setText({"error": "Не удалось войти: %s" % f.get("msg", ""), "ok": "Вход выполнен"}.get(f["state"], ""))

    def save_app(self):
        try:
            self.client.call("/api/auth/app", {"client_id": self.cid.text(), "client_secret": self.csec.text()})
            self.csec.clear()
        except Exception as e:
            self.l_flow.setText("Ошибка: %s" % e)
        self.load_acc()

    def send_code(self):
        try:
            self.client.call("/api/auth/code", {"code": self.code.text()})
            self.code.clear()
        except Exception as e:
            self.l_flow.setText("Ошибка: %s" % e)
            return
        self.load_acc()

    def login(self):
        try:
            f = self.client.call("/api/auth/start", {})
            QtGui.QDesktopServices.openUrl(QtCore.QUrl(f["url"]))
        except Exception as e:
            self.l_flow.setText("Ошибка: %s" % e)
        self.load_acc()

    def logout(self):
        if QtWidgets.QMessageBox.question(self, "ydsync", "Выйти? Токен будет удалён с машины, где работает демон.") \
                == QtWidgets.QMessageBox.Yes:
            try:
                self.client.call("/api/auth/logout", {})
            except Exception as e:
                self.l_flow.setText("Ошибка: %s" % e)
            self.load_acc()

    def browse(self, edit, inside_option=False):
        """Выбор папки; для зеркала есть галочка «Создать YandexDisk внутри»."""
        start = edit.text() or os.path.expanduser("~")
        was_inside = False
        if inside_option and os.path.basename(start.rstrip("/")) == "YandexDisk":
            start, was_inside = os.path.dirname(start.rstrip("/")) or "/", True
        while start != "/" and not os.path.isdir(start):
            start = os.path.dirname(start) or "/"
        dlg = QtWidgets.QFileDialog(self, "Выбери папку", start)
        dlg.setFileMode(QtWidgets.QFileDialog.Directory)
        dlg.setOption(QtWidgets.QFileDialog.ShowDirsOnly, True)
        dlg.setOption(QtWidgets.QFileDialog.DontUseNativeDialog, True)   # только так можно добавить галочку
        cb = None
        if inside_option:
            cb = QtWidgets.QCheckBox("Создать YandexDisk внутри")
            cb.setChecked(was_inside)
            lay = dlg.layout()
            lay.addWidget(cb, lay.rowCount(), 0, 1, max(1, lay.columnCount()))
        if dlg.exec_() and dlg.selectedFiles():
            d = dlg.selectedFiles()[0]
            if cb is not None and cb.isChecked():
                d = os.path.join(d, "YandexDisk")
            edit.setText(d)

    @staticmethod
    def val(e):
        if isinstance(e, QtWidgets.QCheckBox):
            return "true" if e.isChecked() else "false"
        return e.currentText() if isinstance(e, QtWidgets.QComboBox) else e.text()

    def save(self):
        conf = {"url": self.url.text().strip() or DEFAULT["url"], "user": self.user.text().strip() or "admin",
                "password": self.pw.text()}
        changed_conn = conf != self.client.conf
        values = {k: self.val(e) for k, (fl, e) in self.edits.items()
                  if not fl.get("locked") and self.val(e) != ("" if fl["kind"] == "secret" else
                                                              str(fl["value"]).lower() if fl["kind"] == "bool" else str(fl["value"]))}
        action = None
        old_mirror = next((str(fl["value"]) for k, (fl, e) in self.edits.items() if k == "mirror_root"), None)
        if "mirror_root" in values:
            box = QtWidgets.QMessageBox(self)
            box.setWindowTitle("Папка зеркала")
            box.setText("Папка зеркала меняется:\n%s\n→ %s\n\nПеренести содержимое по новому адресу?" % (old_mirror, values["mirror_root"]))
            box.setInformativeText("«Не переносить»: в новой папке файлы скачаются заново, старая папка останется на месте.")
            b_move = box.addButton("Перенести", QtWidgets.QMessageBox.AcceptRole)
            b_keep = box.addButton("Не переносить", QtWidgets.QMessageBox.DestructiveRole)
            box.addButton("Отмена", QtWidgets.QMessageBox.RejectRole)
            box.exec_()
            if box.clickedButton() == b_move:
                action = "move"
            elif box.clickedButton() == b_keep:
                action = "keep"
            else:
                values.pop("mirror_root")
        try:
            if values and self.writable:
                r = self.client.call("/api/settings", {"values": values, "mirror_action": action})
                self.restart_needed = r["restart_required"]
                note = ("Сохранено: " + ", ".join(r["changed"]) if r["changed"] else "Изменений нет")
                if r["restart_required"]:
                    note += ". Нужен перезапуск демона: " + ", ".join(r["restart_required"])
                if r.get("moving"):
                    note = "Идёт перенос папки зеркала (прогресс в главном окне), потом демон перезапустится."

                self.msg.setText(note)
        except Exception as e:
            self.msg.setText("Ошибка: %s" % e)
            return
        if changed_conn:
            self.client.conf.update(conf)
            save_conf(self.client.conf)
        self.load()

    def restart(self):
        if QtWidgets.QMessageBox.question(self, "ydsync", "Перезапустить демон? Загрузки продолжатся с места остановки.") \
                != QtWidgets.QMessageBox.Yes:
            return
        try:
            self.client.call("/api/restart", {})
            self.msg.setText("Перезапуск… демон вернётся через несколько секунд.")
        except Exception as e:
            self.msg.setText("Ошибка: %s" % e)


class Main(QtWidgets.QWidget):
    def __init__(self, client):
        super().__init__()
        self.client = client
        self.setWindowTitle("ydsync")
        self.resize(460, 300)
        lay = QtWidgets.QVBoxLayout(self)
        self.l_phase = QtWidgets.QLabel("…")
        f = self.l_phase.font()
        f.setBold(True)
        f.setPointSize(f.pointSize() + 2)
        self.l_phase.setFont(f)
        self.l_speed = QtWidgets.QLabel("")
        self.bar = QtWidgets.QProgressBar()
        self.bar.setRange(0, 1000)
        self.l_tot = QtWidgets.QLabel("")
        self.l_act = QtWidgets.QLabel("")
        self.l_list = QtWidgets.QListWidget()
        self.l_list.setMinimumHeight(90)
        self.l_list.setVisible(False)
        self.b_list = QtWidgets.QToolButton()
        self.b_list.setCheckable(True)
        self.b_list.setArrowType(QtCore.Qt.RightArrow)
        self.b_list.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
        self.b_list.setText("Файлы, которые качаются сейчас")
        self.b_list.setAutoRaise(True)
        self.b_list.toggled.connect(lambda on: (self.b_list.setArrowType(QtCore.Qt.DownArrow if on else QtCore.Qt.RightArrow),
                                                self.l_list.setVisible(on and self.l_list.count() > 0)))
        self.l_list.setToolTip("Файлы, которые качаются сейчас (полный путь, скачано / размер)")
        self.l_err = QtWidgets.QLabel("")
        self.l_err.setStyleSheet("color: #c0392b;")
        self.l_err.setWordWrap(True)
        for w in (self.l_phase, self.l_speed, self.bar, self.l_tot, self.l_act, self.b_list, self.l_list, self.l_err):
            lay.addWidget(w)
        lay.addStretch(1)
        row = QtWidgets.QHBoxLayout()
        self.b_browse = QtWidgets.QPushButton("Обзор папок и файлов")
        self.b_web = QtWidgets.QPushButton("В браузере")
        self.b_set = QtWidgets.QPushButton("Настройки")
        self.b_conn = QtWidgets.QPushButton("Подключение")
        self.b_scan = QtWidgets.QPushButton("Синхронизировать сейчас")
        for b in (self.b_browse, self.b_web, self.b_scan, self.b_set, self.b_conn):
            row.addWidget(b)
        lay.addLayout(row)
        self.browser = Browser(client)
        self.b_browse.clicked.connect(self.show_browser)
        self.b_web.clicked.connect(self.open_web)
        self.b_set.clicked.connect(self.settings)
        self.b_conn.clicked.connect(self.connection)
        self.b_scan.clicked.connect(self.rescan)
        self.state = ("grey", "Нет данных")

    def show_browser(self):
        self.browser.show()
        self.browser.raise_()
        self.browser.activateWindow()

    def open_web(self):
        open_app_window(self.client.conf["url"])

    def open_mirror(self):
        """«Показать в Проводнике»: открыть папку зеркала в файловом менеджере (только для демона на этом компьютере)."""
        try:
            j = self.client.call("/api/settings")
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "ydsync", str(e))
            return
        root = next((str(f["value"]) for f in j.get("fields", []) if f.get("key") == "mirror_root"), "")
        if root and not os.path.isdir(root):
            try:
                os.makedirs(root, exist_ok=True)
            except OSError:
                pass
        if root and os.path.isdir(root):
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(root))
        else:
            QtWidgets.QMessageBox.information(self, "ydsync", "Папка синхронизации не найдена на этом компьютере: %s" % root)

    @staticmethod
    def open_disk_site():
        QtGui.QDesktopServices.openUrl(QtCore.QUrl(DISK_URL))

    def settings(self):
        """Настройки синхронизации: вкладка «Настройки» веб-интерфейса. Демон не отвечает — окно подключения."""
        try:
            self.client.call("/api/status")
        except Exception:
            QtWidgets.QMessageBox.information(self, "ydsync", "Демон не отвечает. Проверь адрес и пароль.")
            return self.connection()
        open_app_window(self.client.conf["url"].rstrip("/") + "/#set")

    def connection(self):
        SettingsDialog(self.client, self).exec_()

    def check_update(self):
        """Меню трея «Проверить обновление»: спрашивает демон, и если вышла новая версия, предлагает установить."""
        try:
            u = self.client.call("/api/update/check", {})
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "ydsync", "Не удалось проверить обновление: %s" % e)
            return
        if u.get("error"):
            QtWidgets.QMessageBox.warning(self, "ydsync", "Не удалось проверить обновление: %s" % u["error"])
            return
        if not u.get("available"):
            QtWidgets.QMessageBox.information(self, "ydsync", "Установлена последняя версия (%s)." % u.get("current", ""))
            return
        head = "Доступно обновление: %s (у вас %s)." % (u["latest"], u["current"])
        if u.get("can_install"):
            if QtWidgets.QMessageBox.question(self, "ydsync", head + "\nУстановить сейчас? Демон перезапустится.") \
                    != QtWidgets.QMessageBox.Yes:
                return
            try:
                self.client.call("/api/update/install", {})
            except Exception as e:
                QtWidgets.QMessageBox.warning(self, "ydsync", "Не удалось начать обновление: %s" % e)
                return
            QtWidgets.QMessageBox.information(self, "ydsync", "Обновление запущено. Ход и результат видны в окне ydsync; "
                                              "демон перезапустится сам.")
            return
        link = u.get("dl_url") or u.get("url")
        why = ("В настройках не указан доступ к Portainer (адрес и токен)." if u.get("kind") == "docker"
               else "На этой установке автоматическое обновление недоступно.")
        if QtWidgets.QMessageBox.question(self, "ydsync", "%s\n%s\nОткрыть страницу выпуска?" % (head, why)) \
                == QtWidgets.QMessageBox.Yes and link:
            QtGui.QDesktopServices.openUrl(QtCore.QUrl(link))

    def restart_daemon(self):
        """Меню трея «Перезапустить демон»: службу на этом компьютере перезапускает systemd, иначе просим демон выйти
        (его поднимает systemd или политика перезапуска Docker на NAS)."""
        if QtWidgets.QMessageBox.question(self, "ydsync", "Перезапустить демон? Загрузки продолжатся с места остановки.") \
                != QtWidgets.QMessageBox.Yes:
            return
        err = ""
        done = False
        if self.client.is_local():
            from . import autostart
            done, msg = autostart.daemon_restart()
            if not done:
                err = msg
        if not done:
            try:
                self.client.call("/api/restart", {})
                done = True
            except Exception as e:
                err = err or str(e)
        if done:
            self.l_err.setText("Перезапуск… демон вернётся через несколько секунд.")
        else:
            self.l_err.setText("Не удалось перезапустить демон: %s" % err)
        return done

    def rescan(self):
        try:
            self.client.call("/api/rescan", {})
        except Exception as e:
            self.l_err.setText(str(e))

    def update_status(self, s, err):
        if s is None:
            self.state = ("#7f8c8d", "ydsync: " + err)
            self.l_phase.setText("Нет связи с демоном")
            self.l_err.setText(err)
            self.l_speed.setText("")
            return
        t = s.get("totals")
        speed = s["speed_bps"]
        self.l_phase.setText("Состояние: " + s["phase"])
        self.l_speed.setText(("Скорость: %s/с, %.1f файлов/с" % (fmt(speed), s["files_per_s"])) if speed > 1 else "")
        if t:
            self.bar.setValue(int(min(1.0, t["done_bytes"] / max(t["sel_bytes"], 1)) * 1000))
            self.l_tot.setText("Скачано %d из %d файлов, %s из %s" % (
                t["done_files"], t["sel_files"], fmt(t["done_bytes"]), fmt(t["sel_bytes"])))
        self.l_act.setText("Сейчас передаётся файлов: %d" % s["active_n"] if s["active_n"] else "")
        self.b_list.setVisible(bool(s["active_n"]))
        rows = ["%s   %s / %s" % (a["path"], fmt(a["done"]), fmt(a["size"])) for a in s["active"]]
        if [self.l_list.item(i).text() for i in range(self.l_list.count())] != rows:
            self.l_list.clear()
            self.l_list.addItems(rows)
        self.l_list.setVisible(self.b_list.isChecked() and bool(rows))
        errs = []
        if s.get("fatal"):
            errs.append("Остановлено: " + s["fatal"])
        mv = s.get("move")
        if mv and mv.get("state") == "running":
            errs.append("Перенос папки зеркала: %s" % ("переименование…" if mv.get("mode") == "rename" else
                                                       "%s из %s" % (fmt(mv["done"]), fmt(mv["total"]))))
        elif mv and mv.get("state") == "error":
            errs.append("Перенос не удался: %s" % mv.get("msg", ""))
        if s.get("no_login"):
            errs.append("Нет входа в Яндекс: Настройки → Аккаунт → Войти")
        if s.get("blocked_delete"):
            errs.append("К удалению %d файлов: подтверди в браузере (лимит защиты)" % s["blocked_delete"])
        aa = s.get("archive_alert")
        if aa:
            errs.append("За сутки в архив ушло %d файлов (порог %d): проверь журнал, пока архив не очистился" % (aa["n"], aa["limit"]))
        up = s.get("upload") or {}
        if up.get("blocked_upload"):
            errs.append("К выгрузке в облако %d файлов: подтверди в веб-интерфейсе (лимит защиты)" % up["blocked_upload"])
        if up.get("blocked_delete"):
            errs.append("На устройстве пропало %d файлов: решение об удалении в облаке за тобой, открой веб-интерфейс" % up["blocked_delete"])
        if s.get("halted"):
            errs.insert(0, "ДЕМОН ОСТАНОВЛЕН: ничего не удаляется и не синхронизируется (меню трея → «Продолжить»)")
        self.l_err.setText("\n".join(errs))
        if s.get("halted"):
            self.state = ("#c0392b", "ydsync: ОСТАНОВЛЕН пользователем")
        elif errs:
            self.state = ("#c0392b", "ydsync: требуется внимание")
        elif speed > 1 or s["active_n"]:
            self.state = ("#2b6cff", "ydsync: загрузка %s/с" % fmt(speed))
        else:
            self.state = ("#1a9b55", "ydsync: %s" % s["phase"])

    def closeEvent(self, ev):      # закрытие окна сворачивает в трей
        ev.ignore()
        self.hide()


def start_local_daemon(client):
    """Демон на этом компьютере не отвечает: запускаем службу systemd, задание Планировщика или LaunchAgent."""
    if not client.is_local():
        return
    from . import autostart
    try:
        if autostart.mac_heal():                   # macOS: LaunchAgent мог остаться с путём к временной копии приложения
            tlog("автозапуск macOS переписан на текущий путь приложения")
    except Exception as e:
        tlog("mac_heal: %s" % e)
    try:
        client.call("/api/status", timeout=2)
        return
    except Exception:
        pass
    autostart.daemon_start()


def _daemon_later(client):
    try:
        start_local_daemon(client)
    except Exception as e:
        tlog("запуск демона: %s" % e)


def mac_bootstrap():
    """macOS, собранное приложение. Главный исполняемый файл ydsync.app — сам трей (запуск через скрипт и exec
    прячет значок в macOS 26). Поэтому то, что раньше делал скрипт запуска, делаем здесь.
    Возвращает True, если запуск закончен (приложение ставит себя в «Программы»)."""
    if sys.platform != "darwin" or not getattr(sys, "frozen", False):
        return False
    exe = os.path.realpath(sys.executable)
    bundle = exe
    while bundle != "/" and not bundle.endswith(".app"):
        bundle = os.path.dirname(bundle)
    if bundle == "/":
        return False
    if len(sys.argv) == 1:                               # двойной щелчок в Finder: как раньше с --open
        sys.argv.append("--open")
    if bundle.startswith(("/Volumes/", "/private/var/folders/")):
        script = os.path.join(bundle, "Contents", "Resources", "mac-install.sh")
        tmp = os.path.join(tempfile.gettempdir(), "ydsync-mac-install.sh")
        if os.path.isfile(script):                       # запущено из образа или временной копии: ставим в Программы
            shutil.copyfile(script, tmp)
            mnt = os.path.dirname(bundle) if bundle.startswith("/Volumes/") else ""
            tlog("запуск из %s: устанавливаю в /Applications" % bundle)
            subprocess.Popen(["/bin/bash", tmp, bundle, "/Applications/ydsync.app", mnt], start_new_session=True,
                             close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    mark = os.path.join(app_dir(), ".autostart-set")
    if not os.path.exists(mark):                         # первый запуск: автозапуск демона и значка при входе
        from . import autostart
        cli = os.path.join(autostart.frozen_dir(), "ydsync")
        try:
            r = subprocess.run([cli, "autostart", "on"], capture_output=True, text=True, timeout=60)
            tlog("автозапуск включён (код %d) %s" % (r.returncode, (r.stdout + r.stderr).strip()[:200]))
            if r.returncode == 0:
                os.makedirs(app_dir(), exist_ok=True)
                open(mark, "w").close()
        except Exception as e:
            tlog("автозапуск: %s" % e)
    return False


def main():
    if mac_bootstrap():
        return 0
    app = QtWidgets.QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("ydsync")
    app.setWindowIcon(make_icon("#2f80ed"))           # значок в заголовках всех окон (иначе серый по умолчанию)
    client = Client(load_conf())
    tlog("запуск %s, Qt %s, трей доступен: %s" % (" ".join(sys.argv[1:]) or "(без параметров)", QtCore.QT_VERSION_STR,
                                                   QtWidgets.QSystemTrayIcon.isSystemTrayAvailable()))
    lock_path = os.path.join(tempfile.gettempdir(), "ydsync-tray-%s.lock" % getpass.getuser())
    lock = QtCore.QLockFile(lock_path)
    lock.setStaleLockTime(0)
    if not lock.tryLock(100):                         # трей уже запущен: только открыть окно, если просили
        tlog("трей уже запущен (замок %s), второй экземпляр завершается" % lock_path)
        if "--minimized" not in sys.argv and "--status" not in sys.argv:
            open_app_window(client.conf["url"])
        return 0
    win = Main(client)
    tray = QtWidgets.QSystemTrayIcon(make_icon("#7f8c8d"))
    menu = QtWidgets.QMenu()
    act_web = menu.addAction("Открыть ydsync")
    act_site = menu.addAction("Открыть сайт Яндекс.Диск")
    act_dir = menu.addAction("Показать папку синхронизации в Проводнике")
    act_dir.setEnabled(client.is_local())
    if not client.is_local():
        act_dir.setToolTip("Демон работает на другой машине (NAS): папка недоступна этому компьютеру")
    act_show = menu.addAction("Окно состояния")
    act_scan = menu.addAction("Синхронизировать сейчас")
    act_set = menu.addAction("Настройки…")
    act_conn = menu.addAction("Подключение к демону…")
    act_upd = menu.addAction("Проверить обновление")
    act_restart = menu.addAction("Перезапустить демон")
    act_halt = menu.addAction("⛔ Остановить демон!")
    menu.addSeparator()
    act_quit = menu.addAction("Выход")
    act_show.triggered.connect(lambda: (win.show(), win.raise_(), win.activateWindow()))
    act_web.triggered.connect(win.open_web)
    act_site.triggered.connect(win.open_disk_site)
    act_dir.triggered.connect(win.open_mirror)
    act_scan.triggered.connect(win.rescan)
    act_set.triggered.connect(win.settings)
    act_conn.triggered.connect(win.connection)
    act_upd.triggered.connect(win.check_update)

    def do_restart():
        if win.restart_daemon():
            tray.showMessage("ydsync", "Демон перезапускается…", QtWidgets.QSystemTrayIcon.Information, 4000)
        elif win.l_err.text():
            tray.showMessage("ydsync", win.l_err.text(), QtWidgets.QSystemTrayIcon.Warning, 8000)
    act_restart.triggered.connect(do_restart)
    halted = [False]

    def do_halt():
        try:                                          # без подтверждения: кнопка нужна, когда дорога каждая секунда
            client.call("/api/resume" if halted[0] else "/api/halt", {})
        except Exception as e:
            tray.showMessage("ydsync", "Не удалось передать команду демону: %s" % e, QtWidgets.QSystemTrayIcon.Warning, 8000)
    act_halt.triggered.connect(do_halt)
    act_quit.triggered.connect(app.quit)
    tray.setContextMenu(menu)
    tray.activated.connect(lambda r: act_web.trigger() if r == QtWidgets.QSystemTrayIcon.Trigger else None)
    tray.show()
    tlog("значок показан: visible=%s, место на экране %s, значок пуст: %s" % (
        tray.isVisible(), tray.geometry().getRect(), tray.icon().isNull()))
    QtCore.QTimer.singleShot(200, lambda: _daemon_later(client))   # запуск демона не должен задерживать появление значка

    last = [None]

    def on_status(s, err):
        win.update_status(s, err)
        h = bool(s and s.get("halted"))
        if h != halted[0]:
            halted[0] = h
            act_halt.setText("▶ Продолжить работу демона" if h else "⛔ Остановить демон!")
        color, tip = win.state
        if color != last[0]:
            tray.setIcon(make_icon(color))
            last[0] = color
        tray.setToolTip(tip)

    poller = Poller(client)
    poller.got.connect(on_status)
    poller.start()
    if "--status" in sys.argv:
        win.show()
    elif "--minimized" not in sys.argv:               # ярлык, запуск вручную, --open: открыть ydsync; автозапуск (--minimized): только значок в трее
        open_app_window(client.conf["url"])
    code = app.exec_()
    poller.stop()
    poller.wait(2000)
    return code


if __name__ == "__main__":
    sys.exit(main())
