"""回归测试：按批/单组撤回、撤回恢复冲突大组候选、冲突画质高亮与跨小组自由交叉匹配。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.analysis import dedupe, livepair
from app.config import Config
from app.db import Database
from app.executor import Executor
from app.pipeline import Pipeline
from app.planner import Planner
from app.web_server import LocalWebServer


class UndoAndCrossMatchTests(unittest.TestCase):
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
        self.server = LocalWebServer(cfg=self.cfg, db=self.db, port=0)
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"
        self.token = self.server.state.token

    def tearDown(self) -> None:
        self.server.stop()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None):
        hdrs = {"X-LP-Token": self.token}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=hdrs, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def _wait_main(self, timeout: float = 15.0) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            _, snap = self._req("GET", "/api/tasks")
            if not snap["main"]["running"]:
                return snap["main"]
            time.sleep(0.05)
        self.fail("后台主任务超时未结束")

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
        taken_at: str = "2024-06-01 12:00:00",
    ) -> tuple[int, Path]:
        p = self.src / rel_name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        sha = dedupe.sha256_of(str(p))
        fid = self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status,"
            "width,height,duration,taken_at,apple_id,sha256,disk,source_root,placed) "
            "VALUES(?,?,?,?,?,100,100,?,'ok',?,?,?,?,?,?,'ssd',?,0)",
            (
                str(p),
                str(p.parent),
                p.name,
                p.suffix.lower(),
                len(content),
                kind,
                w,
                h,
                dur,
                taken_at,
                apple_id,
                sha,
                str(self.src),
            ),
        )
        return fid, p

    def test_undo_specific_older_batch_and_single_group_without_affecting_siblings(self) -> None:
        """支持独立撤回较早的互不依赖批次，也支持展开单批次只撤回其中一组实况或单个文件。"""
        # 批次 1：2 组实况
        p1, p1_path = self._add_file("g1/A.JPG", "photo", b"A-photo-" * 100, apple_id="AID-A1")
        v1, v1_path = self._add_file("g1/A.MOV", "video", b"A-video-" * 120, apple_id="AID-A1", w=1440, h=1080, dur=2.0)
        p2, p2_path = self._add_file("g2/B.JPG", "photo", b"B-photo-" * 100, apple_id="AID-B2", taken_at="2024-06-02 12:00:00")
        v2, v2_path = self._add_file("g2/B.MOV", "video", b"B-video-" * 120, apple_id="AID-B2", w=1440, h=1080, dur=2.0, taken_at="2024-06-02 12:00:00")

        # 批次 2：2 张普通照片
        p3, p3_path = self._add_file("single/C.JPG", "photo", b"C-photo-" * 90, taken_at="2024-06-03 12:00:00")
        p4, p4_path = self._add_file("single/D.JPG", "photo", b"D-photo-" * 95, taken_at="2024-06-04 12:00:00")
        pipe = Pipeline(self.cfg, self.db)
        pipe.set_label(p3, "selfshot")
        pipe.set_label(p4, "selfshot")

        pipe.pair(visual=False)
        lp1 = self.db.q1("SELECT id FROM live_pairs WHERE photo_id=?", (p1,))["id"]
        lp2 = self.db.q1("SELECT id FROM live_pairs WHERE photo_id=?", (p2,))["id"]

        # 执行批次 1（2 组实况）和批次 2（2 张普通照片）
        code, res = self._req("POST", "/api/live/move", {"pair_ids": [lp1, lp2]})
        self.assertEqual(code, 200, res)
        self.assertTrue(self._wait_main()["ok"])
        b1 = self.db.scalar("SELECT MAX(id) FROM batches")

        code, res = self._req("POST", "/api/photos/move", {"file_ids": [p3, p4]})
        self.assertEqual(code, 200, res)
        self.assertTrue(self._wait_main()["ok"])
        b2 = self.db.scalar("SELECT MAX(id) FROM batches")
        self.assertGreater(b2, b1)

        # GET /api/history：两个批次都应可独立撤回
        code, hist = self._req("GET", "/api/history")
        self.assertEqual(code, 200)
        bmap = {b["id"]: b for b in hist["batches"]}
        self.assertTrue(bmap[b1]["can_undo"])
        self.assertTrue(bmap[b2]["can_undo"])

        # 展开批次 1 明细，只撤回 live-{lp1}（不动批次 2，也不动 live-{lp2}）
        code, det1 = self._req("GET", f"/api/history/batch?id={b1}")
        self.assertEqual(code, 200)
        self.assertEqual(len(det1["groups"]), 2)
        grp1 = f"live-{lp1}"
        code, res = self._req("POST", "/api/history/undo", {"batch_id": b1, "grp": grp1})
        self.assertEqual(code, 200, res)
        self.assertTrue(self._wait_main()["ok"])

        # 验证：第一组双文件回到源盘，第二组仍在目标盘，且不触发 unfinished
        self.assertTrue(p1_path.exists() and v1_path.exists())
        self.assertFalse(p2_path.exists())
        self.assertFalse(v2_path.exists())
        self.assertEqual(Executor.unfinished(self.db), [])

        _, hist_after = self._req("GET", "/api/history")
        b1_info = next(b for b in hist_after["batches"] if b["id"] == b1)
        self.assertEqual(b1_info["status_name"], "部分已撤回")
        self.assertEqual(b1_info["done_count"], 2)
        self.assertEqual(b1_info["reverted_count"], 2)
        self.assertTrue(b1_info["can_undo"])

        # 展开批次 2（普通照片归位），单撤其中 1 张照片
        code, det2 = self._req("GET", f"/api/history/batch?id={b2}")
        self.assertEqual(code, 200)
        self.assertEqual(len(det2["groups"]), 2)
        one_grp = det2["groups"][0]["grp"]
        code, res = self._req("POST", "/api/history/undo", {"batch_id": b2, "grp": one_grp})
        self.assertEqual(code, 200, res)
        self.assertTrue(self._wait_main()["ok"])
        restored_cnt = int(p3_path.exists()) + int(p4_path.exists())
        self.assertEqual(restored_cnt, 1)

        # 继续直接按批次号整批撤回较早的批次 b1（不要求先撤完更晚的批次 b2）
        code, res = self._req("POST", "/api/history/undo", {"batch_id": b1})
        self.assertEqual(code, 200, res)
        self.assertTrue(self._wait_main()["ok"])
        self.assertTrue(p2_path.exists() and v2_path.exists())
        self.assertEqual(self.db.scalar("SELECT status FROM batches WHERE id=?", (b1,)), "reverted")

    def test_undo_moved_conflict_pair_restores_high_res_sibling_and_clears_decisions(self) -> None:
        """误选低清版归档后单组撤回，必须把高清兄弟候选恢复回冲突大组并高亮推荐高清原版。"""
        p_low, p_low_path = self._add_file("IMG_low.JPG", "photo", b"low-photo-" * 100, apple_id="AID-RES", w=1800, h=1350)
        p_hi, p_hi_path = self._add_file("IMG_hi.JPG", "photo", b"high-res-photo-" * 500, apple_id="AID-RES", w=4032, h=3024)
        v1, v1_path = self._add_file("IMG.MOV", "video", b"video-stream-" * 200, apple_id="AID-RES", w=1440, h=1080, dur=2.5)

        Pipeline(self.cfg, self.db).pair(visual=False)
        lp_low = self.db.q1("SELECT id FROM live_pairs WHERE photo_id=? AND video_id=?", (p_low, v1))["id"]
        lp_hi = self.db.q1("SELECT id FROM live_pairs WHERE photo_id=? AND video_id=?", (p_hi, v1))["id"]

        # 模拟用户先误搬了低清版
        code, res = self._req("POST", "/api/live/move", {"pair_ids": [lp_low]})
        self.assertEqual(code, 200, res)
        self.assertTrue(self._wait_main()["ok"])
        bid = self.db.scalar("SELECT MAX(id) FROM batches")
        self.assertEqual(self.db.scalar("SELECT decision FROM live_pairs WHERE id=?", (lp_hi,)), "rejected")

        # 单组撤回
        code, res = self._req("POST", "/api/history/undo", {"batch_id": bid, "grp": f"live-{lp_low}"})
        self.assertEqual(code, 200, res)
        self.assertTrue(self._wait_main()["ok"])

        self.assertTrue(p_low_path.exists() and v1_path.exists() and p_hi_path.exists())
        # 重放 decisions 不应把高清候选再次标为 rejected
        Pipeline(self.cfg, self.db).apply_decisions()

        code, live_data = self._req("GET", "/api/live?tier=conflict")
        self.assertEqual(code, 200)
        groups = live_data["conflict_groups"]
        self.assertEqual(len(groups), 1)
        g = groups[0]
        self.assertEqual(g["default_photo_id"], p_hi)
        self.assertEqual(g["photos"][0]["id"], p_hi)
        self.assertTrue(g["photos"][0]["is_recommended"])
        self.assertEqual(g["photos"][0]["quality_level"], "best")
        self.assertIn("最高分辨率", g["photos"][0]["quality_badge"])
        self.assertEqual(g["photos"][1]["id"], p_low)
        self.assertEqual(g["photos"][1]["quality_level"], "warn")
        self.assertIn("缩放小图", g["photos"][1]["quality_badge"])

    def test_cross_match_best_photo_with_best_video_across_subgroups_and_undo_cycle(self) -> None:
        """大组内 2×2 候选分布在两个不直连的小组时，支持交叉配对最佳照片×最佳视频，安全释放低清件，撤回后全恢复。"""
        p_hi, p_hi_path = self._add_file("p_hi.JPG", "photo", b"hi-photo-" * 600, apple_id="AID-2X2", w=4032, h=3024)
        p_low, p_low_path = self._add_file("p_low.JPG", "photo", b"lo-photo-" * 100, apple_id="AID-2X2", w=1800, h=1350)
        v_hi, v_hi_path = self._add_file("v_hi.MOV", "video", b"hi-video-" * 500, apple_id="AID-2X2", w=1440, h=1080, dur=2.2)
        v_low, v_low_path = self._add_file("v_low.MOV", "video", b"lo-video-" * 120, apple_id="AID-2X2", w=960, h=720, dur=2.2)
        p_unrelated, _ = self._add_file("other.JPG", "photo", b"other-" * 80, w=2000, h=1500)

        # 刻意只插入两个分离的小组边：(p_hi, v_low) 和 (p_low, v_hi)，没有直连边 (p_hi, v_hi)
        lp_a = self.db.x(
            "INSERT INTO live_pairs(photo_id,video_id,pair_key,tier,score,evidence,decision) "
            "VALUES(?,?,?,?,50,'[]','pending')",
            (p_hi, v_low, f"{p_hi}-{v_low}", livepair.TIER_CONFLICT),
        )
        lp_b = self.db.x(
            "INSERT INTO live_pairs(photo_id,video_id,pair_key,tier,score,evidence,decision) "
            "VALUES(?,?,?,?,50,'[]','pending')",
            (p_low, v_hi, f"{p_low}-{v_hi}", livepair.TIER_CONFLICT),
        )

        # 1. GET /api/live?tier=conflict 应归并为同一个大组，并默认推荐 (p_hi, v_hi)
        code, data = self._req("GET", "/api/live?tier=conflict")
        self.assertEqual(code, 200)
        self.assertEqual(len(data["conflict_groups"]), 1)
        g = data["conflict_groups"][0]
        self.assertTrue(g["can_cross"])
        self.assertEqual(g["default_photo_id"], p_hi)
        self.assertEqual(g["default_video_id"], v_hi)
        self.assertEqual(g["videos"][0]["id"], v_hi)
        self.assertEqual(g["videos"][0]["quality_level"], "best")
        self.assertEqual(g["videos"][1]["id"], v_low)
        self.assertEqual(g["videos"][1]["quality_level"], "warn")

        # 2. 安全边界：拒绝把不属于本大组的无关照片硬塞进交叉配对
        bad_code, bad_res = self._req("POST", "/api/live/cross-preview", {
            "selections": [{"photo_id": p_unrelated, "video_id": v_hi, "group_pair_ids": g["pair_ids"]}]
        })
        self.assertEqual(bad_code, 400, bad_res)

        # 3. 预览 + 执行交叉匹配 (p_hi, v_hi)
        sel_payload = {
            "selections": [{"photo_id": p_hi, "video_id": v_hi, "group_pair_ids": g["pair_ids"]}]
        }
        code, prev = self._req("POST", "/api/live/cross-preview", sel_payload)
        self.assertEqual(code, 200, prev)
        self.assertEqual(prev["file_count"], 2)
        self.assertEqual(prev["problems"], [])

        code, mv = self._req("POST", "/api/live/cross-move", sel_payload)
        self.assertEqual(code, 200, mv)
        self.assertTrue(self._wait_main()["ok"])

        # 验证：高清照片+高清视频双双成对搬入目标目录，且同主干名
        self.assertFalse(p_hi_path.exists())
        self.assertFalse(v_hi_path.exists())
        moved_files = sorted(p for p in self.dst.rglob("*") if p.is_file())
        self.assertEqual(len(moved_files), 2)
        self.assertEqual(moved_files[0].stem, moved_files[1].stem)

        # 验证：未选中的低清照片和低清视频安全保留在源盘，且释放回照片/视频分类页
        self.assertTrue(p_low_path.exists())
        self.assertTrue(v_low_path.exists())
        _, photos_resp = self._req("GET", "/api/photos?cat=all")
        self.assertIn(p_low, photos_resp["all_ids"])
        _, videos_resp = self._req("GET", "/api/videos?cat=all")
        self.assertIn(v_low, videos_resp["all_ids"])

        # 验证：冲突已清空
        _, live_empty = self._req("GET", "/api/live?tier=conflict")
        self.assertEqual(live_empty["counts"]["conflict"], 0)

        # 4. 撤回这次交叉配对，验证大组全部候选回到冲突列表
        bid = self.db.scalar("SELECT MAX(id) FROM batches")
        _, det = self._req("GET", f"/api/history/batch?id={bid}")
        self.assertEqual(len(det["groups"]), 1)
        code, undo_res = self._req("POST", "/api/history/undo", {"batch_id": bid, "grp": det["groups"][0]["grp"]})
        self.assertEqual(code, 200, undo_res)
        self.assertTrue(self._wait_main()["ok"])

        self.assertTrue(p_hi_path.exists() and v_hi_path.exists())
        _, live_restored = self._req("GET", "/api/live?tier=conflict")
        self.assertEqual(len(live_restored["conflict_groups"]), 1)
        restored_p_ids = {x["id"] for x in live_restored["conflict_groups"][0]["photos"]}
        restored_v_ids = {x["id"] for x in live_restored["conflict_groups"][0]["videos"]}
        self.assertEqual(restored_p_ids, {p_hi, p_low})
        self.assertEqual(restored_v_ids, {v_hi, v_low})


if __name__ == "__main__":
    unittest.main(verbosity=2)
