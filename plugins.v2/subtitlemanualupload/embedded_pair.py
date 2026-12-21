"""从片源复用明确标为双语、且内容覆盖正片的字幕。"""
import json
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .inventory import track_language
from .media import ENGLISH, SDH, TEXT_CODECS, additional_dialogue, dialogue_intervals, language, media_read_timeout, text_tracks
from .subtitles import MAX_SUBTITLE, TAG, parse


def covers_movie(cues, duration, reference=()):
    if duration <= 0:
        return False
    # 厂标、少量招牌或只有英文专名的中文字幕都不能代替整部双语字幕。
    paired = []
    for cue in cues:
        lines = TAG.sub("", cue.raw).splitlines()
        if (any(re.search(r"[\u3400-\u9fff]", line) for line in lines)
                and any(re.search("[A-Za-z]{2,}", line) and not re.search(r"[\u3400-\u9fff]", line) for line in lines)):
            paired.append(cue.start / 1000)
    if reference:
        spoken = [cue for cue in reference if cue.en and cue.end > cue.start]
        intervals = [(start - 450, end + 450) for start, end in dialogue_intervals(cues)]
        total = sum(end - start for start, end in dialogue_intervals(spoken))
        if not total or additional_dialogue(spoken, intervals) > total * .08:
            return False
    return (len(paired) >= max(15, duration / 30, len(cues) * .65)
            and min(paired) < duration * .15 and max(paired) >= duration * .82
            and all(any(duration * low <= t < duration * (low + .25) for t in paired) for low in (0, .25, .5, .75)))


def pgs_spans_movie(video, index, duration):
    # PGS 是位图。只采信明确的双语标签，另查前、中、后三段确有字幕图像包。
    starts = [duration * fraction for fraction in (.18, .48, .78)]
    intervals = ",".join(f"{start:.3f}%+{min(90, duration * .16):.3f}" for start in starts)
    try:
        data = subprocess.check_output(["ffprobe", "-v", "error", "-read_intervals", intervals,
                                        "-select_streams", str(index), "-show_entries", "packet=pts_time,size",
                                        "-of", "json", str(video)], stderr=subprocess.DEVNULL, timeout=60)
        times = [float(packet["pts_time"]) for packet in json.loads(data).get("packets", [])
                 if packet.get("pts_time") not in (None, "N/A") and int(packet.get("size", 0)) >= 300]
    except (ValueError, OSError, subprocess.SubprocessError):
        return False
    return all(sum(start <= t <= start + min(90, duration * .16) for t in times) >= 2 for start in starts)


def existing_bilingual(video, streams):
    candidates = []
    bitmap_tracks = [track for track in streams if track.get("codec_name") == "hdmv_pgs_subtitle"
                     and not any((track.get("disposition") or {}).get(k) for k in ("forced", "comment"))]
    text = text_tracks(streams)
    for track in text + bitmap_tracks:
        tags = track.get("tags") or {}
        label, limited = track_language({"Language": tags.get("language"), "Title": tags.get("title")}, str(video))
        if label == "bilingual" and not limited:
            candidates.append(track)
    if not candidates:
        return None
    english = [t for t in text if language(t) in ENGLISH and t not in candidates]
    reference = max(english, key=lambda t: bool((t.get("disposition") or {}).get("hearing_impaired")
                                                or SDH.search((t.get("tags") or {}).get("title", ""))), default=None)
    try:
        duration = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                                  "-of", "csv=p=0", str(video)], timeout=30, stderr=subprocess.DEVNULL))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if not 0 < duration < float("inf"):
        return None
    with TemporaryDirectory() as temp:
        paths = [Path(temp) / ("native." + ext) for ext in ("ass", "srt")]
        reference_path = Path(temp) / "reference.srt"
        for track in candidates:
            if track["codec_name"] not in TEXT_CODECS:
                if pgs_spans_movie(video, track["index"], duration):
                    return None, None, {"source": f"内封 PGS #{track['index']} · {(track.get('tags') or {}).get('title', '中英双语')}",
                                        "translation_mode": "embedded_pgs"}
                continue
            args = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(video)]
            for path in paths:
                codec = path.suffix[1:]
                args.extend(["-map", f"0:{track['index']}", "-c:s", "copy" if track["codec_name"] == "ass" and codec == "ass" else codec,
                             "-fs", str(MAX_SUBTITLE + 1), str(path)])
            if reference:
                args.extend(["-map", f"0:{reference['index']}", "-c:s", "srt", "-fs", str(MAX_SUBTITLE + 1), str(reference_path)])
            try:
                result = subprocess.run(args, timeout=media_read_timeout(video), stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
                if result.returncode or any(not 0 < path.stat().st_size < MAX_SUBTITLE for path in paths):
                    continue
                ass, srt = (path.read_bytes() for path in paths)
                cues = parse(srt, ".srt")
                if reference and not 0 < reference_path.stat().st_size < MAX_SUBTITLE:
                    continue
                spoken = parse(reference_path.read_bytes(), ".srt") if reference else []
                if covers_movie(cues, duration, spoken):
                    return ass, srt, {"source": f"内封双语轨 #{track['index']}", "cues": len(cues),
                                      "translation_mode": "embedded_bilingual"}
            except (OSError, ValueError, subprocess.SubprocessError):
                continue
    return None
