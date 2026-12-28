"""Длинные пути Windows (длиннее 259 знаков) без правки реестра и прав администратора.

Windows принимает такие пути только в форме «\\\\?\\C:\\папка\\файл». Переписывать этим все места, где программа обращается к файлам,
не нужно: install() подменяет функции os, os.path и open так, что к пути длиннее LIMIT знаков они сами добавляют префикс.
Короткие пути, как и всё вне Windows, проходят без изменений, поэтому включённая подмена на обычную работу не влияет.
Строки с путями внутри программы остаются обычными (без префикса), их можно сравнивать между собой как раньше."""
import builtins
import io
import ntpath
import os

LIMIT = 240            # с запасом: папку Windows не создаёт уже при 248 знаках, файл при 260
_on = False


def active():
    return _on


def ext(p, mod=None):
    """Путь в форме \\\\?\\… , если он длиннее LIMIT; иначе тот же путь. mod (ntpath) позволяет проверять логику вне Windows."""
    mod = mod or os.path
    if hasattr(p, "__fspath__"):
        p = os.fspath(p)
    if not isinstance(p, str) or p.startswith(("\\\\?\\", "\\\\.\\")):
        return p
    absolute = (p[1:2] == ":" and p[2:3] in ("\\", "/")) or p.startswith("\\\\")
    if absolute and len(p) < LIMIT - 60:        # у относительного пути длина после abspath заранее неизвестна
        return p
    a = p if absolute else mod.abspath(p)
    a = mod.normpath(a)
    if len(a) < LIMIT:
        return p
    if a.startswith("\\\\"):
        return "\\\\?\\UNC\\" + a[2:]
    if a[1:2] != ":":
        a = mod.abspath(a)
    return "\\\\?\\" + a


def plain(p):
    """Обратное к ext(): путь без префикса (для сообщений и сравнения)."""
    if isinstance(p, str):
        if p.startswith("\\\\?\\UNC\\"):
            return "\\\\" + p[8:]
        if p.startswith("\\\\?\\"):
            return p[4:]
    return p


class _Entry:
    """Элемент os.scandir() для длинного пути: путь в .path остаётся обычным (без префикса)."""
    __slots__ = ("_e", "name", "path")

    def __init__(self, e, base):
        self._e, self.name, self.path = e, e.name, os.path.join(base, e.name)

    def is_dir(self, *, follow_symlinks=True):
        return self._e.is_dir(follow_symlinks=follow_symlinks)

    def is_file(self, *, follow_symlinks=True):
        return self._e.is_file(follow_symlinks=follow_symlinks)

    def is_symlink(self):
        return self._e.is_symlink()

    def stat(self, *, follow_symlinks=True):
        return self._e.stat(follow_symlinks=follow_symlinks)

    def inode(self):
        return self._e.inode()

    def __fspath__(self):
        return self.path


class _Scan:
    def __init__(self, it, base):
        self._it, self._base = it, base

    def __iter__(self):
        return self

    def __next__(self):
        return _Entry(next(self._it), self._base)

    def close(self):
        self._it.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def install():
    """Включает подмену (только в Windows, один раз). True, если включили."""
    global _on
    if os.name != "nt" or _on:
        return False
    _on = True

    def one(fn, nargs=1):
        def w(*a, **k):
            if a and not isinstance(a[0], int):
                a = tuple(ext(x) if i < nargs else x for i, x in enumerate(a))
            return fn(*a, **k)
        w.__name__ = getattr(fn, "__name__", "w")
        w.__doc__ = getattr(fn, "__doc__", None)
        return w

    for name, n in (("stat", 1), ("lstat", 1), ("mkdir", 1), ("remove", 1), ("unlink", 1), ("rmdir", 1), ("rename", 2),
                    ("replace", 2), ("utime", 1), ("chmod", 1), ("listdir", 1), ("access", 1), ("open", 1), ("truncate", 1)):
        if hasattr(os, name):
            setattr(os, name, one(getattr(os, name), n))
    for name in ("exists", "isdir", "isfile", "islink", "lexists", "getsize", "getmtime", "getatime", "getctime"):
        if hasattr(os.path, name):
            setattr(os.path, name, one(getattr(os.path, name)))
    real_scandir = os.scandir

    def scandir(path=".", *a, **k):
        if isinstance(path, int):
            return real_scandir(path, *a, **k)
        p = os.fspath(path)
        e = ext(p)
        if e == p:
            return real_scandir(p, *a, **k)
        return _Scan(real_scandir(e), p)
    os.scandir = scandir
    builtins.open = io.open = one(builtins.open)
    return True
