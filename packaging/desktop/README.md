# Установщики для Windows и macOS

Собирает workflow `desktop` (`.github/workflows/build-desktop.yml`): по метке `v*` или вручную (Actions → desktop → Run workflow).
Результат: `ydsync-<версия>-windows-setup.exe` и `ydsync-<версия>-macos.dmg` в артефактах запуска и, для метки, во вложениях выпуска.

Что внутри: три программы PyInstaller (`ydsync` с консолью, `ydsync-daemon` и `ydsync-tray` без окна консоли), веб-страница и пароль приложения (из секрета `YDSYNC_CLIENT_SECRET`, как в пакетах Linux).

## Windows

Установка для текущего пользователя (права администратора не нужны): `%LOCALAPPDATA%\Programs\ydsync`, задание Планировщика `ydsync`
(запуск при входе, перезапуск при сбое) и ключ автозапуска значка в трее. Удаление всё это убирает. Данные (`%APPDATA%\ydsync`, `%LOCALAPPDATA%\ydsync`, зеркало) не трогает.

### Подпись (по желанию)
Без подписи SmartScreen показывает «Windows защитила ваш компьютер»; запуск возможен через «Подробнее → Выполнить в любом случае».
Подпись включается, когда в секретах репозитория есть:

- `WIN_CERT_PFX_BASE64`: сертификат подписи кода (.pfx), закодированный в base64 (`[Convert]::ToBase64String([IO.File]::ReadAllBytes("cert.pfx"))`);
- `WIN_CERT_PASSWORD`: пароль к нему.

Варианты сертификата: обычный OV (около 200–400 $/год; SmartScreen доверяет не сразу, а после накопления репутации), EV (дороже, токен или облачный HSM, доверие сразу),
или бесплатная подпись для открытых проектов через SignPath Foundation (другая схема подключения: действие SignPath вместо signtool).

## macOS

`ydsync.app` в образе `.dmg`: при первом запуске включает автозапуск демона и значка (LaunchAgent) и открывает окно. Приложение собрано под архитектуру раннера (Apple Silicon).
Без подписи и нотаризации Gatekeeper не даёт открыть двойным щелчком: правый щелчок → «Открыть» (или `xattr -dr com.apple.quarantine ydsync.app`).

### Подпись и нотаризация (по желанию, Apple Developer Program, 99 $/год)
Секреты: `MAC_CERT_P12_BASE64` (сертификат «Developer ID Application» с закрытым ключом, .p12 в base64), `MAC_CERT_PASSWORD`,
`MAC_SIGN_IDENTITY` (например `Developer ID Application: Имя (TEAMID)`), и для нотаризации `APPLE_ID`, `APPLE_TEAM_ID`, `APPLE_APP_PASSWORD` (пароль приложения appleid.apple.com).

## Локальная сборка
`pip install pyinstaller PyQt5 watchdog`, затем из корня репозитория `pyinstaller --noconfirm --distpath dist-desktop packaging/desktop/ydsync.spec`.
Файл `ydsync/_secret.py` (если нужен вшитый пароль приложения) нигде не публикуется и лежит в `.gitignore`.
