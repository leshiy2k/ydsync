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
  <key>CFBundleExecutable</key><string>ydsync-tray</string>
  <key>CFBundleVersion</key><string>$VER</string>
  <key>CFBundleShortVersionString</key><string>$VER</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>LSUIElement</key><true/>
  <key>NSHighResolutionCapable</key><true/>
</dict></plist>
EOF
# главный исполняемый файл приложения: сам трей, настоящий файл (codesign не принимает ссылку), рядом ссылка Frameworks на
# общие библиотеки. Запуск через скрипт с exec прячет значок в строке меню macOS 26.
# Установку из образа и включение автозапуска при первом запуске выполняет сам ydsync-tray (tray.mac_bootstrap).
cp "$APP/Contents/Resources/app/ydsync-tray" "$APP/Contents/MacOS/ydsync-tray"
# загрузчик PyInstaller, найдя себя в Contents/MacOS, ищет библиотеки в Contents/Frameworks (не рядом): ссылка туда
ln -s Resources/app/_internal "$APP/Contents/Frameworks"
