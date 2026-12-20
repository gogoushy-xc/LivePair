"""模块五测试：分类与命名。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Config, LABEL_MEME, LABEL_SCREENSHOT, LABEL_SELF, LABEL_UNCONFIRMED  # noqa: E402
from app.db import Database  # noqa: E402
from app.analysis import classify  # noqa: E402
from app.analysis.scanner import Scanner  # noqa: E402
from app import naming  # noqa: E402
from tests import make_fixtures  # noqa: E402


class TestClassify(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.src = base / "来源"
        self.files = make_fixtures.build(self.src)
        self.cfg = Config(base / "config.json")
        self.cfg.set_target(str(base / "整理"))
        self.cfg.add_source(str(self.src), "ssd")
        self.db = Database(base / "t.db")
        Scanner(self.cfg, self.db).scan()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_camera_info_wins(self) -> None:
        """有相机信息就是自己拍的，哪怕画面像截图。"""
        rows = self.db.q("SELECT * FROM files WHERE name LIKE 'IMG_20210412%'")
        self.assertTrue(rows)
        label, conf, why = classify.classify_file(rows[0])
        self.assertEqual(label, LABEL_SELF)
        self.assertGreater(conf, 0.9)
        self.assertIn("相机", why)

    def test_screenshot_by_resolution(self) -> None:
        rows = self.db.q("SELECT * FROM files WHERE name LIKE 'Screenshot%'")
        self.assertTrue(rows)
        label, conf, why = classify.classify_file(rows[0])
        self.assertEqual(label, LABEL_SCREENSHOT)
        self.assertIn("屏幕", why)

    def test_meme_by_size(self) -> None:
        rows = self.db.q("SELECT * FROM files WHERE name LIKE 'doge%'")
        self.assertTrue(rows)
        label, _conf, _why = classify.classify_file(rows[0])
        self.assertIn(label, (LABEL_MEME, LABEL_UNCONFIRMED))

    def test_run_and_count(self) -> None:
        # 没有视觉模型时只做前两层：EXIF 判拍摄，分辨率判截图，其余待确认
        stats = classify.classify_all(self.db, deep=False)
        self.assertGreaterEqual(stats.selfshot, 2, "有相机信息的仍是自己拍的")
        self.assertGreaterEqual(
            stats.screenshot, 1,
            "分辨率命中屏幕表的图不用模型就能定成截图")
        self.assertGreater(stats.unconfirmed, 0, "判不准的进待确认")
        n = self.db.scalar("SELECT COUNT(*) FROM labels") or 0
        self.assertGreaterEqual(n, 5)

    def test_batches_flush_incrementally(self) -> None:
        seen = []
        classify.classify_all(
            self.db, deep=False, batch_size=2,
            on_batch=lambda done, total: seen.append((done, total)))
        self.assertGreaterEqual(len(seen), 2, "每 2 张至少回调一次")
        self.assertEqual(seen[-1][0], seen[-1][1], "结束时进度要等于总数")
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM labels"), seen[-1][1])

    def test_user_label_not_overwritten(self) -> None:
        classify.classify_all(self.db, deep=False)
        row = self.db.q1("SELECT file_id FROM labels LIMIT 1")
        self.db.x("UPDATE labels SET label=?, source='user' WHERE file_id=?",
                  (LABEL_MEME, row["file_id"]))
        classify.classify_all(self.db, deep=False)
        after = self.db.q1("SELECT * FROM labels WHERE file_id=?", (row["file_id"],))
        self.assertEqual(after["label"], LABEL_MEME, "手动改过的不能被覆盖")

    def test_cluster_unconfirmed(self) -> None:
        d = self.src / "杂项"
        d.mkdir(exist_ok=True)
        from PIL import Image
        for i in range(25):
            Image.new("RGB", (1200, 1600), (30 + i, 60, 90)).save(d / f"x{i:02d}.jpg")
        Scanner(self.cfg, self.db).scan()
        classify.classify_all(self.db, deep=False)
        groups = classify.cluster_unconfirmed(self.db, min_group=20)
        self.assertTrue(groups, "同目录同尺寸的要能聚成一批")
        self.assertGreaterEqual(groups[0]["count"], 20)
        self.assertIn("没有相机信息", groups[0]["description"])


class TestNaming(unittest.TestCase):
    def ctx(self, **kw) -> naming.NameContext:
        base = dict(
            label="拍摄文件",
            taken_at="2021-04-12 18:30:12",
            taken_src="exif",
            device="Apple iPhone 13 Pro",
            created="2021-04-12 18:30:02",
            modified="2021-04-12 18:30:05",
            original="IMG_20210412_183012.jpg",
            ext=".jpg",
        )
        base.update(kw)
        return naming.NameContext(**base)

    def test_basic(self) -> None:
        out = naming.render("{分类}_{拍摄时间}_{拍摄设备}", self.ctx())
        self.assertEqual(out, "拍摄文件_20210412_183012_iPhone13Pro")

    def test_missing_device_no_double_underscore(self) -> None:
        out = naming.render("{分类}_{拍摄时间}_{拍摄设备}", self.ctx(device=""))
        self.assertEqual(out, "拍摄文件_20210412_183012")
        self.assertNotIn("__", out)

    def test_missing_time_falls_back_to_filename(self) -> None:
        out = naming.render("{拍摄时间}", self.ctx(taken_at=""))
        self.assertEqual(out, "20210412_183012")

    def test_missing_time_falls_back_to_mtime(self) -> None:
        out = naming.render("{拍摄时间}", self.ctx(taken_at="", original="无日期.jpg"))
        self.assertEqual(out, "20210412_183005")

    def test_illegal_chars_stripped(self) -> None:
        out = naming.safe_filename('a/b:c*d?e"f<g>h|i', ".jpg")
        self.assertNotIn("/", out)
        self.assertNotIn(":", out)
        self.assertTrue(out.endswith(".jpg"))

    def test_reserved_name(self) -> None:
        out = naming.safe_filename("CON", ".jpg")
        self.assertNotEqual(out.upper().split(".")[0], "CON")

    def test_too_long_truncated(self) -> None:
        out = naming.safe_filename("x" * 500, ".jpg")
        self.assertLessEqual(len(out), naming.MAX_NAME_LEN)

    def test_unknown_placeholder_removed(self) -> None:
        out = naming.render("{分类}_{不存在}_{拍摄时间}", self.ctx())
        self.assertNotIn("{", out)
        self.assertNotIn("__", out)

    def test_empty_template(self) -> None:
        out = naming.render("", self.ctx())
        self.assertTrue(out)

    def test_year_of(self) -> None:
        class Row(dict):
            def __getitem__(self, k):
                return dict.get(self, k)
        row = Row(taken_at="2021-04-12 18:30:12", taken_src="exif", device="",
                  ctime=0, mtime=0, name="a.jpg", ext=".jpg")
        self.assertEqual(naming.year_of(row), "2021")

    def test_target_dir_year_vs_flat(self) -> None:
        class Row(dict):
            def __getitem__(self, k):
                return dict.get(self, k)
        row = Row(taken_at="2021-04-12 18:30:12", taken_src="exif", device="",
                  ctime=0, mtime=0, name="a.jpg", ext=".jpg")
        p1 = naming.target_dir(row, "E:/整理", "拍摄文件", "year")
        p2 = naming.target_dir(row, "E:/整理", "截图", "flat")
        self.assertEqual(p1.name, "2021")
        self.assertEqual(p2.name, "截图")

    def test_preview(self) -> None:
        out = naming.preview("{分类}_{拍摄时间}", [self.ctx(), self.ctx()])
        self.assertEqual(len(out), 2)
        self.assertTrue(all(x.endswith(".jpg") for x in out))


if __name__ == "__main__":
    unittest.main(verbosity=2)
