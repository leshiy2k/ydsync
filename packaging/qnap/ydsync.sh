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

first_run() {
    mkdir -p "$DATA/config"
    [ -f "$DATA/config/config.toml" ] && return 0
    PW=$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n' | cut -c1-16)
    cat > "$DATA/config/config.toml" <<EOC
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
    chmod 600 "$DATA/config/config.toml"
}

do_start() {
    running && return 0
    first_run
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
