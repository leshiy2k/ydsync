# Установщики для Windows и macOS

Собирает workflow `desktop` (`.github/workflows/build-desktop.yml`): по метке `v*` или вручную (Actions → desktop → Run workflow).
Результат: `ydsync-<версия>-windows-setup.exe` и `ydsync-<версия>-macos.dmg` в артефактах запуска и, для метки, во вложениях выпуска.

Что внутри: три программы PyInstaller (`ydsync` с консолью, `ydsync-daemon` и `ydsync-tray` без окна консоли), веб-страница и пароль приложения (из секрета `YDSYNC_CLIENT_SECRET`, как в пакетах Linux).

## Windows

Установка для текущего пользователя (права администратора не нужны): `%LOCALAPPDATA%\Programs\ydsync`, задание Планировщика `ydsync`
(запуск при входе, перезапуск при сбое) и ключ автозапуска значка в трее. Удаление всё это убирает. Данные (`%APPDATA%\ydsync`, `%LOCALAPPDATA%\ydsync`, зеркало) не трогает.

### Подпись (бесплатно: SignPath Foundation)
Без подписи SmartScreen показывает «Windows защитила ваш компьютер»; запуск возможен через «Подробнее → Выполнить в любом случае».
Бесплатный путь для открытых проектов: [SignPath Foundation](https://signpath.org/) выдаёт сертификат (издателем в подписи будет SignPath Foundation)
и подписывает файлы, собранные в Actions из публичного репозитория. Лицензия проекта (MIT) подходит. Порядок:

1. Заявка на https://signpath.org/ (Apply): репозиторий `leshiy2k/ydsync`, ссылка на `CODE_SIGNING_POLICY.md`. Нужны включённая двухфакторная защита на GitHub и в SignPath и, как правило, хотя бы один опубликованный выпуск. Рассмотрение занимает от нескольких дней до недель.
2. После одобрения в SignPath: проект со слагом `ydsync`, политика подписи `release-signing`, конфигурация артефакта (zip с установщиком):
   `<artifact-configuration xmlns="http://signpath.io/artifact-configuration/v1"><zip-file><pe-file path="*-setup.exe"><authenticode-sign/></pe-file></zip-file></artifact-configuration>`,
   доверенная система сборки GitHub (подключение репозитория).
3. В репозитории: секрет `SIGNPATH_API_TOKEN` и переменная (Variables) `SIGNPATH_ORGANIZATION_ID`. Дальше workflow подписывает установщик сам.

Подпись нового издателя не снимает предупреждение SmartScreen сразу: доверие копится по числу скачиваний, но видно издателя и убран «неизвестный издатель».

Если появится собственный сертификат (.pfx), годятся секреты `WIN_CERT_PFX_BASE64` и `WIN_CERT_PASSWORD`: подписываются и программы, и установщик.

## macOS

`ydsync.app` в образе `.dmg`: при первом запуске включает автозапуск демона и значка (LaunchAgent) и открывает окно. Приложение собрано под архитектуру раннера (Apple Silicon).
Без подписи и нотаризации Gatekeeper не даёт открыть двойным щелчком: правый щелчок → «Открыть» (или `xattr -dr com.apple.quarantine ydsync.app`).

### Без Apple Developer (бесплатно)
Бесплатного способа нотаризации у Apple нет. Сборка подписывается «ad hoc» (`codesign -s -`): приложение запускается на Apple Silicon, но Gatekeeper
требует разрешить его вручную: правый щелчок → «Открыть», либо `xattr -dr com.apple.quarantine /Applications/ydsync.app`.

### Подпись и нотаризация (по желанию, Apple Developer Program, 99 $/год)
Секреты: `MAC_CERT_P12_BASE64` (сертификат «Developer ID Application» с закрытым ключом, .p12 в base64), `MAC_CERT_PASSWORD`,
`MAC_SIGN_IDENTITY` (например `Developer ID Application: Имя (TEAMID)`), и для нотаризации `APPLE_ID`, `APPLE_TEAM_ID`, `APPLE_APP_PASSWORD` (пароль приложения appleid.apple.com).

## Локальная сборка
`pip install pyinstaller PyQt5 watchdog`, затем из корня репозитория `pyinstaller --noconfirm --distpath dist-desktop packaging/desktop/ydsync.spec`.
Файл `ydsync/_secret.py` (если нужен вшитый пароль приложения) нигде не публикуется и лежит в `.gitignore`.
