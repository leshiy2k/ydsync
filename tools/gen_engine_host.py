"""Генерирует ydsync/engine_host.pyi: стаб со всеми методами и атрибутами Engine и его миксинов.

Нужен только проверке типов: миксины наследуются от этого стаба под `if TYPE_CHECKING`, и mypy видит
self.<имя> из соседних миксинов. На работу программы стаб не влияет. Запуск: python tools/gen_engine_host.py
(тест tests/test_engine_host.py проверяет, что файл в репозитории не отстал от исходников)."""
import ast
import glob
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.join(HERE, "..", "ydsync")
OUT = os.path.join(PKG, "engine_host.pyi")


def sources():
    files = [os.path.join(PKG, "engine.py")] + sorted(glob.glob(os.path.join(PKG, "engine_*.py")))
    return files


def args_text(a: ast.arguments) -> str:
    out = []
    pos = list(a.posonlyargs) + list(a.args)
    defaults = [None] * (len(pos) - len(a.defaults)) + list(a.defaults)
    for i, (x, d) in enumerate(zip(pos, defaults)):
        out.append(x.arg + (" = ..." if d is not None else ""))
        if i == len(a.posonlyargs) - 1 and a.posonlyargs:
            out.append("/")
    if a.vararg:
        out.append("*" + a.vararg.arg)
    elif a.kwonlyargs:
        out.append("*")
    for x, d in zip(a.kwonlyargs, a.kw_defaults):
        out.append(x.arg + (" = ..." if d is not None else ""))
    if a.kwarg:
        out.append("**" + a.kwarg.arg)
    return ", ".join(out)


def collect():
    methods, attrs, props = {}, set(), set()
    for f in sources():
        tree = ast.parse(open(f, encoding="utf-8").read())
        for cls in tree.body:
            if not isinstance(cls, ast.ClassDef) or not (cls.name.endswith("Mixin") or cls.name == "Engine"):
                continue
            for node in cls.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    deco = [d.id for d in node.decorator_list if isinstance(d, ast.Name)]
                    keep = [d for d in deco if d in ("property", "staticmethod", "classmethod")]
                    if "property" in keep or any(isinstance(d, ast.Attribute) and d.attr in ("setter", "getter", "deleter")
                                                 for d in node.decorator_list):
                        props.add(node.name)                         # свойство: в стабе это атрибут
                        continue
                    methods[node.name] = (keep, args_text(node.args))
                elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                    for t in (node.targets if isinstance(node, ast.Assign) else [node.target]):
                        if isinstance(t, ast.Name):
                            attrs.add(t.id)
            for sub in ast.walk(cls):
                targets = []
                if isinstance(sub, ast.Assign):
                    targets = sub.targets
                elif isinstance(sub, (ast.AugAssign, ast.AnnAssign)):
                    targets = [sub.target]
                for t in targets:
                    for x in ast.walk(t):
                        if isinstance(x, ast.Attribute) and isinstance(x.value, ast.Name) and x.value.id == "self":
                            attrs.add(x.attr)
    return methods, (attrs | props) - set(methods)


def render():
    methods, attrs = collect()
    lines = ["# Сгенерировано tools/gen_engine_host.py, руками не править.",
             "# Стаб для проверки типов: все методы и атрибуты Engine и его миксинов (типы Any).",
             "from typing import Any", "", "", "class Host:"]
    for a in sorted(attrs):
        lines.append("    %s: Any" % a)
    for m in sorted(methods):
        keep, args = methods[m]
        for d in keep:
            lines.append("    @" + d)
        params = args                                # self/cls уже в списке параметров
        if m.startswith("__") and m.endswith("__"):
            continue
        lines.append("    def %s(%s) -> Any: ..." % (m, params))
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    text = render()
    if "--check" in sys.argv:
        cur = open(OUT, encoding="utf-8").read() if os.path.exists(OUT) else ""
        sys.exit(0 if cur == text else 1)
    open(OUT, "w", encoding="utf-8").write(text)
    print("записано:", OUT)
