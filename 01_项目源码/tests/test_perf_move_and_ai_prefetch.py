"""跨盘流式复制边算哈希 & AI 分类单线程预取流水线回归测试。"""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import executor  # noqa: E402
from app.analysis import classify  # noqa: E402
from app.config import Config, LABEL_SELF, LABEL_UNCONFIRMED  # noqa: E402
from app.db import Database  # noqa: E402
from app.planner import Plan, PlanItem  # noqa: E402


class TestPerfMoveAndAiPrefetch(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cfg = Config(self.base / "config.json")
        self.cfg.set_target(str(self.base / "target"))
        self.db = Database(self.base / "t.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_copy_and_hash_exact_bytes_and_single_src_read(self) -> None:
        src = self.base / "src_big.bin"
        dst = self.base / "dst_big.bin"
        payload = os.urandom(256 * 1024 + 17)
        src.write_bytes(payload)
        expected_sha = hashlib.sha256(payload).hexdigest()

        size, got_sha = executor._copy_and_hash(str(src), str(dst), block=32768)
        self.assertEqual(size, len(payload))
        self.assertEqual(got_sha, expected_sha)
        self.assertEqual(dst.read_bytes(), payload)

    def test_cross_drive_move_verifies_dst_only_once_not_rereading_src(self) -> None:
        src_dir = self.base / "src"
        dst_dir = self.base / "target" / "拍摄文件" / "2024"
        src_dir.mkdir(parents=True)
        src = src_dir / "IMG_001.jpg"
        src.write_bytes(b"livepair-cross-drive-content-1234567890")
        dst = dst_dir / "IMG_001.jpg"

        self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (str(src), str(src_dir), src.name, ".jpg", src.stat().st_size, 1.0, 1.0, "photo", "ok"),
        )
        fid = self.db.q1("SELECT id FROM files WHERE path=?", (str(src),))["id"]
        plan = Plan(
            items=[PlanItem(file_id=fid, src=str(src), dst=str(dst), size=src.stat().st_size, group="p1")],
        )

        hashed_paths: list[str] = []
        real_sha = executor.sha256_of

        def spy_sha(p: str) -> str:
            hashed_paths.append(p)
            return real_sha(p)

        # 模拟跨盘（drive_of 返回不同盘符）
        def fake_drive(p: str) -> str:
            return "D:" if str(src_dir) in p else "Z:"

        with mock.patch.object(executor, "drive_of", side_effect=fake_drive), \
             mock.patch.object(executor, "sha256_of", side_effect=spy_sha):
            res = executor.Executor(self.db, self.cfg).run(plan)

        self.assertEqual(res.done, 1)
        self.assertEqual(res.failed, 0)
        self.assertFalse(src.exists())
        self.assertTrue(dst.exists())
        # 关键断言：只回读一次 dst 验真，绝不再二次重读 src
        self.assertEqual(hashed_paths, [str(dst)])

    def test_classify_prefetch_pipeline_uses_prepared_b64_and_handles_read_error(self) -> None:
        for i in range(4):
            p = self.base / f"img_{i}.jpg"
            p.write_bytes(b"fakeimg")
            self.db.x(
                "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status,width,height) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (str(p), str(self.base), p.name, ".jpg", 7, 1.0, 1.0, "photo", "ok", 900, 900),
            )

        prepared_calls: list[str] = []
        used_prepared: list[str] = []

        class _FakeVlm:
            name = "gemma4:e4b"
            ready = True
            last_failed = False

            def prepare_image(self, path: str) -> str:
                prepared_calls.append(Path(path).name)
                if "img_2" in path:
                    raise OSError("模拟损坏图")
                return f"b64:{Path(path).name}"

            def suggest(self, path: str, prepared_b64: str | None = None):
                self.last_failed = False
                if prepared_b64 is not None:
                    used_prepared.append(prepared_b64)
                return LABEL_SELF, 0.92, "模型确认"

        eng = _FakeVlm()
        st = classify.classify_all(self.db, engine=eng, deep=True)
        self.assertEqual(st.selfshot, 3)
        self.assertEqual(st.unconfirmed, 1)
        self.assertEqual(len(prepared_calls), 4)
        self.assertEqual(used_prepared, ["b64:img_0.jpg", "b64:img_1.jpg", "b64:img_3.jpg"])

        # 确认读图失败的 img_2 落入 unconfirmed 且不触发模型失败熔断
        r2 = self.db.q1(
            "SELECT l.label, l.evidence FROM labels l JOIN files f ON f.id=l.file_id WHERE f.name='img_2.jpg'"
        )
        self.assertEqual(r2["label"], LABEL_UNCONFIRMED)
        self.assertIn("读图失败", r2["evidence"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
