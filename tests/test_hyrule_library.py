"""统一搜索、原盘归组和字幕写入路径回归。"""

import sys
import types
from pathlib import Path

import pytest

module = types.ModuleType("hyrule_library_test")
module.__path__ = [str(Path(__file__).resolve().parents[1] / "plugins.v3" / "subtitlemanualupload")]
sys.modules[module.__name__] = module
from hyrule_library_test import disc, inventory, library
from hyrule_library_test.media import metadata
from hyrule_library_test.studio import Studio

SRT = b"1\n00:00:00,000 --> 00:00:02,000\nSample.\n"
VIDEO = {"Type": "Video"}


def playlist(clip, language):
    def word(n, size=2):
        return n.to_bytes(size, "big")
    entries = b"\x03\x01\x12\x00\x04\x90" + language
    table = b"\0\0" + bytes([0, 0, 1, 0, 0, 0, 0, 0]) + b"\0" * 4 + entries
    item = clip + b"M2TS\0\x01\0" + word(0, 4) + word(45000 * 1200, 4) + b"\0" * 12 + word(len(table)) + table
    body = b"\0\0" + word(1) + word(0) + word(len(item)) + item
    return b"MPLS0200" + word(20, 4) + b"\0" * 8 + word(len(body), 4) + body


def emby(kind, key, path, title, *, source=None, **fields):
    return {"Type": kind, "Id": key, "Name": title, "Path": path, "DateCreated": "2026-11-24T07:00:00Z",
            "RunTimeTicks": 12_000_000_000, "MediaStreams": [VIDEO], "MediaSources": [source] if source else [],
            **fields}


def snapshot(root, *items):
    rows = [row for item in items for row in inventory.item_versions(item, "test", set(), {})]
    maps = library.directory_maps(f"/emby-media={root}")
    return {"catalog": library.catalog(rows, {"test": ["/emby-media"]}, maps), "rows": rows}


def test_library_page_limits_report_parsing_and_preserves_caller_transaction(tmp_path, monkeypatch):
    studio = Studio(tmp_path / "state", {}, None)
    size = library.PAGE_SIZE
    with studio.db() as conn:
        for i in range(size + 1):
            path = tmp_path / f"Film-{i:03d}.mkv"
            key = library.key_for(str(path))
            conn.execute("INSERT INTO target(id,path,meta) VALUES (?,?,'{\"title\":\"Film\"}')", (key, str(path)))
            conn.execute("INSERT INTO job(target,state,report) VALUES (?,'done','{\"item\":1}')", (key,))
            conn.execute("INSERT INTO job(target,state,hidden) VALUES (?,'failed',1)", (key,))
        seen = []
        describe = library.task_history.describe

        def record(row):
            seen.append(row["id"])
            return describe(row)

        monkeypatch.setattr(library.task_history, "describe", record)
        last = library.page(conn, {}, "", "all", "desc", size)
        assert conn.in_transaction
        assert last["matches"] == size + 1 and not last["more"]
        assert len(last["rows"]) == 1
        row = last["rows"][0]
        assert row["task_count"] == 1 and row["task"]["report"]["item"] == 1
        assert seen == [row["task"]["id"]]
        assert not library.page(conn, {}, "", "failed", "asc", 0)["rows"]
        assert len(seen) == 1


def test_report_error_is_limited_to_selected_rows_and_releases_the_read_transaction(tmp_path):
    studio = Studio(tmp_path / "state", {}, None)
    movie = tmp_path / "broken.mkv"
    movie.touch()
    key = studio.register(movie)
    with studio.db() as conn:
        conn.execute("INSERT INTO job(target,state,report) VALUES (?,'done','{')", (key,))
    with studio.db() as conn:
        assert not library.page(conn, {}, "other", "all", "desc", 0)["rows"]
        with pytest.raises(ValueError):
            library.page(conn, {}, "", "done", "desc", 0)
        assert not conn.in_transaction


def test_library_page_job_snapshot_ends_before_file_checks(tmp_path, monkeypatch):
    studio = Studio(tmp_path / "state", {}, None)
    movie = tmp_path / "film.mkv"
    movie.touch()
    key = studio.register(movie)
    with studio.db() as setup:
        assert setup.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        setup.execute("INSERT INTO job(target,state) VALUES (?,'running')", (key,))

    merge = library.merge
    is_file = Path.is_file
    checked = []

    def change_after_selection(conn, *args, **kwargs):
        rows = merge(conn, *args, **kwargs)
        with studio.db() as other:
            other.execute("UPDATE job SET state='done', hidden=1 WHERE target=?", (key,))
        return rows

    with studio.db() as conn:
        def check_file(path):
            if path == movie:
                checked.append(path)
                assert not conn.in_transaction
            return is_file(path)

        monkeypatch.setattr(library, "merge", change_after_selection)
        monkeypatch.setattr(Path, "is_file", check_file)
        page = library.page(conn, {}, "", "running", "desc", 0)
        assert page["rows"][0]["task"]["state"] == "running"
        assert checked == [movie]
        assert conn.execute("SELECT hidden FROM job WHERE target=?", (key,)).fetchone()[0] == 1


def test_reads_primary_playlist_languages_and_rejects_truncation():
    data = playlist(b"00213", b"zho")
    assert disc.read_playlist(data) == [("00213", 1200, {"zho"})]
    with pytest.raises(ValueError):
        disc.read_playlist(data[:-1])


def test_combines_recent_task_and_emby_with_one_search_result(tmp_path):
    root = tmp_path / "movies"
    root.mkdir()
    file = root / "片源.mkv"
    file.touch()
    another = root / "库存.mkv"
    another.touch()
    studio = Studio(tmp_path / "state", {}, None)
    key = studio.register(file, {**metadata(file, title="片源"), "added": "2026-11-24T08:00:00+00:00"})
    with studio.db() as conn:
        conn.execute("INSERT INTO job(target,state,detail) VALUES (?,'done','已生成双语 ASS 和 SRT')", (key,))
    state = snapshot(root, emby("Movie", "1", "/emby-media/片源.mkv", "片源", OriginalTitle="English Title"),
                     emby("Movie", "2", "/emby-media/库存.mkv", "库存"))
    with studio.db() as conn:
        result = library.page(conn, state, "english title", "all", "desc", 0)
        assert result["matches"] == 1
        combined = result["rows"][0]
        assert combined["recent"] and combined["emby"] and combined["task"]["state"] == "done"
        assert library.page(conn, state, "库存", "all", "desc", 0)["matches"] == 1
        assert library.page(conn, state, "", "recent", "desc", 0)["matches"] == 1
        assert library.page(conn, state, "", "all", "desc", 0, "Episode")["matches"] == 0
    before = library.prepare(studio, state, library.key_for(str(another)))
    assert studio.target(before["target"])[0] == another
    assert "emby_source" not in before
    assert library.prepare(studio, state, library.key_for(str(another)), True)["emby_source"] == ("test", "2")


def test_prepare_does_not_materialize_catalog_or_read_other_jobs(tmp_path, monkeypatch):
    class LookupOnly(dict):
        def items(self):
            pytest.fail("single-item preparation traversed the catalog")

    root = tmp_path / "movies"
    root.mkdir()
    movie = root / "one.mkv"
    movie.touch()
    studio = Studio(tmp_path / "state", {}, None)
    key = studio.register(movie)
    studio.override_meta(key, metadata(movie, title="Edited"))
    state = snapshot(root, emby("Movie", "1", "/emby-media/one.mkv", "Original"))
    original = state["catalog"][key].copy()
    state["catalog"] = LookupOnly(state["catalog"])
    monkeypatch.setattr(library.task_history, "by_target", lambda conn: pytest.fail("read all jobs"))
    assert library.prepare(studio, state, key, True)["emby_source"] == ("test", "1")
    assert state["catalog"][key] == original
    assert studio.target(key)[1]["title"] == "Edited"
    assert library.prepare(studio, {}, key)["target"] == key


@pytest.mark.parametrize("hidden", [False, True])
def test_prepare_unlisted_target_needs_visible_history_or_catalog(tmp_path, monkeypatch, hidden):
    monkeypatch.setattr(library.task_history, "by_target", lambda conn: pytest.fail("read all jobs"))
    movie = tmp_path / "local.mkv"
    movie.touch()
    studio = Studio(tmp_path / "state", {}, None)
    key = studio.register(movie)
    with studio.db() as conn:
        conn.execute("UPDATE target SET listed=0 WHERE id=?", (key,))
        conn.execute("INSERT INTO job(target,state,hidden) VALUES (?,'done',?)", (key, hidden))
    if hidden:
        with pytest.raises(ValueError, match="尚未连接"):
            library.prepare(studio, {}, key)
    else:
        assert library.prepare(studio, {}, key)["target"] == key
    state = snapshot(tmp_path, emby("Movie", "1", "/emby-media/local.mkv", "Local"))
    assert library.prepare(studio, state, key)["target"] == key
    with studio.db() as conn:
        assert conn.execute("SELECT listed FROM target WHERE id=?", (key,)).fetchone()[0] == int(hidden)


@pytest.mark.parametrize("unusual_path", [False, True])
def test_prepare_preserves_existing_target_with_non_path_id(tmp_path, unusual_path):
    movie = tmp_path / "old.mkv"
    movie.touch()
    studio = Studio(tmp_path / "state", {}, None)
    key = studio.register(movie)
    with studio.db() as conn:
        saved = f"{tmp_path}//old.mkv" if unusual_path else str(movie)
        conn.execute("UPDATE target SET id='old',path=? WHERE id=?", (saved, key))
    state = snapshot(tmp_path, emby("Movie", "1", "/emby-media/old.mkv", "Old"))
    for source in ({}, state):
        assert library.prepare(studio, source, key)["target"] == "old"


def test_prepare_hidden_canonical_path_does_not_mask_visible_old_target(tmp_path):
    movie = tmp_path / "old.mkv"
    movie.touch()
    studio = Studio(tmp_path / "state", {}, None)
    key = studio.register(movie)
    with studio.db() as conn:
        conn.execute("UPDATE target SET listed=0 WHERE id=?", (key,))
        conn.execute("INSERT INTO target(id,path,meta) SELECT 'old',?,meta FROM target WHERE id=?",
                     (f"{tmp_path}//old.mkv", key))
        assert library.merge(conn, {})[key]["target"] == "old"
    assert library.prepare(studio, {}, key)["target"] == "old"


@pytest.mark.parametrize("alias_first", [True, False])
def test_prepare_and_list_agree_when_two_visible_ids_have_the_same_path(tmp_path, alias_first):
    movie = tmp_path / "shared.mkv"
    movie.touch()
    studio = Studio(tmp_path / "state", {}, None)
    key = studio.register(movie)
    with studio.db() as conn:
        conn.execute("INSERT INTO target(id,path,meta) SELECT 'old',?,meta FROM target WHERE id=?",
                     (f"{tmp_path}//shared.mkv", key))
        if alias_first:
            conn.execute("UPDATE target SET rowid=0 WHERE id='old'")
        conn.execute("INSERT INTO job(target,state) VALUES ('old','failed'),(?,'running')", (key,))
        row = library.merge(conn, {})[key]
    assert library.prepare(studio, {}, key)["target"] == row["target"] == key
    assert row["task"]["state"] == "running"
    assert row["task_count"] == 1


def test_prepare_unknown_target_never_loads_job_reports(tmp_path, monkeypatch):
    studio = Studio(tmp_path / "state", {}, None)
    monkeypatch.setattr(library.task_history, "by_target", lambda conn: pytest.fail("read all jobs"))
    with pytest.raises(ValueError, match="尚未连接"):
        library.prepare(studio, {}, "0" * 64)


def test_disc_hides_failed_fragments_and_uploads_to_verified_primary(tmp_path):
    root = tmp_path / "movies"
    folder = root / "某部电影 (2024)"
    streams = folder / "BDMV" / "STREAM"
    playlists = folder / "BDMV" / "PLAYLIST"
    streams.mkdir(parents=True)
    playlists.mkdir(parents=True)
    (playlists / "00001.mpls").write_bytes(playlist(b"00002", b"zho"))
    main, fragment = streams / "00002.m2ts", streams / "00003.m2ts"
    main.touch()
    fragment.touch()
    studio = Studio(tmp_path / "state", {}, None)
    key = studio.register(fragment)
    with studio.db() as conn:
        conn.execute("INSERT INTO job(target,state,detail) VALUES (?,'failed','缺少英文字幕')", (key,))
    with pytest.raises(ValueError, match="尚未连接"):
        library.prepare(studio, {}, key)
    state = snapshot(root, *(emby("Episode", str(n), f"/emby-media/某部电影 (2024)/BDMV/STREAM/{file.name}", "分段")
                             for n, file in enumerate((main, fragment), 1)))
    with studio.db() as conn:
        results = library.page(conn, state, "某部电影", "all", "desc", 0)
        assert results["matches"] == 1
        assert library.page(conn, state, "", "failed", "desc", 0)["matches"] == 0
        result = results["rows"][0]
        assert result["original"] and result["status"] == "present" and result["task"] is None
        assert result["directory"] == str(folder)
    ready = library.prepare(studio, state, result["id"])
    assert ready["file"] == main.name and ready["directory"] == str(folder)
    label = studio.upload(ready["target"], "match.srt", SRT, "", "zh-Hans")
    assert (streams / label["file"]).read_bytes() == SRT
    assert label["file"] == "00002.zh-Hans.manual.srt"
    with pytest.raises(ValueError, match="原盘"):
        studio.submit(ready["target"])


def test_unresolved_disc_saves_in_movie_folder_without_guessing_part(tmp_path):
    root = tmp_path / "media"
    volume = root / "电影"
    stream = volume / "BDMV" / "STREAM"
    stream.mkdir(parents=True)
    (stream / "00001.strm").touch()
    state = snapshot(root, emby("Episode", "d1", "/emby-media/电影/BDMV/STREAM/00001.strm", "00001", RunTimeTicks=0))
    studio = Studio(tmp_path / "state", {}, None)
    ready = library.prepare(studio, state, library.key_for(str(volume)))
    assert ready["folder"] and ready["destination"] == str(volume)
    result = studio.upload(ready["target"], "match.srt", SRT, "", "zh-Hans")
    assert (volume / result["file"]).is_file()


def test_path_mapping_checks_root_and_rejects_parent_traversal(tmp_path):
    allowed = tmp_path / "media"
    allowed.mkdir()
    outside = tmp_path / "outside.mkv"
    outside.touch()
    maps = library.directory_maps(f"/emby-media={allowed}")
    assert library.location("/emby-media/safe.mkv", ["/emby-media"], maps) == (str(allowed / "safe.mkv"), str(allowed))
    assert library.location("/emby-media/../outside.mkv", ["/emby-media"], maps) == ("", "")
    assert not library.mounted(str(outside), str(allowed))
