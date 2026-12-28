"""Engine: привязки папок к дискам, локальные пути, снятие файлов с диска."""
import datetime
import json
import os
import shutil
import time

from . import names as _names
from .enghelp import REMOTE_TEMP, log
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engine_host import Host as _Base
else:
    _Base = object


class PlacesMixin(_Base):
    # ---------- привязки: облачная папка хранится не в зеркале, а в другой папке на устройстве ----------
    def _set_places(self, places):
        out = {}
        for k, v in (places or {}).items():
            k = "/" + "/".join(x for x in str(k).split("/") if x)
            if k != "/" and v:
                out[k] = os.path.abspath(str(v))
        self.places = out
        self._places_sorted = sorted(out.items(), key=lambda kv: -len(kv[0]))     # длинные пути вперёд

    def set_places(self, places):
        self._set_places(places)
        self.db.meta_set("places", json.dumps(self.places, ensure_ascii=False))

    def place_of(self, p):
        """(облачный путь привязки, папка на устройстве) для облачного пути p; без привязки ("/", зеркало)."""
        for k, v in self._places_sorted:
            if p == k or p.startswith(k + "/"):
                return k, v
        return "/", self.root

    def base_for(self, p):
        return self.place_of(p)[1]

    def note_offline(self, p):
        k, base = self.place_of(p)
        if time.time() - self._off_logged.get(k, 0) > 600:
            self._off_logged[k] = time.time()
            log.warning("папка привязки недоступна, пропускаю: %s (%s)", k, base)

    def offline(self, p):
        """Папка привязки недоступна (диск отключён, том не смонтирован): ничего в ней не создаём и не удаляем.
        Саму папку привязки программа не создаёт никогда, иначе при отсутствии тома файлы ушли бы на системный диск."""
        k, base = self.place_of(p)
        return k != "/" and not os.path.isdir(base)

    def tmp_for(self, p):
        """Папка временных файлов на том же томе, что и целевой файл (иначе переименование превращается в копирование)."""
        k, base = self.place_of(p)
        return self.tmpdir if k == "/" else os.path.join(base, ".ydsync-tmp")

    def cloud_of_local(self, lp):
        """Облачный путь по локальному (без учёта сокращённых имён): привязка или зеркало."""
        k, base = self.place_by_local(lp)
        rel = os.path.relpath(lp, base)
        if rel == ".":
            return k
        return (k if k != "/" else "") + "/" + rel.replace(os.sep, "/")

    def place_children(self, rp):
        """Облачные папки, которые лежат на устройстве вне каталога rp, но в облаке находятся прямо под ним
        (первая часть пути привязки ниже rp)."""
        out = set()
        pre = "/" if rp == "/" else rp + "/"
        for k in self.places:
            if k.startswith(pre):
                out.add(pre + k[len(pre):].split("/")[0])
        return sorted(out)

    def local_roots(self):
        return [self.root] + [v for _k, v in self._places_sorted]

    def place_by_local(self, lp):
        """Для локального пути: (облачный путь привязки, папка привязки) самой глубокой привязки, внутри которой он лежит."""
        best = ("/", self.root)
        for k, v in self.places.items():
            if (lp == v or lp.startswith(v + os.sep)) and (best[0] == "/" or len(v) > len(best[1])):
                best = (k, v)
        return best

    def local_path(self, p):
        names = [x for x in p.split("/") if x]
        if any(x in (".", "..") for x in names):
            raise ValueError("небезопасный путь: %r" % p)
        k, base = self.place_of(p)
        skip = len([x for x in k.split("/") if x])
        if self.fsn:
            parts, cur = [], ""
            for i, x in enumerate(names):
                cur += "/" + x
                if i >= skip:
                    parts.append(self.local_comp(cur))
        else:
            parts = [self.plain_comp(x) for x in names[skip:]]
        lp = os.path.join(base, *parts)
        if not lp.startswith(base + os.sep) and not (k != "/" and lp == base):
            raise ValueError("путь вне зеркала: %r" % p)
        return lp

    def prune(self, d):
        roots = self.local_roots()
        while any(d.startswith(r + os.sep) for r in roots):      # саму папку зеркала или привязки не убираем
            try:
                os.rmdir(d)
            except OSError:
                return
            d = os.path.dirname(d)

    def dispose_local(self, p, policy, reason):
        """Убрать локальную копию файла по политике delete / archive / keep."""
        if self.dry:
            log.info("[dry-run] %s: %s (%s)", policy, p, reason)
            return
        if self.halted or self.offline(p):
            return
        lp = self.local_path(p)
        if policy == "keep" and os.path.isfile(lp):
            st = os.stat(lp)                       # оставленный файл не должен вернуться в облако выгрузкой
            self.db.noup_put(p, st.st_size, st.st_mtime)
        if os.path.lexists(lp) and policy != "keep":
            if policy == "archive" and not p.lower().endswith(REMOTE_TEMP):
                day = datetime.date.today().isoformat()
                dest = os.path.join(self.archive_root, day, *[_names.sanitize_win(x) if self.fs_win else x
                                                              for x in p.split("/") if x])
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if os.path.lexists(dest):
                    dest += ".%d" % int(time.time())
                row = self.db.local_get(p)
                shutil.move(lp, dest)
                from . import archive as _ar
                _ar.mark_dirty(self, os.path.dirname(dest))
                try:                                    # запоминаем, чтобы восстановленный в облаке файл вернуть отсюда, а не качать
                    if row is not None and row["md5"] and os.path.isfile(dest):
                        self.db.arch_put(dest, p, row["md5"], row["size"], os.stat(dest).st_mtime)
                except Exception as e:
                    log.warning("архив: не записал сведения о %s: %s", dest, e)
            else:
                os.remove(lp)
            log.info("%s: %s (%s)", policy, p, reason)
            self.ev("убран с устройства (%s)" % policy, p, reason)
        self.db.local_del(p)
        self.prune(os.path.dirname(lp))
