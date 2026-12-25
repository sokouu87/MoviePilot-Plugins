"""仅在同片内封字幕提供足够文本锚点时校正整体时移。"""
import re
import subprocess
from dataclasses import replace
from statistics import median
from time import monotonic

from .media import CHINESE_LABEL, ENGLISH, ENGLISH_TITLE, JAPANESE, JAPANESE_LABEL, extract_track, language, probe_streams, text_tracks
from .subtitles import TIME, ass_time, decode, parse, srt_time
from .tongwen import simplify_pairs

NON_JAPANESE = re.compile(r"[^\u3040-\u30ff\u3400-\u9fff]")
NON_CHINESE = re.compile(r"[^\u3400-\u9fff]")
ENGLISH_WORD = re.compile(r"[a-z0-9]+")

REASONS = {
    "disabled": ("skipped", "自动调轴已关闭"),
    "native": ("skipped", "沿用片源内生时间轴"),
    "disc": ("skipped", "原盘的播放列表无法作为此字幕的校准参考"),
    "strm": ("unavailable", "STRM 未读取远端媒体，无法核对片源时间轴"),
    "tool": ("unavailable", "缺少 FFmpeg 或 FFprobe，无法读取内封参考"),
    "tracks": ("unavailable", "片源没有可用的同语言内封文本参考"),
    "read": ("failed", "读取片源或内封字幕失败"),
    "timeout": ("failed", "读取片源或内封字幕超时"),
    "anchors": ("inconclusive", "同文本对白锚点不足，无法确认整体偏移"),
    "variable": ("inconclusive", "不同片段的偏移不一致，无法安全整体平移"),
    "range": ("inconclusive", "平移会超出可接受范围，保留原时间轴"),
    "conflict": ("inconclusive", "片源内多个参考的判断不一致，保留原时间轴"),
    "aligned": ("aligned", "同片对白锚点显示没有明显整体偏移"),
    "shifted": ("corrected", "已使用同片内封对白锚点校正整体偏移"),
    "format": ("failed", "无法安全保留原字幕格式，按原时间轴保存"),
}


def result(code, **details):
    status, reason = REASONS[code]
    return {"status": status, "code": code, "reason": reason, **details}


def unique_dialogue(cues, chinese, *, japanese=False):
    unique = {}
    pairs = ((cue, cue.en) for cue in cues if cue.end > cue.start)
    if chinese and not japanese:
        pairs = simplify_pairs(pairs)
    for cue, dialogue in pairs:
        if japanese:
            text = NON_JAPANESE.sub("", cue.for_language("ja").en)
            eligible = len(text) >= 8
        elif chinese:
            text = NON_CHINESE.sub("", dialogue)
            eligible = len(text) >= 8
        else:
            words = ENGLISH_WORD.findall(dialogue.casefold())
            text = " ".join(words)
            eligible = len(words) >= 5
        if eligible:
            unique[text] = None if text in unique else cue
    return {text: cue for text, cue in unique.items() if cue is not None}


def compare(cues, reference, chinese, *, japanese=False):
    originals = unique_dialogue(cues, chinese, japanese=japanese)
    matches = [(source, ref) for text, ref in unique_dialogue(reference, chinese, japanese=japanese).items()
               if (source := originals.get(text)) is not None]
    if len(matches) < 8:
        return "anchors", None, len(matches)
    start, end = min(c.start for c in cues), max(c.end for c in cues)
    offsets = [ref.start - source.start for source, ref in matches]
    offset = round(median(offsets) / 10) * 10
    consistent = [source.start for (source, _), delta in zip(matches, offsets) if abs(delta - offset) <= 250]
    if len(consistent) < max(8, len(matches) * 0.9):
        return "variable", None, len(consistent)
    # 两端以及中段都应有锚点，避免用集中在片头的碰巧吻合推断整片。
    edges = {min(3, int((position - start) * 4 / (end - start))) for position in consistent}
    if len(edges) < 4 or max(consistent) - min(consistent) < (end - start) * 0.65:
        return "anchors", None, len(consistent)
    if abs(offset) <= 250:
        return "aligned", offset, len(consistent)
    if abs(offset) > 60_000 or start + offset < 0:
        return "range", offset, len(consistent)
    return "shifted", offset, len(consistent)


def check(video, cues, role, *, enabled=True, is_disc=False, native=False, streams=None):
    if not enabled or is_disc or native or video.suffix.lower() == ".strm":
        return cues, result("disabled" if not enabled else "disc" if is_disc else "native" if native else "strm")
    japanese = role == "jpn"
    chinese = role not in ("eng", "jpn")
    try:
        if streams is None:
            streams = probe_streams(video, timeout=8)
        candidates = []
        for track in text_tracks(streams):
            title = (track.get("tags") or {}).get("title") or ""
            lang = language(track)
            unspecified = lang in {"und", "mul", "unk"}
            chinese_track = CHINESE_LABEL.search(lang) or (unspecified and CHINESE_LABEL.search(title))
            english_track = lang in ENGLISH or (unspecified and ENGLISH_TITLE.search(title))
            japanese_track = lang in JAPANESE or (unspecified and JAPANESE_LABEL.search(title))
            if (japanese and japanese_track) or (chinese and chinese_track) or (role == "eng" and english_track):
                candidates.append(track)
        if not candidates:
            return cues, result("tracks")
        candidates.sort(key=lambda track: (not (track.get("disposition") or {}).get("default"), track["index"]))
        deadline = monotonic() + 20
        reports = []
        for track in candidates[:2]:
            reference = extract_track(video, track, timeout=max(0.1, deadline - monotonic()))
            if reference:
                code, offset, anchors = compare(cues, reference, chinese, japanese=japanese)
                reports.append((code, offset, anchors, track["index"]))
        if not reports:
            return cues, result("read")
    except FileNotFoundError:
        return cues, result("tool")
    except subprocess.TimeoutExpired:
        return cues, result("timeout")
    except (OSError, ValueError, subprocess.SubprocessError):
        return cues, result("read")
    votes = [item for item in reports if item[0] in {"aligned", "shifted"}]
    if votes and (any(item[0] in {"variable", "range"} for item in reports)
                  or len(votes) > 1 and (votes[0][0] != votes[1][0] or abs(votes[0][1] - votes[1][1]) > 250)):
        return cues, result("conflict")
    code, offset, anchors, track = max(votes or reports, key=lambda item: item[2])
    label = "日文" if japanese else "中文" if chinese else "英文"
    details = {"reference": f"同片内封{label}轨 #{track}", "anchors": anchors}
    if offset is not None:
        details["offset_ms"] = offset
    if code == "shifted":
        cues = [replace(cue, start=cue.start + offset, end=cue.end + offset) for cue in cues]
    return cues, result(code, **details)


def retime_upload(data, extension, shifted):
    text = decode(data)
    lines = text.splitlines(keepends=True)
    rows = iter(shifted)
    if extension == ".srt":
        timestamps = re.compile(rf"^(\s*){TIME.pattern}(\s*-->\s*){TIME.pattern}(?=\s|$)")
        for i, line in enumerate(lines):
            if match := timestamps.match(line):
                row = next(rows)
                lines[i] = match[1] + srt_time(row.start) + match[6] + srt_time(row.end) + line[match.end():]
    else:
        fields = ["layer", "start", "end", "style", "name", "marginl", "marginr", "marginv", "effect", "text"]
        events = False
        for i, line in enumerate(lines):
            label = line.strip().lower()
            if label.startswith("["):
                events = label == "[events]"
            elif events and label.startswith("format:"):
                fields = [key.strip() for key in label.split(":", 1)[1].split(",")]
            elif events and label.startswith("dialogue:"):
                prefix, value = line.split(":", 1)
                columns = value.split(",", len(fields) - 1)
                row = next(rows)
                columns[fields.index("start")] = ass_time(row.start // 10)
                columns[fields.index("end")] = ass_time(row.end // 10)
                lines[i] = prefix + ":" + ",".join(columns)
    output = "".join(lines).encode("utf-8-sig")
    if parse(output, extension) != shifted:
        raise ValueError("字幕格式校验失败")
    return output
