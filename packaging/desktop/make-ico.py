"""Рисует packaging/desktop/ydsync.ico из packaging/ydsync.svg (нужны PyQt5 и Pillow): python packaging/desktop/make-ico.py"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt5 import QtCore, QtGui, QtSvg, QtWidgets  # noqa: E402
from PIL import Image  # noqa: E402

root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
app = QtWidgets.QApplication(sys.argv)
r = QtSvg.QSvgRenderer(os.path.join(root, "packaging", "ydsync.svg"))
imgs = []
for n in (16, 24, 32, 48, 64, 128, 256):
    im = QtGui.QImage(n, n, QtGui.QImage.Format_ARGB32)
    im.fill(QtCore.Qt.transparent)
    p = QtGui.QPainter(im)
    r.render(p)
    p.end()
    path = "/tmp/_ico%d.png" % n
    im.save(path)
    imgs.append(Image.open(path).convert("RGBA"))
imgs[-1].save(os.path.join(root, "packaging", "desktop", "ydsync.ico"), format="ICO", sizes=[(i.width, i.height) for i in imgs], append_images=imgs[:-1])
