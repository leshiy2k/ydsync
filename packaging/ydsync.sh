#!/bin/sh
# Запуск CLI ydsync от текущего пользователя (настройки в ~/.config/ydsync/config.toml)
export PYTHONPATH=/usr/lib/ydsync
exec python3 -m ydsync "$@"
