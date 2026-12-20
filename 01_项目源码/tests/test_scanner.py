"""模块三测试：扫描器。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Config  # noqa: E402
from app.db import Database  # noqa: E402
from app.analysis.scanner import Scanner  # noqa: E402
from tests import make_fixtures  # noqa: E402


class TestScanner(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.src = base / "来源"
        self.files = make_fixtures.build(self.src)
        self.cfg = Config(base / "config.json")
        self.cfg.set_target(str(base / "整理"))
        self.cfg.add_source(str(self.src), "ssd")
        self.db = Database(base / "t.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_scan_finds_files(self) -> None:
        sc = Scanner(self.cfg, self.db)
        stats = sc.scan()
        self.assertGreater(stats.total, 5)
        self.assertGreater(stats.new, 5)
        self.assertEqual(stats.reused, 0, "第一次扫不该有复用")
        self.assertFalse([n for n in stats.notes if "出错" in n], stats.notes)

        n = self.db.scalar("SELECT COUNT(*) FROM files") or 0
        self.assertGreaterEqual(n, stats.new)

    def test_kind_split(self) -> None:
        Scanner(self.cfg, self.db).scan()
        photos = self.db.scalar("SELECT COUNT(*) FROM files WHERE kind='photo'") or 0
        videos = self.db.scalar("SELECT COUNT(*) FROM files WHERE kind='video'") or 0
        self.assertGreaterEqual(photos, 4)
        self.assertGreaterEqual(videos, 2)

    def test_two_photos_same_size_different(self) -> None:
        """两张照片都要进库，路径是唯一的。"""
        Scanner(self.cfg, self.db).scan()
        p1 = self.db.q1("SELECT * FROM files WHERE name LIKE 'IMG_20210412_183012%'")
        self.assertIsNotNone(p1)
        self.assertEqual(p1["kind"], "photo")

    def test_second_scan_reuses(self) -> None:
        Scanner(self.cfg, self.db).scan()
        stats2 = Scanner(self.cfg, self.db).scan()
        self.assertEqual(stats2.new, 0, "没变的文件不该重算")
        self.assertGreater(stats2.reused, 5)

    def test_changed_file_reprobed(self) -> None:
        Scanner(self.cfg, self.db).scan()
        target = self.files["photo_exif"]
        import os
        st = target.stat()
        os.utime(target, (st.st_atime, st.st_mtime + 10))
        stats2 = Scanner(self.cfg, self.db).scan()
        self.assertEqual(stats2.new, 1, "改过的文件要重算一个")

    def test_missing_file_marked(self) -> None:
        Scanner(self.cfg, self.db).scan()
        self.files["meme"].unlink()
        Scanner(self.cfg, self.db).scan()
        n = self.db.scalar("SELECT COUNT(*) FROM files WHERE status='missing'") or 0
        self.assertGreaterEqual(n, 1)

    def test_skip_target_dir(self) -> None:
        """目标目录不能扫，否则会把自己产出的东西吃一遍。"""
        out = Path(self.cfg.target)
        out.mkdir(parents=True, exist_ok=True)
        (out / "假的.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        Scanner(self.cfg, self.db).scan()
        n = self.db.scalar("SELECT COUNT(*) FROM files WHERE path LIKE ?", (str(out) + "%",)) or 0
        self.assertEqual(n, 0, "目标目录里的文件不该进库")

    def test_no_sources(self) -> None:
        cfg = Config(Path(self.tmp.name) / "empty.json")
        db = Database(Path(self.tmp.name) / "e.db")
        try:
            stats = Scanner(cfg, db).scan()
            self.assertEqual(stats.total, 0)
            self.assertTrue(stats.notes)
        finally:
            db.close()

    def test_progress_called(self) -> None:
        seen = []
        sc = Scanner(self.cfg, self.db, on_progress=lambda d, t, n: seen.append(n))
        sc.scan()
        self.assertTrue(seen, "要回调进度")
        self.assertTrue(any("遍历" in s for s in seen))

    def test_stop_flag(self) -> None:
        sc = Scanner(self.cfg, self.db, should_stop=lambda: True)
        stats = sc.scan()
        self.assertLessEqual(stats.new, 1, "一开始就要求停，不该扫太多")


if __name__ == "__main__":
    unittest.main(verbosity=2)
