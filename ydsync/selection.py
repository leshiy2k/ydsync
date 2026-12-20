import hashlib
import os


def norm(p):
    p = p.strip().replace("\\", "/")
    if p.startswith("disk:"):
        p = p[5:]
    parts = [x for x in p.split("/") if x]
    return "/" + "/".join(parts)


def covers(rule, p):
    return rule == "/" or p == rule or p.startswith(rule + "/")


class Selection:
    """selection.txt: строки '+ /путь' (синхронизировать) и '- /путь' (исключить).
    Побеждает самое длинное совпадающее правило. Без совпадений путь не выбран."""

    def __init__(self, path):
        self.path = path
        self.rules = []
        self._sig = None
        self.reload()

    def _read_lines(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def reload(self):
        rules = []
        for line in self._read_lines():
            s = line.strip()
            if not s or s.startswith("#") or s[0] not in "+-":
                continue
            rules.append((norm(s[1:]), s[0] == "+"))
        self.rules = rules
        self._index()
        self._sig = self.signature()

    def _index(self):
        """Правила в словарь: поиск самого длинного совпадения идёт по предкам пути (O(глубина), а не O(правил))."""
        m, anc, exact = {}, set(), {}
        for rp, inc in self.rules:
            exact[rp] = inc                      # при дублях побеждает последнее правило (как в прежнем цикле)
            m.setdefault(rp, inc)
            if inc:
                d = rp
                while d != "/":
                    d = d.rsplit("/", 1)[0] or "/"
                    anc.add(d)
        self._map, self._anc, self._exact = m, anc, exact

    def _best(self, p):
        """(правило, включено) для самого длинного совпадающего правила или None."""
        m = self._map
        d = p
        while True:
            if d in m:
                return m[d]
            if d == "/" or not d:
                return None
            d = d.rsplit("/", 1)[0] or "/"

    def signature(self):
        h = hashlib.sha1()
        for rp, inc in self.rules:
            h.update((("+" if inc else "-") + rp + "\n").encode())
        return h.hexdigest()

    def reload_if_changed(self):
        before = self._sig
        self.reload()
        return self._sig != before

    def selected(self, p):
        return bool(self._best(p))

    def excluded(self, p):
        """Путь явно исключён правилом «-» (самое длинное совпадение)."""
        r = self._best(p)
        return r is not None and not r

    def add_includes(self, paths):
        """Дописывает записи «+» в конец файла и обновляет индекс на месте: без перечитывания и перезаписи файла
        (при десятках тысяч правил полная перезапись на каждую папку занимала целое ядро процессора)."""
        add, seen = [], set()
        for p in sorted(set(paths)):
            n = norm(p)
            if n in self._exact or n in seen:
                continue
            seen.add(n)
            add.append(n)
        if not add:
            return
        with open(self.path, "ab+") as f:
            f.seek(0, 2)
            if f.tell() > 0:
                f.seek(-1, 2)
                if f.read(1) != b"\n":
                    f.write(b"\n")
            f.write("".join("+ " + n + "\n" for n in add).encode("utf-8"))
        for n in add:
            self.rules.append((n, True))
            self._map.setdefault(n, True)
            self._exact[n] = True
            d = n
            while d != "/":
                d = d.rsplit("/", 1)[0] or "/"
                if d in self._anc:
                    break
                self._anc.add(d)

    def collapse(self, d):
        """Записи «+» внутри папки d заменяются одной записью «+ d» (охват тот же, файл короче)."""
        d = norm(d)
        keep, n = [], 0
        for l in self._read_lines():
            t = l.strip()
            if t[:1] == "+" and covers(d, norm(t[1:])) and norm(t[1:]) != d:
                n += 1
                continue
            keep.append(l)
        if not any(self._line_is(l, d) and l.strip()[0] == "+" for l in keep):
            keep.append("+ " + d)
        self._write(keep)
        self.reload()
        return n

    def includes(self):
        return [rp for rp, inc in self.rules if inc]

    def has_include_below(self, p):
        return p in self._anc

    def _write(self, lines):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + ("\n" if lines else ""))
        os.replace(tmp, self.path)

    def set_rule(self, path, include):
        path = norm(path)
        lines = [l for l in self._read_lines() if not self._line_is(l, path)]
        lines.append(("+ " if include else "- ") + path)
        self._write(lines)
        self.reload()

    def forget(self, path):
        path = norm(path)
        self._write([l for l in self._read_lines() if not self._line_is(l, path)])
        self.reload()

    def forget_subtree(self, path):
        """Убирает правила для пути и всего, что внутри, одной перезаписью файла."""
        path = norm(path)
        lines = self._read_lines()
        keep = []
        for l in lines:
            t = l.strip()
            if t and t[0] in "+-" and covers(path, norm(t[1:])):
                continue
            keep.append(l)
        if len(keep) != len(lines):
            self._write(keep)
        self.reload()
        return len(lines) - len(keep)

    @staticmethod
    def _line_is(line, path):
        s = line.strip()
        return bool(s) and s[0] in "+-" and norm(s[1:]) == path
