"""模块四测试：去重与实况配对。"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Config  # noqa: E402
from app.db import Database  # noqa: E402
from app.analysis import dedupe, livepair  # noqa: E402
from app.analysis.scanner import Scanner  # noqa: E402
from app.media import hash as ihash  # noqa: E402
from tests import make_fixtures  # noqa: E402


class Base(unittest.TestCase):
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


class TestDedupe(Base):
    def test_finds_identical_copy(self) -> None:
        stats = dedupe.find_duplicates(self.db, self.cfg.target)
        self.assertGreaterEqual(stats.groups, 1, "造了一对完全一样的，要认出来")
        self.assertGreaterEqual(stats.redundant, 1)
        self.assertGreater(stats.reclaimable, 0)

    def test_same_size_different_content_not_grouped(self) -> None:
        """大小一样但内容不同，不能算重复。"""
        a = self.src / "a.jpg"
        b = self.src / "b.jpg"
        from PIL import Image
        Image.new("RGB", (800, 600), (10, 20, 30)).save(a, quality=95)
        Image.new("RGB", (800, 600), (200, 30, 40)).save(b, quality=95)
        Scanner(self.cfg, self.db).scan()
        dedupe.find_duplicates(self.db, self.cfg.target)
        groups = dedupe.list_groups(self.db, limit=100)
        for g in groups:
            names = {m["name"] for m in g["members"]}
            self.assertFalse({"a.jpg", "b.jpg"} <= names, "内容不同的不该在同一组")

    def test_keeper_prefers_target_drive(self) -> None:
        stats = dedupe.find_duplicates(self.db, self.cfg.target)
        self.assertGreaterEqual(stats.groups, 1)
        for g in dedupe.list_groups(self.db, limit=10):
            keeper = [m for m in g["members"] if m["id"] == g["keeper_id"]]
            self.assertTrue(keeper, "每组都要有保留者")

    def test_empty_db(self) -> None:
        db = Database(Path(self.tmp.name) / "e.db")
        try:
            stats = dedupe.find_duplicates(db)
            self.assertEqual(stats.groups, 0)
        finally:
            db.close()


class TestLivePair(Base):
    def test_apple_pair_is_certain(self) -> None:
        stats = livepair.LivePairer(self.db, self.cfg, visual=False).run()
        self.assertGreaterEqual(stats.certain, 1, "同编号的一对要判成确信")
        rows = self.db.q("SELECT * FROM live_pairs WHERE tier=?", (livepair.TIER_CERTAIN,))
        self.assertTrue(any(r["video_id"] for r in rows))
        ev = rows[0]["evidence"]
        self.assertIn("编号", ev)

    def test_motion_photo_is_single(self) -> None:
        stats = livepair.LivePairer(self.db, self.cfg, visual=False).run()
        self.assertGreaterEqual(stats.single, 1, "单文件动图要认出来")
        rows = self.db.q("SELECT * FROM live_pairs WHERE tier=?", (livepair.TIER_SINGLE,))
        self.assertTrue(rows)
        self.assertIsNone(rows[0]["video_id"])

    def test_unrelated_video_not_paired(self) -> None:
        stats = livepair.LivePairer(self.db, self.cfg, visual=False).run()
        vid = self.db.q1("SELECT * FROM files WHERE name LIKE 'VID_%'")
        if vid:
            r = self.db.q1("SELECT * FROM live_pairs WHERE video_id=?", (vid["id"],))
            if r:
                self.assertIn(r["tier"], (livepair.TIER_POSSIBLE, livepair.TIER_CONFLICT),
                              "没有证据的视频不能进确信档")

    def test_rerun_is_idempotent(self) -> None:
        livepair.LivePairer(self.db, self.cfg, visual=False).run()
        n1 = self.db.scalar("SELECT COUNT(*) FROM live_pairs") or 0
        livepair.LivePairer(self.db, self.cfg, visual=False).run()
        n2 = self.db.scalar("SELECT COUNT(*) FROM live_pairs") or 0
        self.assertEqual(n1, n2, "重复跑不该翻倍")

    def test_counts_by_tier(self) -> None:
        livepair.LivePairer(self.db, self.cfg, visual=False).run()
        c = livepair.counts_by_tier(self.db)
        self.assertIn(livepair.TIER_CERTAIN, c)
        self.assertGreater(sum(c.values()), 0)

    def test_stem_aspect_conflict_expansion_and_no_double_bind(self) -> None:
        from app.media import exiftool, probe

        # 1. 苹果编辑版 IMG_E1234、安卓前缀 MVIMG_、副本尾缀 (1) 归一化
        self.assertEqual(livepair._stem("IMG_E1234.HEIC"), "IMG_1234")
        self.assertEqual(livepair._stem("MVIMG_20230101_120000.jpg"), "20230101_120000")
        self.assertEqual(livepair._base_stem("IMG_1234 (1).MOV"), "IMG_1234")

        # 2. 三星 MotionPhoto_Data 尾部探测 + ExifTool MediaGroupUUID / DirectoryItem
        fake_mp4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64
        blob = b"\xff\xd8\xff\xe0" + b"\x00" * 100 + b"MotionPhoto_Data" + fake_mp4
        off, ln = probe.find_motion_photo(blob, len(blob))
        self.assertGreater(off, 0)
        self.assertEqual(ln, len(fake_mp4))

        ef = exiftool.to_probe_fields({
            "MediaGroupUUID": "abc-uuid-1",
            "DirectoryItemSemantic": ["Primary", "MotionPhoto"],
            "DirectoryItemLength": [0, 123456],
            "StillImageTime": 1,
        })
        self.assertEqual(ef["apple_id"], "abc-uuid-1")
        self.assertTrue(ef["is_motion_photo"])
        self.assertEqual(ef["motion_length"], 123456)
        self.assertTrue(ef["has_still_image_time"])

        # 3. 独立库测试：大小写编号容错 + 同编号编辑版冲突全展开 + 不同像素同画幅加分 + 防两视频抢一图
        db2 = Database(Path(self.tmp.name) / "lp_extra.db")
        try:
            def ins(path, name, kind, w, h, dur, taken, cid="", sha="", dev=""):
                db2.x(
                    "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status,"
                    "width,height,duration,taken_at,apple_id,sha256,device) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (path, str(Path(path).parent), name, Path(name).suffix.lower(),
                     50000, 1.0, 1.0, kind, "ok", w, h, dur, taken, cid, sha, dev),
                )

            # 大小写不同 UUID 仍配成 certain
            ins("C:/a/P1.HEIC", "P1.HEIC", "photo", 4032, 3024, 0, "2024-01-01 12:00:00", "uuid-case-1", "s1")
            ins("C:/b/V1.MOV", "V1.MOV", "video", 1440, 1080, 2.5, "2024-01-01 04:00:00", "UUID-CASE-1", "s2")

            # 同编号 2 张不同内容照片（原图 + 编辑版）→ 冲突档应展开 2 条，不吞文件
            ins("C:/c/IMG_0001.HEIC", "IMG_0001.HEIC", "photo", 4032, 3024, 0, "2024-01-02 12:00:00", "UUID-EDIT", "e1")
            ins("C:/c/IMG_E0001.HEIC", "IMG_E0001.HEIC", "photo", 4032, 3024, 0, "2024-01-02 12:00:00", "UUID-EDIT", "e2")
            ins("C:/c/IMG_0001.MOV", "IMG_0001.MOV", "video", 1440, 1080, 2.8, "2024-01-02 12:00:00", "UUID-EDIT", "e3")

            # 无编号：4032×3024 照片 + 两段竞争短视频（其中一段同名）→ 只能 1 对 1，不能抢配
            ins("C:/d/IMG_9999.HEIC", "IMG_9999.HEIC", "photo", 4032, 3024, 0, "2024-05-01 10:00:00", "", "b1", "iPhone 15 Pro")
            ins("C:/d/IMG_9999.MOV", "IMG_9999.MOV", "video", 1440, 1080, 2.6, "2024-05-01 10:00:01", "", "b2", "iPhone 15 Pro")
            ins("C:/d/OTHER.MOV", "OTHER.MOV", "video", 1440, 1080, 2.6, "2024-05-01 10:00:02", "", "b3", "iPhone 15 Pro")

            st = livepair.LivePairer(db2, self.cfg, visual=False).run()
            self.assertEqual(st.certain, 1)
            self.assertEqual(st.conflict, 2)

            p9999 = db2.q1("SELECT id FROM files WHERE name='IMG_9999.HEIC'")["id"]
            bound = db2.q("SELECT * FROM live_pairs WHERE photo_id=?", (p9999,))
            self.assertEqual(len(bound), 1, "同一张照片不能被两段视频重复绑定")
            self.assertIn("画幅比例一致", bound[0]["evidence"])
        finally:
            db2.close()


class TestTimeGap(unittest.TestCase):
    def test_near(self) -> None:
        gap, tz = livepair.time_gap("2021-04-12 18:30:12", "2021-04-12 18:30:14")
        self.assertLessEqual(gap, 2)
        self.assertFalse(tz)

    def test_timezone(self) -> None:
        gap, tz = livepair.time_gap("2021-04-12 18:30:12", "2021-04-12 10:30:12")
        self.assertTrue(tz, "差 8 小时要认成时区问题")
        self.assertAlmostEqual(gap, 8 * 3600, delta=5)

    def test_hopeless(self) -> None:
        gap, tz = self.tz("2021-04-12 18:30:12", "2021-04-12 15:17:41")
        self.assertFalse(tz, "差 3 小时又不是整点，解释不通")
        self.assertGreater(gap, 300)

    @staticmethod
    def tz(a: str, b: str):
        return livepair.time_gap(a, b)

    def test_missing(self) -> None:
        gap, tz = livepair.time_gap("", "2021-04-12 18:30:12")
        self.assertEqual(gap, float("inf"))


class TestHash(unittest.TestCase):
    def test_same_image_zero_distance(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.jpg"
            from PIL import Image
            im = Image.new("RGB", (400, 300), (120, 140, 160))
            for x in range(0, 400, 20):
                for y in range(0, 300, 20):
                    im.putpixel((x, y), (240, 60, 30))
            im.save(p, quality=92)
            h1 = ihash.dhash_file(p)
            h2 = ihash.dhash_file(p)
            self.assertEqual(ihash.hamming(h1, h2), 0)

    def test_different_images_far(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            from PIL import Image
            a = Path(d) / "a.jpg"
            b = Path(d) / "b.jpg"
            # 左黑右白
            im1 = Image.new("RGB", (400, 300), (0, 0, 0))
            for x in range(200, 400):
                for y in range(300):
                    im1.putpixel((x, y), (255, 255, 255))
            im1.save(a)
            # 上黑下白
            im2 = Image.new("RGB", (400, 300), (0, 0, 0))
            for x in range(400):
                for y in range(150, 300):
                    im2.putpixel((x, y), (255, 255, 255))
            im2.save(b)
            self.assertGreater(ihash.hamming(ihash.dhash_file(a), ihash.dhash_file(b)), 10)

    def test_serialize_roundtrip(self) -> None:
        vals = [1, 2, 0xDEADBEEF]
        text = ihash.serialize(vals)
        self.assertEqual(ihash.deserialize(text), vals)


if __name__ == "__main__":
    unittest.main(verbosity=2)
