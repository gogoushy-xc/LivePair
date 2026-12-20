"""v11 Web 本地服务与桌面壳端到端接口测试。"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from app import desktop
from app.config import Config
from app.db import Database
from app.web_server import LocalWebServer
from tests import make_fixtures


class TestWebAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.src = self.root / "src"
        self.dst = self.root / "dst"
        self.dst.mkdir(parents=True, exist_ok=True)
        self.made = make_fixtures.build(self.src)

        self.cfg = Config(self.root / "config.json")
        self.db = Database(self.root / "library.db")
        self.picked_folder = str(self.src)
        self.server = LocalWebServer(
            cfg=self.cfg,
            db=self.db,
            folder_picker=lambda title: self.picked_folder,
            port=0,
        )
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"
        self.token = self.server.state.token

    def tearDown(self) -> None:
        self.server.stop()
        self._tmp.cleanup()

    # ---------- HTTP 辅助 ----------
    def _req(self, method: str, path: str, body: dict | None = None,
             with_token: bool = True, headers: dict | None = None):
        hdrs = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        if with_token and path.startswith("/api/"):
            hdrs["X-LP-Token"] = self.token
        req = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=15) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def _get(self, path: str):
        code, hdrs, raw = self._req("GET", path)
        return code, json.loads(raw.decode("utf-8"))

    def _post(self, path: str, body: dict | None = None, with_token: bool = True):
        code, hdrs, raw = self._req("POST", path, body or {}, with_token=with_token)
        return code, json.loads(raw.decode("utf-8"))

    def _wait_main_done(self, timeout: float = 30.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            _, snap = self._get("/api/tasks")
            if not snap["main"]["running"]:
                return snap["main"]
            time.sleep(0.05)
        self.fail("后台主任务超时未结束")

    def _setup_and_scan(self) -> None:
        code, res = self._post("/api/sources/add", {"path": str(self.src), "disk": "ssd"})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        code, res = self._post("/api/target", {"path": str(self.dst)})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        code, res = self._post("/api/scan", {"with_ai": False})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        main = self._wait_main_done()
        self.assertTrue(main["ok"], main)

    # ---------- 测试用例 ----------
    def test_token_guard_and_source_validation(self) -> None:
        # 未带 Token 的写接口一律 403
        code, data = self._post("/api/heartbeat", {}, with_token=False)
        self.assertEqual(code, 403)
        self.assertIn("鉴权", data["error"])

        # 带正确 Token 可正常心跳
        code, data = self._post("/api/heartbeat", {})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])

        # pick-folder 回调生效
        code, data = self._post("/api/pick-folder", {"title": "选来源"})
        self.assertEqual(code, 200)
        self.assertEqual(data["path"], str(self.src))

        # 目标目录不能放在来源内部
        self._post("/api/sources/add", {"path": str(self.src)})
        sub = self.src / "inside"
        sub.mkdir(exist_ok=True)
        code, data = self._post("/api/target", {"path": str(sub)})
        self.assertEqual(code, 400)
        self.assertFalse(data["ok"])

    def test_scan_without_ai_runs_hard_rules_and_keeps_videos_unlabeled(self) -> None:
        self._setup_and_scan()
        code, ov = self._get("/api/overview")
        self.assertEqual(code, 200)
        self.assertGreaterEqual(ov["modules"]["dups"]["groups"], 1)
        self.assertGreaterEqual(ov["modules"]["live"]["certain"], 1)
        # 无 AI 时规则类（带 EXIF 拍摄文件 / 屏幕分辨率截图）仍自动落类，待确认不为空
        self.assertGreaterEqual(ov["modules"]["photos"]["ready"], 2)
        self.assertGreaterEqual(ov["modules"]["photos"]["wait"], 1)
        # 未分析的视频保持 unlabeled，不强行塞进其他视频
        code, vids = self._get("/api/videos?cat=all")
        self.assertEqual(code, 200)
        self.assertEqual(vids["counts"]["unlabeled"], vids["counts"]["all"])

    def test_dups_switch_keeper_preview_and_exec_guard(self) -> None:
        self._setup_and_scan()
        _, dups = self._get("/api/dups")
        self.assertGreaterEqual(len(dups["groups"]), 1)
        g = dups["groups"][0]
        other = next(it for it in g["items"] if not it["is_keeper"])

        # 切换保留项
        code, res = self._post("/api/dups/keeper", {"group_id": g["id"], "file_id": other["id"]})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])

        # 预演
        code, prev = self._post("/api/dups/preview", {"group_ids": [g["id"]]})
        self.assertEqual(code, 200)
        self.assertEqual(prev["file_count"], g["copy_count"])

        # 切到永久删除时，没填「删除」必须拦下
        self._post("/api/settings", {"dup_action": "delete"})
        code, bad = self._post("/api/dups/exec", {"group_ids": [g["id"]], "confirm_word": "错了"})
        self.assertEqual(code, 400)
        self.assertFalse(bad["ok"])

        # 改回默认移入回收站（测试环境 LPGALLERY_TRASH_MODE=unlink）并执行
        self._post("/api/settings", {"dup_action": "recycle"})
        code, res = self._post("/api/dups/exec", {"group_ids": [g["id"]]})
        self.assertEqual(code, 200)
        main = self._wait_main_done()
        self.assertTrue(main["ok"], main)

        _, dups_after = self._get("/api/dups")
        self.assertEqual(dups_after["counts"]["all"], dups["counts"]["all"] - 1)

    def test_live_preview_move_undo_and_split(self) -> None:
        self._setup_and_scan()
        _, live = self._get("/api/live?tier=certain")
        self.assertGreaterEqual(len(live["items"]), 2)
        pair_move = live["items"][0]
        pair_split = live["items"][1]

        # 1. 预演 & 成对搬进实况目录
        code, prev = self._post("/api/live/preview", {"pair_ids": [pair_move["id"]]})
        self.assertEqual(code, 200)
        self.assertGreaterEqual(prev["file_count"], 1)
        self.assertEqual(prev["problems"], [])

        code, res = self._post("/api/live/move", {"pair_ids": [pair_move["id"]]})
        self.assertEqual(code, 200)
        main = self._wait_main_done()
        self.assertTrue(main["ok"], main)

        # 撤回后，live_pairs.decision 必须回到 confirmed
        code, res = self._post("/api/history/undo", {})
        self.assertEqual(code, 200)
        main = self._wait_main_done()
        self.assertTrue(main["ok"], main)
        row = self.db.q1("SELECT decision FROM live_pairs WHERE id=?", (pair_move["id"],))
        self.assertEqual(row["decision"], "confirmed")

        # 2. 拆开实况后，照片释放回照片分类
        code, res = self._post("/api/live/split", {"pair_ids": [pair_split["id"]]})
        self.assertEqual(code, 200)
        self.assertEqual(res["count"], 1)
        _, photos = self._get("/api/photos?cat=all")
        self.assertIn(pair_split["photo"]["id"], photos["all_ids"])

    def test_photos_and_videos_relabel_and_move(self) -> None:
        self._setup_and_scan()

        # 照片：查看聚类 -> 手动改类 -> 预演 -> 搬动
        _, cl = self._get("/api/photos/clusters")
        self.assertIn("clusters", cl)
        _, photos = self._get("/api/photos?cat=unconfirmed")
        self.assertGreaterEqual(len(photos["items"]), 1)
        pid = photos["items"][0]["id"]

        code, res = self._post("/api/photos/relabel", {"file_ids": [pid], "label": "meme"})
        self.assertEqual(code, 200)
        self.assertEqual(res["count"], 1)
        row = self.db.q1("SELECT label, source FROM labels WHERE file_id=?", (pid,))
        self.assertEqual(row["label"], "meme")
        self.assertEqual(row["source"], "user")

        code, prev = self._post("/api/photos/preview", {"file_ids": [pid]})
        self.assertEqual(code, 200)
        self.assertEqual(prev["file_count"], 1)

        code, res = self._post("/api/photos/move", {"file_ids": [pid]})
        self.assertEqual(code, 200)
        main = self._wait_main_done()
        self.assertTrue(main["ok"], main)
        moved = self.db.q1("SELECT placed, path FROM files WHERE id=?", (pid,))
        self.assertEqual(moved["placed"], 1)
        self.assertIn("表情包", moved["path"])

        # 视频：手动改类 -> 预演 -> 搬动，保留原文件名在 视频\录屏\ 下
        _, vids = self._get("/api/videos?cat=all")
        self.assertGreaterEqual(len(vids["items"]), 1)
        vid = vids["items"][0]
        orig_name = vid["name"]

        code, res = self._post("/api/videos/relabel", {"file_ids": [vid["id"]], "label": "video_screen"})
        self.assertEqual(code, 200)
        code, prev = self._post("/api/videos/preview", {"file_ids": [vid["id"]]})
        self.assertEqual(code, 200)
        self.assertEqual(prev["file_count"], 1)
        self.assertTrue(prev["samples"][0].endswith(orig_name))

        code, res = self._post("/api/videos/move", {"file_ids": [vid["id"]]})
        self.assertEqual(code, 200)
        main = self._wait_main_done()
        self.assertTrue(main["ok"], main)
        vrow = self.db.q1("SELECT placed, path FROM files WHERE id=?", (vid["id"],))
        self.assertEqual(vrow["placed"], 1)
        self.assertEqual(Path(vrow["path"]).name, orig_name)
        self.assertEqual(Path(vrow["path"]).parent.name, "录屏")

    def test_oneclick_thumb_media_range_and_settings(self) -> None:
        self._setup_and_scan()

        # 缩略图 + ETag 304
        _, photos = self._get("/api/photos?cat=all")
        pid = photos["items"][0]["id"]
        code, hdrs, raw = self._req("GET", f"/api/thumb?id={pid}")
        self.assertEqual(code, 200)
        self.assertGreater(len(raw), 100)
        etag = hdrs.get("ETag")
        if etag:
            code304, _, _ = self._req("GET", f"/api/thumb?id={pid}", headers={"If-None-Match": etag})
            self.assertEqual(code304, 304)

        # 视频 HTTP Range 206
        _, vids = self._get("/api/videos?cat=all")
        if vids["items"]:
            vid = vids["items"][0]["id"]
            code206, hdrs206, chunk = self._req(
                "GET", f"/api/media?id={vid}", headers={"Range": "bytes=0-1023"}
            )
            self.assertEqual(code206, 206)
            self.assertEqual(len(chunk), 1024)
            self.assertIn("bytes 0-1023/", hdrs206.get("Content-Range", ""))

        # 一键预演 & 一键只做重复+照片
        code, prev = self._get("/api/oneclick/preview")
        self.assertEqual(code, 200)
        self.assertIn("tree", prev)

        code, res = self._post("/api/oneclick/exec", {
            "do_dup": True, "do_live": True, "do_photo": True, "do_video": False,
        })
        self.assertEqual(code, 200)
        main = self._wait_main_done()
        self.assertTrue(main["ok"], main)

        # 历史能看到记录
        code, hist = self._get("/api/history")
        self.assertEqual(code, 200)
        self.assertGreaterEqual(len(hist["batches"]), 1)

        # 设置更新 & 缓存清理
        code, s = self._post("/api/settings", {
            "template_other": "{taken_ymd}_{orig_stem}",
            "columns_photos": ["label_name", "size_text", "taken_at"],
        })
        self.assertEqual(code, 200)
        self.assertEqual(s["settings"]["template_other"], "{taken_ymd}_{orig_stem}")
        self.assertEqual(s["settings"]["columns_photos"], ["label_name", "size_text", "taken_at"])

        code, c = self._post("/api/cache/clear-thumbs", {})
        self.assertEqual(code, 200)
        self.assertTrue(c["ok"])

        code, c = self._post("/api/cache/clear-scan", {})
        self.assertEqual(code, 200)
        self.assertTrue(c["ok"])

    def test_desktop_headless_probe(self) -> None:
        cfg2 = Config(self.root / "probe_cfg.json")
        db2 = Database(self.root / "probe.db")
        rc = desktop.run_desktop(["--headless-probe"], cfg=cfg2, db=db2)
        self.assertEqual(rc, 0)

    def test_single_instance_mutex_lock(self) -> None:
        lock_dir = self.root / "mutex_test"
        lock_dir.mkdir(exist_ok=True)
        l1 = desktop._SingleInstanceLock(lock_dir)
        try:
            self.assertTrue(l1.acquired)
            l2 = desktop._SingleInstanceLock(lock_dir)
            try:
                self.assertFalse(l2.acquired, "同目录第二次获取互斥锁必须拦截双开")
            finally:
                l2.release()
        finally:
            l1.release()
        l3 = desktop._SingleInstanceLock(lock_dir)
        try:
            self.assertTrue(l3.acquired, "释放后应可再次获取")
        finally:
            l3.release()

    def test_static_web_assets_cookie_auth_and_bindings(self) -> None:
        import re
        # 1. GET /?token=... 返回 HTML 且种下 HttpOnly lp_token Cookie
        code, hdrs, raw_html = self._req("GET", f"/?token={self.token}")
        self.assertEqual(code, 200)
        html = raw_html.decode("utf-8")
        self.assertIn("归帧 LivePair", html)
        set_cookie = hdrs.get("Set-Cookie") or ""
        self.assertIn(f"lp_token={self.token}", set_cookie)

        # 用 Cookie 也能通过 POST 鉴权（无需 X-LP-Token 头）
        code_ck, _, raw_ck = self._req(
            "POST", "/api/heartbeat", {}, with_token=False,
            headers={"Cookie": f"lp_token={self.token}"},
        )
        self.assertEqual(code_ck, 200)
        self.assertTrue(json.loads(raw_ck.decode("utf-8"))["ok"])

        # 2. CSS / JS 静态资源 200 返回
        code_css, _, raw_css = self._req("GET", "/style.css")
        self.assertEqual(code_css, 200)
        self.assertIn("--paper", raw_css.decode("utf-8"))

        code_js, _, raw_js = self._req("GET", "/app.js")
        self.assertEqual(code_js, 200)
        js_parts = [raw_js.decode("utf-8")]
        for script_src in re.findall(r'<script\s+[^>]*src="([^"]+)"', html):
            if script_src.startswith("/"):
                c_mod, _, raw_mod = self._req("GET", script_src)
                self.assertEqual(c_mod, 200, f"JS 资源加载失败: {script_src}")
                js_parts.append(raw_mod.decode("utf-8"))
        js = "\n".join(js_parts)

        # 3. 核对 HTML + JS 中所有 onclick/onchange/oninput 函数和 DOM ID 无遗漏
        defined = set(re.findall(r"(?:async\s+)?function\s+([A-Za-z0-9_]+)\s*\(", js))
        defined |= set(re.findall(r"const\s+([A-Za-z0-9_]+)\s*=\s*debounce\(", js))
        called = set()
        for src in (html, js):
            for expr in re.findall(r'on(?:click|change|input)="([^"]+)"', src):
                for fn in re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(", expr):
                    if fn not in ("event", "if", "stopPropagation", "preventDefault"):
                        called.add(fn)
        self.assertEqual(sorted(called - defined), [])

        all_ids = set(re.findall(r'id="([^"$]+)"', html)) | set(re.findall(r'id="([^"$]+)"', js))
        queried = set(re.findall(r'getElementById\([\'"]([A-Za-z0-9_\-]+)[\'"]\)', js))
        self.assertEqual(sorted(queried - all_ids), [])

    def test_switch_model_only_reruns_unconfirmed_or_selected(self) -> None:
        from unittest import mock
        from app.analysis import vidclass

        self._setup_and_scan()
        _, photos = self._get("/api/photos?cat=unconfirmed")
        self.assertGreaterEqual(len(photos["items"]), 1)
        unconf_id = photos["items"][0]["id"]
        # 再造一条已由旧模型 gemma4:e4b 分好为网图的记录（无规则命中）
        p_web = self.src / "already_web.png"
        from PIL import Image
        Image.new("RGB", (500, 500), (120, 80, 200)).save(p_web)
        self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status,width,height,placed) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
            (str(p_web), str(self.src), p_web.name, ".png", p_web.stat().st_size,
             1.0, 1.0, "photo", "ok", 500, 500),
        )
        web_id = self.db.q1("SELECT id FROM files WHERE name=?", (p_web.name,))["id"]
        self.db.x(
            "INSERT OR REPLACE INTO labels(file_id,label,confidence,source,evidence,engine,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (web_id, "web", 0.82, "engine", "旧模型已分好", "gemma4:e4b", "2026-11-22 00:00:00"),
        )
        self.db.x(
            "UPDATE labels SET engine='gemma4:e4b', label='unconfirmed', confidence=0 WHERE file_id=?",
            (unconf_id,),
        )

        seen_paths: list[str] = []

        class FakeStrongEngine:
            name = "qwen3-vl:8b"
            model = "qwen3-vl:8b"
            provider = "Ollama"
            ready = True
            error = ""

            def suggest(self, path: str):
                seen_paths.append(Path(path).name)
                return ("meme", 0.88, "强模型判出表情包")

        with mock.patch("app.vision.load", return_value=FakeStrongEngine()):
            # 1. 换强模型点「AI 识别待确认」：只应跑 unconf_id，绝不重扫 already_web.png
            code, res = self._post("/api/photos/ai-start", {
                "scope": "unconfirmed", "model": "qwen3-vl:8b",
            })
            self.assertEqual(code, 200, res)
            self.assertEqual(res["count"], 1)
            deadline = time.time() + 15
            while time.time() < deadline:
                _, snap = self._get("/api/tasks")
                if not snap["ai"]["running"]:
                    break
                time.sleep(0.05)

            self.assertNotIn("already_web.png", seen_paths, "已分好的网图绝不该被换模型重扫")
            row_web = self.db.q1("SELECT label, engine FROM labels WHERE file_id=?", (web_id,))
            self.assertEqual(row_web["label"], "web")
            self.assertEqual(row_web["engine"], "gemma4:e4b")
            row_unc = self.db.q1("SELECT label, engine FROM labels WHERE file_id=?", (unconf_id,))
            self.assertEqual(row_unc["label"], "meme")
            self.assertEqual(row_unc["engine"], "qwen3-vl:8b")

            # 2. 显式勾选 already_web.png 点「AI 重判选中」：应只跑这一张
            seen_paths.clear()
            code, res = self._post("/api/photos/ai-start", {
                "scope": "selected", "model": "qwen3-vl:8b", "file_ids": [web_id],
            })
            self.assertEqual(code, 200, res)
            self.assertEqual(res["count"], 1)
            deadline = time.time() + 15
            while time.time() < deadline:
                _, snap = self._get("/api/tasks")
                if not snap["ai"]["running"]:
                    break
                time.sleep(0.05)
            self.assertEqual(seen_paths, ["already_web.png"])
            row_web2 = self.db.q1("SELECT label, engine FROM labels WHERE file_id=?", (web_id,))
            self.assertEqual(row_web2["label"], "meme")
            self.assertEqual(row_web2["engine"], "qwen3-vl:8b")

        # 3. 视频 only_pending=True 同样不重扫已高置信分好的视频
        _, vids = self._get("/api/videos?cat=all")
        if vids["items"]:
            vid = vids["items"][0]["id"]
            self.db.x(
                "INSERT OR REPLACE INTO labels(file_id,label,confidence,source,evidence,engine,updated_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (vid, "video_shot", 0.8, "engine", "已分好", "gemma4:e4b", "2026-11-22 00:00:00"),
            )
            st = vidclass.classify_videos(self.db, engine=FakeStrongEngine(), only_pending=True)
            self.assertEqual(st["total"], 0)

    def test_reset_and_load_history_cache_roundtrip(self) -> None:
        self._setup_and_scan()
        _, ov_before = self._get("/api/overview")
        orig_total = ov_before["progress"]["total"]
        self.assertGreater(orig_total, 0)

        # 做一条手动决定，验证重置后清空、加载历史缓存后完整找回
        _, photos = self._get("/api/photos?cat=unconfirmed")
        pid = photos["items"][0]["id"]
        self._post("/api/photos/relabel", {"file_ids": [pid], "label": "meme"})
        src_files_before = sorted(p.name for p in self.src.rglob("*") if p.is_file())

        # 1. 重新开始（不保留设置）：清空当前索引与配置，并自动落一份 backups/ 快照
        code, rst = self._post("/api/cache/reset", {"keep_settings": False, "clear_thumbs": False})
        self.assertEqual(code, 200, rst)
        self.assertTrue(rst["ok"])
        self.assertTrue(rst["backup_dir"])
        self.assertTrue((Path(rst["backup_dir"]) / "library.db").is_file())

        _, ov_empty = self._get("/api/overview")
        self.assertEqual(ov_empty["progress"]["total"], 0)
        self.assertEqual(ov_empty["sources"], [])
        self.assertEqual(ov_empty["target"], "")
        # 原照片文件夹纹丝不动
        self.assertEqual(sorted(p.name for p in self.src.rglob("*") if p.is_file()), src_files_before)

        # 2. 查询历史缓存列表：自动发现刚才重置前的快照
        code, hs = self._get("/api/cache/history-sources")
        self.assertEqual(code, 200)
        paths = [c["path"] for c in hs["candidates"]]
        self.assertIn(rst["backup_dir"], paths)
        snap_info = next(c for c in hs["candidates"] if c["path"] == rst["backup_dir"])
        self.assertEqual(snap_info["files"], orig_total)
        self.assertGreaterEqual(snap_info["decisions"], 1)

        # 3. 异常路径拦截
        bad_dir = self.root / "no_db_here"
        bad_dir.mkdir(exist_ok=True)
        code_bad, _ = self._post("/api/cache/load", {"path": str(bad_dir)})
        self.assertEqual(code_bad, 400)
        code_same, _ = self._post("/api/cache/load", {"path": str(self.root)})
        self.assertEqual(code_same, 400)

        # 4. 热加载历史缓存：无需重启，立刻找回全部文件、目录配置和手动决定
        code, loaded = self._post("/api/cache/load", {
            "path": rst["backup_dir"], "load_config": True, "load_thumbs": True,
        })
        self.assertEqual(code, 200, loaded)
        self.assertTrue(loaded["ok"])
        self.assertEqual(loaded["files"], orig_total)
        self.assertGreaterEqual(loaded["decisions"], 1)

        _, ov_restored = self._get("/api/overview")
        self.assertEqual(ov_restored["progress"]["total"], orig_total)
        self.assertEqual(len(ov_restored["sources"]), 1)
        self.assertEqual(ov_restored["target"], str(self.dst))
        # 更新 self.db 引用指向新打开的库，确保 tearDown 正常收尾
        self.db = self.server.db

    def test_code_review_regressions(self) -> None:
        from PIL import Image
        from app.analysis import classify, dedupe, livepair, screens, vidclass
        from app.analysis.scanner import Scanner
        from app.executor import Executor
        from app.pipeline import Pipeline
        from app.planner import Planner, active_live_photo_ids

        # 1. P0 #1 & #14：续跑中断的删除批次绝不删未勾选的 b2；保留者被改写后拒绝删副本
        d_root = self.root / "cr_dups"
        d_root.mkdir(exist_ok=True)
        a1, a2 = d_root / "a1.jpg", d_root / "a2.jpg"
        b1, b2 = d_root / "b1.jpg", d_root / "b2.jpg"
        Image.new("RGB", (200, 200), (11, 22, 33)).save(a1)
        a2.write_bytes(a1.read_bytes())
        Image.new("RGB", (200, 200), (99, 88, 77)).save(b1)
        b2.write_bytes(b1.read_bytes())

        cfg_d = Config(self.root / "cr_cfg.json")
        cfg_d.add_source(str(d_root), "ssd")
        cfg_d.set_target(str(self.root / "cr_out"))
        db_d = Database(self.root / "cr_d.db")
        try:
            Scanner(cfg_d, db_d).scan()
            dedupe.find_duplicates(db_d, cfg_d.target)
            # 找出两组的非保留副本 ID
            dups = db_d.q(
                "SELECT m.file_id, g.keeper_id, f.name FROM dup_members m "
                "JOIN dup_groups g ON g.id=m.group_id JOIN files f ON f.id=m.file_id "
                "WHERE m.file_id != g.keeper_id ORDER BY f.name"
            )
            self.assertEqual(len(dups), 2)
            only_a = dups[0]["file_id"]
            other_b = dups[1]["file_id"]
            other_b_path = db_d.q1("SELECT path FROM files WHERE id=?", (other_b,))["path"]

            # 模拟只勾选 only_a，但在第一个文件动手前就被中断
            ex_stop = Executor(db_d, cfg_d, should_stop=lambda: True)
            r_int = ex_stop.delete_duplicates(only_ids=[only_a])
            self.assertTrue(r_int.interrupted)
            self.assertEqual(r_int.done, 0)

            # 续跑该批次：只能删 only_a，绝不能把未勾选的 other_b 删掉
            ex_res = Executor(db_d, cfg_d)
            r_res = ex_res.resume(r_int.batch_id)
            self.assertEqual(r_res.done, 1)
            self.assertTrue(os.path.exists(other_b_path), "未勾选的重复组副本绝不能被续跑误删")

            # #14：篡改第二组的保留者文件内容后，删副本必须被拦下
            keeper_b_id = dups[1]["keeper_id"]
            keeper_b_path = Path(db_d.q1("SELECT path FROM files WHERE id=?", (keeper_b_id,))["path"])
            keeper_b_path.write_bytes(b"modified-after-scan")
            r_tamper = ex_res.delete_duplicates(only_ids=[other_b])
            self.assertEqual(r_tamper.done, 0)
            self.assertEqual(r_tamper.failed, 1)
            self.assertTrue(os.path.exists(other_b_path), "保留者被改写后绝不能删掉唯一原版副本")
        finally:
            db_d.close()

        # 2. P1 #2, #3, #5：拆开冲突对 (P,V2) 后，(P,V1) 自动升格为 certain，且重跑配对不会锁死 P
        db_lp = Database(self.root / "cr_lp.db")
        try:
            def add_f(name, kind, w, h, dur, cid, sha):
                p = self.root / name
                p.write_bytes(sha.encode("utf-8") * 20)
                return db_lp.x(
                    "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status,"
                    "width,height,duration,taken_at,apple_id,sha256,placed) "
                    "VALUES(?,?,?,?,?,1,1,?,'ok',?,?,?,'2024-06-01 12:00:00',?,?,0)",
                    (str(p), str(self.root), name, Path(name).suffix.lower(),
                     p.stat().st_size, kind, w, h, dur, cid, sha),
                )

            pid = add_f("P.HEIC", "photo", 4032, 3024, 0, "CID-CONFLICT-1", "sha_p")
            v1_id = add_f("V1.MOV", "video", 1440, 1080, 2.5, "CID-CONFLICT-1", "sha_v1")
            v2_id = add_f("V2.MOV", "video", 1440, 1080, 2.5, "CID-CONFLICT-1", "sha_v2")

            pipe = Pipeline(cfg_d, db_lp)
            pipe.pair(visual=False)
            c_rows = db_lp.q("SELECT * FROM live_pairs WHERE photo_id=? ORDER BY video_id", (pid,))
            self.assertEqual(len(c_rows), 2)
            self.assertEqual(c_rows[0]["tier"], livepair.TIER_CONFLICT)

            # 拆开错误的 (P, V2)
            pair_v1 = next(r for r in c_rows if r["video_id"] == v1_id)
            pair_v2 = next(r for r in c_rows if r["video_id"] == v2_id)
            pipe.confirm_live([pair_v2["id"]], "rejected")

            # 剩下的 (P, V1) 应立即自动解除 conflict 升格为 certain
            after_v1 = db_lp.q1("SELECT * FROM live_pairs WHERE id=?", (pair_v1["id"],))
            self.assertEqual(after_v1["tier"], livepair.TIER_CERTAIN)

            # 重新跑一次配对：(P, V1) 依然能配成 certain，P 没有被 (P, V2) 的拆开锁死
            pipe.pair(visual=False)
            active_v1 = db_lp.q1(
                "SELECT * FROM live_pairs WHERE photo_id=? AND video_id=? AND decision!='rejected'",
                (pid, v1_id),
            )
            self.assertIsNotNone(active_v1)
            self.assertEqual(active_v1["tier"], livepair.TIER_CERTAIN)

            # #3：possible 档未审核照片也必须在 active_live_photo_ids 锁定范围内
            pid_pos = add_f("POS.JPG", "photo", 4032, 3024, 0, "", "sha_pos_p")
            vid_pos = add_f("POS.MOV", "video", 1440, 1080, 2.5, "", "sha_pos_v")
            db_lp.x(
                "INSERT INTO live_pairs(pair_key,photo_id,video_id,tier,score,evidence,decision) "
                "VALUES(?,?,?,'possible',55,'[]','pending')",
                (f"{pid_pos}-{vid_pos}", pid_pos, vid_pos),
            )
            db_lp.x(
                "INSERT INTO labels(file_id,label,confidence,source,evidence,engine) "
                "VALUES(?,'selfshot',0.99,'engine','exif','rule')",
                (pid_pos,),
            )
            self.assertIn(pid_pos, active_live_photo_ids(db_lp))
            plan_p = Planner(db_lp, cfg_d).plan_labels()
            self.assertNotIn(pid_pos, [i.file_id for i in plan_p.items])
        finally:
            db_lp.close()

        # 3. P1 #6, #7, #8, #13, #20：歧义分辨率、视频规则、模型失败熔断与尺寸分桶
        # 1080×1920 的 JPG 不应被硬规则直接锁死为截图；1080×1920 的 PNG 或专属尺寸 1179×2556 则命中截图
        self.assertIsNone(classify.rule_label({
            "make": "", "model": "", "width": 1080, "height": 1920, "name": "wall.jpg", "ext": ".jpg",
        }))
        self.assertEqual(classify.rule_label({
            "make": "", "model": "", "width": 1080, "height": 1920, "name": "shot.png", "ext": ".png",
        })[0], "screenshot")
        self.assertEqual(classify.rule_label({
            "make": "", "model": "", "width": 1179, "height": 2556, "name": "img.jpg", "ext": ".jpg",
        })[0], "screenshot")

        # 竖屏 1080×1920 45s 无设备视频不能被硬规则直接判成录屏；带设备型号判 video_shot；横屏 15 分钟判 video_other
        v_1080 = vidclass.suggest({"width": 1080, "height": 1920, "duration": 45, "make": "", "model": ""}, engine=None)
        self.assertNotEqual(v_1080[0], "video_screen")
        v_cam = vidclass.suggest({"width": 1080, "height": 1920, "duration": 45, "make": "Apple", "model": "iPhone 15"}, engine=None)
        self.assertEqual(v_cam[0], "video_shot")
        v_long = vidclass.suggest({"width": 1920, "height": 1080, "duration": 900, "make": "", "model": ""}, engine=None)
        self.assertEqual(v_long[0], "video_other")
        self.assertGreaterEqual(v_long[1], 0.8)

        # _size_bucket 量化分桶：1279 和 1280 归入同一桶
        self.assertEqual(classify._size_bucket(1279, 1000), classify._size_bucket(1280, 1000))

        # #8：模型调用失败写 engine='error' 且连续 3 次失败自动熔断
        db_err = Database(self.root / "cr_err.db")
        try:
            for i in range(5):
                db_err.x(
                    "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status,width,height,placed) "
                    "VALUES(?,?,?,'.jpg',1000,1,1,'photo','ok',500,400,0)",
                    (f"C:/e/{i}.jpg", "C:/e", f"{i}.jpg"),
                )

            class FailingEngine:
                name = "gemma4:e4b"
                provider = "Ollama"
                ready = True
                last_failed = True
                calls = 0

                def suggest(self, path: str):
                    self.calls += 1
                    self.last_failed = True
                    return ("unconfirmed", 0.0, "连接超时")

            fe = FailingEngine()
            st_err = classify.classify_all(db_err, engine=fe, skip_engine="gemma4:e4b")
            self.assertEqual(fe.calls, 3, "连续 3 次失败后必须触发熔断停止")
            err_engines = [r["engine"] for r in db_err.q("SELECT engine FROM labels")]
            self.assertEqual(err_engines, ["error", "error", "error"])
        finally:
            db_err.close()


    def test_source_subfolder_missing_marks_offline_and_preserves_records(self) -> None:
        """在线盘符下的来源子目录被改名/移走后，overview 必须标为离线且增量扫描不误清历史记录。"""
        sub_b = self.root / "src_offline_sub"
        sub_b.mkdir(parents=True, exist_ok=True)
        img_b = sub_b / "KEEP_HISTORY.jpg"
        from PIL import Image
        Image.new("RGB", (320, 240), (80, 120, 160)).save(img_b, "JPEG")

        code, _ = self._post("/api/sources/add", {"path": str(sub_b), "disk": "ssd"})
        self.assertEqual(code, 200)
        self._post("/api/scan", {"mode": "full", "with_ai": False})
        self._wait_main_done()

        sub_b_moved = self.root / "src_offline_sub_moved"
        sub_b.rename(sub_b_moved)
        try:
            code, ov = self._get("/api/overview")
            self.assertEqual(code, 200)
            entry = next(s for s in ov["sources"] if s["path"] == str(sub_b))
            self.assertFalse(entry["online"], "改名后的来源子目录必须标记为离线")

            self._post("/api/scan", {"mode": "diff", "with_ai": False})
            self._wait_main_done()
            code, ph = self._get("/api/photos?cat=all&page=1&page_size=200")
            self.assertEqual(code, 200)
            names = {it["name"] for it in ph["items"]}
            self.assertIn("KEEP_HISTORY.jpg", names, "离线子目录的历史记录绝不能在增量扫描中被误清")
        finally:
            sub_b_moved.rename(sub_b)

    def test_custom_category_with_quotes_and_backslash_safe_delete(self) -> None:
        """含单引号与反斜杠的自定义分类增删不崩坏，且前端不再向 onclick 字符串直接拼接分类名。"""
        photos_js = (Path(__file__).resolve().parents[1] / "app" / "web" / "js" / "photos.js").read_text(encoding="utf-8")
        self.assertNotIn("deleteCustomCategory('${esc(c.key)}'", photos_js, "禁止把分类名直接拼入内联 onclick 字符串")
        self.assertIn("deleteCustomCategoryBtn(this)", photos_js)

        # 含非法路径分隔符反斜杠应被后端拦截
        bad_code, _ = self._post("/api/categories/add", {"name": "Mom's\\票据", "color": "#2563EB", "prompt": "测试"})
        self.assertEqual(bad_code, 400)
        # 含单引号的合法分类名必须能正常新增并安全删除
        code, res = self._post("/api/categories/add", {"name": "Mom's 票据", "color": "#2563EB", "prompt": "测试"})
        self.assertEqual(code, 200)
        key = (res.get("category") or {}).get("key") or res.get("key")
        self.assertTrue(key)
        code, del_res = self._post("/api/categories/delete", {"key": key})
        self.assertEqual(code, 200)
        self.assertTrue(del_res.get("ok"))

    def test_undo_preserves_new_user_file_at_original_path(self) -> None:
        """撤回批次时若原路径已被用户新建同名文件占用，绝不静默覆盖新文件。"""
        self._setup_and_scan()
        code, ph = self._get("/api/photos?cat=screenshot&page=1&page_size=20")
        self.assertEqual(code, 200)
        self.assertTrue(ph["items"], "需要至少 1 张已识别截图照片")
        item = ph["items"][0]
        orig_path = Path(item["path"])
        self.assertTrue(orig_path.exists())

        code, _ = self._post("/api/photos/move", {"file_ids": [item["id"]]})
        self.assertEqual(code, 200)
        main = self._wait_main_done()
        self.assertTrue(main["ok"], main)
        self.assertFalse(orig_path.exists())

        code, hist = self._get("/api/history")
        self.assertEqual(code, 200)
        batch = next(b for b in hist["batches"] if b["status"] == "done")
        marker = b"NEW_USER_FILE_DO_NOT_OVERWRITE_ON_UNDO"
        orig_path.write_bytes(marker)

        code, _ = self._post("/api/history/undo", {"batch_id": batch["id"]})
        self.assertEqual(code, 200)
        self._wait_main_done()
        self.assertEqual(orig_path.read_bytes(), marker, "撤回绝不能覆盖原路径上用户新建的文件")


if __name__ == "__main__":
    unittest.main()
