"""回归测试：删除/暂存/切换重复文件保留者时的实况配对联动、幽灵防锁死与总览计数口径。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.analysis import dedupe, livepair, vidclass
from app.config import Config
from app.db import Database
from app.executor import Executor
from app.pipeline import Pipeline
from app.planner import Planner, active_live_photo_ids, active_live_video_ids
from app.server.state import WebAppState
from app.web_server import LocalWebServer


class DedupeLivepairSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.src = self.root / "src"
        self.src.mkdir()
        self.dst = self.root / "dst"
        self.dst.mkdir()
        self.cfg = Config(self.root / "config.json")
        self.cfg.add_source(str(self.src), "ssd")
        self.cfg.set_target(str(self.dst))
        self.db = Database(self.root / "test.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _add_file(
        self,
        rel_name: str,
        kind: str,
        content: bytes,
        *,
        apple_id: str = "",
        w: int = 4032,
        h: int = 3024,
        dur: float = 0.0,
        status: str = "ok",
        placed: int = 0,
    ) -> tuple[int, Path]:
        p = self.src / rel_name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        sha = dedupe.sha256_of(str(p))
        fid = self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status,"
            "width,height,duration,taken_at,apple_id,sha256,disk,source_root,placed) "
            "VALUES(?,?,?,?,?,100,100,?,?,?,?,?,'2024-06-01 12:00:00',?,?,'ssd',?,?)",
            (
                str(p),
                str(p.parent),
                p.name,
                p.suffix.lower(),
                len(content),
                kind,
                status,
                w,
                h,
                dur,
                apple_id,
                sha,
                str(self.src),
                placed,
            ),
        )
        return fid, p

    def test_switch_keeper_and_delete_duplicate_keeps_live_pair_alive(self) -> None:
        """切换保留者并删掉旧保留者副本后，实况配对自动改绑到新保留者，不会消失或锁死。"""
        p_bytes = b"photo-identical-payload-" * 30
        v_bytes = b"video-payload-unique---" * 40
        p1, p1_path = self._add_file("a/IMG_0001.JPG", "photo", p_bytes, apple_id="CID-KEEP-1")
        p2, p2_path = self._add_file("sub/deep/IMG_0001_copy.JPG", "photo", p_bytes, apple_id="CID-KEEP-1")
        v1, _ = self._add_file("a/IMG_0001.MOV", "video", v_bytes, apple_id="CID-KEEP-1", w=1440, h=1080, dur=2.2)

        dedupe.find_duplicates(self.db, self.cfg.target)
        Pipeline(self.cfg, self.db).pair(visual=False)

        g = self.db.q1("SELECT * FROM dup_groups")
        self.assertIsNotNone(g)
        old_keeper = g["keeper_id"]
        new_keeper = p2 if old_keeper == p1 else p1

        # 切保留者并触发联动重绑
        self.db.x("UPDATE dup_groups SET keeper_id=? WHERE id=?", (new_keeper, g["id"]))
        st = livepair.rebind_live_pairs_for_dup_group(self.db, g["id"], new_keeper)
        self.assertEqual(st["rebound"], 1)

        lp_after_switch = self.db.q1("SELECT * FROM live_pairs WHERE decision='pending'")
        self.assertEqual(lp_after_switch["photo_id"], new_keeper)
        self.assertEqual(lp_after_switch["video_id"], v1)
        self.assertEqual(lp_after_switch["pair_key"], f"{new_keeper}-{v1}")

        # 删除非保留副本
        res = Executor(self.db, self.cfg).delete_duplicates(permanent=True)
        self.assertEqual(res.done, 1)
        self.assertEqual(res.failed, 0)
        self.assertFalse((p1_path if old_keeper == p1 else p2_path).exists())

        lp_after_del = self.db.q1("SELECT * FROM live_pairs WHERE decision='pending'")
        self.assertIsNotNone(lp_after_del)
        self.assertEqual(lp_after_del["photo_id"], new_keeper)
        self.assertIn(new_keeper, active_live_photo_ids(self.db))
        self.assertNotIn(old_keeper, active_live_photo_ids(self.db))

    def test_delete_duplicate_without_prior_rebind_syncs_and_promotes_conflict(self) -> None:
        """若重复副本与保留者同时挂在 conflict 冲突配对上，删掉重复副本后应自动合并并升格为 certain。"""
        p_bytes = b"conflict-dup-photo-----" * 30
        v_bytes = b"conflict-dup-video-----" * 40
        p1, _ = self._add_file("IMG_2001.JPG", "photo", p_bytes, apple_id="CID-CONF-DUP")
        p2, _ = self._add_file("dup/IMG_2001_copy.JPG", "photo", p_bytes, apple_id="CID-CONF-DUP")
        v1, _ = self._add_file("IMG_2001.MOV", "video", v_bytes, apple_id="CID-CONF-DUP", w=1440, h=1080, dur=2.5)

        dedupe.find_duplicates(self.db, self.cfg.target)
        g = self.db.q1("SELECT * FROM dup_groups")
        keeper = g["keeper_id"]

        # 模拟旧数据中重复副本和保留者同时产生两条 conflict 冲突
        ev = json.dumps([{"k": "同编号存在 2 组候选配对，请勾选正确的一组或拆开多余项", "ok": False, "w": 0}], ensure_ascii=False)
        self.db.x(
            "INSERT INTO live_pairs(pair_key,photo_id,video_id,tier,score,evidence,decision) "
            "VALUES(?,?,?,'conflict',50,?,'pending')",
            (f"{p1}-{v1}", p1, v1, ev),
        )
        self.db.x(
            "INSERT INTO live_pairs(pair_key,photo_id,video_id,tier,score,evidence,decision) "
            "VALUES(?,?,?,'conflict',50,?,'pending')",
            (f"{p2}-{v1}", p2, v1, ev),
        )

        res = Executor(self.db, self.cfg).delete_duplicates(permanent=True)
        self.assertEqual(res.done, 1)

        rows = self.db.q("SELECT * FROM live_pairs WHERE decision='pending'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["photo_id"], keeper)
        self.assertEqual(rows[0]["video_id"], v1)
        self.assertEqual(rows[0]["tier"], livepair.TIER_CERTAIN)
        self.assertEqual(rows[0]["score"], 100)
        self.assertNotIn("候选配对", rows[0]["evidence"])

    def test_delete_both_photo_and_video_duplicates_in_single_batch(self) -> None:
        """同一删除批次同时删除照片副本与视频副本时，实况配对一次性完整改绑到双侧保留者。"""
        p_bytes = b"both-dup-photo---------" * 30
        v_bytes = b"both-dup-video---------" * 40
        p1, _ = self._add_file("p_keep.jpg", "photo", p_bytes, apple_id="CID-BOTH")
        p2, _ = self._add_file("sub/p_dup.jpg", "photo", p_bytes, apple_id="CID-BOTH")
        v1, _ = self._add_file("v_keep.mov", "video", v_bytes, apple_id="CID-BOTH", w=1440, h=1080, dur=2.0)
        v2, _ = self._add_file("sub/v_dup.mov", "video", v_bytes, apple_id="CID-BOTH", w=1440, h=1080, dur=2.0)

        dedupe.find_duplicates(self.db, self.cfg.target)
        # 故意把配对挂在两个即将被删的副本 (p2, v2) 上
        self.db.x(
            "INSERT INTO live_pairs(pair_key,photo_id,video_id,tier,score,evidence,decision) "
            "VALUES(?,?,?,'certain',100,'[]','pending')",
            (f"{p2}-{v2}", p2, v2),
        )

        res = Executor(self.db, self.cfg).delete_duplicates(permanent=True)
        self.assertEqual(res.done, 2)

        rows = self.db.q("SELECT * FROM live_pairs WHERE decision='pending'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["photo_id"], p1)
        self.assertEqual(rows[0]["video_id"], v1)
        self.assertEqual(rows[0]["pair_key"], f"{p1}-{v1}")

    def test_half_broken_live_pair_never_locks_surviving_partner(self) -> None:
        """配对任一侧已删除/失效时，活跃口径绝不幽灵锁死活着的那一半，并能自动解开残留冲突。"""
        p1, _ = self._add_file("alive_p.jpg", "photo", b"p1" * 50)
        v_dead, _ = self._add_file("dead_v.mov", "video", b"vd" * 50, w=1440, h=1080, dur=2.0, status="deleted", placed=1)
        p_dead, _ = self._add_file("dead_p.jpg", "photo", b"pd" * 50, status="deleted", placed=1)
        v1, _ = self._add_file("alive_v.mov", "video", b"v1" * 50, w=1440, h=1080, dur=2.0)

        self.db.x(
            "INSERT INTO live_pairs(pair_key,photo_id,video_id,tier,score,evidence,decision) "
            "VALUES(?,?,?,'strong',80,'[]','pending')",
            (f"{p1}-{v_dead}", p1, v_dead),
        )
        self.db.x(
            "INSERT INTO live_pairs(pair_key,photo_id,video_id,tier,score,evidence,decision) "
            "VALUES(?,?,?,'strong',80,'[]','pending')",
            (f"{p_dead}-{v1}", p_dead, v1),
        )
        self.db.x(
            "INSERT INTO labels(file_id,label,confidence,source,evidence,engine) "
            "VALUES(?,'video_shot',0.9,'engine','test','rule')",
            (v1,),
        )

        # 即使未清理 live_pairs 脏行，活跃集合和视频分类也必须释放活着的文件
        self.assertNotIn(p1, active_live_photo_ids(self.db))
        self.assertNotIn(v1, active_live_video_ids(self.db))
        self.assertEqual([r["id"] for r in vidclass.unpaired_videos(self.db)], [v1])
        self.assertEqual(vidclass.label_stats(self.db), {"video_shot": 1})
        self.assertEqual(livepair.counts_by_tier(self.db), {})

        # 调用同步函数应自动清除残废记录
        st = livepair.sync_live_pairs_after_file_removed(self.db, [p_dead, v_dead])
        self.assertEqual(st["removed"], 2)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM live_pairs"), 0)

    def test_stage_mode_moves_duplicate_and_rebinds_live_pair(self) -> None:
        """暂存模式下，即使实况暂挂在非保留副本上，只要保留者在原位有效，仍可移入暂存并自动改绑。"""
        p_bytes = b"stage-dup-photo--------" * 30
        v_bytes = b"stage-dup-video--------" * 40
        p1, _ = self._add_file("keep.jpg", "photo", p_bytes, apple_id="CID-STAGE")
        p2, p2_path = self._add_file("nested/copy.jpg", "photo", p_bytes, apple_id="CID-STAGE")
        v1, _ = self._add_file("keep.mov", "video", v_bytes, apple_id="CID-STAGE", w=1440, h=1080, dur=2.0)

        dedupe.find_duplicates(self.db, self.cfg.target)
        # 故意把 live_pairs 挂在非保留者 p2 上
        self.db.x(
            "INSERT INTO live_pairs(pair_key,photo_id,video_id,tier,score,evidence,decision) "
            "VALUES(?,?,?,'certain',100,'[]','pending')",
            (f"{p2}-{v1}", p2, v1),
        )

        plan = Planner(self.db, self.cfg).plan_stage()
        self.assertEqual([i.file_id for i in plan.items], [p2])

        res = Pipeline(self.cfg, self.db).step_stage()
        self.assertTrue(res.ok)
        self.assertEqual(res.count, 1)
        self.assertFalse(p2_path.exists())

        lp = self.db.q1("SELECT * FROM live_pairs WHERE decision='pending'")
        self.assertIsNotNone(lp)
        self.assertEqual(lp["photo_id"], p1)
        self.assertEqual(lp["video_id"], v1)

    def test_overview_photo_count_matches_photos_tab_after_live_moved(self) -> None:
        """已归位（decision='moved'）的实况照片不应再从总览页未归位照片总数里多扣。"""
        # 1 组已搬走实况
        pm, _ = self._add_file("moved_p.jpg", "photo", b"mp" * 30, placed=1)
        vm, _ = self._add_file("moved_v.mov", "video", b"mv" * 30, w=1440, h=1080, dur=2.0, placed=1)
        self.db.x(
            "INSERT INTO live_pairs(pair_key,photo_id,video_id,tier,score,evidence,decision) "
            "VALUES(?,?,?,'certain',100,'[]','moved')",
            (f"{pm}-{vm}", pm, vm),
        )
        # 1 组待处理实况
        pa, _ = self._add_file("active_p.jpg", "photo", b"ap" * 30)
        va, _ = self._add_file("active_v.mov", "video", b"av" * 30, w=1440, h=1080, dur=2.0)
        self.db.x(
            "INSERT INTO live_pairs(pair_key,photo_id,video_id,tier,score,evidence,decision) "
            "VALUES(?,?,?,'certain',100,'[]','pending')",
            (f"{pa}-{va}", pa, va),
        )
        # 3 张普通未归位照片
        for idx in range(3):
            self._add_file(f"plain_{idx}.jpg", "photo", f"plain-{idx}".encode() * 20)

        self.assertEqual(active_live_photo_ids(self.db), {pa})

        state = WebAppState(self.cfg, self.db)
        ov = state.get_overview()
        photos = state.get_photos(cat="all")
        self.assertEqual(photos["total"], 3)
        self.assertEqual(ov["modules"]["photos"]["total"], 3)

    def test_http_dups_keeper_rebinds_live_pairs(self) -> None:
        """HTTP 接口 POST /api/dups/keeper 切换保留者后，live_pairs 立即改绑到新保留者。"""
        import urllib.request

        p_bytes = b"http-keeper-photo------" * 30
        v_bytes = b"http-keeper-video------" * 40
        p1, _ = self._add_file("a/IMG_9001.JPG", "photo", p_bytes, apple_id="CID-HTTP-K")
        p2, _ = self._add_file("sub/deep/IMG_9001_copy.JPG", "photo", p_bytes, apple_id="CID-HTTP-K")
        v1, _ = self._add_file("a/IMG_9001.MOV", "video", v_bytes, apple_id="CID-HTTP-K", w=1440, h=1080, dur=2.0)

        dedupe.find_duplicates(self.db, self.cfg.target)
        Pipeline(self.cfg, self.db).pair(visual=False)
        g = self.db.q1("SELECT * FROM dup_groups")
        new_keeper = p2 if g["keeper_id"] == p1 else p1

        srv = LocalWebServer(cfg=self.cfg, db=self.db, port=0)
        srv.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{srv.port}/api/dups/keeper",
                data=json.dumps({"group_id": g["id"], "file_id": new_keeper}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-LP-Token": srv.state.token,
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["ok"])
            lp = self.db.q1("SELECT * FROM live_pairs WHERE decision='pending'")
            self.assertEqual(lp["photo_id"], new_keeper)
            self.assertEqual(lp["video_id"], v1)
        finally:
            srv.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
