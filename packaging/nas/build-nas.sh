#!/bin/bash
# Пакеты ydsync для NAS без Docker. Сейчас: ADM (Asustor), x86-64.
# Внутри свой Python (python-build-standalone, собран под glibc 2.17: работает и на старых системах) и сертификаты certifi,
# поэтому на NAS ничего ставить не нужно.
#   bash packaging/nas/build-nas.sh [выходная папка]
# Для сборки без сети: NAS_PYTHON_DIR=/путь/к/распакованному/python (папка с bin/python3), NAS_CERTIFI_DIR=/путь/к/certifi.
set -euo pipefail
cd "$(dirname "$0")/../.."
VER=$(python3 -c "import re;print(re.search(r'__version__ = \"(.+?)\"',open('ydsync/__init__.py').read()).group(1))")
OUT=${1:-dist}; mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd)
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT

# --- Python ---
if [ -n "${NAS_PYTHON_DIR:-}" ]; then
  cp -a "$NAS_PYTHON_DIR" "$W/python"
else
  python3 - "$W" <<'EOP'
import hashlib, json, re, sys, urllib.request
w = sys.argv[1]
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
pat = re.compile(r"^cpython-3\.12\.\d+\+\d+-x86_64-unknown-linux-gnu-install_only\.tar\.gz$")
asset = next(a for a in rel["assets"] if pat.match(a["name"]))
sums = next(a for a in rel["assets"] if a["name"] == "SHA256SUMS")
want = {l.split()[1].lstrip("*"): l.split()[0] for l in get(sums["browser_download_url"]).decode().splitlines() if l.strip()}
data = get(asset["browser_download_url"])
if hashlib.sha256(data).hexdigest() != want[asset["name"]]:
    sys.exit("контрольная сумма Python не совпала: " + asset["name"])
open(w + "/python.tar.gz", "wb").write(data)
print("Python:", asset["name"])
EOP
  tar -xzf "$W/python.tar.gz" -C "$W"          # внутри папка python/
  rm -f "$W/python.tar.gz"
fi
test -x "$W/python/bin/python3"

# --- общее дерево приложения ---
A=$W/app/ydsync
install -d "$A/bin" "$A/lib/ydsync"
mv "$W/python" "$A/python"
install -m 644 ydsync/*.py ydsync/webui.html "$A/lib/ydsync/"
if [ -n "${YDSYNC_CLIENT_SECRET:-}" ]; then
  python3 -c 'import json,sys;print("CLIENT_SECRET = " + json.dumps(sys.argv[1]))' "$YDSYNC_CLIENT_SECRET" > "$A/lib/ydsync/_secret.py"
  chmod 644 "$A/lib/ydsync/_secret.py"
fi
if [ -n "${NAS_CERTIFI_DIR:-}" ]; then
  cp -a "$NAS_CERTIFI_DIR" "$A/lib/certifi"
else
  "$A/python/bin/python3" -m pip install --quiet --no-compile --target "$A/lib" certifi
fi
test -f "$A/lib/certifi/cacert.pem"
install -m 755 packaging/nas/ydsync-run "$A/bin/ydsync-run"
install -m 644 README.md CHANGELOG.md LICENSE "$A/"
find "$A" -name __pycache__ -prune -exec rm -rf {} +

# --- ADM ---
D=$W/adm
mkdir -p "$D"; cp -a "$W/app/ydsync/." "$D/"
install -d "$D/CONTROL"
sed "s/@VERSION@/$VER/" packaging/nas/adm/config.json > "$D/CONTROL/config.json"
install -m 755 packaging/nas/adm/start-stop.sh packaging/nas/adm/post-install.sh packaging/nas/adm/pre-uninstall.sh "$D/CONTROL/"
rsvg-convert -w 90 -h 90 packaging/ydsync.svg -o "$D/CONTROL/icon.png"
install -m 644 packaging/nas/adm/description.txt "$D/CONTROL/description.txt"
# список изменений для App Central: последний раздел CHANGELOG.md
awk '/^## /{n++} n==1' CHANGELOG.md | sed -e 's/^## //' -e 's/`//g' > "$D/CONTROL/changelog.txt"
test -s "$D/CONTROL/changelog.txt"
python3 packaging/nas/mk_apk.py "$D" "$OUT/ydsync_${VER}_x86-64.apk"
