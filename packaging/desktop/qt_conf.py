"""CI: если Qt не находит свои плагины (PyInstaller: "Qt plugin directory ... does not exist"),
кладёт qt.conf туда, где Qt его читает (рядом с python.exe; на macOS ещё и в Contents/Resources
приложения Python.app), указывая на PyQt5/Qt5. Если всё в порядке, ничего не делает."""
import os
import subprocess
import sys

CHECK = ("from PyQt5.QtCore import QLibraryInfo as L, QCoreApplication as A;"
         "a=A([]);print(L.location(L.PluginsPath))")


def plugins_path():
    r = subprocess.run([sys.executable, "-c", CHECK], capture_output=True, text=True)
    return (r.stdout.strip().splitlines() or [""])[-1], r.stderr.strip()[-300:]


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
        print("после: PluginsPath:", p, "exists:", os.path.isdir(p), err)
        if not os.path.isdir(p):
            sys.exit("Qt по-прежнему не видит плагины")
