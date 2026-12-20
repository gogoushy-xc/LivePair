"""视觉门面的测试：只测降级行为，不依赖本机模型是否装好。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import vision  # noqa: E402


class TestFacade(unittest.TestCase):
    def test_discover_always_offers_builtin(self) -> None:
        names = [i.name for i in vision.discover()]
        self.assertIn(vision.HEUR, names)
        self.assertIn(vision.DEFAULT_MODEL, names)

    def test_load_falls_back_to_builtin_when_model_missing(self) -> None:
        eng = vision.load("definitely-not-installed:1b")
        self.assertEqual(eng.name, vision.HEUR, "模型缺失要退回内置算法")
        self.assertTrue(eng.ready)
        self.assertTrue(eng.error, "要让界面知道为什么退回了")

    def test_status_text_never_loads_model(self) -> None:
        text = vision.status_text(None)
        self.assertIn("视觉模型", text)
        self.assertIn("Ollama", text)

    def test_status_text_reflects_switch(self) -> None:
        class Cfg(dict):
            def get(self, k, d=None):
                return dict.get(self, k, d)
        self.assertIn("已关闭", vision.status_text(Cfg(vision_enabled=False)))

    def test_heur_engine_returns_unconfirmed_for_unknown(self) -> None:
        eng = vision.HeurEngine()
        label, conf, why = eng.suggest("no-such-file.jpg")
        self.assertEqual(label, "unconfirmed")
        self.assertIn("内置算法", why)


if __name__ == "__main__":
    unittest.main()
