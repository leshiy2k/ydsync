#!/bin/sh
# Собирает .deb и .rpm в контейнере (на NAS нет dpkg-deb/rpmbuild). Пароль приложения спрашивает скрыто
# и вшивает только в пакеты. Запуск из папки проекта: sh packaging/build-docker.sh
cd "$(dirname "$0")/.." || exit 1
# пароль можно передать переменной: YDSYNC_CLIENT_SECRET='...' sh packaging/build-docker.sh
S="${YDSYNC_CLIENT_SECRET:-}"
if [ -z "$S" ]; then
  printf 'Client Secret приложения (вставь правой кнопкой, ввод скрыт; Enter - собрать без пароля): '
  stty -echo; read -r S; stty echo; echo
fi
export YDSYNC_CLIENT_SECRET="$S"        # без значения в -e: пароль не попадает в аргументы процесса docker
docker run --rm -e YDSYNC_CLIENT_SECRET -v "$PWD":/src debian:12-slim bash -c \
  'apt-get update -qq && apt-get install -y -qq rpm python3 dpkg-dev >/dev/null && cd /src && bash packaging/build.sh /src/dist'
