#!/bin/sh
# ydsync для QNAP (QTS): запуск и остановка демона. Данные: <том>/ydsync (config, база, журнал, зеркало, архив).
CONF=/etc/config/qpkg.conf
QPKG_NAME=ydsync
QPKG_ROOT=`/sbin/getcfg $QPKG_NAME Install_Path -f ${CONF}`
VOL=$(dirname "$(dirname "$QPKG_ROOT")")                 # корень тома: /share/CACHEDEV1_DATA и т.п.
DATA=${YDSYNC_DATA:-$VOL/ydsync}
PID="$DATA/ydsync.pid"
OUT="$DATA/ydsync.out"
PORT=18384

running() { [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; }

newpw() { tr -dc 'a-f0-9' < /dev/urandom | head -c 16; }       # od и подобного на QTS может не быть: хватает tr и head

first_run() {
    mkdir -p "$DATA/config"
    CFG="$DATA/config/config.toml"
    if [ ! -f "$CFG" ]; then
        PW=$(newpw)
        [ ${#PW} -ge 12 ] || { echo "не удалось создать пароль веб-интерфейса, запуск отменён" >> "$OUT"; return 1; }
        cat > "$CFG" <<EOC
# ydsync на QNAP. Меняй папки здесь или во вкладке «Настройки» веб-интерфейса, потом перезапусти приложение.
state_dir = "$DATA/config"
token_file = "$DATA/config/token"
mirror_root = "$DATA/mirror"
archive_root = "$DATA/archive"
web_host = "0.0.0.0"
web_port = $PORT
web_user = "admin"
web_password = "$PW"
EOC
        chmod 600 "$CFG"
        return 0
    fi
    # конфиг от версии 0.45.3 мог остаться с пустым паролем: задаю новый, остальное не трогаю
    if grep -q '^web_password = ""' "$CFG"; then
        PW=$(newpw)
        [ ${#PW} -ge 12 ] || { echo "не удалось создать пароль веб-интерфейса, запуск отменён" >> "$OUT"; return 1; }
        sed "s/^web_password = \"\"/web_password = \"$PW\"/" "$CFG" > "$CFG.new" && mv "$CFG.new" "$CFG" && chmod 600 "$CFG"
    fi
}

do_start() {
    running && return 0
    first_run || return 1
    chmod 755 "$QPKG_ROOT/bin/ydsync-run" "$QPKG_ROOT/python/bin/"* 2>/dev/null
    cd "$DATA" || exit 1
    # nohup в QTS нет (в busybox его нет): отсоединяемся сами, игнорируя HUP; exec оставляет в $! pid самого ydsync-run
    ( trap '' HUP; YDSYNC_DATA="$DATA" exec "$QPKG_ROOT/bin/ydsync-run" daemon >> "$OUT" 2>&1 < /dev/null ) &
    echo $! > "$PID"
}

do_stop() {
    running || { rm -f "$PID"; return 0; }
    kill -TERM "$(cat "$PID")" 2>/dev/null
    i=0
    while running && [ $i -lt 40 ]; do sleep 1; i=$((i + 1)); done
    running && kill -KILL "$(cat "$PID")" 2>/dev/null
    rm -f "$PID"
}

case "$1" in
  start)
    ENABLED=$(/sbin/getcfg $QPKG_NAME Enable -u -d FALSE -f $CONF)
    if [ "$ENABLED" != "TRUE" ]; then
        echo "$QPKG_NAME is disabled."
        exit 1
    fi
    do_start
    ;;
  stop)
    do_stop
    ;;
  restart)
    do_stop
    do_start
    ;;
  remove)
    do_stop                                   # данные в $DATA при удалении пакета остаются
    ;;
  *)
    echo "Usage: $0 {start|stop|restart|remove}"
    exit 1
    ;;
esac
exit 0
