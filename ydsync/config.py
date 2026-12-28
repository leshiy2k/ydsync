import os
import sys

try:
    import tomllib  # type: ignore[import-not-found,unused-ignore]
except ImportError:          # Python < 3.11 (Ubuntu 22.04 и др.)
    try:
        import tomli as tomllib  # type: ignore[import-not-found,no-redef,unused-ignore]
    except ImportError:
        tomllib = None  # type: ignore[assignment,unused-ignore]


def _mini_toml(text):
    """Запасной разбор плоского TOML (ключ = значение), если нет tomllib/tomli."""
    out = {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        if "=" not in line:
            raise ValueError("config.toml, строка %d: ожидается ключ = значение" % n)
        k, v = [x.strip() for x in line.split("=", 1)]
        if v[:1] in "\"'":
            q = v[0]
            end = v.find(q, 1)
            if end < 0:
                raise ValueError("config.toml, строка %d: незакрытая строка" % n)
            val = v[1:end]
        else:
            v = v.split("#", 1)[0].strip()
            if v in ("true", "false"):
                val = v == "true"
            else:
                try:
                    val = int(v.replace("_", ""))
                except ValueError:
                    try:
                        val = float(v)
                    except ValueError:
                        raise ValueError("config.toml, строка %d: непонятное значение %r" % (n, v))
        out[k] = val
    return out

DEFAULTS = {
    "token_file": "/config/token",
    "state_dir": "/config",
    "mirror_root": "/data/mirror",
    "archive_root": "/data/archive",
    "api_base": "https://cloud-api.yandex.net/v1/disk",
    "oauth_base": "https://oauth.yandex.ru",
    # ClientID приложения (не секрет): с ним вход работает без ввода ClientID на каждой машине
    "oauth_client_id": "c6722307d1a74991addbefcb45913e1a",
    # false: пароль приложения не используется вовсе (ни вшитый, ни из настроек); вход и обновление токена только через PKCE
    "oauth_use_secret": True,
    # скорость запросов к API (запросов/с); при 429 клиент сам снижает, потом плавно растит
    "rps_start": 6.0,
    "rps_max": 11.0,
    "rps_min": 1.0,
    "scan_workers": 8,
    "download_workers": 4,
    "poll_seconds": 30,
    "full_scan_hours": 72,
    "walk_recheck_hours": 24,
    "fail_attempts": 3,
    "fail_retry_hours": 24,
    "fast_recent": True,
    "hot_days": 7,
    # что делать с локальной копией, если файл удалили в облаке: archive | keep | delete
    "on_remote_delete": "archive",
    # что делать с локальной копией, если с папки сняли выбор: delete | archive | keep
    "on_unselect": "delete",
    "name_collision": "ask",          # одинаковый по содержимому файл с другим именем: ask (спросить в списке) или keep_cloud (наш сразу в архив)
    # защита: больше стольких локальных удалений за один проход без --force не выполняем
    "max_delete": 2000,
    "archive_warn_files": 100,        # предупредить, если за сутки в архив ушло больше стольких файлов (0 = не предупреждать)
    "cloud_copies_keep_days": 30,     # сколько дней хранить в облаке копии «(облако до замены ДАТА)» (0 = не удалять)
    "archive_keep_days": 30,          # сколько дней хранить архив удалённого (0 = не чистить)
    # выгрузка на Диск (двусторонняя синхронизация); по умолчанию выключена
    "upload_enabled": False,
    "upload_empty_dirs": False,
    "upload_drop_empty_dirs": True,   # убирать в корзину облака папки, оставшиеся пустыми после удаления файлов на устройстве
    "update_check": True,             # периодически смотреть, не вышла ли новая версия
    "update_check_minutes": 1440,     # как часто проверять (минимум 10: у GitHub лимит запросов без входа)
    "update_auto": False,             # ставить найденное обновление само (Docker через Portainer, Windows, macOS)
    "update_webhook": "",             # Docker: адрес вебхука стека в Portainer (Business Edition) для кнопки «Обновить»
    "update_portainer_url": "",       # Docker, Portainer CE: адрес Portainer (https://nas:9443), токен доступа и имя стека
    "update_portainer_token": "",
    "update_portainer_stack": "ydsync",
    "web_max_connections": 128,        # одновременных соединений с веб-интерфейсом (поток на каждое)
    "web_require_tls": False,          # не открывать веб-интерфейс в сеть без HTTPS (останется только 127.0.0.1)
    "update_portainer_insecure": True,  # не проверять сертификат Portainer (у него обычно самоподписанный)
    "win_long_paths": True,           # Windows: пути длиннее 259 знаков открывать с префиксом \\?\ (без правки реестра)
    "fs_names": "auto",               # имена на устройстве: auto (Windows/macOS: без учёта регистра), on, off
    "upload_instant": True,           # следить за зеркалом через inotify и выгружать почти сразу
    "trash_poll_minutes": 60,         # как часто читать корзину Диска, чтобы заметить удаления в облаке (0 = выкл)
    "upload_workers": 2,
    "upload_resume": True,            # эксперимент: после обрыва пробовать докачать выгрузку (Content-Range)
    "upload_scan_minutes": 10,        # как часто искать изменения на NAS
    "conflict_rule": "newer",         # изменён и там, и там: newer (побеждает более новый, проигравший остаётся копией) | both (всегда оставлять оба)
    "upload_grace_minutes": 10,       # файл должен отсутствовать на NAS столько времени, прежде чем удалить в облаке
    "max_upload": 500,                # защита: больше столько новых/изменённых файлов за проход ждут подтверждения
    "max_upload_delete": 50,          # защита: больше столько удалений в облаке за проход ждут подтверждения
    "min_free_gb": 20,
    # если файл уже лежит в зеркале без записи в базе и размер совпал, сверить md5 и принять
    "adopt_existing": True,
    # быстрое принятие: размер совпал и время изменения совпало с облачным (до 2 с), тогда файл принимается без
    # чтения; если время не совпало, по-прежнему сверяется md5. Для папок, скачанных другой программой (другой программой)
    "adopt_fast": False,
    "archive_scan": True,
    "archive_hash_mbps": 20,
    # файлы, уже лежащие на устройстве и совпадающие с облаком, принимаются под синхронизацию независимо от выгрузки
    "adopt_local": True,
    "adopt_local_hours": 6,
    "adopt_hash_mbps": 50,
    "db_cache_mb": 64,                  # кэш страниц базы индекса в памяти; на больших зеркалах (миллионы файлов) полезно 256-1024
    # сворачивать записи по файлам в запись на папку (папка станет тянуть и всё новое в ней): по умолчанию выключено
    "selection_compact": False,
    "log_level": "INFO",
    # веб-интерфейс (встроен в демон); для доступа из сети поставь web_host = "0.0.0.0"
    "web_enabled": True,
    "web_host": "127.0.0.1",
    "web_port": 8384,
    "web_user": "admin",
    "web_password": "",
    # HTTPS для веб-интерфейса: файл сертификата (при необходимости с цепочкой) и закрытого ключа в формате PEM
    "web_tls_cert": "",
    "web_tls_key": "",
    # Docker: файл CA, которому доверяем при обращении к Portainer (если задан, сертификат проверяется)
    "update_portainer_ca": "",
}


def user_dirs():
    """Каталоги обычной (не Docker) установки. Linux: настройки в ~/.config, база в ~/.local/share; Windows: %APPDATA% и
    %LOCALAPPDATA%; macOS: ~/Library/Application Support. Зеркало везде в ~/YandexDisk."""
    home = os.path.expanduser("~")
    if os.name == "nt":
        cfgd = os.path.join(os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming"), "ydsync")
        data = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local"), "ydsync")
    elif sys.platform == "darwin":
        cfgd = os.path.join(home, "Library", "Application Support", "ydsync")
        data = os.path.join(cfgd, "state")
    else:
        cfgd = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "ydsync")
        data = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share"), "ydsync")
    return {"config_dir": cfgd, "state_dir": data, "mirror_root": os.path.join(home, "YandexDisk")}


def default_config_path():
    env = os.environ.get("YDSYNC_CONFIG")
    if env:
        return env
    if os.path.exists("/config/config.toml") or os.path.exists("/.dockerenv"):
        return "/config/config.toml"                       # контейнер Docker
    return os.path.join(user_dirs()["config_dir"], "config.toml")


def load(path):
    cfg = dict(DEFAULTS)
    cfg["_path"] = path
    ud = user_dirs()
    if path and os.path.abspath(path).startswith(ud["config_dir"] + os.sep):
        # конфиг в ~/.config/ydsync: всё лежит в домашнем каталоге пользователя, под которым работает демон
        cfg.update(token_file=os.path.join(ud["config_dir"], "token"), state_dir=ud["state_dir"],
                   mirror_root=ud["mirror_root"], archive_root=os.path.join(ud["state_dir"], "archive"))
    if path and os.path.exists(path):
        with open(path, "rb") as f:
            data = f.read()
        if tomllib is not None:
            cfg.update(tomllib.loads(data.decode("utf-8")))
        else:
            cfg.update(_mini_toml(data.decode("utf-8")))
    # переменные окружения перекрывают конфиг (удобно для Docker: -e YDSYNC_WEB_PASSWORD=...)
    for k, conv in (("web_host", str), ("web_port", int), ("web_user", str), ("web_password", str)):
        v = os.environ.get("YDSYNC_" + k.upper())
        if v:
            cfg[k] = conv(v)
    if cfg.get("name_collision", "ask") not in ("ask", "keep_cloud"):
        raise ValueError("name_collision: ожидается ask или keep_cloud")
    for k in ("on_remote_delete", "on_unselect"):
        if cfg[k] not in ("archive", "keep", "delete"):
            raise ValueError("%s: ожидается archive, keep или delete" % k)
    return cfg


# Что можно менять из интерфейса: (ключ, тип, подпись, нужен ли перезапуск, подсказка)
EDITABLE = [
    ("mirror_root", "path", "Папка зеркала", True,
     "Файлы при смене не переносятся: перенеси папку сам до перезапуска, иначе всё скачается заново."),
    ("archive_root", "path", "Папка архива удалённого", True, ""),
    ("win_long_paths", "bool", "Windows: длинные пути (больше 259 знаков)", True,
     "Файлы с длинными путями работают без правки реестра. Выключай, только если с этим что-то не так. Только для Windows."),
    ("download_workers", "int:1:64", "Потоков загрузки", False, "Больше потоков не всегда быстрее: 8-16."),
    ("scan_workers", "int:1:32", "Потоков обхода", False, ""),
    ("rps_max", "float:1:30", "Потолок запросов к API, запр/с", False, "Выше ~11 Яндекс отвечает 429."),
    ("poll_seconds", "int:5:3600", "Опрос изменений, с", False, ""),
    ("full_scan_hours", "int:1:720", "Полный обход раз в, ч", False,
     "Прерванный обход продолжается с того же места. Новые файлы подхватываются быстро и без него."),
    ("walk_recheck_hours", "int:0:720", "Перепроверка папок после долгого обхода, ч", False,
     "Если обход шёл дольше этого срока, папки, прочитанные раньше, после его конца читаются повторно (сначала те, что есть на устройстве). 0: не перепроверять."),
    ("fail_attempts", "int:1:20", "Попыток скачать файл до пометки ❌", False,
     "После этого файл пробуется раз в сутки (или вручную: «Повторить скачивание»)."),
    ("fail_retry_hours", "int:1:720", "Повтор неудавшихся файлов раз в, ч", False, ""),
    ("update_check", "bool", "Проверять обновления", False,
     "Смотрит последний выпуск на GitHub. Без галки «Ставить обновления автоматически» ничего не ставит без твоего нажатия."),
    ("update_check_minutes", "int:10:10080", "Как часто проверять обновления, мин", False,
     "По умолчанию 1440 (раз в сутки). Минимум 10. Действует сразу, без перезапуска."),
    ("update_auto", "bool", "Ставить обновления автоматически", False,
     "Docker (через Portainer, настройки ниже), Windows и macOS: найденная новая версия ставится сама, демон перезапускается. "
     "Контрольная сумма файла проверяется; не больше 3 попыток на версию. Для deb и rpm нужен пароль администратора, поэтому там только уведомление."),
    ("update_webhook", "str", "Docker: вебхук стека Portainer (Business) для обновления", False,
     "Только Portainer Business: Stacks → ydsync → Editor → Create a stack webhook. Для Community вместо этого заполни три поля ниже."),
    ("update_portainer_url", "str", "Docker: адрес Portainer для обновления", False,
     "Например https://адрес-NAS:9443. Кнопка «Обновить» через API Portainer пересоздаёт стек с подтягиванием свежего образа."),
    ("update_portainer_token", "secret", "Docker: токен доступа Portainer (пусто: не менять)", False,
     "Portainer → My account → Access tokens → Add access token. Токен хранится в config.toml."),
    ("update_portainer_stack", "str", "Docker: имя стека в Portainer", False, "По умолчанию ydsync."),
    ("update_portainer_insecure", "bool", "Docker: не проверять сертификат Portainer", False,
     "У Portainer обычно самоподписанный сертификат. Снять галку, если у него настоящий."),
    ("update_portainer_ca", "str", "Docker: файл CA для проверки сертификата Portainer", False,
     "Например /config/tls/ca.crt (корневой сертификат своего удостоверяющего центра). Если задан, сертификат проверяется всегда, галка выше не действует."),
    ("adopt_fast", "bool", "Принимать существующие файлы по размеру и времени (без чтения)", False,
     "Для папок, уже скачанных другой программой. Если время не совпало, файл всё равно сверяется по md5."),
    ("adopt_local", "bool", "Принимать файлы на устройстве, совпадающие с облаком (даже при выключенной выгрузке)", False,
     "Файл, который уже лежит в папке синхронизации и есть в облаке с тем же содержимым, становится синхронизируемым, ничего не выгружая."),
    ("adopt_local_hours", "int:1:720", "Как часто искать такие файлы, ч", False, ""),
    ("oauth_use_secret", "bool", "Использовать пароль приложения при входе", False, "Выключено: вход по ссылке и коду подтверждения (PKCE), токен обновляется без пароля. Нужно для проверки пакетов без секрета."),
    ("db_cache_mb", "int:16:8192", "Кэш базы индекса в памяти, МБ", True,
     "Больше быстрее на зеркалах с миллионами файлов, если памяти хватает. 64 МБ хватает для обычного Диска; 512-1024 имеет смысл при 1+ млн файлов и 16+ ГБ памяти. Применяется после перезапуска."),
    ("adopt_hash_mbps", "int:0:2000", "Скорость чтения при сверке md5 таких файлов, МБ/с", False, "0: без ограничения."),
    ("selection_compact", "bool", "Сворачивать выбор по файлам в выбор папки", False,
     "Если все файлы папки в облаке уже выбраны, записи по файлам заменяются одной записью на папку. Минус: папка начнёт скачивать и всё новое, что в ней появится. Выключено: как у родного клиента."),
    ("archive_scan", "bool", "Фоновый проход по архиву (индекс папок и md5 файлов)", False,
     "Чтобы чужие файлы в архиве (скачанные другой программой) тоже попали в базу и находились при восстановлении. Выключение останавливает проход."),
    ("archive_hash_mbps", "int:0:500", "Скорость чтения архива при подсчёте md5, МБ/с", False,
     "0: md5 не считать, только индекс папок."),
    ("fast_recent", "bool", "Быстро находить новые файлы (список последних загрузок)", False, ""),
    ("on_remote_delete", "enum:archive:keep:delete", "Если файл удалили в облаке", False,
     "archive: убрать в архив, keep: оставить, delete: удалить."),
    ("on_unselect", "enum:delete:archive:keep", "Если сняли галочку", False,
     "delete: удалить скачанные файлы с устройства, archive: убрать в архив, keep: оставить на устройстве (выбор снимается, файлы остаются и в облаке)."),
    ("name_collision", "enum:ask:keep_cloud", "Файл на устройстве совпадает по содержимому с облачным, но имя другое", False,
     "ask: показать в списке «Одинаковые файлы с разными именами» и дать выбрать, какой оставить; keep_cloud: сразу убрать наш "
     "файл в архив, облачный оставить. В облако такой файл в любом случае не выгружается."),
    ("archive_warn_files", "int:0:10000000", "Предупреждать, если за сутки в архив ушло файлов больше", False,
     "Плашка в интерфейсе и в трее, чтобы массовую потерю заметить, пока архив не очистился (0 = выкл)."),
    ("cloud_copies_keep_days", "int:0:36500", "Хранить в облаке копии «облако до замены», дней (0 = всегда)", False,
     "Когда на устройстве файл новее облачного, облачная версия остаётся копией «(облако до замены ДАТА)». Копии старше срока уходят "
     "в корзину Диска; копия без исходного файла рядом не трогается. Копии «(конфликт NAS)» не удаляются никогда."),
    ("archive_keep_days", "int:0:36500", "Хранить архив, дней (0 = всегда)", False,
     "Папки архива старше этого срока удаляются раз в сутки."),
    ("max_delete", "int:1:10000000", "Защита: макс. удалений за проход", False, ""),
    ("upload_enabled", "bool", "Выгрузка изменений на Диск (двусторонняя синхронизация)", False,
     "Файлы, изменённые или созданные на устройстве в выбранных папках, уходят в облако; удалённые на устройстве идут в корзину Диска."),
    ("upload_empty_dirs", "bool", "Создавать в облаке пустые папки с устройства", False,
     "Выключено: пустая папка на NAS в облаке не создаётся (папки с файлами создаются при выгрузке файлов, как обычно)."),
    ("upload_drop_empty_dirs", "bool", "Убирать в облаке папки, опустевшие после удаления на устройстве", True,
     "Включено: когда на устройстве удалены все файлы папки (и сама папка), пустая папка в облаке тоже уходит в корзину Диска, "
     "вместе с опустевшими родителями. Выключено: удаляются только файлы, пустые папки остаются в облаке."),
    ("conflict_rule", "enum:newer:both", "Если файл изменён и на устройстве, и в облаке", False,
     "newer: побеждает более новый по дате; облачная версия перед заменой остаётся в облаке копией «(облако до замены)», "
     "а если новее облако, версия с устройства остаётся рядом как «(конфликт NAS)». both: всегда оставлять оба файла."),
    ("upload_resume", "bool", "Докачка выгрузки после обрыва (эксперимент)", False,
     "Крупный файл после обрыва досылается с середины; если Яндекс не принял докачку или md5 не сошёлся, файл уходит заново."),
    ("upload_instant", "bool", "Мгновенная выгрузка (слежение за папками через inotify)", False,
     "Изменения на устройстве уходят в облако через несколько секунд; полный обход остаётся страховкой."),
    ("trash_poll_minutes", "int:0:100000", "Чтение корзины Диска, минут (0 = выкл)", False,
     "Так быстро замечаются файлы, удалённые в облаке, без полного обхода."),
    ("max_upload", "int:1:10000000", "Защита: макс. новых/изменённых файлов за проход", False,
     "Больше: ждёт подтверждения в веб-интерфейсе."),
    ("max_upload_delete", "int:1:10000000", "Защита: макс. удалений в облаке за проход", False,
     "Больше: ждёт подтверждения в веб-интерфейсе."),
    ("min_free_gb", "int:0:100000", "Минимум свободного места, ГБ", False, ""),
    ("web_host", "str", "Адрес веб-интерфейса", True, "127.0.0.1 только с этой машины, 0.0.0.0 из сети."),
    ("web_port", "int:1:65535", "Порт веб-интерфейса", True, ""),
    ("web_user", "str", "Логин", True, ""),
    ("web_password", "secret", "Пароль (пусто: не менять)", True, ""),
    ("web_tls_cert", "str", "HTTPS: файл сертификата (PEM)", True,
     "Пусто: веб-интерфейс по http. В Docker путь внутри контейнера, например /config/tls/nas.crt. Нужен и файл ключа."),
    ("web_tls_key", "str", "HTTPS: файл закрытого ключа (PEM)", True, "Например /config/tls/nas.key. Права на файл: только владелец."),
    ("web_require_tls", "bool", "Не открывать веб-интерфейс в сеть без HTTPS", False,
     "Включено: если HTTPS не настроен или не загрузился, веб-интерфейс слушает только 127.0.0.1. Меняется после перезапуска демона."),
]


def coerce(kind, v):
    t = kind.split(":")
    if t[0] == "int":
        v = int(v)
        if not int(t[1]) <= v <= int(t[2]):
            raise ValueError("ожидается число от %s до %s" % (t[1], t[2]))
    elif t[0] == "float":
        v = float(v)
        if not float(t[1]) <= v <= float(t[2]):
            raise ValueError("ожидается число от %s до %s" % (t[1], t[2]))
    elif t[0] == "bool":
        if isinstance(v, str):
            if v.strip().lower() not in ("true", "false", "1", "0", "yes", "no"):
                raise ValueError("допустимо: true или false")
            v = v.strip().lower() in ("true", "1", "yes")
        else:
            v = bool(v)
    elif t[0] == "enum":
        if v not in t[1:]:
            raise ValueError("допустимо: " + ", ".join(t[1:]))
    elif t[0] == "path":
        v = str(v).strip()
        parts = v.replace("\\", "/").split("/")
        if not (v.startswith("/") or os.path.isabs(v)) or ".." in parts:      # C:\Users\... в Windows, /home/... в Linux
            raise ValueError("нужен абсолютный путь")
    else:
        v = str(v).strip()
        if "\n" in v or '"' in v:
            raise ValueError("недопустимые символы")
    return v


def _fmt(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    return '"%s"' % str(v).replace("\\", "\\\\")


def update_file(path, changes):
    """Меняет значения в config.toml, сохраняя комментарии и остальные строки; новые ключи добавляет в конец."""
    import re
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        lines = []
    left = dict(changes)
    for i, line in enumerate(lines):
        m = re.match(r"^\s*([A-Za-z_]+)\s*=", line)
        if m and m.group(1) in left:
            k = m.group(1)
            tail = ""
            c = re.search(r"\s+#.*$", line[m.end():])
            if c and '"' not in c.group(0):
                tail = c.group(0)
            lines[i] = "%s = %s%s" % (k, _fmt(left.pop(k)), tail)
    for k, v in left.items():
        lines.append("%s = %s" % (k, _fmt(v)))
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    try:
        mode = os.stat(path).st_mode & 0o777           # права прежнего файла сохраняем (в нём может лежать пароль, 600)
    except OSError:
        mode = 0o600
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)
