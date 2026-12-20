"""模块五测试：执行、成对事务、撤回、断点续跑。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# 测试里不进真实回收站，否则每跑一次就塞几十个临时文件
os.environ.setdefault("LPGALLERY_TRASH_MODE", "unlink")

from app.config import Config  # noqa: E402
from app.db import Database  # noqa: E402
from app.executor import Executor  # noqa: E402
from app.planner import Plan, PlanItem  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.src = base / "来源"
        self.dst = base / "整理"
        self.src.mkdir()
        self.dst.mkdir()
        self.cfg = Config(base / "config.json")
        self.cfg.set_target(str(self.dst))
        self.db = Database(base / "t.db")
        self.files: dict[str, str] = {}
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            p = self.src / name
            p.write_bytes(("内容-" + name).encode("utf-8") * 20)
            self.files[name] = str(p)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _plan(self, names, group_prefix="one", op="move") -> Plan:
        plan = Plan()
        for i, name in enumerate(names):
            src = self.files[name]
            item = PlanItem(
                file_id=i + 1, src=src, dst=str(self.dst / name), op=op,
                group=f"{group_prefix}-{i}" if group_prefix != "pair" else "pair",
                size=Path(src).stat().st_size,
            )
            plan.items.append(item)
        plan.total_bytes = sum(i.size for i in plan.items)
        return plan

    def _insert_files(self) -> None:
        """给 PlanItem 的 file_id 造对应的库行，测路径回填。"""
        for i, name in enumerate(self.files, 1):
            p = Path(self.files[name])
            self.db.x(
                "INSERT OR IGNORE INTO files(id,path,dir,name,ext,size,mtime,status,placed) "
                "VALUES(?,?,?,?,?,?,?,?,0)",
                (i, str(p), str(p.parent), p.name, p.suffix, p.stat().st_size,
                 p.stat().st_mtime, "ok"),
            )


class TestMove(Base):
    def test_move_and_verify(self) -> None:
        self._insert_files()
        r = Executor(self.db, self.cfg).run(self._plan(["a.jpg", "b.jpg"]))
        self.assertEqual(r.done, 2)
        self.assertEqual(r.failed, 0)
        self.assertFalse(Path(self.files["a.jpg"]).exists())
        self.assertTrue((self.dst / "a.jpg").exists())
        self.assertEqual((self.dst / "a.jpg").read_bytes(),
                         "内容-a.jpg".encode("utf-8") * 20)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM journal WHERE state='done'"), 2)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM files WHERE placed=1"), 2)
        self.assertEqual(self.db.q1("SELECT status FROM batches")["status"], "done")

    def test_pair_failure_rolls_back_both(self) -> None:
        """实况成对一个失败，两个原件都要还在。"""
        (self.dst / "b.jpg").write_bytes("占位的别的东西".encode("utf-8"))
        r = Executor(self.db, self.cfg).run(self._plan(["a.jpg", "b.jpg"], "pair"))
        self.assertEqual(r.done, 0)
        self.assertEqual(r.failed, 2)
        self.assertTrue(Path(self.files["a.jpg"]).exists(), "第一个也必须留着")
        self.assertTrue(Path(self.files["b.jpg"]).exists())
        self.assertEqual((self.dst / "b.jpg").read_bytes(), "占位的别的东西".encode("utf-8"))
        self.assertFalse((self.dst / "a.jpg").exists(), "回滚要把已搬走的收回来")
        self.assertTrue(r.issues)

    def test_existing_target_not_overwritten(self) -> None:
        (self.dst / "a.jpg").write_bytes("先来的".encode("utf-8"))
        r = Executor(self.db, self.cfg).run(self._plan(["a.jpg"]))
        self.assertEqual(r.failed, 1)
        self.assertEqual((self.dst / "a.jpg").read_bytes(), "先来的".encode("utf-8"))
        self.assertTrue(Path(self.files["a.jpg"]).exists())

    def test_report_written(self) -> None:
        r = Executor(self.db, self.cfg).run(self._plan(["a.jpg"]))
        ex = Executor(self.db, self.cfg)
        p = ex.write_report(r.batch_id, r)
        self.assertTrue(p.exists())
        text = p.read_text(encoding="utf-8")
        self.assertIn("搬动报告", text)
        self.assertIn("a.jpg", text)


class TestUndo(Base):
    def test_undo_restores_and_adds_suffix_on_collision(self) -> None:
        ex = Executor(self.db, self.cfg)
        r = ex.run(self._plan(["a.jpg", "b.jpg"]))
        # 原位置被人放了一个同名文件，撤回不能覆盖它
        Path(self.files["a.jpg"]).write_bytes("新来的同名文件".encode("utf-8"))
        u = ex.undo()
        self.assertTrue(u.ok, u.reason)
        self.assertEqual(u.done, 2)
        self.assertEqual(Path(self.files["a.jpg"]).read_bytes(), "新来的同名文件".encode("utf-8"))
        restored = self.src / "a_恢复.jpg"
        self.assertTrue(restored.exists(), "撞名要加 _恢复")
        self.assertEqual(restored.read_bytes(), "内容-a.jpg".encode("utf-8") * 20)
        self.assertFalse((self.dst / "a.jpg").exists())
        self.assertEqual(self.db.q1("SELECT status FROM batches")["status"], "reverted")

    def test_only_last_batch_can_be_undone(self) -> None:
        ex = Executor(self.db, self.cfg)
        r1 = ex.run(self._plan(["a.jpg"]))
        ex.run(self._plan(["b.jpg"]))
        u = ex.undo(r1.batch_id)
        self.assertFalse(u.ok)
        self.assertIn("最近一批", u.reason)


class TestResume(Base):
    def test_stop_then_resume(self) -> None:
        calls = {"n": 0}

        def stop() -> bool:
            calls["n"] += 1
            return calls["n"] == 2      # 第一组做完就停

        ex = Executor(self.db, self.cfg, should_stop=stop)
        r = ex.run(self._plan(["a.jpg", "b.jpg", "c.jpg"]))
        self.assertTrue(r.interrupted)
        self.assertEqual(r.done, 1)
        self.assertEqual(self.db.q1("SELECT status FROM batches")["status"], "interrupted")
        self.assertEqual(len(Executor.unfinished(self.db)), 1)

        r2 = Executor(self.db, self.cfg).resume(r.batch_id)
        self.assertEqual(r2.done, 2)
        self.assertFalse(r2.interrupted)
        self.assertEqual(self.db.q1("SELECT status FROM batches")["status"], "done")
        self.assertEqual(len(Executor.unfinished(self.db)), 0)
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            self.assertTrue((self.dst / name).exists())


class TestDeleteDuplicates(Base):
    def _group(self, keeper_id: int, members: list[int], digest: str) -> None:
        gid = self.db.x(
            "INSERT INTO dup_groups(kind,sha256,keeper_id,signature,created_at) "
            "VALUES('photo',?,?,?,'now')", (digest, keeper_id, digest[:8]))
        self.db.xmany(
            "INSERT INTO dup_members(group_id,file_id) VALUES(?,?)",
            [(gid, i) for i in [keeper_id, *members]])

    def test_only_deletes_identical_bytes(self) -> None:
        self._insert_files()
        import shutil
        from app.analysis.dedupe import sha256_of
        a, b, c = self.files["a.jpg"], self.files["b.jpg"], self.files["c.jpg"]
        shutil.copy2(a, b)                 # b 与 a 字节一致
        digest = sha256_of(a)
        # c 谎报成同一个哈希，删前复算必须把它拦下来
        self.db.x("UPDATE files SET sha256=? WHERE id IN (1,2,3)", (digest,))
        self._group(1, [2, 3], digest)

        r = Executor(self.db, self.cfg).delete_duplicates()
        self.assertEqual(r.done, 1)
        self.assertEqual(r.failed, 1)
        self.assertFalse(Path(b).exists(), "哈希一致的副本要删掉")
        self.assertTrue(Path(c).exists(), "删前复算对不上，绝不能删")
        self.assertTrue(Path(a).exists(), "保留者不能有闪失")
        self.assertEqual(
            self.db.scalar("SELECT COUNT(*) FROM files WHERE status='deleted'"), 1)

    def test_batch_defers_commit_until_exit(self) -> None:
        import sqlite3
        other = sqlite3.connect(str(self.db.path))
        with self.db.batch():
            self.db.x("INSERT INTO meta(key,value) VALUES('probe','1')")
            n = other.execute(
                "SELECT COUNT(*) FROM meta WHERE key='probe'").fetchone()[0]
            self.assertEqual(n, 0, "batch 里不该逐条提交")
        n = other.execute(
            "SELECT COUNT(*) FROM meta WHERE key='probe'").fetchone()[0]
        self.assertEqual(n, 1, "batch 退出要提交")
        other.close()

    def test_default_action_is_recycle_bin(self) -> None:
        from app.config import DEFAULTS
        self.assertEqual(DEFAULTS.get("dup_action"), "recycle")

    def test_to_recycle_bin_removes_file(self) -> None:
        from app.media.trash import to_recycle_bin
        target = self.files["c.jpg"]
        ok, why = to_recycle_bin(target)
        self.assertTrue(ok, why)
        self.assertFalse(Path(target).exists())
        ok2, why2 = to_recycle_bin(target)
        self.assertFalse(ok2)
        self.assertIn("不在", why2)

    def test_permanent_delete_removes_file(self) -> None:
        from app.media.trash import permanent_delete
        target = self.files["c.jpg"]
        ok, _ = permanent_delete(target)
        self.assertTrue(ok)
        self.assertFalse(Path(target).exists())

    def test_delete_batch_cannot_be_undone(self) -> None:
        self._insert_files()
        import shutil
        from app.analysis.dedupe import sha256_of
        a, b = self.files["a.jpg"], self.files["b.jpg"]
        shutil.copy2(a, b)
        digest = sha256_of(a)
        self.db.x("UPDATE files SET sha256=? WHERE id IN (1,2)", (digest,))
        self._group(1, [2], digest)
        ex = Executor(self.db, self.cfg)
        ex.delete_duplicates()
        ok, why = ex.can_undo()
        self.assertFalse(ok)
        self.assertIn("不能自动撤回", why)
        self.assertIn("回收站", why)


if __name__ == "__main__":
    unittest.main(verbosity=2)
