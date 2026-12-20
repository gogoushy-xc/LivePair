"""分辨率表与视觉模型判定映射的测试。

这两处是分类的新地基，错了会把整批图搬错目录，所以单独测。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.ai.vlm import _flag, decide  # noqa: E402
from app.analysis import screens  # noqa: E402


class TestScreenTable(unittest.TestCase):
    def test_common_phone_sizes_hit(self) -> None:
        cases = [(1284, 2778), (1290, 2796), (1125, 2436), (1440, 3088),
                 (1242, 2208), (640, 1136), (1170, 2532), (750, 1334)]
        for w, h in cases:
            self.assertTrue(screens.looks_like_screen(w, h), f"{w}×{h} 应该命中")

    def test_camera_photos_do_not_hit(self) -> None:
        for w, h in [(3024, 4032), (4032, 3024), (3264, 2448), (6000, 4000)]:
            self.assertFalse(screens.looks_like_screen(w, h), f"{w}×{h} 不该命中")

    def test_tolerance_allows_one_pixel_off(self) -> None:
        self.assertTrue(screens.looks_like_screen(1080, 2399))
        self.assertTrue(screens.looks_like_screen(1171, 2533))

    def test_landscape_is_normalized(self) -> None:
        self.assertTrue(screens.looks_like_screen(2778, 1284))

    def test_long_screenshot_hits(self) -> None:
        # 1080×4800 是 1080×2400 的两倍，典型的滚动截图
        self.assertTrue(screens.looks_like_screen(1080, 4800))
        self.assertIn("长截图", screens.match_screen(1080, 4800))
        # 非整数倍任意位置手动点停的滚动长截图（如 iPhone 1179 宽、5230 高）
        self.assertTrue(screens.looks_like_screen(1179, 5230))
        self.assertIn("长截图", screens.match_screen(1179, 5230))

    def test_rule_label_filename_and_small_gif(self) -> None:
        from app.analysis.classify import rule_label
        # 局部裁剪的电脑截图，靠明确软件命名前缀零成本命中
        r1 = rule_label({"make": "", "model": "", "width": 520, "height": 310,
                         "name": "Snipaste_2024-08-01_12-00-00.png", "ext": ".png"})
        self.assertIsNotNone(r1)
        self.assertEqual(r1[0], "screenshot")

        # 小尺寸 GIF 无相机信息 → 表情包
        r2 = rule_label({"make": "", "model": "", "width": 320, "height": 320,
                         "name": "laugh.gif", "ext": ".gif"})
        self.assertIsNotNone(r2)
        self.assertEqual(r2[0], "meme")

        # 带相机 EXIF 永远优先判拍摄文件，即使文件名怪异
        r3 = rule_label({"make": "Apple", "model": "iPhone 15 Pro", "width": 1179, "height": 2556,
                         "name": "Screenshot_fake.jpg", "ext": ".jpg"})
        self.assertIsNotNone(r3)
        self.assertEqual(r3[0], "selfshot")

    def test_describe_is_human_readable(self) -> None:
        text = screens.describe(1284, 2778)
        self.assertIn("1284×2778", text)
        self.assertIn("截图", text)
        self.assertIn("不是屏幕尺寸", screens.describe(3024, 4032))


class TestDecide(unittest.TestCase):
    def test_ui_means_screenshot(self) -> None:
        label, conf, why = decide({"ui": True, "caption": False,
                                   "kind": "说不清", "confident": True})
        self.assertEqual(label, "screenshot")
        self.assertGreater(conf, 0.8)
        self.assertIn("界面有", why)

    def test_caption_without_ui_means_meme(self) -> None:
        label, _, _ = decide({"ui": False, "caption": True,
                              "kind": "随手拍", "confident": True})
        self.assertEqual(label, "meme")

    def test_poster_with_caption_is_not_meme(self) -> None:
        # 海报上的标题字不该被当成表情包配字
        label, _, _ = decide({"ui": False, "caption": True,
                              "kind": "海报广告", "confident": True})
        self.assertEqual(label, "web")

    def test_casual_photo_means_selfshot(self) -> None:
        label, _, _ = decide({"ui": False, "caption": False,
                              "kind": "随手拍", "confident": True})
        self.assertEqual(label, "selfshot")

    def test_poster_without_confidence_goes_unconfirmed(self) -> None:
        label, conf, why = decide({"ui": False, "caption": False,
                                   "kind": "海报广告", "confident": False})
        self.assertEqual(label, "unconfirmed")
        self.assertIn("没把握", why)

    def test_film_screenshot_goes_unconfirmed(self) -> None:
        label, _, _ = decide({"ui": False, "caption": False,
                              "kind": "影视动画截图", "confident": True})
        self.assertEqual(label, "unconfirmed")
        # 影视截图带电影字幕也不该被误判成表情包
        label2, _, _ = decide({"ui": False, "caption": True,
                               "kind": "影视动画截图", "confident": True})
        self.assertEqual(label2, "unconfirmed")

    def test_explicit_meme_kind(self) -> None:
        label, conf, _ = decide({"ui": False, "caption": False,
                                 "kind": "表情包梗图", "confident": True})
        self.assertEqual(label, "meme")
        self.assertGreaterEqual(conf, 0.85)

    def test_flag_accepts_mixed_types(self) -> None:
        self.assertTrue(_flag(True))
        self.assertTrue(_flag(1))
        self.assertTrue(_flag("是"))
        self.assertFalse(_flag(False))
        self.assertFalse(_flag(0))
        self.assertFalse(_flag("否"))


if __name__ == "__main__":
    unittest.main()
