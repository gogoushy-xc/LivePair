"""端到端自测：造一批混合素材，跑完「扫描 → 去重 → 实况 → 分类 → 搬动 → 撤回」。

不看中间变量，只看磁盘上最后长什么样。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Config  # noqa: E402
from app.db import Database  # noqa: E402
from app.executor import Executor  # noqa: E402
from app.pipeline import Pipeline  # noqa: E402
from tests import make_fixtures  # noqa: E402


class TestFullPipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.base = Path(cls.tmp.name)
        cls.src = cls.base / "来源"
        cls.dst = cls.base / "整理"
        cls.fixtures = make_fixtures.build(cls.src)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def setUp(self) -> None:
        # 每个用例用独立的一份素材和独立数据库，互不干扰
        self.case = Path(tempfile.mkdtemp(prefix="lp_e2e_"))
        import shutil
        self.src_run = self.case / "来源"
        shutil.copytree(self.src, self.src_run)
        self.dst_run = self.case / "整理"
        self.cfg = Config(self.case / "config.json")
        self.cfg.set_target(str(self.dst_run))
        self.cfg.add_source(str(self.src_run), "ssd")
        self.db = Database(self.case / "t.db")

    def tearDown(self) -> None:
        self.db.close()
        import shutil
        shutil.rmtree(self.case, ignore_errors=True)

    def _all_dst(self) -> list[Path]:
        return [p for p in self.dst_run.rglob("*") if p.is_file()] if self.dst_run.exists() else []

    def test_full_pipeline_moves_real_files(self) -> None:
        pipe = Pipeline(self.cfg, self.db)
        r = pipe.full(include_strong=False, use_vision=False, dry_run=False)
        for s in r.stages:
            self.assertTrue(s.ok, f"{s.name} 没跑成：{s.text}")

        files = self._all_dst()
        rels = [str(p.relative_to(self.dst_run)) for p in files]
        print("\n  E2E 目标目录：")
        for x in sorted(rels):
            print("    " + x)

        # 实况按年分，且 LP_ 前缀保留
        live = [x for x in rels if x.startswith("实况")]
        self.assertTrue(live, "实况一组都没搬走")
        self.assertTrue(any(len(Path(x).parts) >= 3 and Path(x).parts[1].isdigit()
                            for x in live), "实况要按年分目录")
        self.assertTrue(any(Path(x).name.startswith("LP_") for x in live), "实况文件名要带 LP_")

        # 带相机信息的照片进拍摄文件，按年
        selfshot = [x for x in rels if x.startswith("拍摄文件")]
        self.assertTrue(selfshot, "带 EXIF 的照片没进拍摄文件")
        self.assertTrue(any("2021" in x for x in selfshot))

        # 哈希一致的副本默认直接删除，每组只留一套
        dup_copy = self.src_run / "备份" / "IMG_20210412_183012.jpg"
        self.assertFalse(dup_copy.exists(), "字节完全一致的副本应被删除")
        self.assertFalse((self.dst_run / "暂存").exists(), "默认不该进暂存")
        self.assertGreaterEqual(
            self.db.scalar("SELECT COUNT(*) FROM files WHERE status='deleted'") or 0, 1)

        # 每个批次都要做完
        bad = self.db.q("SELECT id,status,failed FROM batches WHERE status NOT IN ('done','reverted')")
        self.assertFalse(bad, f"有没做完的批次：{ [dict(x) for x in bad] }")
        self.assertGreater(self.db.scalar("SELECT COUNT(*) FROM files WHERE placed=1") or 0, 3)

        # 报告文件真的落盘了
        for b in self.db.q("SELECT id FROM batches"):
            p = Executor(self.db, self.cfg).write_report(b["id"])
            self.assertTrue(p.exists())
            self.assertIn("搬动报告", p.read_text(encoding="utf-8"))

    def test_dry_run_touches_nothing(self) -> None:
        before = sorted(str(p) for p in self.src_run.rglob("*") if p.is_file())
        r = Pipeline(self.cfg, self.db).full(dry_run=True)
        after = sorted(str(p) for p in self.src_run.rglob("*") if p.is_file())
        self.assertEqual(before, after, "预演模式动了文件")
        self.assertFalse(self.dst_run.exists(), "预演模式建了目标目录")
        self.assertTrue(any(s.name == "去重" for s in r.stages))

    def test_undo_last_batch_comes_back(self) -> None:
        pipe = Pipeline(self.cfg, self.db)
        pipe.full()
        last = self.db.q1("SELECT MAX(id) AS m FROM batches")["m"]
        ex = Executor(self.db, self.cfg)
        ok, why = ex.can_undo(last)
        self.assertTrue(ok, why)
        srcs = [r["src"] for r in self.db.q(
            "SELECT src FROM journal WHERE batch_id=? AND state='done'", (last,))]
        u = ex.undo(last)
        self.assertTrue(u.ok, u.reason)
        self.assertGreater(u.done, 0)
        for s in srcs:
            self.assertTrue(Path(s).exists(), f"撤回后原件没回来：{s}")

    def test_decision_survives_rename_and_rescan(self) -> None:
        """决定按内容指纹存：文件改名、扫描缓存清空、重扫之后仍然认得。"""
        pipe = Pipeline(self.cfg, self.db)
        pipe.scan()
        row = self.db.q1("SELECT * FROM files WHERE name LIKE 'Screenshot%'")
        self.assertIsNotNone(row)
        pipe.set_label(row["id"], "selfshot")
        old_id = row["id"]

        p = Path(row["path"])
        p.rename(p.with_name("改过名字的截图.png"))
        self.db.clear_scan_cache()          # 决定保留，扫描结果清空
        pipe.scan()
        self.assertIsNone(self.db.q1("SELECT * FROM files WHERE id=?", (old_id,)))
        pipe.apply_decisions()

        new_row = self.db.q1("SELECT * FROM files WHERE name='改过名字的截图.png'")
        self.assertIsNotNone(new_row)
        self.assertEqual(
            self.db.scalar("SELECT label FROM labels WHERE file_id=?", (new_row["id"],)),
            "selfshot",
            "改名重扫后手动决定丢了",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
