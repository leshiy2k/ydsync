#!/bin/sh
# ydsync для ADM (Asustor): запуск и остановка демона. Данные: /volume1/ydsync (config, база, журнал).
APP=/usr/local/AppCentral/ydsync
DATA=${YDSYNC_DATA:-/volume1/ydsync}
PID="$DATA/ydsync.pid"
OUT="$DATA/ydsync.out"

running() { [ -f "$PID" ] && kill -0 "$(cat "$PID")" 2>/dev/null; }

do_start() {
    running && return 0
    mkdir -p "$DATA/config"
    cd "$DATA" || exit 1
    YDSYNC_DATA="$DATA" nohup "$APP/bin/ydsync-run" daemon >> "$OUT" 2>&1 &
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
    start) do_start ;;
    stop) do_stop ;;
    restart) do_stop; do_start ;;
    status) running ;;
    *) do_start ;;
esac
exit 0
