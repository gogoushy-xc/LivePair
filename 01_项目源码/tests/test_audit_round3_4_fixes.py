"""第 3 / 4 轮定向只读审计（1 P0 + 9 P1 + 7 P2）全量回归测试。

全部在临时目录执行，绝不触碰真实用户照片库与数据库。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Config
from app.db import Database, ENGINE_VERSION
from app import paths
from app.analysis import dedupe, livepair
from app.analysis.scanner import Scanner
from app.media import probe, thumbs
from app.pipeline import Pipeline
from app.server.ollama_setup import OllamaPullManager


def _make_tiny_jpeg(path: Path, color=(120, 180, 220)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (32, 24), color)
    img.save(path, format="JPEG", quality=85)


class TestRound3BackendAuditFixes(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = Path(self.td.name)
        self.db = Database(self.tmp / "test.db")
        self.cfg = Config(self.tmp / "config.json")
        self.cfg.set_target(str(self.tmp / "target"))

    def tearDown(self):
        self.db.close()
        self.td.cleanup()

    def _insert_file(
        self,
        p: Path,
        kind: str = "photo",
        size: int = 1000,
        mtime: float = 1700000000.0,
        sha256: str = "",
        status: str = "ok",
        engine_version: str = ENGINE_VERSION,
        source_root: str = "",
    ) -> int:
        np = paths.norm(p)
        cur = self.db.conn.execute(
            "INSERT INTO files (path, dir, name, ext, kind, size, mtime, sha256, status, engine_version, source_root, disk) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ssd')",
            (
                np,
                paths.norm(p.parent),
                p.name,
                p.suffix.lower(),
                kind,
                size,
                mtime,
                sha256,
                status,
                engine_version,
                paths.norm(source_root) if source_root else paths.norm(p.parent),
            ),
        )
        return cur.lastrowid

    # ---------- [P0] dedupe 物理别名去重 ----------
    def test_p0_dedupe_skips_physical_aliases_but_keeps_real_copies(self):
        real_a = self.tmp / "src" / "a.jpg"
        alias_b = self.tmp / "src" / "b_link.jpg"
        copy_c = self.tmp / "src" / "c_copy.jpg"
        real_a.parent.mkdir(parents=True, exist_ok=True)
        payload = b"LIVEPAIR_DEDUPE_TEST_PAYLOAD_" * 512
        real_a.write_bytes(payload)
        copy_c.write_bytes(payload)
        try:
            os.link(real_a, alias_b)
        except OSError:
            os.symlink(real_a, alias_b)

        sha = dedupe.sha256_of(str(real_a))
        sz = len(payload)

        # 只有原文件 + 别名：不得形成重复组
        self._insert_file(real_a, size=sz, sha256=sha)
        self._insert_file(alias_b, size=sz, sha256=sha)
        self.db.conn.commit()

        st1 = dedupe.find_duplicates(self.db, "")
        self.assertEqual(st1.groups, 0, "指向同一物理文件的路径别名不应被判成重复组")

        # 加入真正独立的副本 copy_c：应形成 1 组且成员数为 2（排除别名）
        self._insert_file(copy_c, size=sz, sha256=sha)
        self.db.conn.commit()
        st2 = dedupe.find_duplicates(self.db, "")
        self.assertEqual(st2.groups, 1)
        self.assertEqual(st2.redundant, 1)

    # ---------- [P1] Pipeline.scan 不得把离线源盘标成 missing ----------
    def test_p1_pipeline_scan_preserves_offline_root_files(self):
        online_root = self.tmp / "online_src"
        offline_root = self.tmp / "offline_src_missing"
        online_root.mkdir(parents=True, exist_ok=True)
        _make_tiny_jpeg(online_root / "IMG_20250101_100000.jpg")

        offline_file = offline_root / "old_photo.jpg"
        self._insert_file(offline_file, size=1234, source_root=str(offline_root))
        self.db.conn.commit()

        self.cfg.add_source(str(online_root), disk="ssd")
        self.cfg.add_source(str(offline_root), disk="hdd")
        pipe = Pipeline(self.cfg, self.db)
        res = pipe.scan()
        self.assertTrue(res.ok)

        row = self.db.conn.execute(
            "SELECT status FROM files WHERE path=?", (paths.norm(offline_file),)
        ).fetchone()
        self.assertEqual(row["status"], "ok", "离线未挂载源目录的文件不应被标成 missing")

    # ---------- [P1] Scanner._prededupe_pending 与 _adjust_copy_time ----------
    def test_p1_scanner_prededupe_skips_stale_engine_and_preserves_filename_time(self):
        src = self.tmp / "scan_src"
        p1 = src / "IMG_20240501_120000.jpg"
        old_file = self.tmp / "old_dir" / "old.jpg"
        _make_tiny_jpeg(p1)
        old_file.parent.mkdir(parents=True, exist_ok=True)
        old_file.write_bytes(p1.read_bytes())
        st = p1.stat()

        # 写入一条旧引擎版本的同内容记录，应不被 _prededupe_pending 复用来绕过重探针
        self._insert_file(old_file, size=st.st_size, engine_version="legacy_v0")
        self.db.conn.commit()

        sc = Scanner(self.cfg, self.db)
        sha_by_path, reused_db, rep_siblings, to_probe = sc._prededupe_pending([(paths.norm(p1), st, "photo", "ssd")])
        self.assertEqual(len(reused_db), 0, "旧 engine_version 记录不得被预去重复用")
        self.assertEqual(len(to_probe), 1)

        # _adjust_copy_time 应优先从文件名解析时间，而非直接用 mtime
        base_r = probe.ProbeResult(kind="photo", taken_at="2020-01-01 00:00:00", taken_src="mtime")
        adj = Scanner._adjust_copy_time(base_r, str(p1), st)
        self.assertEqual(adj.taken_at, "2024-05-01 12:00:00")
        self.assertEqual(adj.taken_src, "filename")

    # ---------- [P1] confirm_live & apply_decisions 全档位互斥 ----------
    def test_p1_confirm_live_and_apply_decisions_reject_siblings_all_tiers(self):
        pid = self._insert_file(self.tmp / "p1.jpg", kind="photo", sha256="sha_p1")
        v1 = self._insert_file(self.tmp / "v1.mov", kind="video", sha256="sha_v1")
        v2 = self._insert_file(self.tmp / "v2.mov", kind="video", sha256="sha_v2")
        c1 = self.db.conn.execute(
            "INSERT INTO live_pairs (pair_key, photo_id, video_id, tier, score, decision) VALUES ('pk1', ?, ?, 'strong', 90, 'pending')",
            (pid, v1),
        ).lastrowid
        c2 = self.db.conn.execute(
            "INSERT INTO live_pairs (pair_key, photo_id, video_id, tier, score, decision) VALUES ('pk2', ?, ?, 'strong', 85, 'pending')",
            (pid, v2),
        ).lastrowid
        self.db.conn.commit()

        pipe = Pipeline(self.cfg, self.db)
        # 同时确认共享同一 photo_id 的两条 strong 配对，只允许第一条成功、第二条自动 rejected
        n = pipe.confirm_live([c1, c2], "confirmed")
        self.assertEqual(n, 1)
        s1 = self.db.conn.execute("SELECT decision FROM live_pairs WHERE id=?", (c1,)).fetchone()["decision"]
        s2 = self.db.conn.execute("SELECT decision FROM live_pairs WHERE id=?", (c2,)).fetchone()["decision"]
        self.assertEqual(s1, "confirmed")
        self.assertEqual(s2, "rejected")

        # apply_decisions 回放：即使 decisions 里两条都记了 confirmed，也只能确认一条
        self.db.conn.execute(
            "INSERT OR REPLACE INTO decisions (kind, key, value, updated_at) VALUES ('live', ?, 'confirmed', datetime('now'))",
            ("sha_p1|sha_v1",),
        )
        self.db.conn.execute(
            "INSERT OR REPLACE INTO decisions (kind, key, value, updated_at) VALUES ('live', ?, 'confirmed', datetime('now'))",
            ("sha_p1|sha_v2",),
        )
        self.db.conn.execute("UPDATE live_pairs SET decision='pending'")
        self.db.conn.commit()

        pipe.apply_decisions()
        rows = self.db.conn.execute("SELECT id, decision FROM live_pairs ORDER BY id").fetchall()
        statuses = [r["decision"] for r in rows]
        self.assertEqual(statuses.count("confirmed"), 1, f"不应双确认同一张照片: {statuses}")
        self.assertEqual(statuses.count("rejected"), 1, f"同源冲突对必须被自动拒绝: {statuses}")

    # ---------- [P1] livepair._collapse 无 hash 碰撞时补算真实哈希 ----------
    def test_p1_livepair_collapse_checks_hash_on_size_mtime_collision(self):
        f1 = self.tmp / "col1.jpg"
        f2 = self.tmp / "col2.jpg"
        f3 = self.tmp / "col3.jpg"
        f1.write_bytes(b"A" * 4096)
        f2.write_bytes(b"B" * 4096)
        f3.write_bytes(b"A" * 4096)
        ts = 1700001234.0
        for f in (f1, f2, f3):
            os.utime(f, (ts, ts))

        items = [
            {"id": 1, "path": str(f1), "name": "col1.jpg", "disk": "ssd", "size": 4096, "mtime": ts, "sha256": ""},
            {"id": 2, "path": str(f2), "name": "col2.jpg", "disk": "ssd", "size": 4096, "mtime": ts, "sha256": ""},
            {"id": 3, "path": str(f3), "name": "col3.jpg", "disk": "ssd", "size": 4096, "mtime": ts, "sha256": ""},
        ]
        kept, folded = livepair._collapse(items)
        self.assertEqual(len(kept), 2, "内容不同的文件绝不能因 (size, mtime) 相同被折叠吞掉")
        self.assertEqual(folded, 1, "真正内容相同的副本应被折叠")

    # ---------- [P1 + P2] probe 兜底、64MB 上限与像素上限 ----------
    def test_p1_p2_probe_fallbacks_motion_cap_and_pixel_limit(self):
        self.assertEqual(probe.MAX_EMBEDDED_VIDEO_BYTES, 64 * 1024 * 1024)

        # 伪造超大 Item:Length (>64MB) 的 XMP，应被拦截返回 (0, 0)
        fake_xmp = b'<x:xmpmeta><rdf:Description Item:Semantic="MotionPhoto" Item:Length="999999999"/></x:xmpmeta>'
        self.assertEqual(probe.find_motion_photo(fake_xmp, 2_000_000_000), (0, 0))

        # 无 EXIF 文件：优先文件名时间，否则回退 mtime
        p_named = self.tmp / "IMG_20250315_083045.jpg"
        p_plain = self.tmp / "random_pic.jpg"
        _make_tiny_jpeg(p_named)
        _make_tiny_jpeg(p_plain)

        r1 = probe.probe_file(p_named)
        self.assertEqual(r1.taken_at, "2025-03-15 08:30:45")
        self.assertEqual(r1.taken_src, "filename")
        self.assertGreaterEqual(Image.MAX_IMAGE_PIXELS, 300_000_000)

        r2 = probe.probe_file(p_plain)
        self.assertTrue(bool(r2.taken_at))
        self.assertEqual(r2.taken_src, "mtime")

    # ---------- [P1] OllamaPullManager 早断流校验 & cancel 立即关闭连接 ----------
    def test_p1_ollama_pull_early_eof_and_cancel_closes_resp(self):
        class _FakeResp:
            def __init__(self, lines: list[bytes]):
                self._lines = lines
                self.closed = False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

            def __iter__(self):
                return iter(self._lines)

            def close(self):
                self.closed = True

        # 1) 早断流（无 success）不得标 done=True
        mgr = OllamaPullManager()
        fake_eof = _FakeResp([b'{"status":"pulling manifest"}\n'])
        with mock.patch("urllib.request.urlopen", return_value=fake_eof):
            mgr._run_pull("qwen3-vl:8b", "http://127.0.0.1:11434")
        snap = mgr.snapshot()
        self.assertFalse(snap["done"], "未收到 success 的断流不得标为 done=True")
        self.assertTrue(bool(snap["error"]))
        self.assertTrue(fake_eof.closed)

        # 2) 正常收到 success 才标 done=True
        mgr2 = OllamaPullManager()
        fake_ok = _FakeResp([b'{"status":"verifying sha256 digest"}\n', b'{"status":"success"}\n'])
        with mock.patch("urllib.request.urlopen", return_value=fake_ok):
            mgr2._run_pull("qwen3-vl:8b", "http://127.0.0.1:11434")
        snap2 = mgr2.snapshot()
        self.assertTrue(snap2["done"])
        self.assertEqual(snap2["error"], "")

        # 3) cancel() 立即关闭活动响应对象
        mgr3 = OllamaPullManager()
        active_resp = _FakeResp([])
        mgr3._state["running"] = True
        mgr3._resp = active_resp
        self.assertTrue(mgr3.cancel())
        self.assertTrue(active_resp.closed)

    # ---------- [P2] Pipeline.videos 走 best_engine & full 透传 visual ----------
    def test_p2_pipeline_videos_and_full_visual_forwarding(self):
        pipe = Pipeline(self.cfg, self.db)
        with mock.patch.object(pipe, "scan", return_value=mock.Mock(ok=True)), \
             mock.patch.object(pipe, "dedupe", return_value=mock.Mock(ok=True)), \
             mock.patch.object(pipe, "pair", return_value=mock.Mock(ok=True)) as m_pair, \
             mock.patch.object(pipe, "classify", return_value=mock.Mock(ok=True)), \
             mock.patch.object(pipe, "videos", return_value=mock.Mock(ok=True)), \
             mock.patch.object(pipe, "step_dedupe", return_value=mock.Mock(ok=True)), \
             mock.patch.object(pipe, "step_live", return_value=mock.Mock(ok=True)), \
             mock.patch.object(pipe, "step_classify", return_value=mock.Mock(ok=True)):
            pipe.full(visual=False)
            m_pair.assert_called_once_with(visual=False)

        src_text = (ROOT / "app" / "pipeline.py").read_text(encoding="utf-8")
        self.assertIn("vision.best_engine", src_text)


class TestRound4FrontendAuditFixes(unittest.TestCase):
    def _read_js(self, name: str) -> str:
        return (ROOT / "app" / "web" / "js" / name).read_text(encoding="utf-8")

    def test_frontend_all_round4_guards_present(self):
        modals = self._read_js("modals.js")
        self.assertIn("_stopPullPolling", modals, "closeModal 必须停止 Ollama 拉取轮询")

        wizard = self._read_js("ollama_wizard.js")
        self.assertIn("_pullPollEpoch", wizard, "拉取轮询必须有代次防重入保护")
        self.assertIn("setTimeout", wizard, "拉取轮询应使用串行 setTimeout 替代 setInterval")
        self.assertNotIn("setInterval(", wizard, "不应残留并发重入的 setInterval")
        self.assertIn("data-model=", wizard, "模型名应通过 data-model 传递而非单引号内联拼接")
        self.assertIn("catch (_e)", wizard, "异步向导入口必须有异常捕获")

        main_js = self._read_js("main.js")
        self.assertIn("drawerMask", main_js, "打开抽屉时必须拦截全局快捷键")
        self.assertIn("e.repeat", main_js, "必须拦截长按连发快捷键")
        self.assertIn("e.ctrlKey", main_js, "必须拦截组合键")
        self.assertIn("_kbdBusy", main_js, "快捷键动作应有单飞防并发锁")
        self.assertIn("pollTasks()", main_js, "boot() 应并行启动 pollTasks")

        live_js = self._read_js("live.js")
        self.assertIn("pendingLiveMovePids", live_js, "暗房单组移动不应覆盖批量多选状态")
        self.assertNotIn("state.lastMainRunning = true", live_js, "不应手动置 lastMainRunning 制造竞态")

        tasks_js = self._read_js("tasks.js")
        self.assertIn("state.photoSelected.size === 0", tasks_js, "照片 AI 选中按钮应检查 photoSelected.size")
        self.assertIn("state.videoSelected.size === 0", tasks_js, "视频 AI 选中按钮应检查 videoSelected.size")


if __name__ == "__main__":
    unittest.main()
