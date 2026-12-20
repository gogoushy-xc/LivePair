"""Qwen 3.5 4B 默认模型 + A2 像素统计辅助 + 偏果断分类策略回归测试。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import version, vision
from app.ai import ollama, vlm
from app.analysis import classify
from app.config import (
    LABEL_MEME, LABEL_SCREENSHOT, LABEL_SELF, LABEL_UNCONFIRMED, LABEL_WEB,
)
from app.db import Database
from app.server import ollama_setup


class TestClassifyA2Qwen35(unittest.TestCase):
    def test_default_model_and_recommendations_use_qwen35_4b(self) -> None:
        self.assertEqual(ollama.DEFAULT_MODEL, "qwen3.5:4b")
        self.assertEqual(version.DEFAULT_VISION_ENGINE, "qwen3.5:4b")
        self.assertEqual(vision.DEFAULT_MODEL, "qwen3.5:4b")
        self.assertEqual(ollama_setup.RECOMMENDED_MODELS[0]["name"], "qwen3.5:4b")
        names = [m["name"] for m in ollama_setup.RECOMMENDED_MODELS]
        self.assertIn("gemma4:e4b", names)
        self.assertIn("qwen3.5:9b", names)

    def test_a2_prompt_schema_alignment_and_1024_side(self) -> None:
        self.assertEqual(vlm.MAX_SIDE, 1024)
        enum_vals = vlm.PHOTO_SCHEMA["properties"]["kind"]["enum"]
        for val in enum_vals:
            self.assertIn(val, vlm.PROMPT, f"PROMPT 必须包含 Schema 枚举项 {val}")
        self.assertIn("physical screen", vlm.PROMPT)

    def test_prepare_image_and_suggest_inject_pixel_stats_and_keep_str_compat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            img_path = Path(td) / "ui.png"
            Image.new("RGB", (320, 240), (255, 255, 255)).save(img_path, "PNG")

            eng = vlm.VlmEngine.__new__(vlm.VlmEngine)
            eng.name = "qwen3.5:4b"
            eng.model = "qwen3.5:4b"
            eng.base_url = "http://127.0.0.1:11434"
            eng.ready = True
            eng.error = ""
            eng.last_failed = False

            prepared = eng.prepare_image(str(img_path))
            self.assertIsInstance(prepared, tuple)
            self.assertEqual(len(prepared), 2)
            self.assertIn("[Pixel stats:", prepared[1])

            captured_prompts: list[str] = []

            def fake_ask_json(model, prompt, images, base_url, **kwargs):
                captured_prompts.append(prompt)
                return {
                    "ui": True, "caption": False, "kind": "其他",
                    "confident": True, "why": "纯白软件界面",
                }

            with mock.patch("app.ai.vlm.ollama.ask_json", side_effect=fake_ask_json):
                lab1, _, _ = eng.suggest(str(img_path), prepared_b64=prepared)
                self.assertEqual(lab1, LABEL_SCREENSHOT)
                self.assertIn("[Pixel stats:", captured_prompts[0])

                # 兼容外部直接传入纯 base64 字符串
                lab2, _, _ = eng.suggest(str(img_path), prepared_b64=prepared[0])
                self.assertEqual(lab2, LABEL_SCREENSHOT)
                self.assertNotIn("[Pixel stats:", captured_prompts[1])

    def test_decisive_mode_reduces_unconfirmed_and_keeps_film_conservative(self) -> None:
        lab1, conf1, why1 = vlm.decide(
            {"ui": False, "caption": False, "kind": "随手拍照片", "confident": False, "why": "生活照"},
            decisive=True,
        )
        self.assertEqual(lab1, LABEL_SELF)
        self.assertGreaterEqual(conf1, 0.70)
        self.assertIn("偏果断", why1)

        lab2, conf2, _ = vlm.decide(
            {"ui": False, "caption": False, "kind": "商品图", "confident": False, "why": "白底商品"},
            decisive=True,
        )
        self.assertEqual(lab2, LABEL_WEB)
        self.assertGreaterEqual(conf2, 0.70)

        # 无配字影视动画截图保持落入待确认
        lab3, _, _ = vlm.decide(
            {"ui": False, "caption": False, "kind": "影视动画截图", "confident": False, "why": "电影剧照"},
            decisive=True,
        )
        self.assertEqual(lab3, LABEL_UNCONFIRMED)

        # 默认兼容模式保持原行为
        lab4, _, _ = vlm.decide(
            {"ui": False, "caption": False, "kind": "海报广告", "confident": False},
        )
        self.assertEqual(lab4, LABEL_UNCONFIRMED)

    def test_jpg_screen_size_defers_to_vlm_when_ready_png_stays_rule(self) -> None:
        jpg_wall = {
            "id": 1, "path": "/tmp/wall.jpg", "name": "wall.jpg", "ext": ".jpg",
            "make": "", "model": "", "width": 1179, "height": 2556,
        }
        png_shot = {
            "id": 2, "path": "/tmp/shot.png", "name": "shot.png", "ext": ".png",
            "make": "", "model": "", "width": 1179, "height": 2556,
        }

        fake_eng = mock.Mock()
        fake_eng.ready = True
        fake_eng.name = "qwen3.5:4b"
        fake_eng.suggest.return_value = (LABEL_WEB, 0.85, "界面无 · 配字无 · 插画设计稿（模型判定）")

        lab_jpg, _, _ = classify.decide_row(jpg_wall, engine=fake_eng, use_vision=True)
        self.assertEqual(lab_jpg, LABEL_WEB)
        fake_eng.suggest.assert_called_once_with("/tmp/wall.jpg")

        fake_eng.suggest.reset_mock()
        lab_png, _, _ = classify.decide_row(png_shot, engine=fake_eng, use_vision=True)
        self.assertEqual(lab_png, LABEL_SCREENSHOT)
        fake_eng.suggest.assert_not_called()

        lab_offline, _, _ = classify.decide_row(jpg_wall, engine=None, use_vision=False)
        self.assertEqual(lab_offline, LABEL_SCREENSHOT)

    def test_classify_all_uses_vlm_for_jpg_screen_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "t.db")
            try:
                db.conn.execute(
                    "INSERT INTO files (path, dir, name, ext, kind, size, mtime, width, height, status, engine_version) "
                    "VALUES ('/tmp/p.jpg', '/tmp', 'p.jpg', '.jpg', 'photo', 1000, 1700000000.0, 1179, 2556, 'ok', 'v1')"
                )
                db.conn.commit()
                eng = mock.Mock()
                eng.ready = True
                eng.name = "qwen3.5:4b"
                eng.last_failed = False
                eng.prepare_image = None
                eng.suggest.return_value = (LABEL_SELF, 0.85, "界面无 · 配字无 · 随手拍照片（模型判定）")

                st = classify.classify_all(db, engine=eng)
                self.assertEqual(st.selfshot, 1)
                self.assertEqual(st.screenshot, 0)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
