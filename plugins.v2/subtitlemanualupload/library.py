"""统一 Emby 片源、整理记录和字幕任务；原盘按目录归组。"""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from . import disc, task_history
from .media import VIDEO, metadata

PAGE_SIZE = 50
TASK_STATES = ("queued", "running", "done", "failed", "cancelled", "skipped")
FILTERS = ("all", "recent", "present", "missing", "unknown", "disc", *TASK_STATES)


def timestamp(value, *, utc=False):
    try:
        instant = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        if utc and instant.tzinfo is None:
            instant = instant.replace(tzinfo=timezone.utc)
        return instant.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OSError, OverflowError):
        return ""


def emby_path(value):
    text = str(value or "")
    path = PurePosixPath(text)
    return str(path) if path.is_absolute() and ".." not in path.parts and "://" not in text and "\x00" not in text else ""


def directory_maps(value):
    pairs = []
    for line in str(value or "").splitlines():
        if not line.strip():
            continue
        source, sep, local = (part.strip() for part in line.partition("="))
        if not sep or not emby_path(source) or not Path(local).is_absolute() or ".." in Path(local).parts:
            raise ValueError("Emby 目录映射请填写绝对路径，格式为 /Emby目录=/MoviePilot目录")
        pairs.append((PurePosixPath(source), Path(local)))
    return sorted(pairs, key=lambda pair: len(pair[0].parts), reverse=True)


def location(value, roots, mappings):
    if not emby_path(value):
        return "", ""
    path = PurePosixPath(value)
    library = next((p for p in sorted(map(PurePosixPath, roots), key=lambda p: -len(p.parts)) if path.is_relative_to(p)), None)
    if library is None:
        return "", ""

    for remote_root, local_root in mappings:
        if path.is_relative_to(remote_root):
            scope = library if library.is_relative_to(remote_root) else remote_root
            return (str(local_root.joinpath(*path.relative_to(remote_root).parts)),
                    str(local_root.joinpath(*scope.relative_to(remote_root).parts)))
    return str(path), str(library)


def mounted(path, root):
    if not path or not root:
        return False
    try:
        p, r = Path(path).resolve(strict=True), Path(root).resolve(strict=True)
        return r.is_dir() and p.is_relative_to(r) and (p.is_file() or p.is_dir())
    except (OSError, RuntimeError):
        return False


def key_for(path, fallback=""):
    return hashlib.sha256(os.path.normcase(path or fallback).encode("utf-8")).hexdigest()


def title_label(title, year, season, episode):
    number = f"S{season or 0:02}E{episode:02}" if episode is not None else ""
    return " ".join(str(v) for v in (title, year, number) if v)


def entry(row, roots, mappings):
    raw = row["path"]
    path, root = location(raw, roots, mappings)
    title = row["series"] or row["title"]
    original = row.get("original_disk", False)
    return {
        "id": key_for(path or raw, f"{row['server']}:{row['item']}:{row['version']}"),
        "path": path, "root": root, "display": raw, "file": row["file"], "kind": row["type"],
        "title": title_label(title, row["year"], row["season"], row["episode"]),
        "alias": " ".join((row["original"], row["title"])),
        "meta": {"title": title, "year": str(row["year"] or ""), "season": row["season"],
                 "episode": row["episode"], "series_id": str(row["series_id"] or "")},
        "original": original, "folder": row.get("disk_folder", False), "added": row["added"],
        "status": row["state"], "reason": row["reason"], "chinese": row["chinese"],
        "chinese_scripts": row.get("chinese_scripts", []), "bilingual": row["bilingual"], "english": row["english"], "emby": True,
    }


def original_entry(members, raw, roots, mappings):
    path, root = location(raw, roots, mappings)
    title, year = disc.title(raw)
    name = title_label(title, year, None, None)
    options = sorted((row for row in members if PurePosixPath(row["path"]).parent.name.lower() == "stream"
                      and PurePosixPath(row["path"]).suffix.lower() in (".m2ts", ".strm") and row["seconds"] >= 600),
                     key=lambda row: (-row["seconds"], row["path"]))
    clips = disc.main_playlist(path) if mounted(path, root) else []
    primary = ""
    state, chinese, bilingual = "unknown", [], False
    chinese_scripts = []
    reason = "主片字幕待确认，可上传到原盘目录"
    streams = set()
    if clips:
        significant = [languages for _, duration, languages in clips if duration >= 30] or [clips[0][2]]
        streams = set().union(*significant)
        if all(langs & disc.CHINESE for langs in significant):
            state, chinese, reason = "present", ["embedded"], "蓝光主播放列表含中文轨"
        elif not streams.intersection(disc.CHINESE | {"", "und", "mul", "zxx"}):
            state, reason = "missing", "蓝光主播放列表未标出中文轨"
        else:
            reason = "蓝光主播放列表有未标语言或覆盖不同的轨道"
        ids = {clip for clip, _, _ in clips}
        if len(ids) == 1:
            target = next((row for row in members if PurePosixPath(row["path"]).stem in ids
                           and PurePosixPath(row["path"]).parent.name.lower() == "stream"), None)
            if target:
                primary, _ = location(target["path"], roots, mappings)
                coverage = target["disc_coverage"]
                if coverage["chinese"]:
                    state = "present"
                    reason = "Emby 已识别主片的中文外挂" if "external" in coverage["chinese"] else "Emby 已识别主片的中文内嵌轨"
                    chinese = sorted(set(chinese) | set(coverage["chinese"]))
                    bilingual = coverage["bilingual"]
                    chinese_scripts = coverage.get("chinese_scripts", [])
    elif options and (len(options) == 1 or options[0]["seconds"] >= options[1]["seconds"] * 1.45):
        first = options[0]
        primary, _ = location(first["path"], roots, mappings)
        info = first["disc_coverage"]
        if info["state"] == "present":
            state, chinese, bilingual = "present", info["chinese"], info["bilingual"]
            chinese_scripts = info.get("chinese_scripts", [])
            reason = "Emby 已识别最长主片的中文轨"
        elif info["state"] == "missing":
            reason = "最长片段未识别中文，原盘主片字幕待确认"
    elif any(row["disc_coverage"]["chinese"] for row in members):
        reason = "原盘片段有中文轨，主片对应关系待确认"
    return {
        "id": key_for(path or raw), "path": path, "root": root, "display": raw,
        "file": PurePosixPath(raw).name, "title": name, "alias": "", "kind": "Disc",
        "meta": {"title": title, "year": year, "season": None, "episode": None, "series_id": ""},
        "original": True, "folder": True, "primary": primary, "added": max(row["added"] for row in members),
        "status": state, "reason": reason, "chinese": chinese, "chinese_scripts": chinese_scripts,
        "bilingual": bilingual, "english": False, "emby": True,
    }


def catalog(rows, locations, mappings):
    result, originals = {}, defaultdict(list)
    for row in rows:
        folder = disc.parent(row["path"])
        if folder is not None:
            originals[(row["server"], str(folder))].append(row)
        else:
            media = entry(row, locations.get(row["server"], []), mappings)
            result[media["id"]] = media
    for (server, path), members in originals.items():
        media = original_entry(members, path, locations.get(server, []), mappings)
        existing = result.get(media["id"], {})
        if existing.get("status") == "present" and media["status"] != "present":
            for field in ("status", "chinese", "chinese_scripts", "bilingual", "reason"):
                media[field] = existing[field]
        result[media["id"]] = media
    return result


def merge(conn, snapshot, *, summary=False):
    rows = {key: {**row, "recent": False, "task": None} for key, row in snapshot.get("catalog", {}).items()}
    jobs = task_history.summaries(conn) if summary else task_history.by_target(conn)
    targets = conn.execute("SELECT id,path,meta,edited FROM target WHERE listed=1 OR id IN (SELECT target FROM job WHERE hidden=0)")
    return _merge_targets(rows, targets, jobs)


def _merge_targets(rows, targets, jobs):
    for target in targets:
        path = Path(target["path"])
        if disc.parent(path) is not None:
            continue
        target_meta = json.loads(target["meta"])
        key = key_for(str(path))
        task, count = jobs.get(target["id"], (None, 0))
        row = rows.get(key)
        if row is None:
            row = {"id": key, "path": str(path), "root": "", "display": str(path), "file": path.name,
                   "title": title_label(target_meta["title"], target_meta.get("year"), target_meta.get("season"), target_meta.get("episode")),
                   "alias": "", "meta": target_meta, "status": "unknown", "reason": "",
                   "original": disc.is_original(path) or bool(target_meta.get("disc_folder")),
                   "folder": bool(target_meta.get("disc_folder")), "chinese": [], "bilingual": False, "english": False,
                   "kind": "Disc" if target_meta.get("disc_folder") else "Episode" if target_meta.get("episode") is not None else "Movie",
                   "emby": False, "added": "", "recent": False}
            rows[key] = row
        row["added"] = max(row["added"], target_meta.get("added", ""))
        row["recent"] = bool(target_meta.get("added"))
        if target["edited"]:
            row["alias"] += " " + row["title"]
            row["title"] = title_label(target_meta["title"], target_meta.get("year"), target_meta.get("season"), target_meta.get("episode"))
            row["meta"] = target_meta
        # 同路径有旧 ID 时，任务和提交入口都优先指向可见的规范 ID。
        if target["id"] == key or row.get("target") != key:
            row.update(target=target["id"], task=task, task_count=count)
    return rows


def _page_rows(conn, snapshot, query, state, order, offset, kind):
    words = query.casefold().split()
    counted, found = Counter(), []
    for row in merge(conn, snapshot, summary=True).values():
        if kind != "all" and row["kind"] != kind:
            continue
        if not all(word in (row["title"] + " " + row["alias"] + " " + row["file"]).casefold() for word in words):
            continue
        task = row.get("task")
        tags = {"all", row["status"]}
        if row["recent"]:
            tags.add("recent")
        if row["original"]:
            tags.add("disc")
        if task:
            tags.add(task["state"])
        counted.update(tags)
        if state in tags:
            found.append(row)
    found.sort(key=lambda row: (max(row["added"], timestamp((row.get("task") or {}).get("created"), utc=True)),
                                row["title"].casefold()), reverse=order == "desc")
    selected = found[offset:offset + PAGE_SIZE]
    tasks = task_history.details(conn, [row["task"]["id"] for row in selected if row["task"]])
    for row in selected:
        if row["task"]:
            row["task"] = tasks[row["task"]["id"]]
    return selected, counted, len(found)


def page(conn, snapshot, query, state, order, offset, kind="all", metadata_only=False):
    if state not in FILTERS or order not in ("asc", "desc") or kind not in ("all", "Movie", "Episode"):
        raise ValueError("筛选或排序无效")
    # 筛选和任务详情要来自同一快照。访问挂载目录前结束这里开启的读事务。
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN")
    try:
        selected, counted, matches = _page_rows(conn, snapshot, query, state, order, offset, kind)
    finally:
        if own_transaction:
            conn.rollback()
    if metadata_only:
        # 移动端搜索与历史只需要片名和任务。选定片源时仍走下面的文件检查。
        return {"rows": [{k: row[k] for k in ("id", "title", "kind", "task")} for row in selected],
                "matches": matches}
    visible = []
    for row in selected:
        path = Path(row["path"]) if row["path"] else None
        label = str(path if row["folder"] else path.parent) if path else str(PurePosixPath(row["display"]).parent)
        if row["folder"] and not path:
            label = row["display"]
        available = bool(path) and (row["folder"] or path.suffix.lower() in VIDEO)
        if available:
            available = (not row["root"] or mounted(path, row["root"])) and (path.is_dir() if row["folder"] else path.is_file())
        visible.append({**{k: v for k, v in row.items() if k not in ("root", "meta", "primary", "alias")},
                        "directory": label, "available": available,
                        "search_url": "https://subhd.tv/search/" + quote(row["title"], safe="")})
    return {"rows": visible, "counts": dict(counted), "matches": matches, "page_size": PAGE_SIZE,
            "more": offset + PAGE_SIZE < matches, "scanned": snapshot.get("created")}


def subtitle_files(studio, snapshot, key):
    """只读检查点开的片源目录，同目录多集、多版本按最长影片名归属。"""
    row = snapshot.get("catalog", {}).get(key)
    with studio.db() as conn:
        if row is None:
            saved = conn.execute("SELECT path,meta FROM target WHERE id=?", (key,)).fetchone()
            if not saved:
                return {"available": False, "files": [], "reason": "片库暂时找不到这个片源"}
            meta = json.loads(saved["meta"])
            row = {"path": saved["path"], "root": meta.get("library_root"), "folder": meta.get("disc_folder")}
        if not row.get("path") or row.get("root") and not mounted(row["path"], row["root"]):
            return {"available": False, "files": [], "reason": "片源目录未挂载或已移动"}
        video = Path(row["path"])
        if row.get("folder") and row.get("primary") and disc.parent(row["primary"]) == video:
            primary = Path(row["primary"])
            if mounted(primary, video) and primary.is_file():
                video = primary
        try:
            folder = row.get("folder") and video == Path(row["path"])
            if not (video.is_dir() if folder else video.is_file()):
                return {"available": False, "files": [], "reason": "片源文件已移动或离线"}
            directory = video if folder else video.parent
            with os.scandir(directory) as entries:
                names = [entry.name for entry in entries if entry.is_file(follow_symlinks=False)]
            stem = os.path.normcase(video.name if folder else video.stem)
            siblings = {os.path.normcase(Path(n).stem) for n in names if Path(n).suffix.lower() in VIDEO}
            longer = tuple(s + "." for s in siblings if s.startswith(stem + "."))
            receipts = {r["file"]: r for r in conn.execute("SELECT * FROM upload_receipt WHERE target=?",
                                                           (key_for(str(video)),))}
            files = []
            for name in sorted(names, key=str.casefold):
                normalized = os.path.normcase(name)
                if (not normalized.startswith(stem + ".") or normalized.startswith(longer)
                        or Path(name).suffix.lower() not in {".srt", ".ass", ".ssa", ".vtt", ".sup", ".sub", ".idx"}):
                    continue
                item = {"name": name}
                receipt = receipts.get(name)
                if receipt:
                    stat = (directory / name).stat()
                    if (stat.st_size, stat.st_mtime_ns) == (receipt["size"], receipt["mtime_ns"]):
                        item["timing"] = json.loads(receipt["timing"])
                files.append(item)
            return {"available": True, "files": files}
        except OSError:
            return {"available": False, "files": [], "reason": "暂时无法读取片源目录"}


def _prepare_row(conn, snapshot, key):
    item = snapshot.get("catalog", {}).get(key)
    rows = {key: dict(item)} if item else {}

    def visible_target(ident):
        return conn.execute("""SELECT t.* FROM target t WHERE t.id=? AND
            (t.listed=1 OR EXISTS (SELECT 1 FROM job j WHERE j.target=t.id AND j.hidden=0))""", (ident,)).fetchone()

    target = visible_target(key)
    if target and key_for(str(Path(target["path"]))) == key:
        targets = [target]
    else:
        # 旧记录的 id 可能和当前系统的路径键不同。只反查路径，不加载整库任务报告。
        targets = (visible_target(ident)
                   for ident, path in conn.execute("SELECT id,path FROM target ORDER BY rowid")
                   if ident != key and key_for(str(Path(path))) == key)
    return _merge_targets(rows, filter(None, targets), {}).get(key)


def prepare(studio, snapshot, key, include_emby=False):
    with studio.db() as conn:
        row = _prepare_row(conn, snapshot, key)
    if not row or not row["path"]:
        raise ValueError("MoviePilot 尚未连接这个片源的目录")
    path = Path(row["path"])
    if row["root"] and not mounted(path, row["root"]):
        raise ValueError("片源离线或 Emby 目录映射不匹配")
    directory = path if row["folder"] else path.parent
    selected = row.get("primary")
    if row["folder"] and selected:
        member = Path(selected)
        if mounted(member, row["root"]) and member.is_file() and disc.parent(member) == path:
            path = member
    target = row.get("target") if str(path) == row["path"] else None
    if not target:
        values = {**row["meta"], "disc_folder": path.is_dir(), "library_root": row["root"]}
        target = studio.register(path, values)
    if not target:
        raise ValueError("影片目录或主片暂不可用")
    media, _ = studio.target(target)
    if not os.access(media if media.is_dir() else media.parent, os.W_OK):
        raise ValueError("MoviePilot 对字幕保存目录没有写入权限")
    result = {"target": target, "directory": str(directory), "destination": str(media if media.is_dir() else media.parent),
              "file": media.name, "folder": media.is_dir(), "original": row["original"]}
    if include_emby and row["emby"] and row["display"] and not row["original"]:
        sources = {(item["server"], item["item"]) for item in snapshot.get("rows", ())
                   if item["path"] == row["display"] and item["server"] and item["item"]}
        if len(sources) == 1:
            result["emby_source"] = sources.pop()
    return result
