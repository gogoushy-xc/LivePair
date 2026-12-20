"""性能优化、索引、多维筛选与零 stat 缩略图缓存单元测试。"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

from app.config import Config
from app.db import Database, now_str
from app.media import thumbs
from app.server.state import WebAppState


class TestPerfAndFacets(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = Database(self.root / "library.db")
        self.cfg = Config(self.root / "config.json")
        self.state = WebAppState(self.cfg, self.db)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_composite_indexes_created(self) -> None:
        rows = self.db.q("SELECT name FROM sqlite_master WHERE type='index'")
        names = {r["name"] for r in rows}
        for idx in (
            "idx_files_active_kind",
            "idx_files_taken",
            "idx_live_decision_tier",
            "idx_live_photo",
            "idx_live_video",
            "idx_dup_members_file",
            "idx_labels_label",
            "idx_journal_batch_state",
        ):
            self.assertIn(idx, names, f"缺少关键索引: {idx}")

    def test_photo_facets_and_filtering(self) -> None:
        now = now_str()
        samples = [
            (str(self.root / "a.jpg"), str(self.root), "a.jpg", ".jpg", 1000, 100.0, "photo", "2024-05-01 10:00:00", "iPhone 15 Pro"),
            (str(self.root / "b.heic"), str(self.root), "b.heic", ".heic", 2000, 101.0, "photo", "2024-06-02 11:00:00", "iPhone 15 Pro"),
            (str(self.root / "c.png"), str(self.root), "c.png", ".png", 3000, 102.0, "photo", "2023-01-03 12:00:00", "Sony A7M4"),
        ]
        self.db.xmany(
            "INSERT INTO files(path,dir,name,ext,size,mtime,kind,taken_at,device,status,placed,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,'ok',0,?)",
            [(*s, now) for s in samples],
        )

        res_all = self.state.get_photos(cat="all")
        self.assertEqual(res_all["total"], 3)
        years = {x["value"]: x["count"] for x in res_all["facets"]["years"]}
        self.assertEqual(years, {"2024": 2, "2023": 1})
        devs = {x["value"]: x["count"] for x in res_all["facets"]["devices"]}
        self.assertEqual(devs, {"iPhone 15 Pro": 2, "Sony A7M4": 1})
        exts = {x["value"]: x["count"] for x in res_all["facets"]["exts"]}
        self.assertEqual(exts, {".jpg": 1, ".heic": 1, ".png": 1})

        res_y = self.state.get_photos(cat="all", year="2024")
        self.assertEqual(res_y["total"], 2)

        res_d = self.state.get_photos(cat="all", device="Sony A7M4")
        self.assertEqual(res_d["total"], 1)
        self.assertEqual(res_d["items"][0]["name"], "c.png")

        res_e = self.state.get_photos(cat="all", ext="heic")
        self.assertEqual(res_e["total"], 1)
        self.assertEqual(res_e["items"][0]["name"], "b.heic")

    def test_cache_path_known_matches_stat_path(self) -> None:
        f = self.root / "sample.jpg"
        f.write_bytes(b"fake-jpg-content-12345")
        st = os.stat(f)
        p1 = thumbs.cache_path(f, thumbs.THUMB_SIZE)
        p2 = thumbs.cache_path_known(f, st.st_size, st.st_mtime, thumbs.THUMB_SIZE)
        self.assertEqual(p1, p2)

    def test_large_library_query_benchmark(self) -> None:
        """2,000 张照片 + 500 组实况下的真实 SQL 查询耗时回归门禁。"""
        now = now_str()
        photo_rows = []
        video_rows = []
        for i in range(2000):
            yr = 2021 + (i % 5)
            dev = "iPhone 16 Pro" if i % 2 == 0 else "Canon R6"
            ext = ".jpg" if i % 3 else ".heic"
            photo_rows.append((
                str(self.root / f"P_{i:05d}{ext}"), str(self.root), f"P_{i:05d}{ext}",
                ext, 1024 * (100 + (i % 500)), 1700000000.0 + i, "photo",
                4000, 3000, f"{yr}-06-{(i % 28) + 1:02d} 12:00:00", dev, "ok", 0, now,
            ))
        for i in range(500):
            video_rows.append((
                str(self.root / f"P_{i:05d}.mov"), str(self.root), f"P_{i:05d}.mov",
                ".mov", 2 * 1024 * 1024, 1700000000.0 + i, "video",
                1920, 1080, f"2024-06-{(i % 28) + 1:02d} 12:00:00", "iPhone 16 Pro", "ok", 0, now,
            ))
        with self.db.batch():
            self.db.xmany(
                "INSERT INTO files(path,dir,name,ext,size,mtime,kind,width,height,taken_at,device,status,placed,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                photo_rows + video_rows,
            )
            pids = [r["id"] for r in self.db.q("SELECT id FROM files WHERE kind='photo' ORDER BY id LIMIT 500")]
            vids = [r["id"] for r in self.db.q("SELECT id FROM files WHERE kind='video' ORDER BY id LIMIT 500")]
            lp_rows = [
                (f"pk-{p}-{v}", p, v, "certain", 95, "[]", "pending", now)
                for p, v in zip(pids, vids)
            ]
            self.db.xmany(
                "INSERT INTO live_pairs(pair_key,photo_id,video_id,tier,score,evidence,decision,created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                lp_rows,
            )

        t0 = time.perf_counter()
        ov = self.state.get_overview()
        t_ov = (time.perf_counter() - t0) * 1000

        t1 = time.perf_counter()
        ph = self.state.get_photos(cat="all", page=1, page_size=60)
        t_ph = (time.perf_counter() - t1) * 1000

        t2 = time.perf_counter()
        lv = self.state.get_live(tier="certain", page=1, page_size=50)
        t_lv = (time.perf_counter() - t2) * 1000

        self.assertEqual(ov["modules"]["live"]["certain"], 500)
        self.assertEqual(ph["total"], 1500)
        self.assertEqual(len(ph["items"]), 60)
        self.assertEqual(lv["total"], 500)
        self.assertEqual(len(lv["items"]), 50)

        # 宽松上限保证跨机器稳定，同时确保绝不会退化回 N+1 慢查询
        self.assertLess(t_ov, 1500.0, f"get_overview 过慢: {t_ov:.1f}ms")
        self.assertLess(t_ph, 1500.0, f"get_photos 过慢: {t_ph:.1f}ms")
        self.assertLess(t_lv, 1500.0, f"get_live 过慢: {t_lv:.1f}ms")


if __name__ == "__main__":
    unittest.main()
