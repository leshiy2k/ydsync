#!/bin/bash
# Собирает подписанные репозитории пакетов (RPM и APT) для публикации на GitHub Pages.
#   bash packaging/repo/make-repos.sh <папка с .rpm и .deb> <папка сайта> <BASE_URL>
# Нужны: createrepo_c, apt-ftparchive (пакет apt-utils), gpg с импортированным закрытым ключом,
# переменная GPG_KEY_ID (отпечаток ключа). BASE_URL без слеша на конце, например https://user.github.io/ydsync
set -euo pipefail
DIST=${1:?папка с пакетами}; SITE=${2:?папка сайта}; BASE=${3:?BASE_URL}; BASE=${BASE%/}
: "${GPG_KEY_ID:?нужен GPG_KEY_ID}"
GPG=(gpg --batch --yes --pinentry-mode loopback --local-user "$GPG_KEY_ID")
[ -n "${GPG_PASSPHRASE:-}" ] && GPG+=(--passphrase "$GPG_PASSPHRASE")
rm -rf "$SITE"; mkdir -p "$SITE/rpm" "$SITE/apt"
cp "$DIST"/*.rpm "$SITE/rpm/"; cp "$DIST"/*.deb "$SITE/apt/"

gpg --batch --armor --export "$GPG_KEY_ID" > "$SITE/key.asc"
gpg --batch --export "$GPG_KEY_ID" > "$SITE/key.gpg"

# ---- RPM: метаданные подписаны, сами пакеты нет (gpgcheck=0, repo_gpgcheck=1) ----
createrepo_c --quiet "$SITE/rpm"
"${GPG[@]}" --detach-sign --armor -o "$SITE/rpm/repodata/repomd.xml.asc" "$SITE/rpm/repodata/repomd.xml"
cat > "$SITE/ydsync.repo" <<EOR
[ydsync]
name=ydsync
baseurl=$BASE/rpm
enabled=1
gpgcheck=0
repo_gpgcheck=1
gpgkey=$BASE/key.asc
EOR

# ---- APT: плоский репозиторий (deb [signed-by=...] URL ./) ----
( cd "$SITE/apt"
  apt-ftparchive packages . > Packages
  gzip -9 -k -f Packages
  apt-ftparchive release . > Release
  "${GPG[@]}" --detach-sign --armor -o Release.gpg Release
  "${GPG[@]}" --clearsign -o InRelease Release )

cat > "$SITE/index.html" <<EOH
<!doctype html><meta charset="utf-8"><title>ydsync: репозитории</title>
<body style="font:16px/1.5 sans-serif;max-width:46em;margin:2em auto;padding:0 1em">
<h1>ydsync</h1>
<h2>Ubuntu, Debian, Mint</h2>
<pre>sudo install -d -m 0755 /etc/apt/keyrings
sudo curl -fsSL $BASE/key.gpg -o /etc/apt/keyrings/ydsync.gpg
echo "deb [signed-by=/etc/apt/keyrings/ydsync.gpg] $BASE/apt ./" | sudo tee /etc/apt/sources.list.d/ydsync.list
sudo apt update &amp;&amp; sudo apt install ydsync</pre>
<h2>РЕД ОС, RHEL, CentOS, Fedora</h2>
<pre>sudo curl -fsSL $BASE/ydsync.repo -o /etc/yum.repos.d/ydsync.repo
sudo dnf install ydsync</pre>
<h2>Docker</h2>
<p>Образ <code>ghcr.io/OWNER/ydsync</code>, пример <code>compose.yml</code> в репозитории проекта.</p>
EOH
echo "готово: $SITE"
