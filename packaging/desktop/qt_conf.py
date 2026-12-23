"""CI: если Qt не находит свои плагины (PyInstaller: "Qt plugin directory ... does not exist"),
кладёт qt.conf туда, где Qt его читает (рядом с python.exe; на macOS ещё и в Contents/Resources
приложения Python.app), указывая на PyQt5/Qt5. Если всё в порядке, ничего не делает."""
import os
import subprocess
import sys

CHECK = ("from PyQt5.QtCore import QLibraryInfo as L, QCoreApplication as A;"
         "a=A([]);print(L.location(L.PluginsPath));print(L.location(L.TranslationsPath))")


def qt_paths():
    r = subprocess.run([sys.executable, "-c", CHECK], capture_output=True, text=True)
    out = ["", ""] + r.stdout.strip().splitlines()
    return out[-2], out[-1], r.stderr.strip()[-300:]


def plugins_path():
    a, _, err = qt_paths()
    return a, err


import PyQt5  # noqa: E402

p, err = plugins_path()
print("PluginsPath:", p, "exists:", os.path.isdir(p), err)
if not os.path.isdir(p):
    qt = os.path.join(os.path.dirname(PyQt5.__file__), "Qt5")
    print("Qt5 dir:", qt, os.listdir(qt) if os.path.isdir(qt) else "нет")
    if os.path.isdir(os.path.join(qt, "plugins")):
        dirs = [os.path.dirname(sys.executable)]
        if sys.platform == "darwin":
            dirs.append(os.path.join(sys.prefix, "Resources", "Python.app", "Contents", "Resources"))
            dirs.append(os.path.join(sys.prefix, "Resources", "Python.app", "Contents", "MacOS"))
        # macOS: пакет lib/ вместо bin/, плагины и переводы по тем же именам
        body = "[Paths]\nPrefix = %s\nPlugins = plugins\nTranslations = translations\nLibraries = lib\nBinaries = bin\n" % qt.replace("\\", "/")
        for d in dirs:
            if os.path.isdir(d):
                try:
                    with open(os.path.join(d, "qt.conf"), "w") as f:
                        f.write(body)
                    print("написан", os.path.join(d, "qt.conf"))
                except OSError as e:
                    print("не удалось", d, e)
        p, err = plugins_path()
        if not os.path.isdir(p):
            # qt.conf не читается (macOS): создаём то место, куда Qt смотрит, симлинком на настоящие каталоги
            pl, tr, _ = qt_paths()
            for dst, name in ((pl, "plugins"), (tr, "translations")):
                src = os.path.join(qt, name)
                if dst and os.path.isdir(src) and not os.path.exists(dst):
                    try:
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        os.symlink(src, dst)
                        print("симлинк", dst, "->", src)
                    except OSError as e:
                        print("не удалось", dst, e)
            p, err = plugins_path()
        print("после: PluginsPath:", p, "exists:", os.path.isdir(p), err)
        if not os.path.isdir(p):
            sys.exit("Qt по-прежнему не видит плагины")
