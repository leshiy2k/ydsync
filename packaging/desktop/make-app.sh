#!/bin/bash
# macOS: собирает ydsync.app из папки PyInstaller. Использование: make-app.sh <папка ydsync> <ydsync.app> <версия>
set -e
SRC="$1"; APP="$2"; VER="$3"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp -R "$SRC"/. "$APP/Contents/MacOS/"
cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>ydsync</string>
  <key>CFBundleDisplayName</key><string>ydsync</string>
  <key>CFBundleIdentifier</key><string>io.github.leshiy2k.ydsync.app</string>
  <key>CFBundleExecutable</key><string>ydsync-launcher</string>
  <key>CFBundleVersion</key><string>$VER</string>
  <key>CFBundleShortVersionString</key><string>$VER</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>LSUIElement</key><true/>
  <key>NSHighResolutionCapable</key><true/>
</dict></plist>
EOF
# при первом запуске: включает автозапуск демона и значка, затем запускает значок в трее
cat > "$APP/Contents/MacOS/ydsync-launcher" <<'EOF'
#!/bin/bash
D="$(cd "$(dirname "$0")" && pwd)"
MARK="$HOME/Library/Application Support/ydsync/.autostart-set"
if [ ! -f "$MARK" ]; then
  "$D/ydsync" autostart on >/dev/null 2>&1 && mkdir -p "$(dirname "$MARK")" && : > "$MARK"
fi
exec "$D/ydsync-tray" --open
EOF
chmod +x "$APP/Contents/MacOS/ydsync-launcher"
