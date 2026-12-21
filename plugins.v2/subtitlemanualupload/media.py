"""读取本地媒体的字幕和对白。STRM 只处理旁挂字幕。"""
from bisect import bisect_right
from collections import Counter
from importlib.metadata import version
from math import isfinite
import json
import re
import subprocess
import tempfile
from pathlib import Path
from time import monotonic

from .subtitles import Cue, KANA, MAX_SUBTITLE, TEXT_EXTS, dialogue_text, parse, save_json, srt_time

VIDEO = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".mpg", ".mpeg", ".wmv", ".webm", ".iso", ".strm"}
ENGLISH = {"eng", "en", "english"}
JAPANESE = {"jpn", "ja", "japanese"}
JAPANESE_LABEL = re.compile(r"(?<![a-z0-9])(?:jpn|ja|japanese)(?![a-z0-9])|日本語|日语|日語|日文", re.I)
JAPANESE_LIMITED = re.compile(r"(?<![a-z0-9])(?:partial|songs?[ ._-]+only|signs?[ ._-]+only)(?![a-z0-9])|部分字幕|一部字幕|コメンタリー|強制字幕", re.I)
ORIGINAL_AUDIO = re.compile(r"(?<![a-z0-9])(?:original|native)(?![a-z0-9])|原声|原聲|原音|原語", re.I)
DUBBED_AUDIO = re.compile(r"(?<![a-z0-9])dub(?:bed|bing)?(?![a-z0-9])|配音|吹[き]?替[え]?", re.I)
TEXT_CODECS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}
CHINESE_LABEL = re.compile(r"(?<![a-z0-9])(?:zh|chi|zho|chs|cht|cmn|yue|chinese)(?![a-z0-9])|中文|汉语|漢語|简体|簡體|繁体|繁體|简中|簡中|繁中", re.I)
CHINESE_SCRIPTS = {
    "hans": re.compile(r"(?<![a-z0-9])(?:zh[-_]hans|chs|simplified)(?![a-z0-9])|简体|簡體|简中|簡中", re.I),
    "hant": re.compile(r"(?<![a-z0-9])(?:zh[-_]hant|cht|traditional)(?![a-z0-9])|繁体|繁體|繁中", re.I),
}
LIMITED = re.compile(
    r"forced|commentary|director.s comment|signs[\s&/_-]*(?:and[\s_-]*)?songs"
    r"|(?:foreign(?:[ ._-]+(?:dialogue|languages?|parts?|audio)){0,2}|non[ ._-]*english(?:[ ._-]+dialogue)?)[ ._-]+only"
    r"|外语部分|外語部分|导演评论|導演評論|强制|強制", re.I,
)
SDH = re.compile(r"(?<![a-z0-9])(?:sdh|cc|hi|hearing[ ._-]+impaired|closed[ ._-]+captions?)(?![a-z0-9])", re.I)
ENGLISH_TITLE = re.compile(r"(?<![a-z0-9])(?:english|eng|en)(?![a-z0-9])", re.I)
EPISODE = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,3})[ ._-]*e(\d{1,4})")


def metadata(path, *, title="", year="", season="", episode="", series_id=""):
    match = EPISODE.search(path.stem)
    title = title or (path.stem[:match.start()].strip(" ._-") if match else path.stem)
    def number(value, group):
        digits = re.search(r"\d+", str(value or ""))
        return int(digits.group()) if digits else (int(match[group]) if match else None)
    return {"title": title or path.stem, "year": str(year or ""), "season": number(season, 1),
            "episode": number(episode, 2), "series_id": str(series_id or "")}


def english_text(cues):
    sample = " ".join(c.en for c in cues if c.en)[:6000]
    if re.search(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7ff]", sample):
        return False
    return bool(re.search(r"(?i)\b(the|i|you|i'm|we|yes|no|hello|this|that|of|and|to|is|are|it's|don't|what|please|thanks|hi|bye|okay)\b", sample))


def probe_streams(video, *, timeout=90):
    if video.suffix.lower() == ".strm":
        return []
    probe = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(video)],
                           capture_output=True, timeout=timeout, check=True)
    return json.loads(probe.stdout).get("streams", [])


def language(track):
    return re.split("[-_]", str((track.get("tags") or {}).get("language") or "und").lower(), maxsplit=1)[0]


def chinese_script(labels):
    matches = [key for key, pattern in CHINESE_SCRIPTS.items() if pattern.search(labels)]
    return matches[0] if len(matches) == 1 else ""


def text_tracks(streams):
    return [
        track for track in streams if track.get("codec_type") == "subtitle" and track.get("codec_name") in TEXT_CODECS
        and not any((track.get("disposition") or {}).get(k) for k in ("forced", "comment", "hearing_impaired_only"))
        and not LIMITED.search((track.get("tags") or {}).get("title") or "")
    ]


def media_read_timeout(video):
    # FFmpeg 须顺序读取整部片，高码率剧集在 NAS 上经常超过五分钟。
    try:
        size = video.stat().st_size
    except OSError:
        return 300
    return min(3600, max(300, size / (12 * 1024**2)))


def extract_track(video, track, *, timeout=None):
    if timeout is None:
        timeout = media_read_timeout(video)
    codec = (track.get("codec_name") or "").lower()
    attempts = []
    if codec in ("ass", "ssa"):
        attempts.append((["-c:s", "copy", "-f", "ass", "-"], ".ass"))
    attempts.append((["-f", "srt", "-"], ".srt"))
    for extra_args, ext in attempts:
        result = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(video), "-map", f"0:{track['index']}",
                                 *extra_args], capture_output=True, timeout=timeout)
        if not result.stdout:
            continue
        if result.returncode and len(result.stdout) < 512:
            continue
        try:
            cues = parse(result.stdout, ext)
            if cues:
                return cues
        except ValueError:
            continue
    return []


def extract_english_tracks(video, tracks, *, deadline):
    if not tracks:
        return
    deadline = deadline if deadline is not None else monotonic() + media_read_timeout(video)
    if len(tracks) > 1:
        with tempfile.TemporaryDirectory() as directory:
            args = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(video)]
            outputs = [Path(directory) / f"{track['index']}.srt" for track in tracks]
            for track, output in zip(tracks, outputs):
                args.extend(("-map", f"0:{track['index']}", "-f", "srt", str(output)))
            result = subprocess.run(args, capture_output=True, timeout=max(0.1, deadline - monotonic()))
            if not result.returncode:
                for track, output in zip(tracks, outputs):
                    try:
                        if output.stat().st_size <= MAX_SUBTITLE:
                            yield track, parse(output.read_bytes(), ".srt")
                    except (OSError, ValueError):
                        continue
                return
    for track in tracks:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        yield track, extract_track(video, track, timeout=remaining)


def embedded_chinese(video, streams):
    candidates = []
    for track in text_tracks(streams):
        tags = track.get("tags") or {}
        title = tags.get("title") or ""
        lang = language(track)
        if CHINESE_LABEL.search(lang) or (lang in ("und", "unk", "mul") and CHINESE_LABEL.search(title)):
            script = chinese_script(f"{tags.get('language', '')} {title}")
            rank = {"hans": 0, "hant": 1, "": 2}[script]
            candidates.append((rank, bool(track.get("disposition", {}).get("hearing_impaired")), track["index"], script, track))
    for _, _, index, script, track in sorted(candidates):
        cues = extract_track(video, track)
        if any(re.search(r"[\u3400-\u9fff]", cue.raw) for cue in cues):
            label = {"hans": "简中", "hant": "繁中", "": "中文"}[script]
            return cues, script, f"内封{label}轨 #{index}"
    return None


def dialogue_intervals(cues):
    intervals = []
    for cue in sorted(cues, key=lambda cue: cue.start):
        if intervals and cue.start <= intervals[-1][1]:
            intervals[-1] = (intervals[-1][0], max(intervals[-1][1], cue.end))
        else:
            intervals.append((cue.start, cue.end))
    return intervals


def additional_dialogue(cues, reference):
    # 用轴的中点判断是否有新增对白，容许同句字幕有少量时间偏差。
    starts = [start for start, _ in reference]
    added = []
    for cue in cues:
        middle = (cue.start + cue.end) // 2
        index = bisect_right(starts, middle + 300) - 1
        if index < 0 or reference[index][1] + 300 < middle:
            added.append(cue)
    return sum(end - start for start, end in dialogue_intervals(added))


def extends_spoken_words(cues, reference):
    """只有原词按原时间、原顺序全部保留并且确实增加词，才打破覆盖平局。"""
    def timed_words(rows):
        return [(word, c.start, c.end) for c in rows for word in re.findall(r"[^\W_]+", c.en.casefold())]

    words, original = timed_words(cues), timed_words(reference)
    if len(words) <= len(original):
        return False
    candidates = iter(words)
    for expected, start, end in original:
        for word, left, right in candidates:
            if left > end + 300:
                return False
            if word == expected and right >= start - 300:
                break
        else:
            return False
    return True


def english_subtitles(video, streams, *, deadline=None, checkpoint_score=None):
    prefix = video.stem.casefold()
    sidecars = []
    for file in video.parent.iterdir():
        name = file.stem.casefold()
        if not (name == prefix or name.startswith(prefix + ".")) or file.suffix.lower() not in TEXT_EXTS or file.is_symlink():
            continue
        tags = name[len(prefix):].strip(".")
        if any(t in tags for t in ("ai", "chi", "chs", "cht", "zh", "bilingual", "双语", "&")) or LIMITED.search(tags):
            continue
        parts = set(re.split(r"[._ -]", tags))
        if tags and not parts.intersection(ENGLISH | {"sdh", "cc"}):
            continue
        sidecars.append((not parts.intersection(ENGLISH), file.suffix.lower() != ".srt", name, file, tags))
    candidates = []
    for inferred, _, _, file, tags in sorted(sidecars):
        try:
            if file.stat().st_size > MAX_SUBTITLE:
                continue
            rows = parse(file.read_bytes(), file.suffix)
        except (OSError, ValueError):
            continue
        if not any(cue.en and cue.end > cue.start for cue in rows):
            continue
        if english_text(rows) or (not inferred and not re.search(r"[\u3400-\u9fff]", "".join(c.en for c in rows)[:6000])):
            candidates.append((rows, "英文外挂 · " + file.name, bool(SDH.search(tags))))
    tracks = [track for track in text_tracks(streams) if language(track) in ENGLISH | {"und"}]
    tracks.sort(key=lambda track: (language(track) not in ENGLISH, not (track.get("disposition") or {}).get("default")))
    unlabelled = []
    try:
        for track, rows in extract_english_tracks(video, tracks, deadline=deadline):
            if not any(cue.en and cue.end > cue.start for cue in rows):
                continue
            title = (track.get("tags") or {}).get("title") or ""
            sdh = bool((track.get("disposition") or {}).get("hearing_impaired") or SDH.search(title))
            label = f"内封英文轨 #{track['index']}" + ("（SDH）" if sdh else "")
            if language(track) in ENGLISH:
                candidates.append((rows, label, sdh))
            elif english_text(rows):
                (candidates if ENGLISH_TITLE.search(title) else unlabelled).append((rows, label, sdh))
    except (OSError, subprocess.TimeoutExpired):
        if not candidates and not unlabelled:
            raise

    best, best_dialogue, best_intervals = None, [], []
    for rows, label, _ in sorted(candidates or unlabelled, key=lambda candidate: candidate[2]):
        dialogue = [cue for cue in rows if cue.en and cue.end > cue.start]
        intervals = dialogue_intervals(dialogue)
        extra = additional_dialogue(dialogue, best_intervals) - additional_dialogue(best_dialogue, intervals)
        take = not best or extra > 0
        if best and extra == 0:
            progress = checkpoint_score(rows) - checkpoint_score(best[0]) if checkpoint_score else 0
            take = progress > 0 or (progress == 0 and extends_spoken_words(dialogue, best_dialogue))
        if take:
            best, best_dialogue, best_intervals = (rows, label), dialogue, intervals
    return best


def japanese_rows(cues):
    return [c.for_language("ja") for c in cues]


def japanese_text(cues):
    meaningful = [c.en for c in cues if any(ch.isalnum() for ch in c.en)]
    return bool(meaningful) and sum(bool(KANA.search(line)) for line in meaningful) >= max(1, len(meaningful) * .25)


def japanese_subtitles(video, streams):
    prefix = video.stem.casefold()
    candidates = []
    for file in sorted(video.parent.iterdir()):
        stem = file.stem.casefold()
        if (file.suffix.lower() not in TEXT_EXTS or file.is_symlink()
                or not (stem == prefix or stem.startswith(prefix + "."))):
            continue
        tags = stem[len(prefix):].strip(".")
        if (LIMITED.search(tags) or JAPANESE_LIMITED.search(tags) or CHINESE_LABEL.search(tags)
                or ENGLISH_TITLE.search(tags) or re.search(r"双语|雙語|bilingual|[&+]|(?<![a-z0-9])ai(?![a-z0-9])", tags)):
            continue
        try:
            if not file.is_file() or file.stat().st_size > MAX_SUBTITLE:
                continue
            with file.open("rb") as stream:
                data = stream.read(MAX_SUBTITLE + 1)
            rows = parse(data, file.suffix, source_language="ja")
        except (OSError, ValueError):
            continue
        if japanese_text(rows):
            candidates.append((rows, "日文外挂 · " + file.name, bool(JAPANESE_LABEL.search(tags)), bool(SDH.search(tags))))
    tracks = []
    for track in text_tracks(streams):
        title = (track.get("tags") or {}).get("title") or ""
        if (language(track) in JAPANESE | {"und", "unk", "mul"}
                and not (JAPANESE_LIMITED.search(title) or CHINESE_LABEL.search(title) or ENGLISH_TITLE.search(title))):
            tracks.append(track)
    try:
        for track, cues in extract_english_tracks(video, tracks, deadline=None):
            rows = japanese_rows(cues)
            if japanese_text(rows):
                title = (track.get("tags") or {}).get("title") or ""
                candidates.append((rows, f"内封日文轨 #{track['index']}",
                                   language(track) in JAPANESE or bool(JAPANESE_LABEL.search(title)),
                                   bool((track.get("disposition") or {}).get("hearing_impaired") or SDH.search(title))))
    except (OSError, subprocess.SubprocessError):
        pass
    if not candidates:
        return None

    duration = None
    if video.suffix.lower() != ".strm":
        try:
            value = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                                   "-of", "csv=p=0", str(video)], timeout=30, stderr=subprocess.DEVNULL))
            if isfinite(value) and value > 0:
                duration = value * 1000
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    complete = []
    for rows, label, declared, sdh in candidates:
        spoken = [c for c in rows if c.end > c.start and any(ch.isalnum() for ch in c.en)]
        if not spoken:
            continue
        first, last = min(c.start for c in spoken), max(c.end for c in spoken)
        if duration is None:
            spans = len(spoken) >= 12 and last - first >= 60000
        else:
            spans = (len(spoken) >= max(2, min(12, duration / 10000), duration / 60000)
                     and first <= max(15000, duration * .25) and duration * .7 <= last <= duration + 5000
                     and all(any(duration * offset <= c.start < duration * (offset + .25) for c in spoken)
                             for offset in (.25, .5)))
        if spans:
            complete.append((sum(end - start for start, end in dialogue_intervals(spoken)), declared, not sdh, rows, label))
    if complete:
        _, _, _, rows, label = max(complete, key=lambda item: item[:3])
        return rows, label
    return None


def japanese_source(video, streams, model_path, progress, *, checkpoint=None):
    subtitles = japanese_subtitles(video, streams)
    if subtitles:
        return subtitles
    if video.suffix.lower() == ".strm":
        raise ValueError("STRM 未找到完整日文外挂，请上传日文原稿")
    return audio_source(video, streams, model_path, progress, checkpoint=checkpoint, japanese_only=True)


def speech_language(engine, samples, declared, *, supported=("en", "ko")):
    if not engine.model.is_multilingual:
        if declared in ENGLISH:
            return "en"
        raise ValueError("当前 Whisper 只支持英语，无法核实音轨标签。请使用多语言模型或上传英文原稿")
    # 略过无对白片头与片尾，在不同位置听取实际对白，避免错信轨道的语言标签。
    window = 30 * 16000
    if len(samples) < 3 * window:
        clips = [samples]
    else:
        offset = len(samples) - window
        positions = (1, 3, 5, 2, 4) if len(samples) >= 6 * window else (1, 3, 5)
        clips = [samples[start:start + window] for start in (offset * n // 6 for n in positions)]
    votes = []
    for count, clip in enumerate(clips, 1):
        _, info = engine.transcribe(clip, vad_filter=True, beam_size=1)
        if info.duration_after_vad >= 2 and info.language_probability >= 0.8:
            votes.append(info.language)
        if count >= 3 and len(votes) >= 2:
            break
    for lang in (supported if supported is not None else set(votes)):
        if votes.count(lang) >= min(len(clips), 2) and votes.count(lang) > len(votes) // 2:
            return lang
    if supported is None:
        raise ValueError("Whisper 未能确认音轨的对白语种")
    raise ValueError("没有英文字幕，未能确认英语或韩语对白，请从 Emby 选择或手动上传英文原稿")


def check_translated_speech(cues, speech):
    if not english_text(cues) or any(re.search(r"[\uac00-\ud7ff]", cue.en) for cue in cues):
        raise ValueError("Whisper 转译没有输出完整英文，请选择英文原稿")
    if repeats_speech(cues):
        raise ValueError("Whisper 英文稿反复输出相同句子，未通过质检")
    intervals = dialogue_intervals([cue for cue in cues if cue.en])
    ends = [end for _, end in intervals]
    total = covered = longest_gap = 0
    for span in speech:
        start, end = span["start"] // 16, span["end"] // 16  # 16 kHz 样本到毫秒
        total += end - start
        cursor = start
        for index in range(bisect_right(ends, start - 750), len(intervals)):
            left, right = intervals[index]
            if left - 750 >= end:
                break
            lo, hi = max(cursor, left - 750), min(end, right + 750)
            if lo < hi:
                longest_gap = max(longest_gap, lo - cursor)
                covered += hi - lo
                cursor = hi
        longest_gap = max(longest_gap, end - cursor)
    if not total or covered < total * .85 or longest_gap >= 12000:
        raise ValueError("Whisper 英文稿未覆盖足够的实测对白，请选择英文原稿")


def repeats_speech(cues):
    counts = Counter()
    previous, run = "", 0
    for cue in cues:
        words = re.findall(r"[a-z0-9']+", cue.en.casefold())
        text = " ".join(words)
        if not text:
            continue
        counts[text] += 1
        run = run + 1 if text == previous else 1
        previous = text
        if (len(words) >= 4 and len(set(words)) >= 3 and run >= 5) or run >= 20:
            return True
        if len(words) >= 24 and max(Counter(zip(words, words[1:])).values()) * 4 >= len(words):
            return True
    return any(count >= 12 and count > len(cues) * .25 and (len(text.split()) >= 4 or count > len(cues) * .65)
               for text, count in counts.items())


def translate_korean_audio(engine, samples, progress, *, language_code="ko", source="Whisper 韩语转英文（机器原稿）"):
    from faster_whisper.vad import get_speech_timestamps
    # 独立解码，以免同一条错误译文作为提示在整部影片里循环。
    voice = get_speech_timestamps(samples, min_silence_duration_ms=600, max_speech_duration_s=26)
    chunks = []
    for part in voice:
        a, b = part["start"], part["end"]
        if chunks and b - chunks[-1][0] <= 28 * 16000 and a - chunks[-1][1] <= 3 * 16000:
            chunks[-1] = (chunks[-1][0], b)
        else:
            chunks.append((a, b))
    def decode_clip(a, b, beam):
        decoded, _ = engine.transcribe(samples[a:b], language=language_code, task="translate", vad_filter=False, temperature=0,
                                       beam_size=beam, condition_on_previous_text=False)
        lines = []
        for segment in decoded:
            text = segment.text.strip()
            start = round(a / 16 + segment.start * 1000)
            end = min(round(b / 16), round(a / 16 + segment.end * 1000))
            if text and end > start:
                lines.append(Cue(0, start, end, text, dialogue_text(text), False))
        return lines
    rows = []
    next_update = monotonic() + 20
    for a, b in chunks:
        lines = decode_clip(a, b, 5)
        if not lines or repeats_speech(lines):
            # 只重做异常窗口。优先在两句话之间切分，保留其他窗口的原始时间。
            middle = (a + b) // 2
            cuts = [s["start"] for s in voice if a + 16000 <= s["start"] <= b - 16000]
            cut = min(cuts, key=lambda s: abs(s - middle), default=middle)
            lines = decode_clip(a, cut, 3) + decode_clip(cut, b, 3)
            if repeats_speech(lines):
                raise ValueError(f"Whisper 在 {a // 16000} 秒处重复生成同一句，独立分段重试仍失败")
        for c in lines:
            rows.append(Cue(len(rows) + 1, c.start, c.end, c.raw, c.en, False))
        if monotonic() >= next_update:
            progress(f"{source} · 已处理 {min(99, round(b * 100 / len(samples)))}%")
            next_update = monotonic() + 20
    check_translated_speech(rows, get_speech_timestamps(samples))
    return rows


def speech_inputs(video, track, listener, translator):
    def stamp(path):
        path = Path(path).resolve()
        stat = path.stat()
        return [str(path), stat.st_size, stat.st_mtime_ns]
    return {"revision": 3, "video": stamp(video), "track": track["index"], "whisper": version("faster-whisper"),
            "listener": stamp(Path(listener) / "model.bin"),
            "translator": stamp(Path(translator) / "model.bin") if translator else None}


def source_cues(video, model_path, progress, *, streams=None, translator=None, checkpoint=None, checkpoint_score=None):
    if streams is None:
        try:
            streams = probe_streams(video)
        except (OSError, ValueError, subprocess.SubprocessError):
            subtitles = english_subtitles(video, [], checkpoint_score=checkpoint_score)
            if subtitles:
                return subtitles
            raise
    subtitles = english_subtitles(video, streams, checkpoint_score=checkpoint_score)
    if subtitles:
        return subtitles
    if video.suffix.lower() == ".strm":
        raise ValueError("STRM 未找到英文外挂，请选中本集并上传英文原稿")
    return audio_source(video, streams, model_path, progress, translator=translator, checkpoint=checkpoint)


def audio_source(video, streams, model_path, progress, *, translator=None, checkpoint=None, japanese_only=False):
    audio = []
    for track in streams:
        title = (track.get("tags") or {}).get("title") or ""
        if (track.get("codec_type") == "audio" and not LIMITED.search(title) and not JAPANESE_LIMITED.search(title)
                and not (track.get("disposition") or {}).get("comment")):
            audio.append(track)
    def audio_rank(track):
        disposition = track.get("disposition") or {}
        title = (track.get("tags") or {}).get("title") or ""
        dubbed = disposition.get("dub") or DUBBED_AUDIO.search(title)
        original = disposition.get("original") or ORIGINAL_AUDIO.search(title)
        return (bool(japanese_only and language(track) not in JAPANESE), bool(dubbed), not original,
                not disposition.get("default"), not (language(track) in ENGLISH))
    audio.sort(key=audio_rank)
    requested = "日文" if japanese_only else "英文"
    if not audio:
        raise ValueError(f"没有完整{requested}字幕或可听写的音轨")
    try:
        from faster_whisper import WhisperModel
        import numpy as np
    except ImportError as exc:
        raise ValueError(f"无完整{requested}字幕，请安装 faster-whisper 或手动上传{requested}原稿") from exc
    if not model_path or not (Path(model_path) / "model.bin").is_file():
        raise ValueError(f"缺少本地 Whisper 模型，请在插件设置填写模型目录或上传{requested}原稿")
    allowed_sources = {"Whisper 英文听写", "Whisper 英文听写（按音轨英语标签）", "Whisper 韩语转英文（机器原稿）",
                       "Whisper 日语听写"}
    if checkpoint is not None:
        try:
            if checkpoint.stat().st_size <= 2 * MAX_SUBTITLE:
                cached = json.loads(checkpoint.read_bytes())
                source = cached["source"]
                valid_source = (source == "Whisper 日语听写" if japanese_only else
                                source in allowed_sources or re.fullmatch(r"Whisper [a-z]{2,3} 转英文（机器原稿）", source))
                if (valid_source and isinstance(cached["srt"], str)
                        and any(cached["inputs"] == speech_inputs(video, track, model_path, translator) for track in audio)):
                    rows = parse(cached["srt"].encode(), ".srt",
                                 source_language="ja" if source == "Whisper 日语听写" else "en")
                    return rows, source
        except (OSError, ValueError, KeyError, TypeError):
            pass
    progress("Whisper 检测对白语种")
    detection_error = None
    for track in audio:
        inputs = speech_inputs(video, track, model_path, translator) if checkpoint is not None else None
        try:
            rows, source = read_speech(video, track, WhisperModel, np, progress, translator=translator,
                                       model_path=model_path, japanese_only=japanese_only)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            detection_error = exc
            continue
        if checkpoint is not None:
            if inputs != speech_inputs(video, track, model_path, translator):
                raise ValueError("听写期间片源或模型发生变化，请重试")
            srt = "\n\n".join(f"{c.id}\n{srt_time(c.start)} --> {srt_time(c.end)}\n{c.raw}" for c in rows)
            save_json(checkpoint, {"inputs": inputs, "source": source, "srt": srt})
        return rows, source
    message = f"未能生成{requested}原稿，请上传{requested}字幕"
    if detection_error:
        raise ValueError(f"{message}。{detection_error}") from detection_error
    raise ValueError(message)


def read_speech(video, track, model_factory, np, progress, *, model_path, translator, japanese_only):
    engine = model_factory(str(model_path), device="cpu", compute_type="int8", local_files_only=True)
    if japanese_only and not engine.model.is_multilingual:
        raise ValueError("日语原声需要多语言 Whisper 模型，请选择多语言模型或上传日文原稿")
    with tempfile.TemporaryDirectory() as directory:
        # 直接传 16 kHz 单声道样本；兼容 MoviePilot 内置的不同版本 PyAV。
        pcm = str(Path(directory) / "speech.f32")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(video), "-map", f"0:{track['index']}",
                        "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", pcm], check=True, capture_output=True, timeout=3600)
        samples = np.memmap(pcm, dtype="<f4", mode="r")
        lang = speech_language(engine, samples, language(track), supported=None)
        if japanese_only and lang != "ja":
            raise ValueError("未能确认所选音轨为日语对白")
        if lang not in ("en", "ja"):
            full_model = Path(translator or model_path)
            if not ((full_model / "model.bin").is_file() and
                    {"models--Systran--faster-whisper-large-v3", "faster-whisper-large-v3"}.intersection(full_model.parts)):
                raise ValueError("该语种需使用支持转译的本地 Whisper large-v3 或上传英文原稿")
            if full_model != Path(model_path):
                del engine
                engine = model_factory(str(full_model), device="cpu", compute_type="int8", local_files_only=True)
            source = "Whisper 韩语转英文（机器原稿）" if lang == "ko" else f"Whisper {lang} 转英文（机器原稿）"
            progress(f"{source} · 音轨 #{track['index']}")
            rows = translate_korean_audio(engine, samples, progress, language_code=lang, source=source)
        else:
            source = "Whisper 日语听写" if lang == "ja" else "Whisper 英文听写"
            if not engine.model.is_multilingual:
                source = "Whisper 英文听写（按音轨英语标签）"
            progress(f"{source} · 音轨 #{track['index']}")
            kwargs = {"condition_on_previous_text": False} if lang == "ja" else {}
            rows = _transcribe_clean_vad(engine, samples, lang, np, progress, source, kwargs)
        del samples
    if lang == "ja":
        rows = japanese_rows(c for c in rows if c.end > c.start)
        if not japanese_text(rows):
            raise ValueError("Whisper 未识别到可用的日语对白")
    if not rows:
        raise ValueError("音轨没有识别出英文对白")
    return rows, source


def _transcribe_clean_vad(engine, samples, lang, np, progress, source, kwargs):
    """用 1.2s 静音隔离的 Silero VAD 语音岛 + 词级时间戳转写，防止跨静音提前出字。"""
    sr = 16000
    total_samples = max(1, len(samples))
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        chunks = get_speech_timestamps(
            samples, VadOptions(threshold=0.45, min_silence_duration_ms=400, speech_pad_ms=250)
        )
    except Exception:
        chunks = None

    if not chunks:
        segments, _ = engine.transcribe(
            samples, language=lang, task="transcribe", vad_filter=True,
            word_timestamps=True, temperature=0, beam_size=5, **kwargs
        )
        rows = []
        next_update = monotonic() + 20
        for segment in segments:
            if monotonic() >= next_update:
                percent = min(99, round(segment.end * sr * 100 / total_samples))
                progress(f"{source} · 已处理 {percent}%")
                next_update = monotonic() + 20
            text = segment.text.strip()
            if text:
                ws = getattr(segment, "words", None) or []
                st = ws[0].start if ws else segment.start
                en = ws[-1].end if ws else segment.end
                if en > st:
                    rows.append(Cue(len(rows) + 1, round(st * 1000), round(en * 1000),
                                    text, text if lang == "ja" else dialogue_text(text), False))
        del segments
        return rows

    max_gap = int(1.2 * sr)
    islands = []
    for ch in chunks:
        s, e = int(ch["start"]), int(ch["end"])
        if islands and s - islands[-1][1] <= max_gap:
            islands[-1] = (islands[-1][0], max(islands[-1][1], e))
        else:
            islands.append((s, e))

    pad = np.zeros(max_gap, dtype=np.float32)
    pieces = []
    spans = []  # (packed_start_s, packed_end_s, orig_start_s, orig_end_s)
    cursor = 0
    for idx, (s, e) in enumerate(islands):
        if idx > 0:
            pieces.append(pad)
            cursor += len(pad)
        seg_audio = np.array(samples[s:e], dtype=np.float32)
        pieces.append(seg_audio)
        spans.append((cursor / sr, (cursor + len(seg_audio)) / sr, s / sr, e / sr))
        cursor += len(seg_audio)

    packed = np.concatenate(pieces)
    del pieces

    def map_range(ps, pe):
        best = spans[0]
        best_ov = -1.0
        for sp in spans:
            ov = min(pe, sp[1]) - max(ps, sp[0])
            if ov > best_ov:
                best_ov = ov
                best = sp
        sp_s, sp_e, or_s, _ = best
        cs = max(sp_s, min(sp_e, ps))
        ce = max(cs, min(sp_e, pe))
        return or_s + (cs - sp_s), or_s + (ce - sp_s)

    segments, _ = engine.transcribe(
        packed, language=lang, task="transcribe", vad_filter=False,
        word_timestamps=True, temperature=0, beam_size=5, **kwargs
    )
    rows = []
    next_update = monotonic() + 20
    for segment in segments:
        ws = getattr(segment, "words", None) or []
        ps = ws[0].start if ws else segment.start
        pe = ws[-1].end if ws else segment.end
        os_t, oe_t = map_range(ps, pe)
        if monotonic() >= next_update:
            percent = min(99, round(oe_t * sr * 100 / total_samples))
            progress(f"{source} · 已处理 {percent}%")
            next_update = monotonic() + 20
        text = segment.text.strip()
        if text and oe_t > os_t:
            rows.append(Cue(len(rows) + 1, round(os_t * 1000), round(oe_t * 1000),
                            text, text if lang == "ja" else dialogue_text(text), False))
    del segments
    del packed
    return rows
