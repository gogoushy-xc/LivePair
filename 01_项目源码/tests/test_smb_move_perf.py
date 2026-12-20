"""SMB 同盘移动性能优化（P1 规划防撞名/前置过滤 + P2 执行去重/合并事务）回归测试。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Config, LABEL_SELF, VIDEO_LABEL_NAMES  # noqa: E402
from app.db import Database  # noqa: E402
from app.executor import Executor  # noqa: E402
from app.pipeline import Pipeline  # noqa: E402
from app.planner import Plan, PlanItem, Planner  # noqa: E402


class TestSmbMovePerf(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.src_dir = self.base / "src"
        self.src_dir.mkdir(parents=True)
        self.cfg = Config(self.base / "config.json")
        self.cfg.set_target(str(self.base / "target"))
        self.db = Database(self.base / "t.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _add_photo(self, name: str, taken_at: str = "2024-06-01 12:00:00",
                   label: str = LABEL_SELF, payload: bytes = b"img-data") -> tuple[int, Path]:
        p = self.src_dir / name
        p.write_bytes(payload)
        self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,taken_at,status) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (str(p), str(self.src_dir), p.name, p.suffix.lower(), len(payload),
             1.0, 1.0, "photo", taken_at, "ok"),
        )
        fid = self.db.q1("SELECT id FROM files WHERE path=?", (str(p),))["id"]
        self.db.x(
            "INSERT INTO labels(file_id,label,confidence,source) VALUES(?,?,?,?)",
            (fid, label, 0.95, "engine"),
        )
        return fid, p

    def _add_video(self, name: str, vlabel: str = "v_camera",
                   payload: bytes = b"vid-data") -> tuple[int, Path]:
        p = self.src_dir / name
        p.write_bytes(payload)
        self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (str(p), str(self.src_dir), p.name, p.suffix.lower(), len(payload),
             1.0, 1.0, "video", "ok"),
        )
        fid = self.db.q1("SELECT id FROM files WHERE path=?", (str(p),))["id"]
        self.db.x(
            "INSERT INTO labels(file_id,label,confidence,source) VALUES(?,?,?,?)",
            (fid, vlabel, 0.95, "engine"),
        )
        return fid, p

    def _add_dup_pair(self) -> tuple[int, int]:
        k_id, _ = self._add_photo("keeper.jpg", payload=b"same-bytes")
        d_id, _ = self._add_photo("dup.jpg", payload=b"same-bytes")
        gid = self.db.x(
            "INSERT INTO dup_groups(kind,sha256,keeper_id) VALUES('photo','abc',?)",
            (k_id,),
        )
        self.db.x("INSERT INTO dup_members(group_id,file_id) VALUES(?,?)", (gid, k_id))
        self.db.x("INSERT INTO dup_members(group_id,file_id) VALUES(?,?)", (gid, d_id))
        return k_id, d_id

    def test_empty_only_ids_zero_disk_calls(self) -> None:
        """空 only_ids=[] 短路：不触发任何 scandir / exists 磁盘调用。"""
        for i in range(5):
            self._add_photo(f"p_{i}.jpg")
        self._add_video("v_0.mp4")
        self._add_dup_pair()

        planner = Planner(self.db, self.cfg)
        pipe = Pipeline(self.cfg, self.db)

        with mock.patch("app.planner.os.scandir", side_effect=AssertionError("不应调用 scandir")), \
             mock.patch.object(Path, "exists", side_effect=AssertionError("不应调用 Path.exists")), \
             mock.patch("os.path.exists", side_effect=AssertionError("不应调用 os.path.exists")):
            self.assertEqual(planner.plan_labels(only_ids=[]).items, [])
            self.assertEqual(planner.plan_videos(only_ids=[]).items, [])
            self.assertEqual(planner.plan_stage(only_ids=[]).items, [])

            with mock.patch.object(Planner, "plan_labels", side_effect=AssertionError("step_classify 应跳过 plan_labels")):
                res = pipe.step_classify(include_loose_videos=False, only_ids=[])
                self.assertTrue(res.ok)
                self.assertEqual(res.count, 0)

    def test_only_ids_prefilters_and_scandir_once_per_dir(self) -> None:
        """only_ids=[单个ID] 前置过滤，不触发无关文件 _free_name/查盘，且每目录至多 scandir 一次。"""
        fids = [self._add_photo(f"img_{i:02d}.jpg", taken_at="2024-06-01 12:00:00")[0] for i in range(15)]
        # 再加几个不同年份的照片，验证绝不会扫描它们的目标目录
        for i in range(5):
            self._add_photo(f"old_{i:02d}.jpg", taken_at="2021-01-01 08:00:00")

        target_id = fids[7]
        planner = Planner(self.db, self.cfg)

        scandir_dirs: list[str] = []
        real_scandir = os.scandir

        def spy_scandir(path):
            scandir_dirs.append(str(path))
            return real_scandir(path)

        free_calls = 0
        real_free = planner._free_name

        def spy_free(*args, **kwargs):
            nonlocal free_calls
            free_calls += 1
            return real_free(*args, **kwargs)

        with mock.patch("app.planner.os.scandir", side_effect=spy_scandir), \
             mock.patch.object(planner, "_free_name", side_effect=spy_free), \
             mock.patch.object(Path, "exists", side_effect=AssertionError("不应调用 candidate.exists()")):
            plan = planner.plan_labels(only_ids=[target_id])

        self.assertEqual(len(plan.items), 1)
        self.assertEqual(plan.items[0].file_id, target_id)
        self.assertEqual(free_calls, 1)
        self.assertEqual(len(scandir_dirs), 1)

        # 同目录再规划多个文件，缓存命中，不再重复 scandir
        with mock.patch("app.planner.os.scandir", side_effect=spy_scandir), \
             mock.patch.object(Path, "exists", side_effect=AssertionError("不应调用 candidate.exists()")):
            plan_multi = planner.plan_labels(only_ids=fids[:5])

        self.assertEqual(len(plan_multi.items), 5)
        self.assertEqual(len(scandir_dirs), 1)

    def test_scandir_cache_collision_suffixes(self) -> None:
        """目录已有同名文件（含大小写差异）时 _free_name 正确生成 _1/_2/_3 防撞名。"""
        dst_dir = self.base / "target" / "拍摄文件" / "2024"
        dst_dir.mkdir(parents=True)
        (dst_dir / "shot.jpg").write_bytes(b"existing-0")
        (dst_dir / "SHOT_1.JPG").write_bytes(b"existing-1")

        planner = Planner(self.db, self.cfg)
        used: set[str] = set()
        scandir_calls = 0
        real_scandir = os.scandir

        def spy_scandir(path):
            nonlocal scandir_calls
            scandir_calls += 1
            return real_scandir(path)

        with mock.patch("app.planner.os.scandir", side_effect=spy_scandir), \
             mock.patch.object(Path, "exists", side_effect=AssertionError("不应调用 candidate.exists()")):
            p1 = planner._free_name(dst_dir, "shot", ".jpg", used)
            p2 = planner._free_name(dst_dir, "shot", ".jpg", used)

        self.assertEqual(p1.name, "shot_2.jpg")
        self.assertEqual(p2.name, "shot_3.jpg")
        self.assertEqual(scandir_calls, 1)

        # 不存在的目录缓存为空集，连续分配依次为 photo.jpg / photo_1.jpg / photo_2.jpg
        missing_dir = self.base / "target" / "不存在的目录"
        with mock.patch("app.planner.os.scandir", side_effect=spy_scandir):
            m0 = planner._free_name(missing_dir, "photo", ".jpg", used)
            m1 = planner._free_name(missing_dir, "photo", ".jpg", used)
            m2 = planner._free_name(missing_dir, "photo", ".jpg", used)
        self.assertEqual([m0.name, m1.name, m2.name], ["photo.jpg", "photo_1.jpg", "photo_2.jpg"])
        self.assertEqual(scandir_calls, 2)

    def test_same_drive_move_counts_mkdir_dedup_collision_and_undo(self) -> None:
        """同盘移动：mkdir 去重、batches.done/failed 精确、已有目标不误删、undo 正常撤回。"""
        items: list[PlanItem] = []
        dst_dir = self.base / "target" / "拍摄文件" / "2024"
        src_paths: list[Path] = []
        dst_paths: list[Path] = []
        for i in range(5):
            fid, sp = self._add_photo(f"mv_{i}.jpg", payload=f"body-{i}".encode())
            dp = dst_dir / f"mv_{i}.jpg"
            src_paths.append(sp)
            dst_paths.append(dp)
            items.append(PlanItem(file_id=fid, src=str(sp), dst=str(dp), size=len(f"body-{i}"), group=f"file-{fid}"))

        mkdir_calls: list[tuple[str, bool]] = []
        real_mkdir = Path.mkdir

        def spy_mkdir(self_p: Path, *args, **kwargs):
            parents = kwargs.get("parents", args[1] if len(args) > 1 else False)
            mkdir_calls.append((str(self_p), bool(parents)))
            return real_mkdir(self_p, *args, **kwargs)

        ex = Executor(self.db, self.cfg)
        bid = ex.prepare(Plan(items=items))
        with mock.patch.object(Path, "mkdir", autospec=True, side_effect=spy_mkdir):
            res = ex.run(batch_id=bid)

        self.assertEqual(res.done, 5)
        self.assertEqual(res.failed, 0)
        # 单批次执行期间，同一目标目录只调用一次 mkdir(parents=True, exist_ok=True)
        dst_key = os.path.normcase(os.path.normpath(str(dst_dir)))
        dst_mkdirs = [
            p for p, parents in mkdir_calls
            if parents and os.path.normcase(os.path.normpath(p)) == dst_key
        ]
        self.assertEqual(len(dst_mkdirs), 1)

        batch = self.db.q1("SELECT * FROM batches WHERE id=?", (res.batch_id,))
        self.assertEqual(batch["done"], 5)
        self.assertEqual(batch["failed"], 0)
        self.assertEqual(batch["status"], "done")
        for sp, dp in zip(src_paths, dst_paths):
            self.assertFalse(sp.exists())
            self.assertTrue(dp.exists())

        # 撤回后全部恢复原位
        undo_res = ex.undo()
        self.assertTrue(undo_res.ok, undo_res.reason)
        self.assertEqual(undo_res.done, 5)
        self.assertEqual(undo_res.failed, 0)
        for sp, dp in zip(src_paths, dst_paths):
            self.assertTrue(sp.exists())
            self.assertFalse(dp.exists())

        # 同盘目标已存在时：不覆盖也不删除既有目标，batches.failed 精确为 1
        fid_c, sp_c = self._add_photo("clash.jpg", payload=b"new-src")
        dp_c = dst_dir / "clash.jpg"
        dst_dir.mkdir(parents=True, exist_ok=True)
        dp_c.write_bytes(b"precious-existing")
        res_c = ex.run(Plan(items=[
            PlanItem(file_id=fid_c, src=str(sp_c), dst=str(dp_c), size=7, group=f"file-{fid_c}"),
        ]))
        self.assertEqual(res_c.done, 0)
        self.assertEqual(res_c.failed, 1)
        self.assertTrue(sp_c.exists())
        self.assertEqual(dp_c.read_bytes(), b"precious-existing")
        batch_c = self.db.q1("SELECT * FROM batches WHERE id=?", (res_c.batch_id,))
        self.assertEqual(batch_c["done"], 0)
        self.assertEqual(batch_c["failed"], 1)
        self.assertEqual(batch_c["status"], "partial")


if __name__ == "__main__":
    unittest.main(verbosity=2)
