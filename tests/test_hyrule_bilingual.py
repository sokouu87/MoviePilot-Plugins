import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

module = types.ModuleType("hyrule_bilingual_test")
module.__path__ = [str(Path(__file__).resolve().parents[1] / "plugins.v3" / "subtitlemanualupload")]
sys.modules[module.__name__] = module
from hyrule_bilingual_test.bilingual import combine
from hyrule_bilingual_test import media
from hyrule_bilingual_test.media import embedded_chinese
from hyrule_bilingual_test.studio import EMPTY, Studio
from hyrule_bilingual_test.subtitles import Cue, parse, render


def test_simplify_pairs_matches_ordered_replacement_without_crossing_cues():
    from hyrule_bilingual_test import tongwen

    phrases, table = tongwen.dictionaries()
    assert all("\0" not in key + value for key, value in phrases)
    assert "\0".translate(table) == "\0" and all("\0" not in v for v in table.values())
    lines = ["", "檔", "案", "檔案", "阿聯絡", "﹁﹂", "換\n行", "😀", "PN ", "接面"]
    lines.extend(text for key, value in phrases for text in (key, value, key + value))
    lines.extend(["", "含\0分隔", "檔案", ""])
    expected = []
    for i, text in enumerate(lines):
        for key, value in phrases:
            text = text.replace(key, value)
        expected.append((i, text.translate(table)))
    assert list(tongwen.simplify_pairs(enumerate(lines))) == expected
    assert list(tongwen.simplify_pairs(iter(()))) == []


def test_simplification_sees_words_created_by_an_earlier_replacement():
    from hyrule_bilingual_test.tongwen import simplify_pairs

    # 檔案 → 文件 → 文档，第二个词不在原文里。
    lines = [""] + ["檔案"] * 100 + [""]
    expected = [""] + ["文档"] * 100 + [""]
    assert list(simplify_pairs(enumerate(lines))) == list(enumerate(expected))
    assert list(simplify_pairs([(0, "")])) == [(0, "")]
    assert list(simplify_pairs([(1, "巨量資料叢集")])) == [(1, "大数据集群")]
    part = "a" * 33000
    assert list(simplify_pairs([(1, part + "檔"), (2, "案" + part)])) == [
        (1, part + "档"), (2, "案" + part)
    ]
    long = "x" * 65536
    assert list(simplify_pairs([(1, "檔"), (2, long + "檔案"), (3, "案")])) == [
        (1, "档"), (2, long + "文档"), (3, "案")
    ]


def test_converted_dialogue_deduplicates_overlaps_and_ignores_invalid_spans():
    from hyrule_bilingual_test.bilingual import chinese_only
    from hyrule_bilingual_test.timing import unique_dialogue

    first = cue(1, 0, 900, "今天把這個檔案交還給我")
    overlapping = cue(2, 50, 850, "今天把这个文档交还给我")
    invalid = cue(3, 900, 900, overlapping.en)
    rows, items = chinese_only([first, overlapping], "hant")
    assert [row.id for row in rows] == [1]
    assert items[1]["zh"] == overlapping.en
    assert unique_dialogue(iter([first, invalid]), True) == {overlapping.en: first}
    assert unique_dialogue([first, overlapping], True) == {}
    assert chinese_only([first], "hans")[1][1]["zh"] == first.en
    ja = cue(4, 1000, 1900, "明日はここで待っています")
    assert unique_dialogue([ja], True, japanese=True) == {ja.en: ja}
    en = cue(5, 2000, 2900, "Where did the 3 keys go?")
    assert unique_dialogue([first, en], False) == {"where did the 3 keys go": en}


def cue(number, start, end, text):
    return Cue(number, start, end, text, text, False)


def english_track(index, title, **flags):
    return {"codec_type": "subtitle", "codec_name": "subrip", "index": index,
            "tags": {"language": "eng", "title": title}, "disposition": flags}


def test_rerun_prefers_sdh_that_covers_english_dialogue(tmp_path, monkeypatch):
    movie = tmp_path / "Mixed Languages.mkv"
    movie.touch()
    partial = b"1\n00:00:01,000 --> 00:00:02,400\nWe are back.\n"
    complete = partial + (b"\n2\n00:00:08,000 --> 00:00:09,600\n[sighs] You can stay.\n"
                          b"\n3\n00:00:10,000 --> 00:00:11,000\n[wind blowing]\n")
    movie.with_suffix(".eng.srt").write_bytes(partial)
    streams = [english_track(2, "English", default=1), english_track(3, "English [SDH]"),
               english_track(4, "English (foreign dialogue only)"),
               english_track(5, "English", forced=1), english_track(6, "English Commentary")]
    monkeypatch.setattr("hyrule_bilingual_test.studio.probe_streams", lambda _: streams)

    def read_tracks(_, eligible, *, deadline):
        assert [track["index"] for track in eligible] == [2, 3]
        return [(eligible[0], parse(partial, ".srt")), (eligible[1], parse(complete, ".srt"))]

    monkeypatch.setattr(media, "extract_english_tracks", read_tracks)

    def translate(cues, *args, **kwargs):
        assert [line.en for line in cues] == ["We are back.", "You can stay.", ""]
        return ({line.id: {"type": "dialogue" if line.en else "sdh_drop",
                           "zh": {1: "我们回来了", 2: "你可以留下", 3: ""}[line.id], "note": ""}
                 for line in cues}, EMPTY, {})

    monkeypatch.setattr("hyrule_bilingual_test.studio.translate", translate)
    studio = Studio(tmp_path, {"model": "test", "effort": "low", "whisper": ""}, "local")
    old = studio.submit(studio.register(movie), automatic=True)
    original = movie.with_suffix(".zh-en.ai.srt")
    original.write_bytes(partial)
    with studio.db() as db:
        db.execute("UPDATE job SET state='done' WHERE id=?", (old,))
    new = studio.manage("restart", [old])["new_jobs"][0]
    with studio.db() as db:
        db.execute("UPDATE job SET state='running' WHERE id=?", (new,))
        job = db.execute("SELECT * FROM job WHERE id=?", (new,)).fetchone()
    state, _, report = studio.run_job(job)
    assert state == "done" and report["source"] == "内封英文轨 #3（SDH）"
    result = movie.with_suffix(f".r{new}.zh-en.ai.srt")
    assert "00:00:08,000 --> 00:00:09,600\n你可以留下\nYou can stay." in result.read_text(encoding="utf-8-sig")
    assert original.read_bytes() == partial


def test_sdh_sound_cues_and_timing_jitter_do_not_outrank_plain_dialogue(tmp_path, monkeypatch):
    movie = tmp_path / "movie.mkv"
    plain = b"1\n00:00:01,000 --> 00:00:02,500\nYou can stay.\n"
    sdh = (b"1\n00:00:01,100 --> 00:00:02,800\n[sighs] You can stay.\n\n"
           b"2\n00:02:18,000 --> 00:02:22,600\n[wind blowing]\n")
    movie.with_suffix(".eng.sdh.srt").write_bytes(sdh)
    monkeypatch.setattr(media, "extract_track", lambda *args, **kwargs: parse(plain, ".srt"))
    assert media.english_subtitles(movie, [english_track(2, "English")])[1] == "内封英文轨 #2"
    assert media.english_subtitles(movie, [])[1].endswith(".eng.sdh.srt")


def test_prefers_simplified_and_ignores_limited_tracks():
    def track(index, title, **flags):
        return {"codec_type": "subtitle", "codec_name": "subrip", "index": index,
                "tags": {"language": "chi", "title": title}, "disposition": flags}

    streams = [track(2, "Simplified", forced=1), track(3, "Traditional"), track(4, "Simplified")]
    with patch("hyrule_bilingual_test.media.extract_track", return_value=[cue(1, 0, 1000, "这是字幕")]) as read:
        assert embedded_chinese(Path("test.mkv"), streams)[1:] == ("hans", "内封简中轨 #4")
    assert read.call_args.args[1]["index"] == 4


def test_existing_tracks_keep_chinese_timing_and_convert_traditional(tmp_path):
    zh = [cue(1, 1000, 3000, "<i>這是繁體中文</i>"), cue(2, 3010, 4100, "謝謝")]
    en = [cue(1, 1040, 2950, "This is Chinese."), cue(2, 3000, 4130, "Thank you.")]

    def unexpected(*args):
        pytest.fail("对齐的已有英文无需调用模型")

    rows, items, stats = combine(zh, "hant", en, {}, unexpected, tmp_path / "cache",
                                 model="test", progress=unexpected)
    assert [(row.start, row.end, row.en) for row in rows] == [(1000, 3000, "This is Chinese."), (3010, 4100, "Thank you.")]
    assert [item["zh"] for item in items.values()] == ["这是繁体中文", "谢谢"]
    assert stats == {"existing_english": 2, "generated_english": 0}
    ass, srt = render(rows, items)
    assert "这是繁体中文" in ass.decode()
    assert "谢谢\nThank you." in srt.decode()


def test_japanese_pair_reuses_the_track_after_chinese_conversion(tmp_path):
    from hyrule_bilingual_test.bilingual import combine_japanese

    zh = [cue(1, 100, 900, "這是檔案"), cue(2, 200, 800, "这是文档")]
    ja = [cue(3, 110, 920, "これはファイルです")]

    def unexpected(*args):
        pytest.fail("对齐的已有日文无需调用模型")

    rows, items, _ = combine_japanese(zh, "hant", ja, {}, unexpected, tmp_path / "cache",
                                      model="test", progress=unexpected)
    assert [(c.start, c.end, c.en, items[c.id]["zh"]) for c in rows] == [(100, 900, ja[0].en, "这是文档")]


def test_only_missing_english_calls_model_and_reuses_checkpoint(tmp_path):
    zh = [cue(1, 1000, 3000, "这是字幕"), cue(2, 4000, 5100, "谢谢")]
    en = [cue(1, 1020, 2950, "These are subtitles.")]
    requests = []

    def ask(stage, instruction, data, schema, search):
        requests.append(data)
        return {"items": [{"id": 2, "en": "Thanks."}]}, []

    args = (zh, "hans", en, {}, ask, tmp_path / "english-checkpoint.json")
    for _ in range(2):
        rows, _, stats = combine(*args, model="test", progress=lambda _: None)
        assert [c.en for c in rows] == ["These are subtitles.", "Thanks."]
        assert stats == {"existing_english": 1, "generated_english": 1}
    assert len(requests) == 1
    assert [row["id"] for row in requests[0]["translate"]] == [2]


def test_failed_job_becomes_done_only_after_dual_outputs(tmp_path):
    movie = tmp_path / "片源 S01E12.mkv"
    movie.touch()
    studio = Studio(tmp_path, {"model": "test", "effort": "high", "whisper": ""}, "local")
    key = studio.register(movie)
    number = studio.submit(key)
    with studio.db() as db:
        db.execute("UPDATE job SET state='failed',detail='没有英文字幕' WHERE id=?", (number,))
    studio.retry(number)
    cn = [cue(1, 1000, 3000, "谢谢")]
    with (patch("hyrule_bilingual_test.studio.probe_streams", return_value=[]),
          patch("hyrule_bilingual_test.studio.embedded_chinese", return_value=(cn, "hans", "内封简中轨 #5")),
          patch.object(studio, "ask", return_value=({"items": [{"id": 1, "en": "Thank you."}]}, []))):
        studio.current_job = number
        with studio.db() as db:
            db.execute("UPDATE job SET state='running' WHERE id=?", (number,))
            job = db.execute("SELECT * FROM job WHERE id=?", (number,)).fetchone()
        result, _, report = studio.run_job(job)
    assert result == "done" and report["generated_english"] == 1
    srt = movie.with_suffix(".zh-en.ai.srt").read_text(encoding="utf-8-sig")
    assert "00:00:01,000 --> 00:00:03,000\n谢谢\nThank you." in srt
    assert movie.with_suffix(".zh-en.ai.ass").is_file()
