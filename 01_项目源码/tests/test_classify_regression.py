"""分类回归：硬规则必须优先于旧模型标签，且两条入口共用判定链。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.analysis import classify  # noqa: E402
from app.analysis.scanner import Scanner  # noqa: E402
from app.config import LABEL_SCREENSHOT, LABEL_UNCONFIRMED, Config  # noqa: E402
from app.db import Database, now_str  # noqa: E402
from app import vision  # noqa: E402
from tests import make_fixtures  # noqa: E402


class FakeEngine:
    name = "fake-model"
    ready = True
    error = ""

    def __init__(self) -> None:
        self.calls = 0

    def suggest(self, path: str):
        self.calls += 1
        return "meme", 0.9, "假模型"


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.src = base / "来源"
        make_fixtures.build(self.src)
        self.cfg = Config(base / "config.json")
        self.cfg.set_target(str(base / "整理"))
        self.cfg.add_source(str(self.src), "ssd")
        self.db = Database(base / "t.db")
        # 640×1136 是 iPhone 5/SE 屏幕尺寸，必须走规则，不能问模型
        self.shot = self.src / "截图_640x1136.png"
        Image.new("RGB", (640, 1136), (230, 230, 225)).save(self.shot)
        Scanner(self.cfg, self.db).scan()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _file_id(self) -> int:
        return self.db.scalar("SELECT id FROM files WHERE path=?",
                              (str(self.shot),))

    def _set_label(self, label: str, conf: float, engine: str = "gemma4:e4b") -> None:
        self.db.x(
            "INSERT INTO labels(file_id,label,confidence,source,evidence,engine,updated_at) "
            "VALUES(?,?,?,'engine','旧结果',?,?) "
            "ON CONFLICT(file_id) DO UPDATE SET label=excluded.label,"
            "confidence=excluded.confidence,source='engine',engine=excluded.engine",
            (self._file_id(), label, conf, engine, now_str()),
        )

    def test_rule_beats_old_model_label_even_with_same_engine(self) -> None:
        """旧 Gemma 把 640×1136 截图标成表情包后，重跑必须纠正。"""
        self._set_label("meme", 0.85, "gemma4:e4b")
        stats = classify.classify_all(
            self.db, engine=None, skip_engine="gemma4:e4b")
        self.assertGreaterEqual(stats.screenshot, 1)
        row = self.db.q1("SELECT label,engine FROM labels WHERE file_id=?",
                         (self._file_id(),))
        self.assertEqual(row["label"], LABEL_SCREENSHOT)
        self.assertEqual(row["engine"], "none")

    def test_reclassify_pending_uses_rule_before_model(self) -> None:
        """设置里的重算待确认也走同一条判定链，不应把截图问成表情包。"""
        self._set_label(LABEL_UNCONFIRMED, 0.0, "none")
        fake = FakeEngine()
        result = vision.reclassify_pending(self.db, fake)
        self.assertGreaterEqual(result["rules"], 1)
        self.assertEqual(fake.calls, 0, "规则命中的行不该再调用模型")
        row = self.db.q1("SELECT label FROM labels WHERE file_id=?",
                         (self._file_id(),))
        self.assertEqual(row["label"], LABEL_SCREENSHOT)

    def test_reclassify_fixes_wrong_high_confidence_screen_label(self) -> None:
        """真实 bug：640×1136 截图被 Gemma 以 0.85 标成表情包，也要纠正。"""
        self._set_label("meme", 0.85, "gemma4:e4b")
        fake = FakeEngine()
        result = vision.reclassify_pending(self.db, fake)
        self.assertGreaterEqual(result["rules"], 1)
        self.assertEqual(fake.calls, 0)
        row = self.db.q1("SELECT label FROM labels WHERE file_id=?",
                         (self._file_id(),))
        self.assertEqual(row["label"], LABEL_SCREENSHOT)

    def test_decide_row_checks_rules_first(self) -> None:
        row = self.db.q1("SELECT * FROM files WHERE id=?", (self._file_id(),))
        fake = FakeEngine()
        label, _conf, why = classify.decide_row(row, fake)
        self.assertEqual(label, LABEL_SCREENSHOT)
        self.assertIn("屏幕", why)
        self.assertEqual(fake.calls, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)