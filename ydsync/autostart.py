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
import tempfile
from xml.sax.saxutils import escape

TASK_NAME = "ydsync"
LABEL = "io.github.leshiy2k.ydsync"


def daemon_command():
    """Команда запуска демона: [исполняемый файл, аргументы...]. В Windows без консольного окна (pythonw)."""
    exe = sys.executable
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
%(env)s  <env name="PYTHONUNBUFFERED" value="1"/>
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


def run(action):
    """Возвращает (успех, сообщение)."""
    if os.name == "nt":
        return {"on": _win_on, "off": _win_off, "status": _win_status}[action]()
    if sys.platform == "darwin":
        return {"on": _mac_on, "off": _mac_off, "status": _mac_status}[action]()
    return _lin(action)
