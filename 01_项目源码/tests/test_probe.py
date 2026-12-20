"""模块二测试：元数据探测。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.media import probe  # noqa: E402
from tests import make_fixtures  # noqa: E402


class TestProbe(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name) / "fx"
        cls.files = make_fixtures.build(cls.dir)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    # ---------- 图片 ----------
    def test_photo_reads_exif(self) -> None:
        r = probe.probe_file(self.files["photo_exif"])
        self.assertEqual(r.kind, "photo")
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.taken_at, "2021-04-12 18:30:12")
        self.assertEqual(r.taken_src, "exif")
        self.assertEqual(r.tz_offset, 480, "东八区要读成 480 分钟")
        self.assertIn("iPhone", r.device)
        self.assertEqual((r.width, r.height), (1600, 1200))

    def test_screenshot_has_no_camera(self) -> None:
        r = probe.probe_file(self.files["screenshot"])
        self.assertEqual(r.kind, "photo")
        self.assertEqual(r.make, "")
        self.assertEqual(r.model, "")
        self.assertEqual((r.width, r.height), (1440, 3120))

    def test_meme_no_camera(self) -> None:
        r = probe.probe_file(self.files["meme"])
        self.assertEqual((r.width, r.height), (480, 480))
        self.assertEqual(r.model, "")

    # ---------- 视频 ----------
    def test_plain_video(self) -> None:
        r = probe.probe_file(self.files["video"])
        self.assertEqual(r.kind, "video")
        self.assertGreater(r.duration, 2.0)
        self.assertLess(r.duration, 4.0, "3 秒的测试视频不该读出离谱时长")
        self.assertGreater(r.width, 0)
        self.assertFalse(r.has_still_image_time)

    def test_apple_mov(self) -> None:
        r = probe.probe_file(self.files["apple_mov"])
        self.assertEqual(r.kind, "video")
        self.assertTrue(r.apple_id, "MOV 里的苹果编号要能读出来")
        self.assertEqual(r.apple_id, self.files["apple_id"])
        self.assertTrue(r.has_still_image_time, "要认出静帧标记")
        self.assertGreater(r.duration, 1.0)

    # ---------- 单文件动图 ----------
    def test_motion_photo_embedded_video(self) -> None:
        r = probe.probe_file(self.files["motion_photo"])
        self.assertEqual(r.kind, "photo")
        self.assertGreater(r.motion_offset, 0, "要在照片里找到内嵌视频")
        self.assertGreater(r.motion_length, 1000)
        self.assertGreater(r.duration, 1.0, "内嵌视频的时长要读出来")
        self.assertEqual(r.taken_at, "2023-01-18 14:22:33", "时间从 XMP 读")

    def test_motion_offset_points_at_video(self) -> None:
        p = self.files["motion_photo"]
        r = probe.probe_file(p)
        with open(p, "rb") as f:
            f.seek(r.motion_offset)
            head = f.read(8)
        self.assertEqual(head[4:8], b"ftyp", "偏移处应该是 MP4 的文件头")

    def test_apple_photo_makernote(self) -> None:
        r = probe.probe_file(self.files["apple_photo"])
        self.assertEqual(r.apple_id, self.files["apple_id"],
                         "MakerNote 第 17 号字段要能读出来")

    def test_apple_pair_ids_match(self) -> None:
        """一对实况，照片和视频两边的编号必须一致。"""
        p = probe.probe_file(self.files["apple_photo"])
        v = probe.probe_file(self.files["apple_mov"])
        self.assertTrue(p.apple_id, "照片这边要读到编号")
        self.assertTrue(v.apple_id, "视频这边要读到编号")
        self.assertEqual(p.apple_id, v.apple_id)

    def test_makernote_parser_direct(self) -> None:
        cid = "0F1E2D3C-4B5A-6978-8796-A5B4C3D2E1F0"
        blob = make_fixtures.build_apple_makernote(cid)
        self.assertEqual(probe.parse_apple_makernote(blob), cid)
        self.assertEqual(probe.parse_apple_makernote(b""), "")
        self.assertEqual(probe.parse_apple_makernote(b"garbage"), "")

    # ---------- 异常 ----------
    def test_corrupt_file(self) -> None:
        r = probe.probe_file(self.files["corrupt"])
        self.assertEqual(r.status, "corrupt")
        self.assertTrue(r.note)

    def test_missing_file(self) -> None:
        r = probe.probe_file(self.dir / "不存在的.jpg")
        self.assertIn(r.status, ("corrupt", "unreadable"))

    def test_unknown_ext(self) -> None:
        p = self.dir / "readme.txt"
        p.write_text("hello", encoding="utf-8")
        r = probe.probe_file(p)
        self.assertEqual(r.kind, "other")
        self.assertEqual(r.status, "unsupported")

    # ---------- 工具函数 ----------
    def test_guess_taken_from_name(self) -> None:
        cases = {
            "IMG_20210412_183012.jpg": "2021-04-12 18:30:12",
            "Screenshot_2022-02-11-09-45-01.png": "2022-02-11 09:45:01",
            "VID_20200521_204418.mp4": "2020-05-21 20:44:18",
            "20210803_190233.jpg": "2021-08-03 19:02:33",
            "wechat_2021.jpg": "",
            "random.jpg": "",
        }
        for name, want in cases.items():
            self.assertEqual(probe.guess_taken_from_name(name), want, name)

    def test_normalize_dt(self) -> None:
        self.assertEqual(probe._normalize_dt("2021:04:12 18:30:12"), "2021-04-12 18:30:12")
        self.assertEqual(probe._normalize_dt("2021-04-12T18:30:12+08:00"), "2021-04-12 18:30:12")
        self.assertEqual(probe._normalize_dt("2021-04-12"), "2021-04-12 00:00:00")
        self.assertEqual(probe._normalize_dt("胡说八道"), "")

    def test_parse_offset(self) -> None:
        self.assertEqual(probe._parse_offset("+08:00"), 480)
        self.assertEqual(probe._parse_offset("-05:00"), -300)
        self.assertIsNone(probe._parse_offset(""))

    def test_kind_of(self) -> None:
        self.assertEqual(probe.kind_of(Path("a.HEIC")), "photo")
        self.assertEqual(probe.kind_of(Path("a.MOV")), "video")
        self.assertEqual(probe.kind_of(Path("a.txt")), "other")


if __name__ == "__main__":
    unittest.main(verbosity=2)
