"""Файлы версии Windows (VSVersionInfo) для PyInstaller: ProductName=ydsync, ProductVersion/FileVersion = версия.
SignPath Foundation требует, чтобы у подписываемых .exe были заданы название продукта и версия.
Запуск из корня репозитория: python packaging/desktop/make-version.py 0.28.18 build-desktop/version
"""
import os
import sys

TEMPLATE = """VSVersionInfo(
  ffi=FixedFileInfo(filevers={nums}, prodvers={nums}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'leshiy2k'),
      StringStruct('FileDescription', {desc!r}),
      StringStruct('FileVersion', {ver!r}),
      StringStruct('InternalName', {name!r}),
      StringStruct('LegalCopyright', 'Copyright (c) 2026 leshiy2k, MIT License'),
      StringStruct('OriginalFilename', {orig!r}),
      StringStruct('ProductName', 'ydsync'),
      StringStruct('ProductVersion', {ver!r})])]),
    VarFileInfo([VarStruct('Translation', [0x0409, 1200])])
  ]
)
"""

PROGRAMS = {
    "ydsync": "ydsync command line",
    "ydsync-daemon": "ydsync sync daemon",
    "ydsync-tray": "ydsync tray icon",
}


def main(ver, outdir):
    parts = [int(p) for p in ver.split("-")[0].split(".")[:4] if p.isdigit()]
    nums = tuple((parts + [0, 0, 0, 0])[:4])
    os.makedirs(outdir, exist_ok=True)
    for name, desc in PROGRAMS.items():
        with open(os.path.join(outdir, name + ".txt"), "w", encoding="utf-8") as f:
            f.write(TEMPLATE.format(nums=nums, ver=ver, name=name, desc=desc, orig=name + ".exe"))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
