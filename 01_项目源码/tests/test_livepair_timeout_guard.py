"""实况配对防卡死（OpenCV 单视频硬超时、异常帧数兜底、进度实时带文件名、内层响应停止）回归测试。"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Config
from app.db import Database, ENGINE_VERSION
from app.media import hash as ihash
from app.analysis.livepair import LivePairer


class TestLivepairTimeoutGuard(unittest.TestCase):
    def test_video_frames_hard_timeout_returns_empty_without_blocking(self) -> None:
        def _hang(*args, **kwargs):
            time.sleep(5.0)
            return [0x1234]

        t0 = time.monotonic()
        with mock.patch("app.media.hash._video_frames_sync", side_effect=_hang):
            frames = ihash.video_frames("Z:/broken/hang.mov", count=7, timeout=1.0)
        elapsed = time.monotonic() - t0
        self.assertEqual(frames, [])
        self.assertLess(elapsed, 2.2, "超时保护必须按时返回，不得被卡死视频阻塞")

    def test_livepair_reports_filename_and_respects_stop_in_visual_loop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "t.db")
            cfg = Config(Path(td) / "cfg.json")
            try:
                # 写入 1 个视频 + 3 张同目录同时间候选照片，触发视觉比对内层循环
                db.conn.execute(
                    "INSERT INTO files (path, dir, name, ext, kind, size, mtime, taken_at, duration, width, height, status, engine_version) "
                    "VALUES ('Z:/d/clip_hang.mov', 'Z:/d', 'clip_hang.mov', '.mov', 'video', 10000, 1700000000.0, '2025-01-01 12:00:00', 2.5, 1080, 1920, 'ok', ?)",
                    (ENGINE_VERSION,),
                )
                for i in range(3):
                    db.conn.execute(
                        "INSERT INTO files (path, dir, name, ext, kind, size, mtime, taken_at, width, height, status, engine_version) "
                        "VALUES (?, 'Z:/d', ?, '.jpg', 'photo', 5000, 1700000000.0, '2025-01-01 12:00:00', 1080, 1920, 'ok', ?)",
                        (f"Z:/d/p_{i}.jpg", f"p_{i}.jpg", ENGINE_VERSION),
                    )
                db.conn.commit()

                notes: list[str] = []
                stop_flag = {"v": False}
                calls = {"n": 0}

                def _fake_vis(p, v, frames):
                    calls["n"] += 1
                    stop_flag["v"] = True
                    return 20, False, False

                lp = LivePairer(
                    db, cfg,
                    on_progress=lambda tot, rem, note: notes.append(note),
                    should_stop=lambda: stop_flag["v"],
                    visual=True,
                )
                with mock.patch.object(lp, "_get_video_frames", return_value=[0x55AA55AA55AA55AA]), \
                     mock.patch.object(lp, "_visual_match_with_frames", side_effect=_fake_vis):
                    lp.run()

                self.assertTrue(any("clip_hang.mov" in n for n in notes), f"进度文案应包含当前视频文件名: {notes}")
                self.assertEqual(calls["n"], 1, "内层视觉比对循环应在收到 stopped() 后立即中止")
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
