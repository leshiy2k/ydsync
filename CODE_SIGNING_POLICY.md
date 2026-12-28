# Политика подписи кода / Code signing policy

Free code signing provided by [SignPath.io](https://signpath.io), certificate by [SignPath Foundation](https://signpath.org).

Установщик ydsync для Windows и программы внутри него подписываются бесплатным сертификатом SignPath Foundation (после одобрения заявки проекта).

## Что подписывается / What is signed
`ydsync.exe`, `ydsync-daemon.exe`, `ydsync-tray.exe` и установщик `ydsync-<версия>-windows-setup.exe`, собранные workflow [`desktop`](.github/workflows/build-desktop.yml) в GitHub Actions (раннеры GitHub) из этого публичного репозитория по метке выпуска `v*`. Локальные и ручные сборки не подписываются. Сторонние библиотеки (Python, Qt) в установщике остаются с подписями их авторов или без подписи.

Only binaries built by the `desktop` GitHub Actions workflow from this public repository on `v*` release tags are signed: the three ydsync programs and the Windows installer. Third-party libraries are not signed with this certificate.

## Роли / Team roles
| Роль / Role | Кто / Who |
| --- | --- |
| Committers and reviewers | [@leshiy2k](https://github.com/leshiy2k) (единственный автор; чужие pull request'ы просматриваются им до слияния) |
| Approvers | [@leshiy2k](https://github.com/leshiy2k) (утверждает каждый запрос на подпись) |

Двухфакторная защита включена на GitHub и в SignPath. / MFA is enabled for GitHub and SignPath.

## Приватность / Privacy
Программа обращается только к:
- API Яндекса (OAuth и Диск): вход и синхронизация файлов пользователя;
- GitHub (`api.github.com`, страница Releases): периодически (по умолчанию раз в сутки) проверяет, вышла ли новая версия, и при обновлении скачивает установщик. Отключается в настройках («Проверять обновления»);
- адресам, которые пользователь сам задал в настройках (например, Portainer для обновления контейнера Docker).

Веб-интерфейс работает на локальном адресе. Телеметрию программа не собирает и другим узлам данные не отправляет. Токен доступа хранится в файле в профиле пользователя.

This program does not transfer any information to other networked systems unless specifically requested by the user, except: the Yandex Disk API (sign-in and file sync) and a periodic (daily by default) update check against GitHub Releases, which can be turned off in settings.
