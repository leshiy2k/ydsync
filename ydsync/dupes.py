"""Поиск дублей: файлы с одинаковым содержимым (md5 и размер) в уже прочитанной части облака.

Ищем по индексу: ничего не скачиваем и не читаем из облака. Критерии задаются на каждый запуск:
минимальный размер, совпадение имени, только выбранные для синхронизации папки.
Удаление лишних копий: перед удалением каждая копия сверяется с живым облаком, и в группе всегда остаётся хотя бы
одна проверенная копия; сами файлы удаляет remove.remove (облако — в корзину Диска, устройство — в архив).
"""
import logging
import posixpath

from .uploader import skip_name

log = logging.getLogger("ydsync.dupes")

MAX_GROUPS = 3000                    # сколько групп отдаём интерфейсу (самые «дорогие» по занимаемому месту)

SQL = """
SELECT n.md5 AS md5, n.size AS size, n.path AS path, n.modified AS modified
FROM nodes n JOIN (
    SELECT md5, size FROM nodes
    WHERE type='file' AND md5 IS NOT NULL AND md5 != '' AND size >= ?
    GROUP BY md5, size HAVING COUNT(*) > 1
) g ON n.md5 = g.md5 AND n.size = g.size
WHERE n.type = 'file'
"""


def find(eng, min_size=1 << 20, same_name=False, only_selected=False, progress=None):
    """Возвращает {"groups": [...], "total_groups", "total_files", "wasted"}.
    Группа: {"md5", "size", "files": [{"path", "modified"}]}, файлы отсортированы по пути."""
    pg = progress if progress is not None else {}
    pg.update(phase="группировка по md5", n=0)
    groups: dict = {}
    for r in eng.db.qr(SQL, (max(0, int(min_size)),)):
        path = r["path"]
        if skip_name(posixpath.basename(path).lower()):
            continue
        if only_selected and not eng.sel.selected(path):
            continue
        key: tuple = (r["md5"], r["size"])
        if same_name:
            key += (posixpath.basename(path),)
        groups.setdefault(key, []).append({"path": path, "modified": r["modified"]})
        pg["n"] = pg.get("n", 0) + 1
    out = []
    for key, files in groups.items():
        if len(files) < 2:
            continue
        files.sort(key=lambda f: f["path"])
        out.append({"md5": key[0], "size": key[1], "files": files})
    out.sort(key=lambda g: (-g["size"] * (len(g["files"]) - 1), g["files"][0]["path"]))
    return {"groups": out[:MAX_GROUPS], "total_groups": len(out),
            "total_files": sum(len(g["files"]) for g in out),
            "wasted": sum(g["size"] * (len(g["files"]) - 1) for g in out)}


def _norm(raw):
    return "/" + "/".join(x for x in str(raw).split("/") if x)


def delete(eng, groups, remove_fn):
    """groups: [{"md5", "size", "keep": [путь], "delete": [путь]}]. Возвращает список результатов по путям на удаление.
    remove_fn(paths) -> результаты remove.remove. Копия удаляется только если в облаке она сейчас имеет тот же md5,
    и в группе осталась хотя бы одна копия (keep), которая тоже есть в облаке с тем же md5."""
    results, todo = [], []
    for g in groups:
        md5 = str(g.get("md5") or "")
        keep = [_norm(x) for x in (g.get("keep") or [])]
        dele = [_norm(x) for x in (g.get("delete") or [])]
        res = [{"path": p, "ok": False, "msg": ""} for p in dele]
        results.extend(res)
        if not md5 or not keep or not dele:
            for r in res:
                r["msg"] = "в группе должна остаться хотя бы одна копия"
            continue
        if set(keep) & set(dele):
            for r in res:
                r["msg"] = "один и тот же файл отмечен и на удаление, и на сохранение"
            continue
        kept = 0
        for p in keep:
            try:
                m = eng.api.meta(p)
            except Exception as e:
                log.warning("дубли: проверка %s: %s", p, e)
                continue
            if m and m.get("type") == "file" and m.get("md5") == md5:
                kept += 1
        if not kept:
            for r in res:
                r["msg"] = "оставляемая копия не найдена в облаке или изменилась: ничего не удалено"
            continue
        for r in res:
            try:
                m = eng.api.meta(r["path"])
            except Exception as e:
                r["msg"] = "облако: %s" % e
                continue
            if m is None:
                r["msg"] = "уже нет в облаке"
            elif m.get("type") != "file" or m.get("md5") != md5:
                r["msg"] = "файл изменился: пропущен"
            else:
                todo.append(r)
    if todo:
        done = {x["path"]: x for x in remove_fn([r["path"] for r in todo])}
        for r in todo:
            d = done.get(r["path"], {})
            r["ok"], r["msg"] = bool(d.get("ok")), d.get("msg", "")
    return results
