#!/bin/sh
# Первая установка: создаём папку данных и начальный config.toml (при обновлении config.toml не трогаем).
APP=/usr/local/AppCentral/ydsync
DATA=${YDSYNC_DATA:-/volume1/ydsync}
mkdir -p "$DATA/config"
if [ ! -f "$DATA/config/config.toml" ]; then
    PW=$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' | cut -c1-16)
    cat > "$DATA/config/config.toml" <<EOC
# ydsync на ADM. Меняй папки здесь или во вкладке «Настройки» веб-интерфейса, потом перезапусти приложение.
state_dir = "$DATA/config"
token_file = "$DATA/config/token"
mirror_root = "$DATA/mirror"
archive_root = "$DATA/archive"
web_host = "0.0.0.0"
web_port = 18384
web_user = "admin"
web_password = "$PW"
EOC
    chmod 600 "$DATA/config/config.toml"
    echo "ydsync: первый запуск. Веб-интерфейс http://<адрес NAS>:18384/ , пользователь admin, пароль в $DATA/config/config.toml (web_password)."
fi
chmod 755 "$APP/bin/ydsync-run" "$APP/python/bin/"* 2>/dev/null
exit 0
