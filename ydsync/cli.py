import argparse
import logging
import threading
import os
import sys
import time

from . import autostart
from . import longpath
from . import config as cfgmod
from .api import Api
from .db import DB
from .engine import Engine
from .selection import Selection, norm


def human(n):
    n = float(n or 0)
    for u in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if n < 1024 or u == "ТБ":
            return "%.1f %s" % (n, u)
        n /= 1024


def _log_thread_exception(args):
    """Необработанное исключение в фоновом потоке: в журнал с именем потока (иначе поток молча завершился бы)."""
    if args.exc_type is SystemExit:
        return
    name = args.thread.name if args.thread else "?"
    logging.getLogger("ydsync").error("необработанное исключение в потоке %s", name,
                                      exc_info=(args.exc_type, args.exc_value, args.exc_traceback))


def setup_file_log(cfg):
    """Windows и macOS: у демона нет окна, поэтому журнал пишем в файл <state_dir>/ydsync.log (3 файла по 2 МБ).
    На Linux журнал идёт в journald или docker logs."""
    if os.name != "nt" and sys.platform != "darwin":
        return None
    import logging.handlers
    try:
        h = logging.handlers.RotatingFileHandler(os.path.join(cfg["state_dir"], "ydsync.log"), maxBytes=2 << 20,
                                                 backupCount=2, encoding="utf-8")
    except OSError:
        return None
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.getLogger().addHandler(h)
    return h


def _daemon_marker(cfg):
    """Пишет в журнал версию и PID при старте и, если прошлый запуск оборвался без чистого завершения
    (процесс убили, питание, сбой), говорит об этом. Файл daemon.run удаляется при нормальном выходе."""
    import atexit
    from . import __version__
    log = logging.getLogger("ydsync")
    path = os.path.join(cfg["state_dir"], "daemon.run")
    try:
        with open(path, encoding="utf-8") as f:
            old = f.read().strip()
    except OSError:
        old = ""
    if old:
        log.warning("прошлый запуск (%s) завершился без чистой остановки: процесс убит или оборван", old)
    me = "версия %s, PID %d, с %s" % (__version__, os.getpid(), time.strftime("%Y-%m-%d %H:%M:%S"))
    log.info("демон запущен: %s", me)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(me)
    except OSError:
        return

    def _bye():
        log.info("демон остановлен штатно (PID %d)", os.getpid())
        try:
            os.remove(path)
        except OSError:
            pass
    atexit.register(_bye)

    def _restart_bye():              # перезапуск из веб-интерфейса выходит через os._exit, atexit при этом не вызывается
        log.info("перезапуск по просьбе веб-интерфейса (PID %d)", os.getpid())
        try:
            os.remove(path)
        except OSError:
            pass
    from . import autostart
    autostart.PRE_EXIT[:] = [_restart_bye]
    if os.name != "nt":
        _graceful_term(log)


_HARD_EXIT = os._exit
_TERM_TIMER: list = []


def _graceful_term(log):
    """SIGTERM (docker stop, systemd stop, обновление контейнера) завершает демон штатно. В Docker демон — PID 1,
    а у PID 1 без обработчика SIGTERM игнорируется: контейнер ждал 10 секунд и убивался, а в журнале это выглядело как обрыв."""
    import signal
    import threading

    def _term(signum, _frame):
        log.info("получен сигнал остановки (%d), завершаюсь", signum)
        t = threading.Timer(8.0, lambda: _HARD_EXIT(0))      # если выход застрянет (поток не отпускает), не держим docker stop
        t.daemon = True
        t.start()
        _TERM_TIMER.append(t)
        sys.exit(0)
    try:
        signal.signal(signal.SIGTERM, _term)
    except (ValueError, OSError):
        pass                                               # не главный поток


def build(args, need_api=True, dry=False):
    cfg = cfgmod.load(args.config)
    logging.basicConfig(level=getattr(logging, str(cfg["log_level"]).upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(message)s")
    threading.excepthook = _log_thread_exception
    if cfg.get("win_long_paths", True) and longpath.install():
        logging.getLogger("ydsync").info("Windows: пути длиннее %d знаков открываются в форме \\\\?\\ (win_long_paths)", longpath.LIMIT)
    os.makedirs(cfg["state_dir"], exist_ok=True)
    sd = cfg["state_dir"]
    slog = logging.getLogger("ydsync")
    if getattr(args, "cmd", "") == "daemon":
        setup_file_log(cfg)                       # журнал открываем до базы: после обрыва её открытие может идти долго
        slog.info("старт: открываю базы (после принудительной остановки это может занять минуту и больше)")
    t0 = time.time()
    db = DB(os.path.join(sd, "cloud.db"), cfg.get("db_cache_mb", 64), os.path.join(sd, "state.db"),
            os.path.join(sd, "events.db"), legacy=os.path.join(sd, "ydsync.db"))
    t1 = time.time()
    sel = Selection(os.path.join(cfg["state_dir"], "selection.txt"))
    t2 = time.time()
    api = Api(cfg) if need_api else None
    eng = Engine(cfg, db, api, sel, dry=dry)
    if getattr(args, "cmd", "") == "daemon":
        slog.info("старт: базы открыты за %.1f с, список выбора за %.1f с, движок за %.1f с", t1 - t0, t2 - t1, time.time() - t2)
    return cfg, db, sel, eng


def auth_cmd(args):
    import getpass
    from .auth import AuthError, TokenStore
    cfg = cfgmod.load(args.config)
    os.makedirs(cfg["state_dir"], exist_ok=True)
    st = TokenStore(cfg)
    try:
        def show_device(js):
            print("Открой в браузере на любом устройстве: %s" % js.get("verification_url", "https://yandex.ru/device"))
            print("и введи код: %s" % js["user_code"])
            print("Жду подтверждения (до %d мин)…" % (int(js.get("expires_in", 300)) // 60))

        if args.action == "app":
            cid = os.environ.get("YDSYNC_CLIENT_ID") or input("ClientID приложения: ")
            sec = os.environ.get("YDSYNC_CLIENT_SECRET") or getpass.getpass(
                "Пароль приложения (не обязателен, Enter: пропустить; ввод не виден): ")
            st.set_app(cid, sec)
            print("Данные приложения сохранены. Дальше: auth login")
        elif args.action == "login":
            if not args.code and st.app()[1]:       # пароль приложения задан: вход по коду на странице Яндекса
                try:
                    st.login_blocking(show_device)
                    print("Готово: вход выполнен. Демон подхватит токен сам.")
                    return 0
                except AuthError as e:
                    if "ClientID" in str(e) and "нужен" in str(e):
                        raise
                    print("Вход по коду на странице Яндекса не получился (%s).\nПробую вход через ссылку и код подтверждения." % e)
            url, verifier = st.pkce_start()
            print("Открой в браузере на любом устройстве и подтверди доступ:\n%s" % url)
            print("Яндекс покажет код подтверждения. Введи его здесь.")
            st.pkce_finish(input("Код: "), verifier)
            print("Готово: вход выполнен. Демон подхватит токен сам.")
            return 0
        elif args.action == "refresh":
            ok, msg = st.refresh_report()
            print(("Готово: " if ok else "Не вышло: ") + msg)
            return 0 if ok else 1
        elif args.action == "logout":
            st.logout()
            print("Токен удалён (если был файл token_file, он остался нетронутым).")
        else:
            i = st.info()
            print("источник токена: %s; приложение задано: %s; обновление токена: %s" % (
                {"oauth": "вход через OAuth", "token_file": "файл token_file", "none": "нет"}[i["source"]],
                "да" if i["app_configured"] else "нет", "есть" if i["has_refresh"] else "нет"))
            print("пароль приложения: %s (с ним вход идёт коротким кодом на ya.ru/device)" % (
                "есть" if i["has_secret"] else ("отключён настройкой oauth_use_secret" if not st.use_secret else "нет")))
            if i["expires_at"]:
                print("токен действует до:", time.strftime("%Y-%m-%d %H:%M", time.localtime(i["expires_at"])))
            if i["source"] != "none":
                try:
                    print("аккаунт:", Api(cfg)._get_json(cfg["api_base"].rstrip("/") + "?fields=user.login")["user"]["login"])
                except Exception as e:
                    print("аккаунт: не удалось проверить (%s)" % e)
    except AuthError as e:
        print("Ошибка:", e)
        return 1
    return 0


def _stack_dump_on_signal():
    """kill -USR1: стеки всех потоков в журнал (поиск зависаний и потока, грузящего процессор)."""
    try:
        import faulthandler
        import signal
        faulthandler.register(signal.SIGUSR1, all_threads=True)
    except Exception:
        pass


def main(argv=None):
    autostart.wait_old_daemon()
    _stack_dump_on_signal()
    ap = argparse.ArgumentParser(prog="ydsync", description="Клиент Яндекс Диска: зеркало облака, по желанию с выгрузкой обратно")
    ap.add_argument("--config", default=cfgmod.default_config_path())
    from . import __version__
    ap.add_argument("--version", action="version", version="ydsync " + __version__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("daemon", help="работать постоянно")
    p = sub.add_parser("sync", help="один проход: обход, загрузка, очистка")
    p.add_argument("--full", action="store_true", help="полный обход выбранных папок")
    p.add_argument("--dry-run", action="store_true", help="ничего не качать и не удалять")
    p.add_argument("--force", action="store_true", help="разрешить удаление больше max_delete")
    sub.add_parser("status", help="сводка")
    pa = sub.add_parser("auth", help="вход в Яндекс (OAuth своего приложения)")
    pa.add_argument("--code", action="store_true",
                    help="login: вход через ссылку и код подтверждения, который вводится в консоли (запасной вариант)")
    pa.add_argument("action", choices=["app", "login", "status", "logout", "refresh"],
                    help="app: задать ClientID и пароль приложения; login: войти; status; logout; refresh: проверить обновление токена")
    sub.add_parser("rules", help="показать правила выбора и закрепления")
    pz = sub.add_parser("autostart", help="автозапуск демона при входе (Linux: служба пользователя, Windows: Планировщик, macOS: LaunchAgent)")
    pz.add_argument("action", choices=["on", "off", "status", "tray-on", "tray-off", "service-config"],
                    help="on/off/status (в Windows и macOS вместе со значком в трее); tray-on/tray-off только значок; service-config (Windows): напечатать настройки службы для WinSW (работа без входа пользователя)")
    for name, text in (("include", "синхронизировать папку или файл"),
                       ("exclude", "исключить папку или файл"),
                       ("forget", "убрать правило для пути"),
                       ("get", "принудительно скачать и закрепить"),
                       ("unget", "снять закрепление")):
        s = sub.add_parser(name, help=text)
        s.add_argument("path")
    args = ap.parse_args(argv)

    if args.cmd in ("rules", "include", "exclude", "forget", "unget", "status"):
        cfg, db, sel, eng = build(args, need_api=False)
        if args.cmd == "include":
            sel.set_rule(args.path, True)
        elif args.cmd == "exclude":
            sel.set_rule(args.path, False)
        elif args.cmd == "forget":
            sel.forget(args.path)
        elif args.cmd == "unget":
            db.pin_del(norm(args.path))
        elif args.cmd == "status":
            for k, v in eng.status().items():
                print("%-26s %s" % (k, human(v) if "байт" in k else v))
            return 0
        print("правила:")
        for rp, inc in sel.rules:
            print("  %s %s" % ("+" if inc else "-", rp))
        print("закреплено:", db.pins())
        return 0

    if args.cmd == "auth":
        return auth_cmd(args)

    if args.cmd == "autostart":
        if args.action == "service-config":
            print(autostart.winsw_xml(config=os.path.abspath(args.config)))
            print("<!-- Сохрани как ydsync-service.xml рядом с WinSW (ydsync-service.exe), затем в консоли администратора:\n"
                  "     ydsync-service.exe install /p   (спросит пароль учётной записи)\n     ydsync-service.exe start -->", file=sys.stderr)
            return 0
        ok, msg = autostart.run(args.action)
        print(msg)
        return 0 if ok else 1

    dry = bool(getattr(args, "dry_run", False))
    cfg, db, sel, eng = build(args, dry=dry)
    if args.cmd == "get":
        db.pin_add(norm(args.path))
        eng.reload_pins()
        ok = eng.cycle(full=False)
        return 0 if ok else 1
    if args.cmd == "sync":
        ok = eng.cycle(full=args.full, force=args.force)
        if dry:
            print("к загрузке: %d файлов, %s" % (eng.pending_files, human(eng.pending_bytes)))
        return 0 if ok else 1
    if args.cmd == "daemon":
        _daemon_marker(cfg)
        try:                                    # диагностика: docker kill -s USR1 ydsync -> стеки всех потоков в лог
            import faulthandler
            import signal
            faulthandler.register(signal.SIGUSR1, all_threads=True)
        except (ImportError, AttributeError, ValueError, OSError):
            pass
        if cfg["web_enabled"]:
            from . import web
            try:
                _srv, _app = web.start(cfg, eng, db, eng.sel, eng.api)
                _app.upd.start()                      # проверка обновлений раз в сутки
            except OSError as e:
                logging.getLogger("ydsync").error("веб-интерфейс не запущен (%s:%s): %s",
                                                  cfg["web_host"], cfg["web_port"], e)
        eng.daemon()
    return 0


if __name__ == "__main__":
    sys.exit(main())
