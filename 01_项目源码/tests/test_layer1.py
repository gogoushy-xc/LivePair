"""模块一测试：配置与数据库。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import (  # noqa: E402
    Config, LABEL_LIVE, LABEL_SELF, LABEL_SCREENSHOT, DEFAULT_STRUCTURE,
)
from app.paths import norm  # noqa: E402
from app.db import Database, now_str  # noqa: E402


class TestConfig(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_defaults_shape(self) -> None:
        c = Config(self.path)
        self.assertEqual(c.sources, [])
        self.assertEqual(c.target, "")
        self.assertEqual(c.label_dirs[LABEL_SELF], "拍摄文件")
        self.assertEqual(c.structure[LABEL_SCREENSHOT], "flat")
        self.assertEqual(c.structure[LABEL_LIVE], "year")

    def test_add_source_with_disk(self) -> None:
        c = Config(self.path)
        self.assertTrue(c.add_source("D:/Photos", "ssd"))
        self.assertFalse(c.add_source("D:/Photos", "hdd"), "同一个目录不该加两次")
        self.assertEqual(len(c.sources), 1)
        self.assertEqual(c.sources[0]["disk"], "ssd")

        c.add_source("Z:/网络盘", "hdd")
        c.set_source_disk("D:/Photos", "hdd")
        self.assertEqual(c.sources[0]["disk"], "hdd")
        self.assertEqual(c.sources[1]["disk"], "hdd")

    def test_persist_roundtrip(self) -> None:
        c = Config(self.path)
        c.add_source("D:/Photos", "ssd")
        c.set_target("E:/整理")
        c.set_structure(LABEL_SELF, "flat")
        c.set_label_dir(LABEL_SELF, "我拍的")

        c2 = Config(self.path)
        self.assertEqual(len(c2.sources), 1)
        self.assertEqual(c2.sources[0]["disk"], "ssd")
        self.assertEqual(c2.target, norm("E:/整理"))
        self.assertEqual(c2.structure[LABEL_SELF], "flat")
        self.assertEqual(c2.label_dirs[LABEL_SELF], "我拍的")

    def test_legacy_string_sources(self) -> None:
        """老配置里 sources 是字符串数组，要能读进来并默认成机械盘。"""
        self.path.write_text(json.dumps({"sources": ["D:/Old", "E:/Old2"]}), encoding="utf-8")
        c = Config(self.path)
        self.assertEqual(len(c.sources), 2)
        self.assertTrue(all(s["disk"] == "hdd" for s in c.sources))

    def test_old_self_dir_migrates(self) -> None:
        """老配置里的「自己拍的」要迁到「拍摄文件」，并写回文件。"""
        self.path.write_text(
            json.dumps({"label_dirs": {"selfshot": "自己拍的"}}), encoding="utf-8")
        c = Config(self.path)
        self.assertEqual(c.label_dirs[LABEL_SELF], "拍摄文件")
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["label_dirs"]["selfshot"], "拍摄文件")

    def test_broken_config_recovers(self) -> None:
        self.path.write_text("{ 这不是 json", encoding="utf-8")
        c = Config(self.path)
        self.assertEqual(c.sources, [])
        self.assertTrue(self.path.with_suffix(".bad.json").exists(), "坏配置要备份")

    def test_staging_default_follows_target(self) -> None:
        c = Config(self.path)
        self.assertEqual(c.staging_dir, "", "没设目标时不该有暂存目录")
        c.set_target("E:/整理")
        self.assertTrue(c.staging_dir.endswith("暂存"))
        c.set_staging_dir("D:/临时暂存")
        self.assertTrue(c.staging_dir.endswith("临时暂存"))

    def test_system_dir_filter(self) -> None:
        self.assertTrue(Config.is_system_dir("$RECYCLE.BIN"))
        self.assertTrue(Config.is_system_dir("System Volume Information"))
        self.assertTrue(Config.is_system_dir("Windows"))
        self.assertFalse(Config.is_system_dir("Photos"))

    def test_template_fallback(self) -> None:
        c = Config(self.path)
        self.assertIn("LP_", c.template_live)
        c.set("template_live", "")
        self.assertIn("LP_", c.template_live, "模板被清空时要回落到默认值")


class TestDatabase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_schema_created(self) -> None:
        names = {r["name"] for r in self.db.q("SELECT name FROM sqlite_master WHERE type='table'")}
        for t in ("files", "dup_groups", "dup_members", "live_pairs", "labels", "decisions", "batches", "journal"):
            self.assertIn(t, names)

    def test_insert_and_query(self) -> None:
        self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,kind,sha256,status,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("D:/a.jpg", "D:/", "a.jpg", ".jpg", 1000, 1.0, "photo", "abc", "ok", now_str()),
        )
        row = self.db.q1("SELECT * FROM files WHERE path=?", ("D:/a.jpg",))
        self.assertIsNotNone(row)
        self.assertEqual(row["kind"], "photo")
        self.assertEqual(self.db.stats()["photos"], 1)

    def test_path_unique(self) -> None:
        sql = ("INSERT INTO files(path,dir,name,ext,size,kind,status) VALUES(?,?,?,?,?,?,?)")
        self.db.x(sql, ("D:/a.jpg", "D:/", "a.jpg", ".jpg", 1, "photo", "ok"))
        with self.assertRaises(Exception):
            self.db.x(sql, ("D:/a.jpg", "D:/", "a.jpg", ".jpg", 1, "photo", "ok"))

    def test_decisions_survive_cache_clear(self) -> None:
        key = "sha256:deadbeef"
        self.db.set_decision(key, "live", "confirmed")
        self.db.set_decision(key, "label", "selfshot")
        self.db.clear_scan_cache(keep_decisions=True)
        self.assertEqual(self.db.get_decision(key, "live"), "confirmed")
        self.assertEqual(self.db.get_decision(key, "label"), "selfshot")

        self.db.clear_scan_cache(keep_decisions=False)
        self.assertIsNone(self.db.get_decision(key, "live"), "显式要求清决定时要清掉")

    def test_decision_upsert(self) -> None:
        key = "sha256:aaa"
        self.db.set_decision(key, "live", "confirmed")
        self.db.set_decision(key, "live", "skipped")
        self.assertEqual(self.db.get_decision(key, "live"), "skipped")
        self.assertEqual(len(self.db.decisions("live")), 1)

    def test_engine_version_flag(self) -> None:
        self.assertTrue(self.db.needs_reprobe())
        self.db.mark_engine()
        self.assertFalse(self.db.needs_reprobe())

    def test_journal_group(self) -> None:
        bid = self.db.x(
            "INSERT INTO batches(kind,status,total,created_at) VALUES(?,?,?,?)",
            ("move", "running", 2, now_str()),
        )
        self.db.x(
            "INSERT INTO journal(batch_id,seq,grp,op,src,dst,state,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (bid, 1, "live-1", "move", "D:/a.HEIC", "E:/x/a.HEIC", "done", now_str(), now_str()),
        )
        self.db.x(
            "INSERT INTO journal(batch_id,seq,grp,op,src,dst,state,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (bid, 2, "live-1", "move", "D:/a.MOV", "E:/x/a.MOV", "failed", now_str(), now_str()),
        )
        rows = self.db.q("SELECT * FROM journal WHERE grp=?", ("live-1",))
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["state"] for r in rows}, {"done", "failed"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
