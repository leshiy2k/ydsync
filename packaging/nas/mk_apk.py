#!/usr/bin/env python3
"""Собирает .apk для ADM (APKG 2.0) без инструментов Asustor: ZIP из apkg-version, control.tar.gz и data.tar.gz.
Использование: mk_apk.py <каталог пакета> <выходной .apk>. В каталоге: CONTROL/ (config.json, icon.png, скрипты) и остальное (data)."""
import io
import json
import os
import sys
import tarfile
import zipfile


def tar_gz(root, names, prefix=""):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name in names:
            def flt(ti):
                ti.uid = ti.gid = 999                  # admin:administrators
                ti.uname, ti.gname = "admin", "administrators"
                return ti
            t.add(os.path.join(root, name), arcname=os.path.join(prefix, name), filter=flt)
    return buf.getvalue()


def main(src, out):
    cfg = json.load(open(os.path.join(src, "CONTROL", "config.json"), encoding="utf-8"))
    g = cfg["general"]
    names = [n for n in sorted(os.listdir(src)) if n != "CONTROL"]
    control = tar_gz(os.path.join(src, "CONTROL"), sorted(os.listdir(os.path.join(src, "CONTROL"))))
    data = tar_gz(src, names)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as z:
        z.writestr("apkg-version", "2.0\n")
        z.writestr("control.tar.gz", control)
        z.writestr("data.tar.gz", data)
    print("%s: %s %s (%s)" % (out, g["package"], g["version"], g["architecture"]))


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
