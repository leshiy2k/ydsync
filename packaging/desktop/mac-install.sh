#!/bin/bash
# macOS: заменяет установленное ydsync.app новым, останавливая демон и значок.
# Использование: mac-install.sh <новое ydsync.app> <куда: /Applications/ydsync.app> [<точка монтирования .dmg для отключения>]
SRC="$1"; DEST="$2"; MNT="$3"
LOG="$HOME/Library/Logs/ydsync-install.log"
mkdir -p "$(dirname "$LOG")"
exec >>"$LOG" 2>&1
trap '' HUP TERM
echo "=== $(date) установка $SRC -> $DEST"
[ -d "$SRC/Contents/Resources/app" ] || { echo "нет приложения в $SRC"; exit 1; }
UIDN="$(id -u)"
for L in io.github.leshiy2k.ydsync io.github.leshiy2k.ydsync.tray; do
  launchctl bootout "gui/$UIDN/$L" 2>/dev/null
done
APPS="$DEST/Contents/Resources/app/"
pkill -f "$APPS" 2>/dev/null
for i in $(seq 1 20); do pgrep -f "$APPS" >/dev/null || break; sleep 0.5; done
pkill -9 -f "$APPS" 2>/dev/null
rm -rf "$DEST.new"
if ditto "$SRC" "$DEST.new"; then
  rm -rf "$DEST" && mv "$DEST.new" "$DEST" || { echo "не удалось заменить $DEST"; osascript -e 'display notification "Не удалось заменить приложение в Программах" with title "ydsync"'; exit 1; }
else
  echo "ditto не удался"; rm -rf "$DEST.new"
  osascript -e 'display notification "Не удалось скопировать приложение" with title "ydsync"'
  exit 1
fi
xattr -dr com.apple.quarantine "$DEST" 2>/dev/null
touch "$DEST"
"$DEST/Contents/Resources/app/ydsync" autostart on
[ -n "$MNT" ] && hdiutil detach "$MNT" -force >/dev/null 2>&1
open "$DEST"
osascript -e 'display notification "ydsync обновлён и запущен" with title "ydsync"'
echo "готово"
