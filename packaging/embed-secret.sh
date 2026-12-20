#!/bin/sh
# Для Docker-образа на NAS: кладёт пароль приложения в ydsync/_secret.py (скрытый ввод).
# Файла нет в архиве обновлений, поэтому unzip -o его не затирает. Затем docker build -t ydsync .
cd "$(dirname "$0")/.." || exit 1
# пароль можно передать переменной: YDSYNC_CLIENT_SECRET='...' sh packaging/embed-secret.sh
S="${YDSYNC_CLIENT_SECRET:-}"
if [ -z "$S" ]; then
  printf 'Client Secret приложения (вставь правой кнопкой, ввод скрыт): '
  stty -echo; read -r S; stty echo; echo
fi
[ -n "$S" ] || { echo "пусто, ничего не записано"; exit 1; }
python3 -c 'import json,sys;print("CLIENT_SECRET = " + json.dumps(sys.argv[1]))' "$S" > ydsync/_secret.py 2>/dev/null \
  || { E=$(printf '%s' "$S" | sed 's/\\/\\\\/g; s/"/\\"/g'); printf 'CLIENT_SECRET = "%s"\n' "$E" > ydsync/_secret.py; }
chmod 644 ydsync/_secret.py
echo "готово: ydsync/_secret.py"
