"""按原声证据选择 AI 成品的语言。"""
from pathlib import Path
import re
from xml.etree import ElementTree

from .media import DUBBED_AUDIO, JAPANESE, JAPANESE_LIMITED, LIMITED, ORIGINAL_AUDIO, language

_KANA = re.compile(r"[\u3040-\u309f\u30a0-\u30ff]")
_JAPAN_COUNTRY = {"japan", "jp", "jpn", "日本"}


def _role(value):
    value = re.split(r"[-_]", str(value or "").strip().casefold(), maxsplit=1)[0]
    if value in {"en", "eng", "english", "英语", "英文"}:
        return "zh-en"
    if value in {"ja", "jpn", "japanese", "日语", "日文", "日本語"}:
        return "zh-ja"
    if value in {"", "und", "unknown", "mul", "zxx", "none", "未知"}:
        return None
    return "zh-Hans"


def _nfo_roots(video, episodic):
    candidates = [video.with_suffix(".nfo")]
    if episodic:
        show = video.parent
        if re.fullmatch(r"(?:season[ ._-]*\d+|specials)", show.name, re.I):
            show = show.parent
        candidates.append(show / "tvshow.nfo")
    else:
        candidates.append(video.parent / "movie.nfo")
    roots = []
    for path in candidates:
        try:
            with path.open("rb") as stream:
                roots.append(ElementTree.fromstring(stream.read(1024 * 1024)))
        except (OSError, ElementTree.ParseError):
            continue
    return roots


def _nfo_language(video, episodic):
    for root in _nfo_roots(video, episodic):
        for tag in ("original_language", "originallanguage", "originalLanguage"):
            declared = (root.findtext(tag) or "").strip()
            if declared:
                return declared
    return None


def _nfo_inferred_language(video, episodic, audio_roles):
    for root in _nfo_roots(video, episodic):
        orig_title = (root.findtext("originaltitle") or "").strip()
        if orig_title and _KANA.search(orig_title):
            return "ja"
        countries = [(el.text or "").strip().casefold() for el in root.findall("country") if (el.text or "").strip()]
        if countries and all(c in _JAPAN_COUNTRY for c in countries):
            if not audio_roles or "zh-ja" in audio_roles:
                return "ja"
    return None


def _has_japanese_subtitle(streams):
    for track in streams or ():
        if track.get("codec_type") != "subtitle":
            continue
        disp = track.get("disposition") or {}
        if disp.get("forced") or disp.get("comment"):
            continue
        title = (track.get("tags") or {}).get("title") or ""
        if LIMITED.search(title) or JAPANESE_LIMITED.search(title):
            continue
        if language(track) in JAPANESE:
            return True
    return False


def output_language(video, meta, streams, source=""):
    translated = re.match(r"^Whisper (.+?)转英文", source)
    if translated:
        return _role(translated[1]) or "zh-Hans"
    if source.startswith("Whisper 日语听写"):
        return "zh-ja"

    tracks = [track for track in streams or () if track.get("codec_type") == "audio"]
    audio = []
    for track in tracks:
        disp = track.get("disposition") or {}
        title = (track.get("tags") or {}).get("title") or ""
        if disp.get("comment") or LIMITED.search(title):
            continue
        audio.append((
            disp,
            _role(language(track)),
            bool(disp.get("original") or ORIGINAL_AUDIO.search(title)),
            bool(disp.get("dub") or DUBBED_AUDIO.search(title)),
        ))

    original = {role for _, role, is_orig, _ in audio if is_orig}
    if len(original) == 1 and None not in original:
        return next(iter(original))

    video = Path(video)
    meta = meta or {}
    declared = meta.get("original_language")
    role = _role(declared)
    if role:
        return role

    episodic = meta.get("episode") is not None or bool(re.search(r"(?i)s\d+e\d+", video.stem))
    nfo_language = _nfo_language(video, episodic)
    role = _role(nfo_language)
    if role:
        return role

    audio_roles = {r for _, r, _, _ in audio if r}
    inferred = _nfo_inferred_language(video, episodic, audio_roles)
    role = _role(inferred)
    if role:
        return role

    if source == "Whisper 英文听写":
        return "zh-en"

    if not tracks and not declared and not nfo_language and not inferred:
        # STRM 可能没有可探测音轨。只认用户明确上传为日文原稿的那一份。
        for ext in (".srt", ".ass", ".ssa"):
            manuscript = video.with_name(video.stem + ".jpn.manual" + ext)
            if manuscript.is_file() and not manuscript.is_symlink():
                return "zh-ja"
        # 旧任务缺少音轨和原语信息时继续兼容已有的中英成品。
        return "zh-en"
    if original:
        return "zh-Hans"

    non_dub = [(disp, r) for disp, r, _, is_dub in audio if not is_dub]
    candidates = [r for disp, r in non_dub if disp.get("default")] or [r for _, r in non_dub]
    if candidates and candidates[0] and len(set(candidates)) == 1:
        return candidates[0]
    # 双音轨/多音轨（如 Netflix 日英双语）无唯一 default 标记时：若首条非配音音轨为日语且片源含正规日文字幕，优先判定中日双语
    if non_dub and non_dub[0][1] == "zh-ja" and _has_japanese_subtitle(streams):
        return "zh-ja"
    return "zh-Hans"
