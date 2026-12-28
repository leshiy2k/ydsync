#!/bin/bash
# Пакеты ydsync для QNAP (QTS): .qpkg для x86_64 и arm_64 из одного запуска (Python внутри, на NAS ничего ставить не нужно).
#   bash packaging/qnap/build-qnap.sh [выходная папка]
# Нужны: QDK (qbuild: https://github.com/qnap-dev/QDK), librsvg2-bin, imagemagick.
# Переменные: QBUILD=/путь/к/qbuild; QNAP_ARCHES="x86_64 arm_64"; для сборки без сети NAS_PYTHON_DIR_x86_64 и
# NAS_PYTHON_DIR_arm_64 (папки с bin/python3) и NAS_CERTIFI_DIR (папка certifi).
# Python: python-build-standalone под glibc 2.17, поэтому работает и на старых QTS (4.3.3 с glibc 2.21).
# Приложение целиком на Python (без своих бинарных расширений), поэтому lib общая для обеих архитектур.
set -euo pipefail
cd "$(dirname "$0")/../.."
VER=$(python3 -c "import re;print(re.search(r'__version__ = \"(.+?)\"',open('ydsync/__init__.py').read()).group(1))")
OUT=${1:-dist}; mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd)
ARCHES=${QNAP_ARCHES:-"x86_64 arm_64"}
QBUILD=${QBUILD:-$(command -v qbuild || true)}
[ -n "$QBUILD" ] || { echo "qbuild не найден: поставь QDK или задай QBUILD=/путь/к/qbuild" >&2; exit 1; }
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
R=$W/root; mkdir -p "$R/shared" "$R/icons"

triple() { case "$1" in x86_64) echo x86_64-unknown-linux-gnu;; arm_64) echo aarch64-unknown-linux-gnu;; *) echo "неизвестная архитектура $1" >&2; return 1;; esac; }

fetch_python() {   # fetch_python <arch> <куда>: распаковывает папку python/
  local arch=$1 dest=$2 var="NAS_PYTHON_DIR_$1"
  if [ -n "${!var:-}" ]; then cp -a "${!var}" "$dest/python"; return; fi
  python3 - "$dest" "$(triple "$arch")" <<'EOP'
import hashlib, json, re, subprocess, sys, urllib.request
dest, triple = sys.argv[1], sys.argv[2]
def get(url, tries=5):
    import os, time, urllib.error
    hd = {"User-Agent": "ydsync-build"}
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok and url.startswith("https://api.github.com/"):
        hd["Authorization"] = "Bearer " + tok          # без токена у общего адреса раннера лимит 60 запросов в час
    for i in range(tries):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, headers=hd), timeout=120).read()
        except urllib.error.HTTPError as e:
            if i == tries - 1 or e.code not in (403, 429, 500, 502, 503, 504):
                raise
        except OSError:
            if i == tries - 1:
                raise
        time.sleep(10 * (i + 1))
rel = json.loads(get("https://api.github.com/repos/astral-sh/python-build-standalone/releases/latest"))
pat = re.compile(r"^cpython-3\.12\.\d+\+\d+-%s-install_only\.tar\.gz$" % re.escape(triple))
asset = next(a for a in rel["assets"] if pat.match(a["name"]))
sums = next(a for a in rel["assets"] if a["name"] == "SHA256SUMS")
want = {l.split()[1].lstrip("*"): l.split()[0] for l in get(sums["browser_download_url"]).decode().splitlines() if l.strip()}
data = get(asset["browser_download_url"])
if hashlib.sha256(data).hexdigest() != want[asset["name"]]:
    sys.exit("контрольная сумма Python не совпала: " + asset["name"])
open(dest + "/python.tar.gz", "wb").write(data)
subprocess.check_call(["tar", "-xzf", dest + "/python.tar.gz", "-C", dest])     # внутри папка python/
print("Python:", asset["name"])
EOP
  rm -f "$dest/python.tar.gz"
}

# --- общая часть (shared): приложение, certifi, службa ---
S=$R/shared
install -d "$S/bin" "$S/lib/ydsync"
install -m 644 ydsync/*.py ydsync/webui.html "$S/lib/ydsync/"
if [ -n "${YDSYNC_CLIENT_SECRET:-}" ]; then
  python3 -c 'import json,sys;print("CLIENT_SECRET = " + json.dumps(sys.argv[1]))' "$YDSYNC_CLIENT_SECRET" > "$S/lib/ydsync/_secret.py"
  chmod 644 "$S/lib/ydsync/_secret.py"
fi
if [ -n "${NAS_CERTIFI_DIR:-}" ]; then
  cp -a "$NAS_CERTIFI_DIR" "$S/lib/certifi"
else
  python3 -m pip install --quiet --no-compile --target "$S/lib" certifi
fi
test -f "$S/lib/certifi/cacert.pem"
install -m 755 packaging/nas/ydsync-run "$S/bin/ydsync-run"
install -m 755 packaging/qnap/ydsync.sh "$S/ydsync.sh"
install -m 644 README.md CHANGELOG.md LICENSE "$S/"
find "$S" -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true

# --- Python по архитектурам ---
for a in $ARCHES; do
  mkdir -p "$R/$a"
  fetch_python "$a" "$R/$a"
  test -x "$R/$a/python/bin/python3"
done

# --- метаданные и значки ---
sed "s/@VERSION@/$VER/" packaging/qnap/qpkg.cfg > "$R/qpkg.cfg"
install -m 644 packaging/qnap/package_routines "$R/package_routines"
rsvg-convert -w 80 -h 80 packaging/ydsync.svg -o "$W/i80.png"
convert "$W/i80.png" -resize 64x64 "$R/icons/ydsync.gif"
convert "$W/i80.png" -resize 64x64 -colorspace Gray "$R/icons/ydsync_gray.gif"
convert "$W/i80.png" "$R/icons/ydsync_80.gif"
convert "$W/i80.png" "$OUT/ydsync-80.gif"                       # значки для записи в repo.xml
rsvg-convert -w 100 -h 100 packaging/ydsync.svg -o "$W/i100.png"
convert "$W/i100.png" "$OUT/ydsync-100.gif"

# --- сборка ---
bargs=()
for a in $ARCHES; do bargs+=(--build-arch "$a"); done
"$QBUILD" --root "$R" --build-dir "$OUT" "${bargs[@]}"
ls -l "$OUT"/*.qpkg
