#!/bin/bash
# macOS: собирает ydsync.app из папки PyInstaller. Использование: make-app.sh <папка ydsync> <ydsync.app> <версия>
set -e
SRC="$1"; APP="$2"; VER="$3"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
# программы PyInstaller лежат в Resources (папки вроде _internal/python3.12 в MacOS подпись принимает за пакеты)
mkdir -p "$APP/Contents/Resources/app"
cp -R "$SRC"/. "$APP/Contents/Resources/app/"
HERE="$(cd "$(dirname "$0")" && pwd)"
cp "$HERE/mac-install.sh" "$APP/Contents/Resources/mac-install.sh"; chmod +x "$APP/Contents/Resources/mac-install.sh"
if [ -f "$HERE/ydsync.icns" ]; then cp "$HERE/ydsync.icns" "$APP/Contents/Resources/ydsync.icns"; fi
cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>ydsync</string>
  <key>CFBundleDisplayName</key><string>ydsync</string>
  <key>CFBundleIdentifier</key><string>io.github.leshiy2k.ydsync.app</string>
  <key>CFBundleIconFile</key><string>ydsync</string>
  <key>CFBundleExecutable</key><string>ydsync-launcher</string>
  <key>CFBundleVersion</key><string>$VER</string>
  <key>CFBundleShortVersionString</key><string>$VER</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>LSUIElement</key><true/>
  <key>NSHighResolutionCapable</key><true/>
</dict></plist>
EOF
# запуск: из образа .dmg устанавливает себя в Программы (заменяя запущенную копию), иначе включает автозапуск и значок в трее
cat > "$APP/Contents/MacOS/ydsync-launcher" <<'EOF'
#!/bin/bash
BUNDLE="$(cd "$(dirname "$0")/../.." && pwd)"
D="$BUNDLE/Contents/Resources/app"
mkdir -p "$HOME/Library/Logs"
exec >>"$HOME/Library/Logs/ydsync-launcher.log" 2>&1
echo "=== $(date) запуск из $BUNDLE"
case "$BUNDLE" in
  /Volumes/*|/private/var/folders/*)
    # запущено из образа или из временной копии: ставим в Программы
    cp "$BUNDLE/Contents/Resources/mac-install.sh" /tmp/ydsync-mac-install.sh
    nohup bash /tmp/ydsync-mac-install.sh "$BUNDLE" /Applications/ydsync.app "$(dirname "$BUNDLE")" >/dev/null 2>&1 &
    exit 0;;
esac
MARK="$HOME/Library/Application Support/ydsync/.autostart-set"
if [ ! -f "$MARK" ]; then
  "$D/ydsync" autostart on && mkdir -p "$(dirname "$MARK")" && : > "$MARK"
fi
exec "$D/ydsync-tray" --open
EOF
chmod +x "$APP/Contents/MacOS/ydsync-launcher"
