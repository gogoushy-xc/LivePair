"""视频四分类：判定映射、规则、搬动计划。"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.analysis import dedupe, vidclass  # noqa: E402
from app.analysis.scanner import Scanner  # noqa: E402
from app.config import (  # noqa: E402
    LABEL_VIDEO_OTHER, LABEL_VIDEO_SCREEN, LABEL_VIDEO_SHOT, LABEL_VIDEO_SHORT,
    Config,
)
from app.db import Database  # noqa: E402
from app.pipeline import Pipeline  # noqa: E402
from app.planner import Planner  # noqa: E402
from tests import make_fixtures  # noqa: E402


class TestDecideVideo(unittest.TestCase):
    def test_ui_means_screen_recording(self) -> None:
        label, conf, _ = vidclass.decide_video(
            {"ui": True, "portrait": False, "shot": False, "confident": True},
            1920, 1080, 120)
        self.assertEqual(label, LABEL_VIDEO_SCREEN)
        self.assertGreater(conf, 0.8)

    def test_shot_means_camera_video(self) -> None:
        label, _, _ = vidclass.decide_video(
            {"ui": False, "portrait": False, "shot": True, "confident": True},
            1920, 1080, 20)
        self.assertEqual(label, LABEL_VIDEO_SHOT)

    def test_portrait_with_caption_is_short_video(self) -> None:
        label, _, _ = vidclass.decide_video(
            {"ui": False, "portrait": True, "caption": True,
             "shot": False, "confident": True},
            1080, 1920, 60)
        self.assertEqual(label, LABEL_VIDEO_SHORT)

    def test_unknown_goes_other(self) -> None:
        label, _, _ = vidclass.decide_video(
            {"ui": False, "portrait": False, "caption": False,
             "shot": False, "confident": False},
            1920, 1080, 60)
        self.assertEqual(label, LABEL_VIDEO_OTHER)


class TestVideoRun(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.src = base / "来源"
        make_fixtures.build(self.src)
        self.cfg = Config(base / "config.json")
        self.cfg.set_target(str(base / "整理"))
        self.cfg.add_source(str(self.src), "ssd")
        self.db = Database(base / "t.db")
        Scanner(self.cfg, self.db).scan()
        Pipeline(self.cfg, self.db).pair()

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_only_unpaired_videos_are_classified(self) -> None:
        unpaired = vidclass.unpaired_videos(self.db)
        self.assertEqual(len(unpaired), 1, "样本里只有一只有没配对的普通视频")
        stats = vidclass.classify_videos(self.db)
        self.assertGreaterEqual(stats["total"], 1)
        labeled = self.db.scalar(
            "SELECT COUNT(*) FROM labels l JOIN files f ON f.id=l.file_id "
            "WHERE f.kind='video'") or 0
        self.assertEqual(labeled, 1)
        label = self.db.scalar(
            "SELECT l.label FROM labels l JOIN files f ON f.id=l.file_id "
            "WHERE f.kind='video'") or ""
        self.assertIn(label, (LABEL_VIDEO_SHOT, LABEL_VIDEO_SCREEN,
                              LABEL_VIDEO_SHORT, LABEL_VIDEO_OTHER))

    def test_video_duplicates_are_found(self) -> None:
        """去重必须包含视频，不只照片。"""
        video = next(self.src.rglob("*.mp4"))
        copy_dir = self.src / "视频副本"
        copy_dir.mkdir(exist_ok=True)
        shutil.copy2(video, copy_dir / video.name)
        Scanner(self.cfg, self.db).scan()
        dedupe.find_duplicates(self.db)
        groups = self.db.q(
            "SELECT * FROM dup_groups WHERE kind='video'")
        self.assertTrue(groups, "字节完全一致的视频应被分成重复组")

    def test_plan_videos_goes_to_four_flat_dirs(self) -> None:
        vidclass.classify_videos(self.db)
        plan = Planner(self.db, self.cfg).plan_videos()
        self.assertEqual(len(plan.items), 1)
        dst = Path(plan.items[0].dst)
        self.assertEqual(dst.parent.parent.name, "视频")
        self.assertIn(dst.parent.name, ("拍摄视频", "录屏", "短视频", "其他视频"))


if __name__ == "__main__":
    unittest.main(verbosity=2)