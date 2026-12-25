"""沿用海拉姆字幕大师的同文堂繁简词表。"""
import json
from functools import lru_cache
from pathlib import Path

DICTIONARIES = Path(__file__).with_name("resources") / "tongwen"


@lru_cache(maxsize=1)
def dictionaries():
    phrases = json.loads((DICTIONARIES / "t2s-phrase.min.json").read_text(encoding="utf-8"))
    characters = json.loads((DICTIONARIES / "t2s-char.min.json").read_text(encoding="utf-8"))
    return sorted(phrases.items(), key=lambda item: len(item[0]), reverse=True), str.maketrans(characters)


def traditional_to_simplified(text):
    phrases, characters = dictionaries()
    available = set(text) if 256 <= len(text) <= 65536 else None
    for source, target in phrases:
        if available is not None and not available.issuperset(source):
            continue
        if source in text:
            text = text.replace(source, target)
            if available is not None:
                available.update(target)  # Earlier replacements can create later matches.
    return text.translate(characters)


def simplify_pairs(pairs):
    """按批转换对白。词表不含 NUL，词组不会跨过相邻字幕的边界。"""
    def converted_pairs():
        converted = traditional_to_simplified("\0".join(lines))
        return zip(cues, converted.split("\0"), strict=True)

    cues, lines, size = [], [], 0
    for cue, line in pairs:
        separate = "\0" in line or len(line) > 65536
        if lines and (separate or len(lines) == 512 or size + len(line) > 65536):
            yield from converted_pairs()
            cues, lines, size = [], [], 0
        if separate:
            yield cue, traditional_to_simplified(line)
        else:
            cues.append(cue)
            lines.append(line)
            size += len(line) + 1
    if lines:
        yield from converted_pairs()
