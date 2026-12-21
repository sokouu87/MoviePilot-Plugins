"""字幕行与时间码由本地处理，翻译模型只返回按编号对齐的中文。"""
import codecs
import ctypes
import errno
import html
import io
import json
import os
import re
import sys
import tempfile
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path

MAX_SUBTITLE = 12 * 1024 * 1024
TEXT_EXTS = {".srt", ".ass", ".ssa"}
TIME = re.compile(r"(\d{1,3}):([0-5]\d):([0-5]\d)[,.](\d{1,3})")
PREFIX = re.compile(r"^(\s*[-–—]?\s*)(?:[A-Z][A-Z0-9 .’'\-]{0,28}):\s+")
QUOTED_TUNE = r'''(?:["“][^"“”]+["”]|‘[^‘]+’|'[^']+(?:'\w+)*')'''
MUSIC_CREDIT = re.compile(QUOTED_TUNE + r'''\s+(?:(?i:by)\s+(?:the\s+)?[A-Z0-9]\S*.*|(?i:continues?|playing|plays?|fades?|ends?|starts?)\b.*|(?i:ringtone (?:playing|plays|rings)))''')
WHISTLED_TUNE = re.compile(r"(?:[A-Z][\w’'-]*\s+){1,2}(?:whistling|whistles)\s+" + QUOTED_TUNE)
# 未知风格的配乐描述交给模型结合上下文判别。完整歌词、引语和有主语的句子仍走正文。
POSSIBLE_SCORE = re.compile(r"(?:[a-z-]+,?\s+){1,5}(?:music|score|theme|song)\s+"
                            r"(?:playing|plays|starts|continues|ends|fades)(?: playing| in| out)?", re.I)
LYRIC_CLAUSE = re.compile(r"\b(?:when|where|while|until|if|as|let|the|a|this|that|my|your|our|his|her|their|"
                         r"i|we|you|he|she|they|never|don't)\b", re.I)
SCORE_CUE = re.compile(r"(?:(?:soft|dramatic|melancholy|mysterious|tense|emotional|somber|suspenseful|"
                       r"ethereal|intriguing|eerie|ominous|intense|peaceful|instrumental|background|"
                       r"hopeful|bright|slow|muffled|orchestral|string|advertisement),?\s+)*"
                       r"(?:music|song)(?:\s+(?:plays?|playing|builds?|building|continues?(?: playing)?|"
                       r"ends?|fades?(?: (?:in|out))?))?(?: in (?:the )?distance| with lyrics in [A-Za-z-]+)?", re.I)
ANNOTATION = re.compile(r"\[([^\[\]]{1,240})\]|\(([^()]{1,240})\)")
# 保留引语、歌词、直接对白和屏幕文字；其它中括号仍须有声音描述的证据。
CAPTION_TEXT = re.compile(r'''[:!?♪♫“”"]|^['‘].+['’]$|\b(?:i|we|you|me|my|our|your|sign|reads|caption|text|subtitle|lyrics)\b|^(?:no|do not|keep|warning|caution|notice|please)\b''', re.I)
SOUND_EVENT = re.compile(
    r"\b(?:music|theme|score|song|sfx|silence|applause|laughter|footsteps?|gunshots?|sirens?|"
    r"vocali[sz]ations?|voices?|chatter(?:ing)?|breaths?|static|thunder|wind|ahem|"
    r"huff(?:s|ing)?|yelp(?:s|ing)?|meow(?:s|ing)?|growl(?:s|ing)?|cluck(?:s|ing)?|"
    r"crunch(?:es|ing)?|thudding|grunting|panting|groans?|snoring|scoffs?|sizzling|squelching|"
    r"(?:bang|beep|bleep|blow|buzz|chant|cheer|chew|chuckl?e?|click|cough|crash|creak|cry|gasp|"
    r"grunt|hiss|honk|hum|knock|laugh|moan|mumbl?e?|murmur|mutter|pant|ring|rumbl?e?|rustl?e?|"
    r"scream|screech|shout|shriek|sigh|slam|sniff|sob|speak|splutter|squeak|stammer|thud|wail|"
    r"weep|whimper|whirr?|whisper|whistl?e?|yawn|yell)(?:s|es|ing|ed)?|inaudible|indistinct)\b", re.I)
KANA = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\uff66-\uff9d]")
JA_BRACKETS = re.compile(r"\[([^\[\]]+)\]|［([^［］]+)］|【([^【】]+)】|（([^（）]+)）|\(([^()]+)\)")
JA_SOUND = re.compile(
    r"(?:BGM|SE|無音|沈黙|雑音|拍手|笑い(?:声)?|ため息|溜め息|音楽(?:が流れる)?|"
    r"(?:[\w・ ]{1,30}の)?(?:音|物音|足音|銃声|悲鳴|話し声|着信音|ベル|チャイム|ノック|咳|息遣い)"
    r"(?:が(?:する|聞こえる|鳴る|響く))?)[。！!…]*", re.I)
TAG = re.compile(r"</?(?:i|b|u|font|span|br)(?:\s[^<>]*)?\s*/?>", re.I)
EFFECT = re.compile(r"\{[^{}]*\\[^{}]*\}")
HEADER = Path(__file__).with_name("styles.ass").read_text(encoding="utf-8-sig").rstrip()


@dataclass(frozen=True)
class Cue:
    id: int
    start: int
    end: int
    raw: str
    en: str
    italic: bool
    source_language: str = "en"
    source_lines: tuple[str, ...] = ()

    @property
    def duration(self):
        return round(max(self.end - self.start, 0) / 1000, 1)

    def for_language(self, source_language):
        if source_language == self.source_language:
            return self
        if source_language == "ja":
            clean = html.unescape(TAG.sub("", self.raw))
            spoken = JA_BRACKETS.sub(lambda m: " " if japanese_sound(m) else m[0], clean)
            spoken = spoken.strip()
            if not spoken.strip("-–— ♪♫") or JA_BRACKETS.fullmatch(spoken.strip("-–— ")):
                spoken = ""
            return replace(self, en=" ".join(spoken.split()), source_language=source_language)
        return replace(self, en=dialogue_text(self.raw), source_language=source_language)

    @property
    def uncertain_text(self):
        if self.source_language == "ja":
            if self.en:
                return ""
            clean = html.unescape(TAG.sub("", self.raw)).strip(" \t\r\n-–—")
            unknown = JA_BRACKETS.sub(lambda m: " " if japanese_sound(m) else m[0], clean).strip()
            return " ".join(unknown.split()) if JA_BRACKETS.fullmatch(unknown) else ""
        if self.source_language != "en" or self.en:
            return ""
        raw = html.unescape(EFFECT.sub("", TAG.sub("", self.raw)))
        if ANNOTATION.sub("", raw).strip(" \t\r\n-–—.,:;!?…[]()"):
            return ""
        return " ".join(" ".join(match[0].split()) for match in ANNOTATION.finditer(raw)
                        if bracket_kind(match[1] or match[2]) == "unknown")

    def prompt_line(self):
        suffix = "source" if self.source_language == "ja" else "en"
        row = {"id": self.id, "duration_sec": self.duration, f"raw_{suffix}": self.raw, "sdh_only": not self.en}
        uncertain = self.uncertain_text
        if uncertain:
            row.update(sdh_only=None, bracket_text=uncertain)
        if self.en and self.en != self.raw:
            row[f"dialogue_{suffix}"] = self.en
        return row


def japanese_sound(match):
    body = next(part for part in match.groups() if part is not None)
    return JA_SOUND.fullmatch(" ".join(body.split()))


def bracket_kind(body):
    body = " ".join(body.split())
    credit = body.lstrip("♪♫ ")
    if (SCORE_CUE.fullmatch(credit)
            or (MUSIC_CREDIT.fullmatch(credit) and not any(mark in credit for mark in "♪♫"))
            or (body.startswith(("♪", "♫")) and WHISTLED_TUNE.fullmatch(credit))):
        return "sound"
    if body.startswith(("♪", "♫")) and POSSIBLE_SCORE.fullmatch(credit) and not LYRIC_CLAUSE.search(credit):
        return "unknown"
    stripped_music = body.strip("♪♫ ").strip()
    if (("♪" in body or "♫" in body) and stripped_music and len(stripped_music.split()) <= 2
            and (stripped_music.islower() or stripped_music.isupper()) and not LYRIC_CLAUSE.search(stripped_music)
            and not re.search(r"[:!?\u201c\u201d\x22\x27\u2018\u2019]", stripped_music)):
        return "unknown"
    if CAPTION_TEXT.search(body):
        return "text"
    if SOUND_EVENT.search(body):
        return "sound"
    if body.isupper():
        return "unknown"
    words = body.split()
    title = len(words) > 1 and all(w[:1].isupper() or w in {"a", "an", "the", "at", "in", "of", "and", "to", "for"}
                                   for w in words)
    return "text" if title else "unknown"


def dialogue_text(raw):
    clean = html.unescape(EFFECT.sub("", TAG.sub("", raw)))
    surrounding = ANNOTATION.sub("", clean).strip(" \t\r\n-–—")

    def spoken(match):
        kind = bracket_kind(match[1] or match[2])
        if kind == "text" or (match[2] and kind == "unknown" and surrounding):
            return match[0]
        return " "

    clean = ANNOTATION.sub(spoken, clean)
    clean = " ".join(PREFIX.sub(r"\1", line).strip() for line in clean.splitlines())
    clean = " ".join(clean.split())
    if ANNOTATION.search(raw) and not clean.strip("-–— ♪♫.,:;!?…[]()"):
        return ""
    return clean if clean.strip("-–— ♪♫") else ""


def decode(data, *, source_language="en"):
    if len(data) > MAX_SUBTITLE:
        raise ValueError("字幕文件超过 12 MiB")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16")
    encodings = ("utf-8-sig", "cp932", "gb18030", "cp1252") if source_language == "ja" else (
        "utf-8-sig", "gb18030", "cp1252"
    )
    for encoding in encodings:
        try:
            result = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\0" in result:
            break
        return result
    raise ValueError("字幕文本编码无法识别")


def milliseconds(value):
    match = TIME.fullmatch(value.strip())
    if not match:
        raise ValueError("字幕时间码无效")
    h, m, s, frac = match.groups()
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(frac.ljust(3, "0"))


def parse(data, extension, *, source_language="en"):
    text = decode(data, source_language=source_language).replace("\r\n", "\n").replace("\r", "\n").strip()
    rows = []

    def add(start, end, raw, italic=False, source_lines=()):
        start, end = milliseconds(start), milliseconds(end)
        if end < start:
            raise ValueError(f"第 {len(rows) + 1} 轴结束时间早于开始时间")
        raw = raw.strip()
        italic = italic or bool(re.fullmatch(r"<i\b[^>]*>(?:(?!</?i\b).)*</i>", raw, re.I | re.S))
        cue = Cue(len(rows) + 1, start, end, raw, dialogue_text(raw), italic, source_lines=source_lines)
        rows.append(cue.for_language(source_language))

    if extension.lower() == ".srt":
        for block in re.split(r"\n[ \t]*\n+", text):
            lines = block.splitlines()
            if lines and lines[0].strip().isdigit():
                lines = lines[1:]
            if len(lines) < 2 or "-->" not in lines[0]:
                raise ValueError(f"第 {len(rows) + 1} 段缺少有效的 SRT 时间轴或正文")
            start, end = lines[0].split("-->", 1)
            add(start, end.strip().split(" ", 1)[0], "\n".join(lines[1:]))
    elif extension.lower() in (".ass", ".ssa"):
        fields = ["layer", "start", "end", "style", "name", "marginl", "marginr", "marginv", "effect", "text"]
        events = False
        for line in text.splitlines():
            label = line.strip().lower()
            if label.startswith("["):
                events = label == "[events]"
            elif events and label.startswith("format:"):
                fields = [key.strip().lower() for key in line.split(":", 1)[1].split(",")]
            elif events and label.startswith("dialogue:"):
                row = dict(zip(fields, line.split(":", 1)[1].split(",", len(fields) - 1)))
                if not {"start", "end", "text"} <= row.keys():
                    raise ValueError("ASS 事件缺少时间码或文本")
                raw = row["text"].strip()
                italic = bool(re.fullmatch(r"\{\\i1\}(?:(?!\{\\i0\}).)*(?:\{\\i0\})?", raw, re.S))
                raw = re.sub(r"\{[^{}]*\}", "", raw).replace(r"\h", " ")
                source_lines = tuple(re.split(r"\\[Nn]", raw))
                add(row["start"], row["end"], " ".join(source_lines), italic, source_lines)
    else:
        raise ValueError("请选择 SRT、ASS 或 SSA 字幕")
    if not rows:
        raise ValueError("字幕里没有可读的时间轴")
    return rows


def ass_time(cs):
    h, rest = divmod(cs, 360000)
    m, rest = divmod(rest, 6000)
    s, c = divmod(rest, 100)
    return f"{h}:{m:02}:{s:02}.{c:02}"


def srt_time(ms):
    s, milli = divmod(ms, 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02}:{m:02}:{s:02},{milli:03}"


def ass_text(value):
    return " ".join(value.splitlines()).translate(str.maketrans({"{": "｛", "}": "｝", "\\": "＼"}))


def render(cues, items, *, show_original=True, source_language=None):
    ass, srt = [HEADER], []
    for cue in cues:
        item = items[cue.id]
        if item["type"] == "sdh_drop":
            continue
        start = (cue.start + 5) // 10
        end = max((cue.end + 5) // 10, start + 1)
        interval = f"{ass_time(start)},{ass_time(end)}"
        zh = item["zh"] if show_original else " ".join(item["zh"].splitlines())
        if show_original and source_language is not None:
            cue = cue.for_language(source_language)
        original = (cue.en or cue.uncertain_text) if show_original else ""
        if item["type"] == "dialogue":
            style = "Default"
            italic = r"{\i1}" if cue.italic else ""
            body = r"{\b500}" + ass_text(zh)
            plain = html.escape(zh, quote=False)
            if original:
                body += r"\N{\rEng}" + italic + ass_text(original)
                plain += "\n" + html.escape(original, quote=False)
        else:
            style = "Sign" if item["type"] == "sign" else "Default"
            plain = f"【{zh}】"
            body = (r"{\b500}" if style == "Default" else "") + ass_text(plain)
            plain = html.escape(plain, quote=False)
            if item["type"] == "sign" and original:
                body += r"\N{\rEng}" + ass_text(original)
                plain += "\n" + html.escape(original, quote=False)
        ass.append(f"Dialogue: 0,{interval},{style},,0,0,0,,{body}")
        if item["note"]:
            ass.append(f"Dialogue: 1,{interval},Note,,0,0,0,,注：{ass_text(item['note'])}")
            if not show_original:
                plain += "（注：" + html.escape(" ".join(item["note"].splitlines()), quote=False) + "）"
        srt.append(f"{len(srt)+1}\n{srt_time(cue.start)} --> {srt_time(max(cue.end, cue.start+1))}\n{plain}")
    if not srt:
        raise ValueError("全部时间轴都被归为可丢弃音效，请核对源字幕")
    return (("\n".join(ass) + "\n").encode("utf-8-sig"),
            ("\n\n".join(srt) + "\n").encode("utf-8-sig"))


def write_file(path, data, *, replace=False, mode=None):
    """同目录暂存。手动字幕和译稿永远使用原子的不覆盖发布。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".subtitle-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            if mode is not None and os.name != "nt":
                os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        if replace:
            os.replace(name, path)
        elif os.name == "nt":
            os.rename(name, path)
        else:
            try:
                os.link(name, path)
            except OSError as exc:
                if exc.errno not in (errno.ENOTSUP, errno.EPERM, errno.EACCES, errno.EXDEV) or not sys.platform.startswith("linux"):
                    raise
                # 部分云盘挂载不支持硬链接，但实现了不覆盖的 renameat2。
                rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
                if rename is None:
                    raise
                if rename(-100, os.fsencode(name), -100, os.fsencode(path), 1):
                    number = ctypes.get_errno()
                    raise OSError(number, os.strerror(number), str(path))
    finally:
        Path(name).unlink(missing_ok=True)


def save_json(path, value):
    write_file(path, json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"), replace=True)


def upload_member(filename, data, member=""):
    ext = Path(filename).suffix.lower()
    if ext != ".zip":
        return ext, data
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        options = [x for x in archive.infolist() if not x.is_dir() and Path(x.filename).suffix.lower() in TEXT_EXTS
                   and not any(p.startswith((".", "__MACOSX")) for p in x.filename.split("/"))]
        if len(options) > 500 or not options:
            raise ValueError("压缩包中没有可选的文本字幕，或成员过多")
        names = [x.filename for x in options]
        if len(set(names)) != len(names):
            raise ValueError("压缩包内有重名字幕，请先在本地解压")
        if not member and len(options) > 1:
            return "", names
        info = next((x for x in options if x.filename == member), None) if member else options[0]
        if not info or info.flag_bits & 1 or info.file_size > MAX_SUBTITLE:
            raise ValueError("成员不存在、已加密或超过 12 MiB")
        with archive.open(info) as stream:
            return Path(info.filename).suffix.lower(), stream.read(MAX_SUBTITLE + 1)
