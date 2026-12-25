"""本地文件索引、持久任务队列及译稿发布。"""
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path
from time import monotonic
from urllib.parse import quote

import httpx
from filelock import FileLock, Timeout

from .bilingual import chinese_only, combine, combine_japanese
from .embedded_pair import existing_bilingual
from .media import (CHINESE_LABEL, ENGLISH, VIDEO, audio_source, embedded_chinese, english_subtitles, japanese_source, japanese_subtitles, language,
                    metadata, probe_streams, source_cues, text_tracks)
from .output_language import output_language
from .subtitles import MAX_SUBTITLE, parse, render, save_json, upload_member, write_file
from .translation import DEFAULT_BANNED, read_state, source_checkpoint_score, translate, validated_glossary
from . import disc, task_history, timing

MODEL = "gpt-6.2-sol"
BRIDGE = "http://127.0.0.1:18743/v1"
EMPTY = {"context": "", "terms": []}
OUTPUT_LABELS = {"zh-en": "中英双语", "zh-ja": "中日双语", "zh-Hans": "简体中文"}

UPSTREAM_LIMIT_ERR = re.compile(
    r"HTTP\s*(?:429|502|503|504)|订阅未完成推理|连接 ChatGPT 字幕线路失败|请检查模型额度|rate[ _-]?limit|usage[ _-]?limit",
    re.I,
)



def output_files(video, variant, layout):
    return [video.with_name(f"{video.stem}{variant}.{layout}.ai.{ext}") for ext in ("ass", "srt")]


class CancelledJob(Exception):
    pass


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class Studio:
    def __init__(self, directory, config, key, *, bridge=BRIDGE):
        self.root = Path(directory) / "ai_studio"
        self.root.mkdir(parents=True, exist_ok=True)
        self.config = config
        self.key, self.bridge = key, bridge.rstrip("/")
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.worker = None
        self.current_job = None
        with self.db() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS target (
                    id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, meta TEXT NOT NULL, edited INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS job (
                    id INTEGER PRIMARY KEY, target TEXT NOT NULL REFERENCES target(id), state TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '', report TEXT NOT NULL DEFAULT '{}',
                    created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE UNIQUE INDEX IF NOT EXISTS active_job ON job(target) WHERE state IN ('queued','running');
                CREATE TABLE IF NOT EXISTS manuscript(target TEXT PRIMARY KEY REFERENCES target(id), extension TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS upload_receipt(
                    target TEXT NOT NULL REFERENCES target(id), file TEXT NOT NULL, size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL, timing TEXT NOT NULL, PRIMARY KEY(target,file)
                );
            """)
            task_history.migrate(conn, self.root / "jobs")

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.root / "studio.sqlite", timeout=20)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def register(self, path, meta=None):
        return self._register(path, meta, self.db)

    @contextmanager
    def index_writer(self):
        with ExitStack() as stack:
            conn = None

            def index_db():
                nonlocal conn
                if conn is None:
                    conn = stack.enter_context(self.db())
                return conn

            def register(path, meta=None):
                return self._register(path, meta, index_db)

            yield register

    def _register(self, path, meta, open_db):
        path = Path(path)
        if not path.is_absolute():
            return None
        folder = disc.structure(path) if path.is_dir() else None
        if folder is None and (path.suffix.lower() not in VIDEO or not path.is_file()):
            return None
        if folder is not None:
            name, year = disc.title(path)
            meta = {**(meta or metadata(path, title=name, year=year)), "disc_folder": True}
        path = path.absolute()
        key = digest(os.path.normcase(str(path)))
        # Commit each row before scanning another path, even when reusing the index connection.
        with open_db() as conn:
            if meta is None:
                conn.execute("INSERT INTO target(id,path,meta) VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET listed=1 WHERE target.listed=0",
                             (key, str(path), json.dumps(metadata(path))))
            else:
                conn.execute("""INSERT INTO target(id,path,meta) VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET listed=1,
                    meta=json_set(CASE WHEN target.edited<>0 THEN target.meta
                    WHEN json_extract(target.meta,'$.original_language') IS NOT NULL
                      AND json_extract(excluded.meta,'$.original_language') IS NULL
                    THEN json_set(excluded.meta,'$.original_language',json_extract(target.meta,'$.original_language'))
                    ELSE excluded.meta END, '$.added',
                    max(coalesce(json_extract(target.meta,'$.added'),''),coalesce(json_extract(excluded.meta,'$.added'),'')))""",
                    (key, str(path), json.dumps(meta, ensure_ascii=False)))
        return key

    def override_meta(self, key, meta):
        with self.db() as conn:
            conn.execute("UPDATE target SET meta=?,edited=1 WHERE id=?", (json.dumps(meta, ensure_ascii=False), key))

    def target(self, key):
        with self.db() as conn:
            row = conn.execute("SELECT * FROM target WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("目标不存在，请刷新媒体列表")
        path = Path(row["path"])
        meta = json.loads(row["meta"])
        folder = bool(meta.get("disc_folder")) and disc.structure(path) is not None
        if not path.is_absolute() or (not folder and (path.suffix.lower() not in VIDEO or not path.is_file())):
            raise ValueError("目标文件已移动或离线，请刷新媒体列表")
        if meta.get("library_root") and not path.resolve().is_relative_to(Path(meta["library_root"]).resolve()):
            raise ValueError("媒体文件已移出可访问的库目录")
        return path, meta

    def targets(self, query="", offset=0):
        pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self.db() as conn:
            rows = conn.execute(r"SELECT * FROM target WHERE listed=1 AND (path LIKE ? ESCAPE '\' OR meta LIKE ? ESCAPE '\') ORDER BY rowid DESC LIMIT 51 OFFSET ?",
                                (pattern, pattern, offset)).fetchall()
        results = []
        for row in rows[:50]:
            results.append(self.describe(row["id"], Path(row["path"]), json.loads(row["meta"])))
        return {"targets": results, "more": len(rows) > 50}

    @staticmethod
    def describe(key, path, meta):
        season = meta["season"] if meta["season"] is not None else 1
        episode = f"S{season:02}E{meta['episode']:02}" if meta["episode"] is not None else ""
        label = " ".join(filter(None, (meta["title"], meta["year"], episode)))
        return {"id": key, "label": label, "file": path.name, "search_url": "https://subhd.tv/search/" + quote(label, safe=""), "meta": meta}

    def submit(self, key, automatic=False, online=None):
        video, meta = self.target(key)
        if disc.is_original(video) or meta.get("disc_folder"):
            raise ValueError("原盘请前往 SubHD 下载后手动上传")
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute("SELECT id FROM job WHERE target=? AND state IN ('queued','running')", (key,)).fetchone()
            if active:
                return active["id"]
            if automatic:
                last = conn.execute("SELECT id,state FROM job WHERE target=? AND hidden=0 AND legacy_id IS NULL ORDER BY id DESC LIMIT 1", (key,)).fetchone()
                if last and (last["state"] in ("failed", "cancelled") or
                             any(all(path.is_file() for path in output_files(video, "", layout)) for layout in OUTPUT_LABELS)):
                    return last["id"]
            if online is not None:
                last = conn.execute("SELECT id FROM job WHERE target=? ORDER BY id DESC LIMIT 1", (key,)).fetchone()
                rerun = last["id"] if last else None
                job = conn.execute("INSERT INTO job(target,state,origin,rerun_of) VALUES (?,'queued','Emby 英文字幕',?)",
                                   (key, rerun)).lastrowid
                conn.execute("INSERT INTO online_manuscript(job,source,contents) VALUES (?,?,?)", (job, *online))
            else:
                job = conn.execute("INSERT INTO job(target,state,origin) VALUES (?,'queued',?)",
                                   (key, "入库触发" if automatic else "手动提交")).lastrowid
        self.wake.set()
        return job

    def history(self):
        with self.db() as conn:
            return task_history.page(conn, limit=80, native_only=True)["jobs"]

    def manage(self, action, ids):
        with self.db() as conn:
            result = task_history.operate(conn, action, ids)
        self.wake.set()
        return result

    def glossary_path(self, meta):
        title = re.sub(r"[^a-z0-9\u0080-\uffff]+", " ", meta["title"].casefold()).strip()
        identity = meta["series_id"] or f"{title}|{meta['year']}"
        return self.root / "series" / digest(identity) / "glossary.json"

    def job_glossary(self, meta, workspace):
        path = self.glossary_path(meta)
        snapshot = workspace / f"baseline-{path.parent.name}.json"
        if snapshot.is_file():
            return validated_glossary(read_state(snapshot, EMPTY))
        baseline = validated_glossary(read_state(path, EMPTY))
        save_json(snapshot, baseline)
        return baseline

    def upload(self, key, filename, data, member, role):
        video, meta = self.target(key)
        ext, contents = upload_member(filename, data, member)
        if not ext:
            return {"members": contents}
        rows = parse(contents, ext, source_language="ja" if role == "jpn" else "en")
        if role not in ("eng", "jpn", "zh-Hans", "zh-Hant", "zh-en", "zh-ja"):
            raise ValueError("字幕语言无效")
        path = (video / f"{video.name}.{role}.manual{ext}" if meta.get("disc_folder")
                else video.with_name(f"{video.stem}.{role}.manual{ext}"))
        original = contents
        mode = 0o600 | (video.stat().st_mode & 0o044)
        is_disc = bool(meta.get("disc_folder") or disc.is_original(video))
        shifted, timing_report = timing.check(video, rows, role, enabled=self.config.get("auto_sync", True),
                                              is_disc=is_disc)
        if timing_report["status"] == "corrected":
            try:
                contents = timing.retime_upload(original, ext, shifted)
            except (ValueError, StopIteration):
                timing_report = timing.result("format")
            else:
                backup = self.root / "original_uploads" / (hashlib.sha256(original).hexdigest() + ext)
                backup.parent.mkdir(parents=True, exist_ok=True)
                try:
                    write_file(backup, original)
                except FileExistsError:
                    if backup.is_symlink() or backup.read_bytes() != original:
                        raise ValueError("无法安全保留上传原件")
                timing_report["backup"] = backup.name
        # 英文稿有明确用途，下次翻译优先读取。人工成品永远单独保存。
        try:
            write_file(path, contents, mode=mode)
        except FileExistsError:
            if path.is_symlink() or path.read_bytes() != contents:
                raise ValueError(f"已有不同的同名字幕，已保留原文件：{path.name}")
        if role == "eng" and not is_disc:
            with self.db() as conn:
                conn.execute("INSERT OR REPLACE INTO manuscript(target,extension) VALUES (?,?)", (key, ext))
        stat = path.stat()
        with self.db() as conn:
            saved = conn.execute("""
                INSERT INTO upload_receipt(target,file,size,mtime_ns,timing) VALUES (?,?,?,?,?)
                ON CONFLICT(target,file) DO UPDATE SET size=excluded.size, mtime_ns=excluded.mtime_ns,
                    timing=CASE WHEN upload_receipt.size=excluded.size AND upload_receipt.mtime_ns=excluded.mtime_ns
                                THEN upload_receipt.timing ELSE excluded.timing END
                RETURNING timing
            """, (key, path.name, stat.st_size, stat.st_mtime_ns, json.dumps(timing_report, ensure_ascii=False))).fetchone()
            timing_report = json.loads(saved["timing"])
        return {"file": path.name, "cues": len(rows), "timing": timing_report}

    def manual_source(self, video, key):
        with self.db() as conn:
            picked = conn.execute("SELECT extension FROM manuscript WHERE target=?", (key,)).fetchone()
        extensions = [picked[0]] if picked else [".srt", ".ass", ".ssa"]
        for ext in extensions:
            path = video.with_name(video.stem + ".eng.manual" + ext)
            if path.is_file() and not path.is_symlink():
                if path.stat().st_size > MAX_SUBTITLE:
                    raise ValueError("英文原稿超过 12 MiB")
                return parse(path.read_bytes(), path.suffix), "人工英文稿 · " + path.name
        if picked:
            raise ValueError("选用的人工英文稿已被移动，请重新上传")
        return None

    def has_online_source(self, number):
        with self.db() as conn:
            return conn.execute("SELECT 1 FROM online_manuscript WHERE job=?", (number,)).fetchone() is not None

    def has_local_source(self, key):
        video, meta = self.target(key)
        if self.manual_source(video, key) or english_subtitles(video, []):
            return True
        try:
            streams = probe_streams(video, timeout=8)
            if output_language(video, meta, streams) == "zh-ja":
                return True
            tracks = text_tracks(streams)
            if any(language(track) in ENGLISH or CHINESE_LABEL.search(language(track))
                   or (language(track) in ("und", "unk", "mul")
                       and CHINESE_LABEL.search((track.get("tags") or {}).get("title") or ""))
                   for track in tracks):
                return True
            unlabeled = [track for track in tracks if language(track) in ("und", "")]
            return bool(unlabeled and english_subtitles(video, unlabeled, deadline=monotonic() + 6))
        except (OSError, ValueError, subprocess.SubprocessError):
            return False

    def ask(self, stage, instruction, data, schema, search):
        self.check_running()
        if not self.key:
            raise ValueError("尚未配置订阅线路密钥，可继承现有 AutoSubv3 的本机 OAuth 线路")
        request = {"model": self.config["model"], "effort": self.config["effort"], "instructions": instruction,
                   "input": json.dumps(data, ensure_ascii=False, separators=(",", ":")), "schema": schema, "search": search}
        with httpx.Client(timeout=httpx.Timeout(510, connect=8), trust_env=False) as client:
            for delay in (2, 8, 0):
                self.check_running()
                try:
                    result = client.post(self.bridge + "/subtitle", headers={"Authorization": "Bearer " + self.key}, json=request)
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    if not delay:
                        raise ValueError("无法连接本机订阅服务，请检查服务运行状态") from exc
                except httpx.RequestError as exc:
                    raise ValueError("订阅请求中断，请检查本机订阅服务并续跑") from exc
                else:
                    if result.status_code not in (502, 503, 504):
                        break
                    try:
                        message = result.json()["error"]["message"]
                    except (ValueError, TypeError, KeyError):
                        message = ""
                    message = message if isinstance(message, str) else ""
                    permanent = re.search(r"HTTP 4\d\d|请先完成.*授权|账户没有可用|额度已用尽|配额已耗尽|insufficient_quota|model_not_found", message)
                    if not delay or permanent:
                        break
                self.stop.wait(delay)
        if result.status_code == 404:
            raise ValueError("订阅服务需升级至 2.0，旧服务只支持简单文本翻译")
        if result.status_code != 200:
            detail = {401: "请检查本地线路密钥或重新授权", 403: "订阅无权使用此模型", 429: "套餐已限流，请稍后重试",
                      413: "整集文本超过线路容量"}.get(result.status_code, "请检查订阅线路与模型支持")
            if result.status_code in (502, 503, 504):
                if message.startswith(("ChatGPT ", "本次调研", "订阅未完成", "未收到", "请先完成 ChatGPT", "该 ChatGPT 账户")):
                    detail = message
            raise ValueError(f"{stage} HTTP {result.status_code} · {detail}")
        response = result.json()
        self.check_running()
        return (json.loads(response["text"]) if schema else response["text"]), response["sources"]

    def check_running(self):
        if self.stop.is_set():
            raise InterruptedError("插件已暂停")
        if self.current_job is not None:
            with self.db() as conn:
                row = conn.execute("SELECT cancel_requested FROM job WHERE id=?", (self.current_job,)).fetchone()
            if row and row[0]:
                raise CancelledJob()

    def run_job(self, job):
        key = job["target"]
        video, meta = self.target(key)
        if disc.is_original(video) or meta.get("disc_folder"):
            return "skipped", "原盘请使用手动字幕", {"timing": timing.result("disc")}
        number = job["id"]
        variant = f".r{number}" if job["rerun_of"] is not None else ""
        workspace = self.root / "jobs" / str(number)
        workspace.mkdir(parents=True, exist_ok=True)
        manifest = workspace / "export.json"

        def progress(message):
            self.check_running()
            with self.db() as conn:
                conn.execute("UPDATE job SET detail=? WHERE id=?", (message, number))

        if not manifest.is_file():
            if any(p.exists() or p.is_symlink() for layout in OUTPUT_LABELS for p in output_files(video, variant, layout)):
                return "skipped", "已有同名 AI 字幕，可在查看数据中重新生成独立版本", {}
            progress("选择字幕原稿")
            with self.db() as conn:
                online = conn.execute("SELECT source,contents FROM online_manuscript WHERE job=?", (number,)).fetchone()
            english = (parse(online["contents"], ".srt"), online["source"]) if online else self.manual_source(video, key)
            try:
                streams = probe_streams(video)
            except (OSError, ValueError, subprocess.SubprocessError):
                if not english and output_language(video, meta, []) != "zh-ja" and not english_subtitles(video, []):
                    raise
                streams = []
            layout = output_language(video, meta, streams, english[1] if english else "")
            if layout == "zh-en" and not english and job["origin"] == "入库触发":
                native = existing_bilingual(video, streams)
                if native:
                    ass, srt, report = native
                    if report["translation_mode"] == "embedded_pgs":
                        return "skipped", f"片源已有可选的双语图形字幕 · {report['source']}", report
                    progress("导出片源已有双语字幕")
                    for ext, data in (("ass", ass), ("srt", srt)):
                        write_file(workspace / ("result." + ext), data, replace=True)
                    report.update(output_layout=layout, files=[p.name for p in output_files(video, variant, layout)], timing=timing.result("native"))
                    save_json(manifest, {"report": report, "baseline": None, "glossary": None, "meta": meta})

        if not manifest.is_file():
            chinese = embedded_chinese(video, streams) if not online else None
            model = self.config["model"] + "/" + self.config["effort"]
            if chinese:
                cues, script, source = chinese
                report = {"source": source, "cues": len(cues), "translation_mode": "embedded_chinese",
                          "timing": timing.result("native" if self.config.get("auto_sync", True) else "disabled")}
                japanese = None
                japanese_is_asr = False
                if layout == "zh-en":
                    english = english or english_subtitles(video, streams)
                elif layout == "zh-ja":
                    japanese = japanese_subtitles(video, streams)
                    if not japanese and video.suffix.lower() != ".strm":
                        fast_whisper = self.config.get("whisper") or self.config.get("whisper_translator")
                        try:
                            japanese = audio_source(video, streams, fast_whisper, progress,
                                                    checkpoint=workspace / "japanese-source.json", japanese_only=True)
                            japanese_is_asr = True
                        except Exception:
                            japanese = None
                    if japanese:
                        report["japanese_source"] = japanese[1]
                if layout == "zh-en" and english:
                    report["english_source"] = english[1]
                    english_cues, english_timing = timing.check(
                        video, english[0], "eng", enabled=self.config.get("auto_sync", True),
                        native=english[1].startswith("内封英文轨"), streams=streams)
                    english = english_cues, english[1]
                    report["english_timing"] = english_timing
                with self.db() as conn:
                    conn.execute("UPDATE job SET report=? WHERE id=?", (json.dumps(report, ensure_ascii=False), number))
                baseline = glossary = None
                if layout == "zh-Hans":
                    cues, items = chinese_only(cues, script)
                elif layout == "zh-ja":
                    cues, items, stats = combine_japanese(
                        cues, script, japanese[0] if japanese else [], meta, self.ask,
                        workspace / "japanese-checkpoint.json", model=model, progress=progress,
                        japanese_is_asr=japanese_is_asr)
                    report.update(stats)
                    if stats["generated_japanese"]:
                        report["model"] = self.config["model"]
                else:
                    cues, items, stats = combine(cues, script, english[0] if english else [], meta, self.ask,
                                                 workspace / "english-checkpoint.json", model=model, progress=progress)
                    report.update(stats)
                    if stats["generated_english"]:
                        report["model"] = self.config["model"]
                report["cues"] = len(cues)
            else:
                baseline = self.job_glossary(meta, workspace)
                banned = [w.strip() for w in re.split(r"[,，、\n]", self.config.get("banned", DEFAULT_BANNED)) if w.strip()]
                checkpoint = workspace / "checkpoint.json"
                if layout == "zh-ja":
                    cues, source = japanese_source(video, streams, self.config.get("whisper_translator") or self.config.get("whisper"),
                                                   progress, checkpoint=workspace / "japanese-source.json")
                else:
                    cues, source = english or source_cues(video, self.config.get("whisper"), progress, streams=streams,
                                                          translator=self.config.get("whisper_translator"),
                                                          checkpoint=workspace / "speech-source.json",
                                                          checkpoint_score=source_checkpoint_score(checkpoint, meta, baseline, model=model, banned=banned))
                    layout = output_language(video, meta, streams, source)
                source_language = "ja" if layout == "zh-ja" else "en"
                cues, timing_report = timing.check(
                    video, cues, "jpn" if layout == "zh-ja" else "eng", enabled=self.config.get("auto_sync", True),
                    native=source.startswith(("内封", "Whisper ")), streams=streams)
                report = {"source": source, "model": self.config["model"], "cues": len(cues), "timing": timing_report,
                          "output_layout": layout}
                with self.db() as conn:
                    conn.execute("UPDATE job SET report=? WHERE id=?", (json.dumps(report, ensure_ascii=False), number))
                items, glossary, checks = translate(cues, meta, baseline, self.ask, checkpoint,
                                                    model=model, banned=banned, progress=progress, source_language=source_language)
                report.update(checks)
            progress(f"校验{OUTPUT_LABELS[layout]}字幕并写入")
            for ext, data in zip(("ass", "srt"), render(cues, items, show_original=layout != "zh-Hans",
                                                        source_language="ja" if layout == "zh-ja" else None)):
                write_file(workspace / ("result." + ext), data, replace=True)
            report.update(output_layout=layout, files=[p.name for p in output_files(video, variant, layout)])
            save_json(manifest, {"report": report, "baseline": baseline, "glossary": glossary, "meta": meta})

        bundle = read_state(manifest, {})
        layout = bundle["report"].get("output_layout", "zh-en")
        out = output_files(video, variant, layout)
        if not job["publishing"]:
            self.check_running()
        with self.db() as conn:
            if not conn.execute("UPDATE job SET publishing=1 WHERE id=? AND state='running' AND cancel_requested=0", (number,)).rowcount:
                raise CancelledJob()
        for target in out:
            data = (workspace / ("result" + target.suffix)).read_bytes()
            try:
                write_file(target, data, mode=0o600 | (video.stat().st_mode & 0o044))
            except FileExistsError:
                if target.is_symlink() or target.read_bytes() != data:
                    raise ValueError("目标同名文件已变化，保留已有文件，请核对后重试")
        if bundle["glossary"] is not None:
            self.set_glossary(bundle["meta"], bundle["glossary"], baseline=bundle["baseline"])
        detail = "已导出内封双语 ASS 和 SRT" if bundle["report"].get("translation_mode") == "embedded_bilingual" else f"已生成{OUTPUT_LABELS[layout]} ASS 和 SRT"
        return "done", detail, bundle["report"]

    def set_glossary(self, meta, value, baseline=None):
        path = self.glossary_path(meta)
        path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(path) + ".lock", timeout=15):
            value = validated_glossary(value)
            current = read_state(path, EMPTY)
            if baseline is not None and current != baseline:
                # 人工编辑优先，保留翻译期间用户做的改名或删除。
                known = {t["en"].casefold() for t in baseline["terms"] + current["terms"]}
                value = {"context": current["context"], "terms": current["terms"] + [t for t in value["terms"] if t["en"].casefold() not in known]}
            save_json(path, value)

    def retry(self, number):
        with self.db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("""SELECT j.target,t.path FROM job j JOIN target t ON t.id=j.target
                WHERE j.id=? AND j.state='failed' AND j.hidden=0 AND j.legacy_id IS NULL""", (number,)).fetchone()
            if not row:
                raise ValueError("仅失败的任务可续跑")
            if disc.is_original(row["path"]):
                raise ValueError("原盘请使用手动字幕")
            if conn.execute("SELECT 1 FROM job WHERE target=? AND state IN ('running','queued')", (row["target"],)).fetchone():
                raise ValueError("同一目标已有任务")
            conn.execute("UPDATE job SET state='queued',detail='',finished='',cancel_requested=0,publishing=0 WHERE id=?", (number,))
        self.wake.set()

    def start(self):
        self.worker = threading.Thread(target=self.consume, name="hyrule-subtitles", daemon=True)
        self.worker.start()

    def consume(self):
        # 插件热重载与旧线程退出可以重叠。持有文件锁的工作线程独占队列和断点恢复。
        lock = FileLock(str(self.root / "worker.lock"))
        while not self.stop.is_set():
            try:
                lock.acquire(timeout=1)
                break
            except Timeout:
                continue
        else:
            return
        try:
            with self.db() as conn:
                conn.execute("UPDATE job SET state='cancelled',finished=CURRENT_TIMESTAMP,detail='已取消',cancel_requested=0 WHERE state='running' AND cancel_requested=1 AND publishing=0")
                # 发布可能恰好在两份字幕之间中断，恢复时须继续发布，期间保持不可取消。
                conn.execute("UPDATE job SET state='queued',cancel_requested=0 WHERE state='running'")
            consec_upstream_errors = 0
            cooldown_level = 0
            while not self.stop.is_set():
                with self.db() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    job = conn.execute("SELECT * FROM job WHERE state='queued' ORDER BY id LIMIT 1").fetchone()
                    if job:
                        conn.execute("UPDATE job SET state='running' WHERE id=?", (job["id"],))
                if not job:
                    self.wake.wait(5)
                    self.wake.clear()
                    continue
                self.current_job = job["id"]
                cooldown_wait = 0
                try:
                    state, detail, report = self.run_job(job)
                except CancelledJob:
                    state, detail, report = "cancelled", "已取消翻译", None
                except InterruptedError:
                    state, detail, report = "queued", "等待继续", None
                except Exception as exc:
                    state, detail, report = "failed", str(exc)[:500], None
                if state in ("done", "skipped"):
                    consec_upstream_errors = 0
                    cooldown_level = 0
                elif state == "failed" and UPSTREAM_LIMIT_ERR.search(detail or ""):
                    consec_upstream_errors += 1
                    if consec_upstream_errors >= 3:
                        cooldown_wait = min(3600, 900 * (2 ** cooldown_level))
                        cooldown_level = min(cooldown_level + 1, 2)
                        consec_upstream_errors = 2
                        state = "queued"
                        detail = f"上游连续 502/429，队列自动冷却 {cooldown_wait // 60} 分钟后重试（{detail[:120]}）"
                elif state == "failed":
                    consec_upstream_errors = 0
                with self.db() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    flags = conn.execute("SELECT cancel_requested,publishing FROM job WHERE id=?", (job["id"],)).fetchone()
                    if flags[0] and not flags[1]:
                        state, detail, report = "cancelled", "已取消翻译", None
                        cooldown_wait = 0
                    conn.execute("""UPDATE job SET state=?,detail=?,report=COALESCE(?,report),
                                    finished=CASE WHEN ?='queued' THEN '' ELSE CURRENT_TIMESTAMP END,
                                    cancel_requested=0,publishing=CASE WHEN ?='queued' THEN publishing ELSE 0 END WHERE id=?""",
                                 (state, detail, json.dumps(report, ensure_ascii=False) if report is not None else None, state, state, job["id"]))
                self.current_job = None
                if cooldown_wait > 0:
                    self.stop.wait(cooldown_wait)
        finally:
            lock.release()

    def close(self):
        self.stop.set()
        self.wake.set()
