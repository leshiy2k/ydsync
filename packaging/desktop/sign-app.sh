#!/bin/bash
# macOS: подписывает каждый исполняемый файл Mach-O внутри ydsync.app по отдельности, потом само приложение.
# `codesign --deep` не годится: в папке PyInstaller есть каталоги вроде python3.12, которые он принимает за пакеты.
# Использование: sign-app.sh <ydsync.app> <идентификатор подписи или -> [доп. параметры codesign]
set -e
APP="$1"; ID="$2"; shift 2
find "$APP" -type f -print0 | while IFS= read -r -d '' f; do
  if file -b "$f" | grep -q "Mach-O"; then
    codesign --force --sign "$ID" "$@" "$f"
  fi
done
codesign --force --sign "$ID" "$@" "$APP"
codesign --verify --verbose=2 "$APP" || true
