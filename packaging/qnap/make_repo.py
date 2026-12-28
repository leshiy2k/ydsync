#!/usr/bin/env python3
"""Репозиторий для App Center QNAP (QTS): repo.xml + пакеты .qpkg для публикации на GitHub Pages.

    python3 packaging/qnap/make_repo.py <папка с .qpkg и значками> <папка сайта> <BASE_URL>

Результат: <сайт>/qnap/repo.xml, пакеты и значки рядом. В App Center: Настройки -> Репозиторий приложений ->
добавить <BASE_URL>/qnap/repo.xml. Подпись пакетов в записи пустая: на QTS может понадобиться разрешить
установку неподписанных приложений.
"""
import datetime
import os
import re
import shutil
import sys

# Идентификаторы платформ App Center (по образцу чужого репозитория): какому пакету какая платформа.
PLATFORMS = {
    "x86_64": ["TS-NASX86", "TS-X53"],
    "arm_64": ["TS-NASARM_64", "TS-X16", "TS-X28A", "TS-X32", "TS-X32U", "TS-X33", "TS-X33EU", "TS-X33U",
               "TS-X35", "TS-X35A", "TS-X35EU", "TS-X42", "TS-XA28A"],
}
PKG_RE = re.compile(r"^ydsync_(?P<ver>[\w.+-]+?)_(?P<arch>x86_64|arm_64)\.qpkg$")
DESCRIPTION = ("Зеркало Яндекс Диска на NAS: синхронизация облако -> NAS, по желанию и обратно (двусторонняя), веб-интерфейс, "
               "архив удалённого, выбор папок и файлов. Python внутри пакета, ставить на NAS ничего не нужно. "
               "Веб-интерфейс: http://адрес-NAS:18384/ (пользователь admin, пароль в файле config.toml в папке ydsync на томе).")


def find_packages(src):
    found = {}
    for name in sorted(os.listdir(src)):
        m = PKG_RE.match(name)
        if m:
            found.setdefault(m.group("ver"), {})[m.group("arch")] = name
    return found


def build_xml(version, files, base, published=None):
    """files: {arch: имя файла}. base: BASE_URL сайта без слеша на конце."""
    pub = (published or datetime.datetime.now(datetime.timezone.utc)).strftime("%Y-%m-%d %H:%M:%S")
    out = ["<plugins>", "<item>",
           "<name>ydsync</name>", "<internalName>ydsync</internalName>",
           "<changeLog>https://github.com/leshiy2k/ydsync/releases/tag/v%s</changeLog>" % version,
           "<category>ydsync Repo</category>", "<type>Backup/Sync</type>",
           "<icon80>%s/qnap/ydsync-80.gif</icon80>" % base, "<icon100>%s/qnap/ydsync-100.gif</icon100>" % base,
           "<description><![CDATA[ %s ]]></description>" % DESCRIPTION,
           "<version>%s</version>" % version]
    for arch in ("x86_64", "arm_64"):
        if arch not in files:
            continue
        for pid in PLATFORMS[arch]:
            out += ["<platform>", "<platformID>%s</platformID>" % pid,
                    "<location>%s/qnap/%s</location>" % (base, files[arch]),
                    "<signature></signature>", "</platform>"]
    out += ["<publishedDate>%s</publishedDate>" % pub,
            "<maintainer><![CDATA[ leshiy2k ]]></maintainer>", "<developer><![CDATA[ leshiy2k ]]></developer>",
            "<forumlink><![CDATA[ https://github.com/leshiy2k/ydsync ]]></forumlink>",
            "<language><![CDATA[ Russian ]]></language>",
            "</item>", "</plugins>", ""]
    return "\n".join(out)


def main(argv):
    if len(argv) != 4:
        print(__doc__)
        return 2
    src, site, base = argv[1], argv[2], argv[3].rstrip("/")
    pk = find_packages(src)
    if not pk:
        print("в %s нет пакетов ydsync_<версия>_<x86_64|arm_64>.qpkg" % src, file=sys.stderr)
        return 1
    version = sorted(pk, key=lambda v: [int(x) if x.isdigit() else 0 for x in re.split(r"[.+-]", v)])[-1]
    files = pk[version]
    dst = os.path.join(site, "qnap")
    os.makedirs(dst, exist_ok=True)
    for name in files.values():
        shutil.copy2(os.path.join(src, name), dst)
    for icon in ("ydsync-80.gif", "ydsync-100.gif"):
        if os.path.exists(os.path.join(src, icon)):
            shutil.copy2(os.path.join(src, icon), dst)
    with open(os.path.join(dst, "repo.xml"), "w", encoding="utf-8") as f:
        f.write(build_xml(version, files, base))
    print("QNAP: версия %s, архитектуры: %s, %s/repo.xml" % (version, ", ".join(sorted(files)), dst))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
