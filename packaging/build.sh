#!/bin/bash
# Сборка ydsync_<версия>_all.deb и ydsync-<версия>-1.noarch.rpm (нужны dpkg-deb и rpmbuild).
set -euo pipefail
cd "$(dirname "$0")/.."
VER=$(python3 -c "import re;print(re.search(r'__version__ = \"(.+?)\"',open('ydsync/__init__.py').read()).group(1))")
OUT=${1:-dist}; mkdir -p "$OUT"; OUT=$(cd "$OUT" && pwd)
STAGE=$(mktemp -d); trap 'rm -rf "$STAGE"' EXIT
R=$STAGE/root
install -d "$R/usr/lib/ydsync/ydsync" "$R/usr/bin" "$R/usr/lib/systemd/user" "$R/usr/share/doc/ydsync"
install -d "$R/usr/share/applications" "$R/etc/xdg/autostart" "$R/usr/share/icons/hicolor/scalable/apps"
install -m 644 ydsync/*.py ydsync/webui.html "$R/usr/lib/ydsync/ydsync/"
# пароль приложения (Client Secret) вшивается только в собранные пакеты, в исходники не попадает
if [ -n "${YDSYNC_CLIENT_SECRET:-}" ]; then
  python3 -c 'import json,sys;print("CLIENT_SECRET = " + json.dumps(sys.argv[1]))' "$YDSYNC_CLIENT_SECRET" > "$R/usr/lib/ydsync/ydsync/_secret.py"
  chmod 644 "$R/usr/lib/ydsync/ydsync/_secret.py"
fi
install -m 755 packaging/ydsync-tray.sh "$R/usr/bin/ydsync-tray"
install -m 644 packaging/ydsync.desktop "$R/usr/share/applications/ydsync.desktop"
install -m 644 packaging/ydsync-tray-autostart.desktop "$R/etc/xdg/autostart/ydsync-tray.desktop"
install -m 644 packaging/ydsync.svg "$R/usr/share/icons/hicolor/scalable/apps/ydsync.svg"
install -m 755 packaging/ydsync.sh "$R/usr/bin/ydsync"
install -m 644 packaging/config.toml "$R/usr/share/doc/ydsync/config.toml.example"
install -m 644 packaging/ydsync.service "$R/usr/lib/systemd/user/ydsync.service"
install -m 644 README.md CHANGELOG.md LICENSE "$R/usr/share/doc/ydsync/"

# Подключение репозитория прямо из пакета (как у Chrome и Яндекс Браузера): нужны адрес и публичный ключ.
#   YDSYNC_REPO_URL=https://user.github.io/ydsync YDSYNC_REPO_KEY=key.asc bash packaging/build.sh
REPO_URL=${YDSYNC_REPO_URL:-}; REPO_KEY=${YDSYNC_REPO_KEY:-}; REPO_URL=${REPO_URL%/}
RPM_REPO_FILES=""
if [ -n "$REPO_URL" ] && [ -f "$REPO_KEY" ]; then
  RPM_REPO_FILES=$'%config(noreplace) /etc/yum.repos.d/ydsync.repo\n/etc/pki/rpm-gpg/RPM-GPG-KEY-ydsync'
fi

# ---- deb ----
D=$STAGE/deb; cp -a "$R" "$D"; install -d "$D/DEBIAN"
if [ -n "$RPM_REPO_FILES" ]; then
  install -d "$D/usr/share/keyrings" "$D/etc/apt/sources.list.d"
  install -m 644 "$REPO_KEY" "$D/usr/share/keyrings/ydsync.asc"
  echo "deb [signed-by=/usr/share/keyrings/ydsync.asc] $REPO_URL/apt ./" > "$D/etc/apt/sources.list.d/ydsync.list"
  chmod 644 "$D/etc/apt/sources.list.d/ydsync.list"
  echo /etc/apt/sources.list.d/ydsync.list > "$D/DEBIAN/conffiles"
fi
cat > "$D/DEBIAN/control" <<EOC
Package: ydsync
Version: $VER
Section: utils
Priority: optional
Architecture: all
Depends: python3 (>= 3.9), util-linux
Recommends: python3-pyqt5
Maintainer: ydsync <root@localhost>
Description: клиент Яндекс Диска с веб-интерфейсом
 Выбор папок и файлов галочками, принудительное скачивание, удаление копии при снятии выбора.
 Работает на документированном REST API Яндекс Диска.
EOC
{ echo '#!/bin/sh'; echo 'set -e'; cat packaging/postinst.sh; } > "$D/DEBIAN/postinst"
{ echo '#!/bin/sh'; echo 'set -e'; echo 'if [ "$1" = remove ] || [ "$1" = purge ]; then'; cat packaging/prerm.sh | grep -v '^exit'; echo fi; echo 'exit 0'; } > "$D/DEBIAN/prerm"
chmod 755 "$D/DEBIAN/postinst" "$D/DEBIAN/prerm"
dpkg-deb --root-owner-group -Zxz --build "$D" "$OUT/ydsync_${VER}_all.deb" >/dev/null

# ---- rpm ----
T=$STAGE/rpm; mkdir -p "$T"/{BUILD,RPMS,SOURCES,SPECS,SRPMS}
RR=$STAGE/rpmroot; cp -a "$R" "$RR"
if [ -n "$RPM_REPO_FILES" ]; then
  install -d "$RR/etc/yum.repos.d" "$RR/etc/pki/rpm-gpg"
  install -m 644 "$REPO_KEY" "$RR/etc/pki/rpm-gpg/RPM-GPG-KEY-ydsync"
  printf '[ydsync]\nname=ydsync\nbaseurl=%s/rpm\nenabled=1\ngpgcheck=0\nrepo_gpgcheck=1\ngpgkey=file:///etc/pki/rpm-gpg/RPM-GPG-KEY-ydsync\n' "$REPO_URL" > "$RR/etc/yum.repos.d/ydsync.repo"
  chmod 644 "$RR/etc/yum.repos.d/ydsync.repo"
fi
tar -C "$RR" -czf "$T/SOURCES/ydsync.tar.gz" .
cat > "$T/SPECS/ydsync.spec" <<EOC
Name: ydsync
Version: $VER
Release: 1
Summary: Клиент Яндекс Диска (зеркало, по желанию двусторонний) с веб-интерфейсом
License: MIT
BuildArch: noarch
Requires: python3 >= 3.9, util-linux
Recommends: python3-qt5
AutoReqProv: no
Source0: ydsync.tar.gz
%global __os_install_post %{nil}
%global debug_package %{nil}
%description
Выбор папок и файлов галочками, принудительное скачивание, удаление копии при снятии выбора.
Работает на документированном REST API Яндекс Диска.
%prep
%build
%install
mkdir -p %{buildroot}
tar -xzf %{SOURCE0} -C %{buildroot}
%post
$(cat packaging/postinst.sh | grep -v '^getent\|^exit')
%preun
if [ "\$1" = 0 ]; then
$(cat packaging/prerm.sh | grep -v '^exit')
fi
exit 0
%files
%dir /usr/lib/ydsync
/usr/lib/ydsync/ydsync
%attr(755,root,root) /usr/bin/ydsync
%attr(755,root,root) /usr/bin/ydsync-tray
/usr/share/applications/ydsync.desktop
/etc/xdg/autostart/ydsync-tray.desktop
/usr/share/icons/hicolor/scalable/apps/ydsync.svg
/usr/lib/systemd/user/ydsync.service
/usr/share/doc/ydsync
$RPM_REPO_FILES
EOC
rpmbuild -bb --define "_topdir $T" "$T/SPECS/ydsync.spec" >/dev/null
cp "$T"/RPMS/noarch/*.rpm "$OUT/"
ls -l "$OUT"
