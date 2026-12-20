# Выпуск версий и публикация пакетов

Для владельца проекта. Версия выпускается меткой вида `vX.Y.Z`: сценарий `.github/workflows/release.yml` запускает тесты, собирает пакеты `.deb` и `.rpm`, подписанные репозитории APT и RPM (GitHub Pages) и образ Docker (ghcr.io).

Что получается:
- **Releases:** `ydsync_<версия>_all.deb` и `ydsync-<версия>-1.noarch.rpm`. Пакеты сами подключают репозиторий и ключ при установке.
- **Pages:** `https://<аккаунт>.github.io/<репозиторий>/`: страница с командами установки, `key.asc`, `key.gpg`, `ydsync.repo`, каталоги `apt/` и `rpm/`.
- **Образ:** `ghcr.io/<аккаунт>/ydsync:<версия>` и `:latest` (amd64, arm64).

## Пароль приложения (Client Secret)

В репозитории пароля нет (`ydsync/_secret.py` в `.gitignore`). Он лежит в секрете Actions `YDSYNC_CLIENT_SECRET` и вшивается при сборке только в пакеты и образ. Вшитый пароль можно извлечь из пакета (это обфускация, а не защита). Он нужен для короткого входа по коду на `ya.ru/device` и для автоматического обновления токена; без него вход работает через PKCE на год (см. README, «Вход в Яндекс»). Если пароль перевыпущен, обнови секрет и выпусти новую версию.

## Настройка один раз

1. Публичный репозиторий на GitHub (Pages на бесплатном тарифе работает только с публичными репозиториями; лимиты: сайт до 1 ГБ, мягкий лимит трафика 100 ГБ в месяц).
2. Ключ подписи, на своём компьютере: `gpg --quick-gen-key "ydsync <почта-noreply>" rsa3072 sign never`, отпечаток: `gpg --list-secret-keys --keyid-format long`. В Git for Windows перед этим может понадобиться очистить файл `%USERPROFILE%\.gnupg\common.conf` (убрать строку `use-keyboxd`), иначе gpg ругается на `keyboxd`. Закрытый ключ в буфер обмена: `gpg --armor --export-secret-keys <отпечаток> | Set-Clipboard` (PowerShell). Сохрани резервную копию ключа и файл отзыва из `.gnupg/openpgp-revocs.d/`.
3. Секреты: Settings → Secrets and variables → Actions → New repository secret:
   - `GPG_PRIVATE_KEY`: закрытый ключ целиком;
   - `YDSYNC_CLIENT_SECRET`: пароль приложения;
   - `GPG_PASSPHRASE`: только если у ключа есть пароль.
4. Settings → Pages → Source: **GitHub Actions**.
5. Settings → Environments → github-pages → Deployment branches and tags → добавить правило для меток `v*`, правило для `main` оставить (по умолчанию окружение пускает только ветку `main`, иначе публикация падает с «not allowed to deploy to github-pages»).
6. После первой сборки: Packages → `ydsync` → Package settings → Change visibility → Public.

## Выпуск новой версии

1. Поднять версию в `ydsync/__init__.py`, дописать запись в `CHANGELOG.md` (новое сверху) и обзор в `README.md`, если появилась возможность.
2. Прогнать тесты: `python3 -m pytest -q tests` (занимает около 6 минут).
3. `git add . && git commit -m "ydsync X.Y.Z" && git push`.
4. `git tag vX.Y.Z && git push origin vX.Y.Z`. Ход сборки: вкладка Actions.

Метка запускает публикацию пакетов и образа с вшитым паролем: ставь её, когда версия готова. Пересобрать ту же метку можно кнопкой Re-run во вкладке Actions или вручную (Actions → release → Run workflow; запуск с ветки `main` тоже проходит, пока в окружении остались оба правила, `main` и `v*`; образ при этом пересобирается с версией из `__version__`).

Сайт репозиториев при каждом выпуске пересоздаётся целиком и содержит только последнюю версию. Старые `.deb` и `.rpm` остаются во вкладке Releases: откат делается установкой нужного файла напрямую (`apt install ./ydsync_X_all.deb`, `dnf install ./….rpm`).

## Проверка после выпуска

Ubuntu, Debian, Mint:
```
curl -fsSLO https://github.com/<аккаунт>/<репозиторий>/releases/download/vX.Y.Z/ydsync_X.Y.Z_all.deb
sudo apt install ./ydsync_X.Y.Z_all.deb
cat /etc/apt/sources.list.d/ydsync.list
sudo apt update
```

РЕД ОС:
```
curl -fsSLO https://github.com/<аккаунт>/<репозиторий>/releases/download/vX.Y.Z/ydsync-X.Y.Z-1.noarch.rpm
sudo dnf install ./ydsync-X.Y.Z-1.noarch.rpm
cat /etc/yum.repos.d/ydsync.repo
sudo dnf makecache
```

`apt update` не должен выдавать предупреждений о подписи, `dnf` при первом обращении спросит про импорт ключа.

## Что подписано

Метаданные репозиториев подписаны ключом проекта (`repo_gpgcheck=1` в `.repo`, `signed-by` в APT), сами пакеты нет (`gpgcheck=0`). Репозиторий APT плоский (`deb [signed-by=…] URL ./`).

## Локальная сборка

- Пакеты: `bash packaging/build.sh dist` (нужны `dpkg-deb` и `rpmbuild`) или в контейнере `sh packaging/build-docker.sh`. Пароль приложения берётся из переменной `YDSYNC_CLIENT_SECRET` (или спрашивается скрыто). Чтобы пакет подключал репозиторий, задай `YDSYNC_REPO_URL=https://<аккаунт>.github.io/<репозиторий>` и `YDSYNC_REPO_KEY=<файл с публичным ключом>`.
- Образ с паролем: `sh packaging/embed-secret.sh && docker build -t ydsync .`; файл `ydsync/_secret.py` не попадает в архивы обновлений.
- Репозитории: `GPG_KEY_ID=<отпечаток> bash packaging/repo/make-repos.sh dist site https://адрес` (нужны `createrepo_c` и `apt-utils`).
