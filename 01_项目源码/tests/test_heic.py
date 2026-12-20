"""HEIC 解码回归测试。

真实 iPhone 17 Pro 样本暴露过两个 bug：
1. Pillow 没注册 HEIF 插件，Image.open 直接失败；
2. info["thumbnails"] 里是图片 ID，get_thumbnail 要的却是位置索引。

自造的 HEIC 不带内嵌小图，这里覆盖「注册解码器 + 全图兜底」；
内嵌缩略图那条路径由 .probe/real_sample_recheck.py 在真机上验。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.media import thumbs  # noqa: E402


class TestHeic(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "sample.heic"
        from PIL import Image
        import pillow_heif
        im = Image.new("RGB", (800, 600), (120, 150, 180))
        for x in range(0, 800, 40):
            for y in range(0, 600, 40):
                im.putpixel((x, y), (200, 180, 90))
        pillow_heif.from_pillow(im).save(str(self.path), quality=90)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_ensure_heif_registers_pillow_opener(self) -> None:
        self.assertTrue(thumbs._ensure_heif())
        from PIL import Image
        with Image.open(self.path) as im:
            self.assertEqual(im.size, (800, 600))
            self.assertEqual(im.format, "HEIF")

    def test_load_image_decodes_heic(self) -> None:
        img = thumbs.load_image(self.path, 320)
        self.assertIsNotNone(img, "HEIC 必须能出缩略图")
        self.assertLessEqual(max(img.size), 320)

    def test_no_embedded_thumbnail_falls_back_to_full_decode(self) -> None:
        self.assertIsNone(thumbs._heic_embedded(self.path, 320))
        self.assertIsNotNone(thumbs.load_image(self.path, 320))

    def test_bad_file_returns_none(self) -> None:
        bad = Path(self.tmp.name) / "bad.heic"
        bad.write_bytes(b"\x00\x00\x00\x18ftypheic" + b"\x00" * 100)
        self.assertIsNone(thumbs.load_image(bad, 320))


if __name__ == "__main__":
    unittest.main(verbosity=2)
