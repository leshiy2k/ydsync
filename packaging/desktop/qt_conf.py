"""CI: если Qt не находит свои плагины (PyInstaller: "Qt plugin directory ... does not exist"),
кладёт qt.conf рядом с python.exe, указывающий на PyQt5/Qt5. Если всё в порядке, ничего не делает."""
import os
import sys

from PyQt5 import QtCore, __file__ as pq_file

L = QtCore.QLibraryInfo
plugins = L.location(L.PluginsPath)
print("Qt", QtCore.QT_VERSION_STR, "PluginsPath:", plugins, "exists:", os.path.isdir(plugins))
if not os.path.isdir(plugins):
    qt = os.path.join(os.path.dirname(pq_file), "Qt5")
    print("Qt5 dir:", qt, os.listdir(qt) if os.path.isdir(qt) else "нет")
    if os.path.isdir(os.path.join(qt, "plugins")):
        conf = os.path.join(os.path.dirname(sys.executable), "qt.conf")
        with open(conf, "w") as f:
            f.write("[Paths]\nPrefix = %s\nBinaries = bin\nPlugins = plugins\nTranslations = translations\n" % qt.replace("\\", "/"))
        print("написан", conf)
        print("после: PluginsPath:", L.location(L.PluginsPath))
