"""Автозапуск демона при входе пользователя: `ydsync autostart on|off|status`.

Linux:   пользовательская служба systemd ydsync.service (ставится пакетами deb/rpm);
Windows: задание Планировщика «при входе» с перезапуском при сбое; для компьютеров без входа пользователя
         `service-config` печатает настройки службы для WinSW (сама WinSW скачивается отдельно);
macOS:   LaunchAgent в ~/Library/LaunchAgents.
"""
import getpass
import os
import plistlib
import subprocess
import sys
import time
import tempfile
from xml.sax.saxutils import escape

TASK_NAME = "ydsync"
LABEL = "io.github.leshiy2k.ydsync"


def frozen_dir():
    """Папка с программами ydsync, ydsync-daemon, ydsync-tray в собранном виде. В ydsync.app (macOS) трей запускается
    из Contents/MacOS (главный исполняемый файл), остальные программы лежат в Contents/Resources/app."""
    d = os.path.dirname(os.path.realpath(sys.executable))
    if sys.platform == "darwin" and d.endswith(os.sep + "Contents" + os.sep + "MacOS"):
        return os.path.join(os.path.dirname(d), "Resources", "app")
    return d


def daemon_command():
    """Команда запуска демона: [исполняемый файл, аргументы...]. В Windows без консольного окна (pythonw)."""
    exe = sys.executable
    if getattr(sys, "frozen", False):                       # собранный вид (PyInstaller): рядом лежит ydsync-daemon
        return [os.path.join(frozen_dir(), "ydsync-daemon" + (".exe" if os.name == "nt" else ""))]
    if os.name == "nt":
        w = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.exists(w):
            exe = w
    return [exe, "-m", "ydsync", "daemon"]


def _quote_win(arg):
    return '"%s"' % arg if (" " in arg or not arg) else arg


def task_xml(cmd=None, user=None, description="ydsync: зеркало Яндекс Диска"):
    """XML задания Планировщика Windows: запуск при входе пользователя, без ограничения по времени, без остановки на
    батарее, перезапуск раз в минуту при сбое (в том числе при перезапуске демона из интерфейса)."""
    cmd = cmd or daemon_command()
    if user is None:
        dom = os.environ.get("USERDOMAIN") or os.environ.get("COMPUTERNAME") or "."
        user = "%s\\%s" % (dom, getpass.getuser())
    args = " ".join(_quote_win(a) for a in cmd[1:])
    return """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>%(desc)s</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>%(user)s</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>%(user)s</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>%(exe)s</Command>
      <Arguments>%(args)s</Arguments>
    </Exec>
  </Actions>
</Task>
""" % {"desc": escape(description), "user": escape(user), "exe": escape(cmd[0]), "args": escape(args)}


def launchd_plist(cmd=None, label=LABEL, log=None):
    """LaunchAgent macOS: запуск при входе, перезапуск, если демон завершился с ошибкой (код не 0)."""
    cmd = cmd or daemon_command()
    log = log or os.path.join(os.path.expanduser("~"), "Library", "Logs", "ydsync.log")
    d = {"Label": label, "ProgramArguments": list(cmd), "RunAtLoad": True,
         "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 20, "ProcessType": "Background",
         "StandardOutPath": log, "StandardErrorPath": log,
         "EnvironmentVariables": {"PYTHONUNBUFFERED": "1"}}
    return plistlib.dumps(d)


def winsw_xml(cmd=None, user=None, config=None, service_id="ydsync"):
    """Настройки службы для WinSW (https://github.com/winsw/winsw): для компьютера, где синхронизация нужна без входа
    пользователя. Пароль учётной записи сюда не пишется: его спросит `ydsync-service.exe install /p`."""
    cmd = cmd or daemon_command()
    exe = cmd[0]
    if os.name == "nt" and exe.lower().endswith("pythonw.exe"):
        exe = exe[:-len("pythonw.exe")] + "python.exe"             # у службы нет окна, консольный python подходит
    if user is None:
        dom = os.environ.get("USERDOMAIN") or "."
        user = "%s\\%s" % (dom, getpass.getuser())
    env = '  <env name="YDSYNC_CONFIG" value="%s"/>\n' % escape(config, {'"': "&quot;"}) if config else ""
    return """<service>
  <id>%(id)s</id>
  <name>ydsync</name>
  <description>ydsync: зеркало Яндекс Диска</description>
  <executable>%(exe)s</executable>
  <arguments>%(args)s</arguments>
%(env)s  <env name="YDSYNC_SUPERVISED" value="1"/>
  <env name="PYTHONUNBUFFERED" value="1"/>
  <serviceaccount>
    <username>%(user)s</username>
    <allowservicelogon>true</allowservicelogon>
  </serviceaccount>
  <onfailure action="restart" delay="10 sec"/>
  <onfailure action="restart" delay="20 sec"/>
  <onfailure action="restart" delay="60 sec"/>
  <resetfailure>1 hour</resetfailure>
  <log mode="roll"/>
</service>
""" % {"id": escape(service_id), "exe": escape(exe), "args": escape(" ".join(_quote_win(a) for a in cmd[1:])),
       "env": env, "user": escape(user)}


def _run(args, **kw):
    try:
        p = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=60, **kw)
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)


# ---------- Windows ----------
def _win_on(name=TASK_NAME):
    fd, path = tempfile.mkstemp(suffix=".xml")
    try:
        with os.fdopen(fd, "w", encoding="utf-16") as f:
            f.write(task_xml())
        rc, out = _run(["schtasks", "/Create", "/TN", name, "/XML", path, "/F"])
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    return rc == 0, out or "задание «%s» создано" % name


def _win_off(name=TASK_NAME):
    rc, out = _run(["schtasks", "/Delete", "/TN", name, "/F"])
    return rc == 0, out


def _win_status(name=TASK_NAME):
    rc, out = _run(["schtasks", "/Query", "/TN", name])
    return rc == 0, out


# ---------- macOS ----------
def _mac_path():
    return os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents", LABEL + ".plist")


def _mac_on():
    if is_translocated():
        return False, ("Приложение запущено из временной копии macOS (AppTranslocation). Перенеси ydsync в «Программы» "
                       "Проводником Finder, запусти оттуда и включи автозапуск снова.")
    path = _mac_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(launchd_plist())
    uid = str(os.getuid())
    _run(["launchctl", "bootout", "gui/" + uid + "/" + LABEL])
    rc, out = _run(["launchctl", "bootstrap", "gui/" + uid, path])
    if rc != 0:
        rc, out = _run(["launchctl", "load", "-w", path])
    return rc == 0, out or "LaunchAgent установлен: %s" % path


def _mac_off():
    path = _mac_path()
    rc, out = _run(["launchctl", "bootout", "gui/%d/%s" % (os.getuid(), LABEL)])
    if rc != 0:
        _run(["launchctl", "unload", "-w", path])
    try:
        os.remove(path)
    except OSError:
        pass
    return True, "LaunchAgent удалён"


def _mac_status():
    rc, out = _run(["launchctl", "print", "gui/%d/%s" % (os.getuid(), LABEL)])
    return rc == 0, out[:400]


# ---------- Linux ----------
def _lin(action):
    unit = "ydsync.service"
    if action == "on":
        rc, out = _run(["systemctl", "--user", "enable", "--now", unit])
        return rc == 0, out or "служба пользователя включена"
    if action == "off":
        rc, out = _run(["systemctl", "--user", "disable", "--now", unit])
        return rc == 0, out or "служба пользователя выключена"
    rc1, o1 = _run(["systemctl", "--user", "is-enabled", unit])
    rc2, o2 = _run(["systemctl", "--user", "is-active", unit])
    return rc1 == 0, "автозапуск: %s, работает: %s" % (o1, o2)


# ---------- значок в трее при входе (Windows, macOS; на Linux его ставит пакет) ----------
RUN_KEY = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run"
TRAY_LABEL = LABEL + ".tray"


def pid_alive(pid):
    if os.name == "nt":
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x00100000, False, int(pid))      # SYNCHRONIZE
        if not h:
            return False
        try:
            return ctypes.windll.kernel32.WaitForSingleObject(h, 0) == 0x102      # WAIT_TIMEOUT: ещё работает
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def wait_old_daemon(timeout=60):
    """Демон, запущенный прежним при перезапуске (YDSYNC_WAIT_PID), ждёт его выхода: порт и база освобождаются."""
    pid = os.environ.pop("YDSYNC_WAIT_PID", "")
    if not pid.isdigit():
        return
    end = time.time() + timeout
    while time.time() < end and pid_alive(pid):
        time.sleep(0.3)


PRE_EXIT: list = []         # что выполнить перед выходом по просьбе перезапуска (os._exit обходит atexit): снять метку запуска и т.п.


def restart_self(code=3):
    """Перезапуск демона из него самого (веб-интерфейс). Под systemd, launchd, Docker и службой WinSW достаточно выйти:
    их перезапускают. Задание Планировщика Windows демон не перезапускает, поэтому запускаем новый процесс заранее:
    он дождётся выхода этого."""
    if os.name == "nt" and not os.environ.get("YDSYNC_SUPERVISED"):
        env = dict(os.environ, YDSYNC_WAIT_PID=str(os.getpid()))
        kw = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "stdin": subprocess.DEVNULL, "env": env,
              "close_fds": True}
        flags = 0x00000008 | 0x00000200 | 0x08000000       # DETACHED_PROCESS | NEW_PROCESS_GROUP | NO_WINDOW
        try:
            try:
                subprocess.Popen(daemon_command(), creationflags=flags | 0x01000000, **kw)   # + BREAKAWAY_FROM_JOB
            except OSError:
                subprocess.Popen(daemon_command(), creationflags=flags, **kw)
        except OSError:
            pass
    for fn in PRE_EXIT:
        try:
            fn()
        except Exception:
            pass
    os._exit(code)


def mac_bundle():
    """Путь к ydsync.app, если мы запущены из него (macOS, собранный вид), иначе пустая строка."""
    if sys.platform != "darwin" or not getattr(sys, "frozen", False):
        return ""
    b = os.path.realpath(sys.executable)
    while b != "/" and not b.endswith(".app"):
        b = os.path.dirname(b)
    return "" if b == "/" else b


def tray_command():
    b = mac_bundle()
    if b:       # значок в строке меню macOS 26 показывается только у процесса, запущенного как приложение (не из Resources)
        return ["/usr/bin/open", "-g", "-a", b, "--args", "--minimized"]
    if getattr(sys, "frozen", False):
        return [os.path.join(frozen_dir(), "ydsync-tray" + (".exe" if os.name == "nt" else "")), "--minimized"]
    return daemon_command()[:-2] + ["-m", "ydsync.tray", "--minimized"]


def _win_tray(on):
    if on:
        value = " ".join(_quote_win(a) for a in tray_command())
        rc, out = _run(["reg", "add", RUN_KEY, "/v", "ydsync-tray", "/t", "REG_SZ", "/d", value, "/f"])
    else:
        rc, out = _run(["reg", "delete", RUN_KEY, "/v", "ydsync-tray", "/f"])
        rc = 0
    return rc == 0, out


def _mac_tray_path():
    return os.path.join(os.path.expanduser("~"), "Library", "LaunchAgents", TRAY_LABEL + ".plist")


def _mac_tray(on):
    path = _mac_tray_path()
    if on:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(plistlib.dumps({"Label": TRAY_LABEL, "ProgramArguments": tray_command(), "RunAtLoad": True,
                                    "ProcessType": "Interactive"}))
        return True, "значок в трее будет запускаться при входе"
    try:
        os.remove(path)
    except OSError:
        pass
    return True, "автозапуск значка выключен"


def tray(on):
    if os.name == "nt":
        return _win_tray(on)
    if sys.platform == "darwin":
        return _mac_tray(on)
    return True, "на Linux значок в трее запускается файлом автозапуска из пакета"


def run(action):
    """Возвращает (успех, сообщение)."""
    if action in ("tray-on", "tray-off"):
        return tray(action == "tray-on")
    if os.name == "nt":
        ok, msg = {"on": _win_on, "off": _win_off, "status": _win_status}[action]()
    elif sys.platform == "darwin":
        ok, msg = {"on": _mac_on, "off": _mac_off, "status": _mac_status}[action]()
    else:
        return _lin(action)
    if action in ("on", "off") and ok:
        tray(action == "on")
    return ok, msg


# ---------- запуск и перезапуск демона из трея ----------
def _spawn_detached():
    """Демон не установлен как задание/служба: запускаем отдельным процессом, который переживёт трей."""
    kw = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000   # DETACHED_PROCESS | NEW_PROCESS_GROUP | NO_WINDOW
    else:
        kw["start_new_session"] = True
    try:
        subprocess.Popen(daemon_command(), **kw)
        return True, "демон запущен отдельным процессом"
    except OSError as e:
        return False, str(e)


def is_translocated(path=None):
    """macOS запускает приложение, скачанное из интернета и не перенесённое в «Программы», из временной копии
    (AppTranslocation): путь к ней исчезает при следующем запуске, и автозапуск с таким путём не работает."""
    return "/AppTranslocation/" in (path or sys.executable)


def mac_heal():
    """macOS: если LaunchAgent указывает не на то приложение (старый путь, временная копия, приложение перенесли),
    переписываем его по текущему пути. Возвращает True, если что-то исправили."""
    if sys.platform != "darwin" or not getattr(sys, "frozen", False) or is_translocated():
        return False
    path = _mac_path()
    if not os.path.exists(path):
        return False                                   # автозапуск не включали: ничего не навязываем
    try:
        with open(path, "rb") as f:
            old = (plistlib.load(f).get("ProgramArguments") or [""])[0]
    except Exception:
        old = ""
    cur = daemon_command()[0]
    if old == cur and os.path.exists(old):
        return False
    ok, msg = _mac_on()
    if ok and os.path.exists(_mac_tray_path()):
        _mac_tray(True)
    return ok


def daemon_start():
    """Запустить демон на этом компьютере (если он не работает). Возвращает (успех, сообщение)."""
    if os.name == "nt":
        rc, out = _run(["schtasks", "/Run", "/TN", TASK_NAME])
        return (True, out) if rc == 0 else _spawn_detached()
    if sys.platform == "darwin":
        mac_heal()
        rc, out = _run(["launchctl", "kickstart", "gui/%d/%s" % (os.getuid(), LABEL)])
        return (True, out) if rc == 0 else _spawn_detached()
    rc, out = _run(["systemctl", "--user", "start", "ydsync.service"])
    return rc == 0, out


def daemon_restart():
    """Перезапустить демон на этом компьютере. Возвращает (успех, сообщение); при неудаче вызывающий просит демон выйти сам."""
    if os.name == "nt":
        _run(["schtasks", "/End", "/TN", TASK_NAME])
        return daemon_start()
    if sys.platform == "darwin":
        mac_heal()
        rc, out = _run(["launchctl", "kickstart", "-k", "gui/%d/%s" % (os.getuid(), LABEL)])
        return rc == 0, out
    rc, out = _run(["systemctl", "--user", "restart", "ydsync.service"])
    return rc == 0, out
