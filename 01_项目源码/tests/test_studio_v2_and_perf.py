"""Studio v2 单步独立 API + 先同大小去重复用 Exif + 按盘型调度回归测试。"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image  # noqa: E402

from app.analysis import classify, dedupe, livepair  # noqa: E402
from app.analysis.scanner import Scanner  # noqa: E402
from app.config import Config  # noqa: E402
from app.db import Database  # noqa: E402
from app.media import probe  # noqa: E402
from app.web_server import LocalWebServer  # noqa: E402


class TestStudioV2AndPerf(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.src = self.base / "来源"
        self.src.mkdir(parents=True, exist_ok=True)
        self.cfg = Config(self.base / "config.json")
        self.cfg.set_target(str(self.base / "整理"))
        self.cfg.add_source(str(self.src), "hdd")
        self.db = Database(self.base / "t.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_scanner_prededupe_reuses_exif_within_batch_and_across_scans(self) -> None:
        # 制造 3 份字节完全相同的照片 + 1 份唯一大小照片
        p1 = self.src / "A_001.jpg"
        p2 = self.src / "A_001_copy1.jpg"
        p3 = self.src / "A_001_copy2.jpg"
        p_uniq = self.src / "UNIQUE.jpg"

        Image.new("RGB", (640, 480), (40, 90, 140)).save(p1, quality=92)
        shutil.copy2(p1, p2)
        shutil.copy2(p1, p3)
        Image.new("RGB", (800, 600), (180, 70, 50)).save(p_uniq, quality=95)

        probed_paths: list[str] = []
        orig_probe_many = probe.probe_many

        def spy_probe_many(paths, et=None):
            probed_paths.extend(paths)
            return orig_probe_many(paths, et)

        with mock.patch.object(probe, "probe_many", side_effect=spy_probe_many):
            st1 = Scanner(self.cfg, self.db).scan()

        self.assertEqual(st1.new, 4)
        self.assertEqual(st1.reused_exif, 2, "同批次 3 份同哈希副本只应探测 1 次，其余 2 份复用 Exif")
        self.assertEqual(len(probed_paths), 2, "probe_many 只应被传进 1 个唯一文件 + 1 个副本代表")

        rows = self.db.q("SELECT name, width, height, sha256 FROM files WHERE name LIKE 'A_001%'")
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["width"] == 640 and r["height"] == 480 for r in rows))
        self.assertTrue(all(r["sha256"] for r in rows), "预去重算出的 sha256 应直接落库复用")
        self.assertEqual(len({r["sha256"] for r in rows}), 1)

        # 第二次扫描新增第 4 份同哈希副本：直接命中历史库元数据，probe_many 零调用
        p4 = self.src / "A_001_copy3.jpg"
        shutil.copy2(p1, p4)
        probed_paths.clear()
        with mock.patch.object(probe, "probe_many", side_effect=spy_probe_many):
            st2 = Scanner(self.cfg, self.db).scan()
        self.assertEqual(st2.new, 1)
        self.assertEqual(st2.reused_exif, 1)
        self.assertEqual(len(probed_paths), 0, "命中历史库同哈希副本不应再调用 ExifTool")

    def test_dedupe_two_stage_quick_hash_skips_full_sha_for_diff_large_files_and_hdd_serial(self) -> None:
        # 构造两个 >256KB、字节大小完全相同但头部不同的大文件
        f1 = self.src / "BIG_1.jpg"
        f2 = self.src / "BIG_2.jpg"
        f1.write_bytes(b"A" * 300_000)
        f2.write_bytes(b"B" * 300_000)
        # 再构造两个 >256KB 完全相同的副本
        f3 = self.src / "SAME_1.jpg"
        f4 = self.src / "SAME_2.jpg"
        payload = b"XYZ123" * 50_000
        f3.write_bytes(payload)
        f4.write_bytes(payload)

        for p in (f1, f2, f3, f4):
            self.db.x(
                "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status,disk) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (str(p), str(p.parent), p.name, ".jpg", p.stat().st_size, 1000.0, 1000.0, "photo", "ok", "hdd"),
            )

        full_hashed: list[str] = []
        active = 0
        max_active = 0
        lock = threading.Lock()
        orig_sha = dedupe.sha256_of

        def spy_sha(path, block=1024 * 1024):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                full_hashed.append(Path(path).name)
                time.sleep(0.01)
                return orig_sha(path, block)
            finally:
                with lock:
                    active -= 1

        with mock.patch.object(dedupe, "sha256_of", side_effect=spy_sha):
            st = dedupe.find_duplicates(self.db, self.cfg.target, workers=4)

        self.assertEqual(st.groups, 1)
        self.assertEqual(max_active, 1, "机械盘/HDD 算哈希必须严格单线程顺序读")
        self.assertEqual(set(full_hashed), {"SAME_1.jpg", "SAME_2.jpg"}, "头尾快筛不同的大文件不应算全量 SHA-256")

    def test_classify_vlm_skips_redundant_duplicate_copies(self) -> None:
        p1 = self.src / "IMG_KEEP.jpg"
        p2 = self.src / "IMG_DUP.jpg"
        Image.new("RGB", (600, 400), (90, 120, 150)).save(p1, quality=90)
        shutil.copy2(p1, p2)

        Scanner(self.cfg, self.db).scan()
        dedupe.find_duplicates(self.db, self.cfg.target)

        seen_paths: list[str] = []

        class FakeEngine:
            name = "fake_vlm"
            ready = True

            def suggest(self, path):
                seen_paths.append(Path(path).name)
                return ("selfshot", 0.92, "测试模型")

        classify.classify_all(self.db, engine=FakeEngine())
        self.assertEqual(len(seen_paths), 1, "AI 视觉分类应跳过重复组里的冗余副本，只算保留原件")

    def test_standalone_step_apis_and_studio_v2_frontend_assets(self) -> None:
        p1 = self.src / "P1.jpg"
        Image.new("RGB", (400, 300), (20, 40, 60)).save(p1)

        srv = LocalWebServer(self.cfg, self.db, port=0)
        srv.start()
        try:
            base_url = f"http://127.0.0.1:{srv.port}"
            token = srv.state.token

            def post(path: str, payload: dict):
                req = urllib.request.Request(
                    base_url + path,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-LP-Token": token},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            def wait_idle():
                for _ in range(80):
                    req = urllib.request.Request(base_url + "/api/tasks", headers={"X-LP-Token": token})
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        st = json.loads(resp.read().decode("utf-8"))
                    if not st["main"]["running"]:
                        return st["main"]
                    time.sleep(0.05)
                raise AssertionError("task timeout")

            for ep in ("/api/scan-only", "/api/dedupe-only", "/api/pair-only"):
                code, res = post(ep, {})
                self.assertEqual(code, 200, ep)
                self.assertTrue(res["ok"], f"{ep} failed: {res}")
                done = wait_idle()
                self.assertTrue(done["ok"], f"{ep} task failed: {done}")

            # 静态前端资产检查：确认 Studio v2 关键元素与函数完整
            web_dir = Path(__file__).resolve().parent.parent / "app" / "web"
            html = (web_dir / "index.html").read_text(encoding="utf-8")
            css = (web_dir / "style.css").read_text(encoding="utf-8")
            js = "\n".join(f.read_text(encoding="utf-8") for f in sorted((web_dir / "js").glob("*.js")))
            for needle in ("studio-shell", "startScanOnly()", "startDedupeOnly()", "startPairOnly()", "toggleLiveDarkroom()", "toggleTheme()"):
                self.assertIn(needle, html)
            self.assertIn("darkroom-stage", css)
            self.assertIn('[data-theme="dark"]', css)
            for fn in ("async function startScanOnly", "async function startDedupeOnly", "async function startPairOnly", "function renderLiveDarkroom"):
                self.assertIn(fn, js)
            self.assertNotIn("/api/media/${", js)
            self.assertNotIn('loading="lazy"', js)
        finally:
            srv.stop()

    def test_darkroom_media_route_offline_drive_guard_and_thumb_race(self):
        """回归：暗房 /api/media/<id> 兼容、离线盘秒返 no-store 占位图、Windows 并发写缩略图竞争。"""
        from PIL import Image
        from app.media import thumbs
        from app.web_server import LocalWebServer

        p1 = self.src / "darkroom_sample.jpg"
        Image.new("RGB", (400, 300), (80, 120, 200)).save(p1, "JPEG")
        Scanner(self.cfg, self.db).scan()
        row = self.db.q1("SELECT id FROM files WHERE name='darkroom_sample.jpg'")
        self.assertIsNotNone(row)
        fid = row["id"]

        # 1) 并发写缩略图竞争：os.replace 报 PermissionError 但目标缓存文件已由并发线程写好时仍返回有效路径
        cp = thumbs.ensure(p1)
        self.assertIsNotNone(cp)
        self.assertTrue(cp.exists())
        cp_copy = cp.read_bytes()
        cp.unlink()

        def _racy_replace(src_tmp, dst_cp):
            Path(dst_cp).write_bytes(cp_copy)
            raise PermissionError("locked by sibling thread")

        with mock.patch("os.replace", side_effect=_racy_replace):
            cp2 = thumbs.ensure(p1)
            self.assertIsNotNone(cp2)
            self.assertEqual(cp2.read_bytes(), cp_copy)

        # 2) /api/media?id= 与 /api/media/<id> 均返回 200；离线盘秒返“磁盘离线”SVG 且 no-store
        srv = LocalWebServer(self.cfg, self.db, port=0)
        srv.start()
        try:
            base = f"http://127.0.0.1:{srv.port}"
            hdrs = {"X-LP-Token": srv.state.token}
            for ep in (f"/api/media?id={fid}", f"/api/media/{fid}"):
                req = urllib.request.Request(base + ep, headers=hdrs)
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200, ep)
                    self.assertGreater(len(resp.read()), 100)

            with mock.patch.object(srv.state, "drive_reachable", return_value=False):
                req = urllib.request.Request(f"{base}/api/thumb?id={fid}&mode=photo", headers=hdrs)
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("image/svg+xml", resp.headers.get("Content-Type", ""))
                    self.assertIn("no-store", resp.headers.get("Cache-Control", ""))
                    body = resp.read().decode("utf-8")
                    self.assertIn("磁盘离线", body)
        finally:
            srv.stop()

    def test_step3_folds_identical_copies_without_cross_conflict(self) -> None:
        """Step 3 入口折叠同内容副本，LP_20220924_190915 与 _1 不交叉冲突且折叠数计入 stats.folded。"""
        from app.media import hash as ihash

        h_same = 0xA5A55A5AF00F0FF0
        rows = [
            ("C:/nas/LP_20220924_190915.heic", "LP_20220924_190915.heic", "photo", 4032, 3024, 0.0, "2022-09-24 19:09:15", 0, "sha_photo_1", ihash.to_hex(h_same)),
            ("C:/nas/LP_20220924_190915_1.heic", "LP_20220924_190915_1.heic", "photo", 4032, 3024, 0.0, "2022-09-24 19:09:15", 0, "sha_photo_1", ihash.to_hex(h_same)),
            ("C:/nas/LP_20220924_190915.mov", "LP_20220924_190915.mov", "video", 1440, 1080, 2.5, "2022-09-24 19:09:15", 1, "sha_video_1", None),
            ("C:/nas/LP_20220924_190915_1.mov", "LP_20220924_190915_1.mov", "video", 1440, 1080, 2.5, "2022-09-24 19:09:15", 1, "sha_video_1", None),
        ]
        for path, name, kind, w, h, dur, taken, still, sha, ph in rows:
            self.db.x(
                "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status,"
                "width,height,duration,taken_at,has_still_image_time,sha256,phash) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (path, str(Path(path).parent), name, Path(name).suffix.lower(),
                 123456, 1000.0, 1000.0, kind, "ok", w, h, dur, taken, still, sha, ph),
            )

        vf_calls: list[str] = []

        def fake_vf(path, count=7):
            vf_calls.append(str(path))
            return [h_same]

        with mock.patch.object(ihash, "video_frames", side_effect=fake_vf):
            st = livepair.LivePairer(self.db, self.cfg, visual=True).run()

        self.assertEqual(st.folded, 2, "照片副本与视频副本各应折叠 1 个")
        self.assertEqual(st.conflict, 0, "同内容副本折叠后不应产生交叉冲突")
        self.assertEqual(st.strong, 1)
        self.assertEqual(len(self.db.q("SELECT * FROM live_pairs")), 1)
        self.assertLessEqual(len(vf_calls), 1, "被折叠的视频副本不应进入视觉比对")

    def test_video_frames_persisted_and_reused_across_step3_pass4_and_reruns(self) -> None:
        """files.frames 读写复用：同轮 Step 3→Pass 4 只解码一次，重跑直接读库零解码。"""
        from app.media import hash as ihash

        h_target = 0x5A3C96C3A5693C5A
        h_wrong = 0x0F0FF0F03333CCCC
        # 照片 A 时间近但画面不同（触发 Step 3 抽帧后落败），照片 B 跨年但画面完全吻合（触发 Pass 4）
        self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status,"
            "width,height,taken_at,sha256,phash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("C:/nas/NEAR_WRONG.heic", "C:/nas", "NEAR_WRONG.heic", ".heic",
             50000, 1000.0, 1000.0, "photo", "ok", 4032, 3024, "2024-05-01 12:00:00", "sha_a", ihash.to_hex(h_wrong)),
        )
        p_real = self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status,"
            "width,height,taken_at,sha256,phash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("C:/nas/OLD_REAL.heic", "C:/nas", "OLD_REAL.heic", ".heic",
             50001, 1000.0, 1000.0, "photo", "ok", 4032, 3024, "2021-01-01 10:00:00", "sha_b", ihash.to_hex(h_target)),
        )
        vid = self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status,"
            "width,height,duration,taken_at,has_still_image_time,sha256) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("C:/nas/CLIP.mov", "C:/nas", "CLIP.mov", ".mov",
             80000, 1000.0, 1000.0, "video", "ok", 1440, 1080, 2.5, "2024-05-01 12:00:02", 1, "sha_v"),
        )

        call_count = 0

        def fake_vf(path, count=7):
            nonlocal call_count
            call_count += 1
            return [h_target]

        with mock.patch.object(ihash, "video_frames", side_effect=fake_vf):
            st1 = livepair.LivePairer(self.db, self.cfg, visual=True).run()

        self.assertEqual(call_count, 1, "同轮 Step 3 与 Pass 4 必须复用内存缓存，只抽帧一次")
        self.assertEqual(st1.strong, 1)
        pair1 = self.db.q1("SELECT photo_id FROM live_pairs WHERE video_id=?", (vid,))
        self.assertEqual(pair1["photo_id"], p_real)
        saved_frames = self.db.scalar("SELECT frames FROM files WHERE id=?", (vid,))
        self.assertEqual(ihash.deserialize(saved_frames), [h_target], "非空抽帧指纹应写回 files.frames")

        # 第二轮重跑：直接命中 files.frames，零次调用 ihash.video_frames
        call_count = 0
        with mock.patch.object(ihash, "video_frames", side_effect=fake_vf):
            st2 = livepair.LivePairer(self.db, self.cfg, visual=True).run()

        self.assertEqual(call_count, 0, "重跑配对命中 files.frames 时不应再次解码视频")
        self.assertEqual(st2.strong, 1)

    def test_dhash_file_prefers_ssd_thumb_cache_and_preserves_jpeg_exif_orientation(self) -> None:
        """dhash_file 优先复用本地 SSD 缩略图缓存；无缓存 JPEG 走 draft 同时保留 exif_transpose 方向一致。"""
        from PIL import ImageDraw, ImageOps
        from app.media import hash as ihash, thumbs

        # 1) 构造带 EXIF 旋转（Orientation=6）的高信息量测试 JPEG
        p_rot = self.src / "rot_test.jpg"
        im = Image.new("RGB", (960, 640), (25, 35, 45))
        dr = ImageDraw.Draw(im)
        dr.rectangle((0, 0, 480, 320), fill=(240, 200, 90))
        dr.ellipse((520, 220, 900, 580), fill=(90, 220, 240))
        exif = im.getexif()
        exif[274] = 6  # Rotate 90 CW
        im.save(p_rot, "JPEG", quality=92, exif=exif)

        # 基准：标准 exif_transpose 全图解码的 dHash
        with Image.open(p_rot) as ref:
            ref = ImageOps.exif_transpose(ref).convert("RGB")
            ref.thumbnail((256, 256), Image.Resampling.LANCZOS)
            ref_hash = ihash.dhash_image(ref)

        # 无缩略图缓存时：走 JPEG draft("L", (256, 256)) + exif_transpose，方向与哈希必须一致
        cp = thumbs.cache_path(p_rot, thumbs.THUMB_SIZE)
        if cp.exists():
            cp.unlink()
        h_draft = ihash.dhash_file(p_rot)
        self.assertTrue(ihash.is_informative(h_draft))
        self.assertLessEqual(ihash.hamming(h_draft, ref_hash), 2, "JPEG draft 必须保留 exif_transpose 方向一致")

        # 2) 生成本地 SSD 缩略图缓存后，dhash_file 必须只打开缓存图，绝不读原图
        ensured = thumbs.ensure(p_rot)
        self.assertIsNotNone(ensured)
        opened_paths: list[str] = []
        orig_open = Image.open

        def spy_open(fp, *args, **kwargs):
            opened_paths.append(str(fp))
            return orig_open(fp, *args, **kwargs)

        with mock.patch("PIL.Image.open", side_effect=spy_open), \
             mock.patch.object(thumbs, "load_image", side_effect=AssertionError("命中缩略图缓存不应回退 load_image")):
            h_cached = ihash.dhash_file(p_rot)

        self.assertEqual(opened_paths, [str(ensured)], "命中缩略图缓存时应只读本地 SSD 缩略图，零原图读取")
        self.assertLessEqual(ihash.hamming(h_cached, ref_hash), 2)

    def test_probe_many_skips_pillow_reopen_for_apple_without_id_and_sha256_4mb_block(self) -> None:
        """ExifTool 成功返回标签时不对无编号苹果图二次 Pillow 重开；sha256_of 默认读缓冲 4MB。"""
        import inspect

        p_apple = self.src / "IMG_APPLE_NO_ID.jpg"
        Image.new("RGB", (800, 600), (60, 100, 140)).save(p_apple, "JPEG")

        class FakeET:
            available = True

            def probe(self, paths):
                return {
                    str(p_apple): {
                        "SourceFile": str(p_apple),
                        "FileName": p_apple.name,
                        "Make": "Apple",
                        "Model": "iPhone 15 Pro",
                        "ImageWidth": 800,
                        "ImageHeight": 600,
                        "DateTimeOriginal": "2024:05:01 12:00:00",
                    }
                }

        with mock.patch.object(probe, "_apple_content_id_from_file", side_effect=AssertionError("不应二次重开原图")), \
             mock.patch("PIL.Image.open", side_effect=AssertionError("ExifTool 成功时不应调 Pillow 重开原图")):
            got = probe.probe_many([p_apple], FakeET())

        r = got[str(p_apple)]
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.apple_id, "")
        self.assertEqual((r.width, r.height), (800, 600))
        self.assertEqual(inspect.signature(dedupe.sha256_of).parameters["block"].default, 4 * 1024 * 1024)

    def test_tasks_finished_seq_monotonic_on_fast_completion_and_failure(self) -> None:
        """秒完/失败/停止任务均使 /api/tasks 的 finished_seq 严格单调递增，且前端已接入序列号与补轮询。"""
        srv = LocalWebServer(self.cfg, self.db, port=0)
        srv.start()
        try:
            base = f"http://127.0.0.1:{srv.port}"
            hdrs = {"X-LP-Token": srv.state.token}

            def get_tasks():
                req = urllib.request.Request(base + "/api/tasks", headers=hdrs)
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            def wait_main(target_fin: int):
                for _ in range(100):
                    snap = get_tasks()
                    if not snap["main"]["running"] and snap["main"]["finished_seq"] >= target_fin:
                        return snap["main"]
                    time.sleep(0.02)
                raise AssertionError(f"main finished_seq did not reach {target_fin}")

            def wait_ai(target_fin: int):
                for _ in range(100):
                    snap = get_tasks()
                    if not snap["ai"]["running"] and snap["ai"]["finished_seq"] >= target_fin:
                        return snap["ai"]
                    time.sleep(0.02)
                raise AssertionError(f"ai finished_seq did not reach {target_fin}")

            s0 = get_tasks()
            self.assertEqual(s0["main"]["finished_seq"], 0)
            self.assertEqual(s0["ai"]["finished_seq"], 0)

            # 1) 毫秒级秒完主任务
            ok, _ = srv.state.tasks.start_main("scan_only", "秒完任务", lambda p, s, st: "秒完")
            self.assertTrue(ok)
            m1 = wait_main(1)
            self.assertEqual(m1["finished_seq"], 1)
            self.assertTrue(m1["ok"])

            # 2) 异常失败主任务
            def boom(p, s, st):
                raise RuntimeError("模拟失败")

            ok, _ = srv.state.tasks.start_main("scan_only", "失败任务", boom)
            self.assertTrue(ok)
            m2 = wait_main(2)
            self.assertEqual(m2["finished_seq"], 2)
            self.assertFalse(m2["ok"])

            # 3) 被停止主任务
            started = threading.Event()

            def stoppable(p, s, st):
                started.set()
                while not s():
                    time.sleep(0.01)
                return "已停"

            ok, _ = srv.state.tasks.start_main("scan_only", "可停任务", stoppable)
            self.assertTrue(ok)
            self.assertTrue(started.wait(timeout=2.0))
            srv.state.tasks.stop_main()
            m3 = wait_main(3)
            self.assertEqual(m3["finished_seq"], 3)

            # 4) AI 秒完与异常失败同样单调递增
            ok, _ = srv.state.tasks.start_ai("photo", 1, lambda p, s, w, b, bi: "AI完成")
            self.assertTrue(ok)
            a1 = wait_ai(1)
            self.assertEqual(a1["finished_seq"], 1)

            def ai_boom(p, s, w, b, bi):
                raise RuntimeError("AI失败")

            ok, _ = srv.state.tasks.start_ai("photo", 1, ai_boom)
            self.assertTrue(ok)
            a2 = wait_ai(2)
            self.assertEqual(a2["finished_seq"], 2)
            self.assertIn("AI失败", a2["error"])

            # 5) 前端关键防漏刷逻辑检查
            js = "\n".join(f.read_text(encoding="utf-8") for f in sorted((Path(__file__).resolve().parent.parent / "app" / "web" / "js").glob("*.js")))
            for needle in ("lastMainFinishedSeq", "lastAiFinishedSeq", "pollPending", "cacheEpoch", "previewUrl"):
                self.assertIn(needle, js)
            self.assertNotIn('src="/api/media?id=${it.id}"', js)
        finally:
            srv.stop()

    def test_thumb_no_cache_etag_304_and_cache_epoch_changes_on_reset(self) -> None:
        """回归：/api/thumb 禁用长缓存并支持 If-None-Match 304；重置/清缓存刷新 cache_epoch。"""
        import urllib.error
        from app.media import thumbs

        p1 = self.src / "epoch_sample.jpg"
        Image.new("RGB", (400, 300), (140, 80, 50)).save(p1, "JPEG")
        Scanner(self.cfg, self.db).scan()
        row = self.db.q1("SELECT id FROM files WHERE name='epoch_sample.jpg'")
        self.assertIsNotNone(row)
        fid = row["id"]

        srv = LocalWebServer(self.cfg, self.db, port=0)
        srv.start()
        try:
            base = f"http://127.0.0.1:{srv.port}"
            hdrs = {"X-LP-Token": srv.state.token}

            def get_json(path: str):
                req = urllib.request.Request(base + path, headers=hdrs)
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            def post_json(path: str, payload: dict):
                req = urllib.request.Request(
                    base + path,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={**hdrs, "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            ov1 = get_json("/api/overview")
            ep1 = ov1.get("cache_epoch", "")
            self.assertTrue(ep1)

            # 1) /api/thumb 返回 Cache-Control 含 no-cache 且带 ETag
            req = urllib.request.Request(f"{base}/api/thumb?id={fid}&mode=photo&v={ep1}", headers=hdrs)
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                cc = resp.headers.get("Cache-Control", "")
                etag = resp.headers.get("ETag", "")
                self.assertIn("no-cache", cc)
                self.assertNotIn("max-age=86400", cc)
                self.assertTrue(etag)
                self.assertGreater(len(resp.read()), 100)

            # 2) If-None-Match 命中返回 304 Not Modified
            req304 = urllib.request.Request(
                f"{base}/api/thumb?id={fid}&mode=photo&v={ep1}",
                headers={**hdrs, "If-None-Match": etag},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req304, timeout=5)
            self.assertEqual(ctx.exception.code, 304)
            self.assertEqual(ctx.exception.headers.get("ETag"), etag)

            # 3) /api/media 也禁用长缓存
            req_m = urllib.request.Request(f"{base}/api/media?id={fid}&v={ep1}", headers=hdrs)
            with urllib.request.urlopen(req_m, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("no-cache", resp.headers.get("Cache-Control", ""))

            # 4) clear-thumbs 刷新 cache_epoch
            code, r_ct = post_json("/api/cache/clear-thumbs", {})
            self.assertEqual(code, 200)
            ep2 = r_ct.get("cache_epoch", "")
            self.assertTrue(ep2)
            self.assertNotEqual(ep2, ep1)

            # 5) reset_workspace(clear_thumbs=True) 清空缩略图并刷新 cache_epoch
            self.assertIsNotNone(thumbs.ensure(p1))
            code, r_rs = post_json("/api/cache/reset", {"keep_settings": True, "clear_thumbs": True})
            self.assertEqual(code, 200)
            ep3 = r_rs.get("cache_epoch", "")
            self.assertTrue(ep3)
            self.assertNotEqual(ep3, ep2)
            self.assertEqual(thumbs.cache_size(), 0)
            ov3 = get_json("/api/overview")
            self.assertEqual(ov3.get("cache_epoch"), ep3)
        finally:
            srv.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
