"""全面代码审查回归测试（覆盖 P0 / P1 / P2 核心修复）。"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from PIL import Image

from app import naming
from app.ai import ollama
from app.analysis import dedupe, scanner, screens, vidclass
from app.config import Config
from app.db import Database
from app.executor import Executor
from app.media import hash as ihash, probe
from app.planner import Plan, PlanItem, Planner, redundant_dup_ids
from app.vision import HeurEngine
from app.web_server import LocalWebServer


class TestAuditFixesRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = Database(self.root / "library.db")
        self.cfg = Config(self.root / "config.json")
        (self.root / "out").mkdir(exist_ok=True)
        self.cfg.set_target(str(self.root / "out"))

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    # ---------- P0 回归 ----------
    def test_db_batch_rollback_on_exception(self) -> None:
        with self.assertRaises(RuntimeError):
            with self.db.batch():
                self.db.x("INSERT INTO meta(key,value) VALUES('k1','v1')")
                raise RuntimeError("boom")
        self.assertEqual(self.db.get_meta("k1", ""), "")

    def test_db_close_epoch_invalidates_other_thread_conn(self) -> None:
        errors: list[Exception] = []
        ready = threading.Event()
        proceed = threading.Event()

        def worker() -> None:
            try:
                _ = self.db.q("SELECT 1")
                ready.set()
                proceed.wait(timeout=5)
                assert self.db.scalar("SELECT 1") == 1
            except Exception as e:
                errors.append(e)
            finally:
                self.db.close_thread()

        t = threading.Thread(target=worker)
        t.start()
        self.assertTrue(ready.wait(timeout=5))
        self.db.close()
        proceed.set()
        t.join(timeout=5)
        self.assertEqual(errors, [])

    def test_scanner_modified_file_clears_stale_sha256_and_offline_root_safe(self) -> None:
        src1 = self.root / "src1"
        src2 = self.root / "src2"
        src1.mkdir()
        src2.mkdir()
        p1 = src1 / "a.jpg"
        p2 = src2 / "b.jpg"
        Image.new("RGB", (16, 16), (255, 0, 0)).save(p1, format="JPEG")
        Image.new("RGB", (16, 16), (0, 255, 0)).save(p2, format="JPEG")
        self.cfg.add_source(str(src1), "ssd")
        self.cfg.add_source(str(src2), "hdd")

        sc = scanner.Scanner(self.cfg, self.db)
        sc.scan()
        self.db.x("UPDATE files SET sha256='deadbeef', placed=1 WHERE name='a.jpg'")

        Image.new("RGB", (32, 32), (0, 0, 255)).save(p1, format="JPEG")
        os.utime(p1, (os.path.getatime(p1), os.path.getmtime(p1) + 5))
        sc.scan()
        row_a = self.db.q1("SELECT sha256, placed, status FROM files WHERE name='a.jpg'")
        self.assertIsNone(row_a["sha256"])
        self.assertEqual(row_a["placed"], 0)
        self.assertEqual(row_a["status"], "ok")

        src2.rename(self.root / "src2_offline")
        sc.scan()
        self.assertEqual(self.db.q1("SELECT status FROM files WHERE name='b.jpg'")["status"], "ok")

        self.db.x("UPDATE files SET status='missing' WHERE name='a.jpg'")
        sc.scan()
        self.assertEqual(self.db.q1("SELECT status FROM files WHERE name='a.jpg'")["status"], "ok")

    def test_executor_samefile_blocks_duplicate_delete(self) -> None:
        f = self.root / "only_copy.jpg"
        f.write_bytes(b"unique-photo-bytes")
        sha = dedupe.sha256_of(str(f))
        row = {"id": 1, "path": str(f), "sha256": sha}
        keeper = {"id": 2, "path": str(f), "sha256": sha}
        self.assertIn("同一个物理文件", Executor._same_bytes(row, keeper, {}))

    def test_executor_resume_copied_and_verified_no_deadlock(self) -> None:
        src = self.root / "src_img.jpg"
        dst = self.root / "dst_dir" / "dst_img.jpg"
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(b"hello-world-photo")
        dst.write_bytes(b"hello-world-photo")

        fid = self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,kind,status) VALUES(?,?,?,?,?,?,?,?)",
            (str(src), str(src.parent), src.name, ".jpg", src.stat().st_size, src.stat().st_mtime, "photo", "ok"),
        )
        bid = self.db.x(
            "INSERT INTO batches(kind,status,total,done,failed,created_at) VALUES('move','interrupted',1,0,0,'2026-01-01')"
        )
        self.db.x(
            "INSERT INTO journal(batch_id,seq,grp,file_id,op,src,dst,size,state,note,updated_at) "
            "VALUES(?,0,'g1',?,'move',?,?,?,'verified','跨盘复制并校验指纹','2026-01-01')",
            (bid, fid, str(src), str(dst), src.stat().st_size),
        )

        res = Executor(self.db, self.cfg).resume(bid)
        self.assertEqual(res.done, 1)
        self.assertEqual(res.failed, 0)
        self.assertFalse(src.exists())
        self.assertTrue(dst.exists())

    def test_executor_cross_drive_lp_half_delete_recovers_cleanly(self) -> None:
        src_p = self.root / "p.jpg"
        src_v = self.root / "v.mov"
        dst_dir = self.root / "out"
        dst_p = dst_dir / "LP_1.jpg"
        dst_v = dst_dir / "LP_1.mov"
        src_p.write_bytes(b"photo-bytes-123")
        src_v.write_bytes(b"video-bytes-456")

        fid_p = self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,kind,status) VALUES(?,?,?,?,?,?,?,?)",
            (str(src_p), str(self.root), src_p.name, ".jpg", 15, 1.0, "photo", "ok"),
        )
        fid_v = self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,kind,status) VALUES(?,?,?,?,?,?,?,?)",
            (str(src_v), str(self.root), src_v.name, ".mov", 15, 1.0, "video", "ok"),
        )
        plan = Plan(items=[
            PlanItem(file_id=fid_p, src=str(src_p), dst=str(dst_p), size=15, group="live-1"),
            PlanItem(file_id=fid_v, src=str(src_v), dst=str(dst_v), size=15, group="live-1"),
        ])

        real_remove = os.remove
        fail_once = {"done": False}

        def flaky_remove(path):
            if str(path) == str(src_v) and not fail_once["done"]:
                fail_once["done"] = True
                raise PermissionError("locked by antivirus")
            return real_remove(path)

        with mock.patch("app.executor.drive_of", side_effect=lambda p: "D:" if "out" in str(p) else "C:"):
            with mock.patch("app.executor.os.remove", side_effect=flaky_remove):
                r1 = Executor(self.db, self.cfg).run(plan)
        self.assertEqual(r1.failed, 2)
        self.assertTrue(src_p.exists() and src_v.exists())
        self.assertFalse(dst_p.exists() or dst_v.exists())

        with mock.patch("app.executor.drive_of", side_effect=lambda p: "D:" if "out" in str(p) else "C:"):
            r2 = Executor(self.db, self.cfg).resume(r1.batch_id)
        self.assertEqual(r2.done, 2)
        self.assertEqual(r2.failed, 0)
        self.assertTrue(dst_p.exists() and dst_v.exists())

    def test_executor_undo_and_rollback_batch_safety(self) -> None:
        src = self.root / "m1.jpg"
        dst = self.root / "m1_dst.jpg"
        dst.write_bytes(b"abc")
        b1 = self.db.x("INSERT INTO batches(kind,status,total,done,failed,created_at) VALUES('move','done',1,1,0,'2026-01-01')")
        self.db.x(
            "INSERT INTO journal(batch_id,seq,grp,file_id,op,src,dst,size,state,note,updated_at) "
            "VALUES(?,0,'g1',NULL,'move',?,?,3,'done','ok','2026-01-01')",
            (b1, str(src), str(dst)),
        )
        b2 = self.db.x("INSERT INTO batches(kind,status,total,done,failed,created_at) VALUES('delete','done',1,1,0,'2026-01-02')")
        self.db.x(
            "INSERT INTO journal(batch_id,seq,grp,file_id,op,src,dst,size,state,note,updated_at) "
            "VALUES(?,0,'d1',NULL,'delete',?,NULL,3,'done','ok','2026-01-02')",
            (b2, str(src)),
        )
        self.db.x("INSERT INTO batches(kind,status,total,done,failed,created_at) VALUES('move','reverted',1,0,0,'2026-01-03')")

        ex = Executor(self.db, self.cfg)
        self.assertFalse(ex.rollback_batch(b2).ok)
        self.assertTrue(ex.undo().ok)
        self.assertTrue(src.exists())

    def test_executor_progress_args_order(self) -> None:
        from app.web_tasks import TaskManager

        s1 = self.root / "p1.jpg"
        s2 = self.root / "p2.jpg"
        d1 = self.root / "out" / "p1_dst.jpg"
        d2 = self.root / "out" / "p2_dst.jpg"
        s1.write_bytes(b"123")
        s2.write_bytes(b"456")

        seen: list[tuple[int, int]] = []
        plan = Plan(items=[
            PlanItem(file_id=0, src=str(s1), dst=str(d1), size=3, group="g1"),
            PlanItem(file_id=0, src=str(s2), dst=str(d2), size=3, group="g2"),
        ])
        Executor(self.db, self.cfg, on_progress=lambda t, l, n: seen.append((t, l))).run(plan)
        self.assertEqual(seen, [(2, 2), (2, 1), (2, 0)])

        # 验证 TaskManager.start_main 能正确将 Executor 的 (total, left) 算出中间 50% 与最终 100%
        s3 = self.root / "p3.jpg"
        s4 = self.root / "p4.jpg"
        d3 = self.root / "out" / "p3_dst.jpg"
        d4 = self.root / "out" / "p4_dst.jpg"
        s3.write_bytes(b"aaa")
        s4.write_bytes(b"bbb")
        tm = TaskManager()
        snaps: list[tuple[int, int, int]] = []
        done_ev = threading.Event()
        plan2 = Plan(items=[
            PlanItem(file_id=0, src=str(s3), dst=str(d3), size=3, group="g3"),
            PlanItem(file_id=0, src=str(s4), dst=str(d4), size=3, group="g4"),
        ])

        def run_with_capture(p, st, sg):
            def cap_progress(total: int, left: int, note: str) -> None:
                p(total, left, note)
                cur = tm.snapshot()["main"]
                snaps.append((cur["done"], cur["total"], cur["pct"]))
            try:
                return Executor(self.db, self.cfg, on_progress=cap_progress, should_stop=st).run(plan2)
            finally:
                done_ev.set()

        ok, err = tm.start_main("move_test", "搬动测试", run_with_capture)
        self.assertTrue(ok, err)
        self.assertTrue(done_ev.wait(timeout=10))
        self.assertIn((1, 2, 50), snaps)
        self.assertEqual(snaps[-1], (2, 2, 100))

        # 验证 delete_duplicates 也会按 (total, left, note) 上报进度
        keep = self.root / "dup_keep.jpg"
        copy = self.root / "dup_copy.jpg"
        keep.write_bytes(b"same-dup-content")
        copy.write_bytes(b"same-dup-content")
        sha = dedupe.sha256_of(str(keep))
        for idx, p in enumerate((keep, copy), 1):
            self.db.x(
                "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,sha256,status,placed) "
                "VALUES(?,?,?,?,16,1.0,1.0,'photo',?,'ok',0)",
                (str(p), str(p.parent), p.name, ".jpg", sha),
            )
        dedupe_seen: list[tuple[int, int]] = []
        dedupe.find_duplicates(self.db, self.cfg.target, on_progress=lambda t, l, n: dedupe_seen.append((t, l)))
        del_seen: list[tuple[int, int]] = []
        Executor(self.db, self.cfg, on_progress=lambda t, l, n: del_seen.append((t, l))).delete_duplicates(permanent=True)
        self.assertEqual(del_seen, [(1, 1), (1, 0)])

        # 验证 dedupe.find_duplicates 在需计算 sha256 时初始上报 left == total（不假跳 100%）
        unhashed = self.root / "dup_unhashed.jpg"
        unhashed.write_bytes(b"same-dup-content")
        self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,sha256,status,placed) "
            "VALUES(?,?,?,?,16,1.0,1.0,'photo',NULL,'ok',0)",
            (str(unhashed), str(unhashed.parent), unhashed.name, ".jpg"),
        )
        dedupe_seen.clear()
        dedupe.find_duplicates(self.db, self.cfg.target, on_progress=lambda t, l, n: dedupe_seen.append((t, l)))
        self.assertGreaterEqual(len(dedupe_seen), 2)
        self.assertEqual(dedupe_seen[0], (1, 1))
        self.assertEqual(dedupe_seen[-1], (0, 0))

    def test_vidclass_heur_engine_does_not_crash_or_trip_breaker(self) -> None:
        eng = HeurEngine()
        row = {"path": str(self.root / "clip.mp4"), "width": 720, "height": 1280, "duration": 25.0, "make": "", "model": ""}
        label, _conf, _why = vidclass.suggest(row, engine=eng)
        self.assertEqual(label, vidclass.LABEL_VIDEO_SHORT)
        self.assertFalse(getattr(eng, "last_failed", False))

    # ---------- P1 / P2 回归 ----------
    def test_screens_21_9_landscape_not_exclusive_long_screenshot(self) -> None:
        self.assertTrue(screens.is_ambiguous_screen(2560, 1080))
        self.assertTrue(screens.is_ambiguous_screen(3440, 1440))
        self.assertFalse(screens.is_exclusive_screen(2560, 1080))
        self.assertFalse(screens.looks_like_screen(2880, 1080))
        self.assertTrue(screens.looks_like_screen(1080, 2880))

    def test_naming_reserved_with_space_and_ext_sanitize(self) -> None:
        self.assertTrue(naming.safe_filename("CON .foo", ".jpg").startswith("_"))
        self.assertNotIn("..", naming.safe_filename("a", ".jp*g "))

    def test_hash_best_match_all_zeros_returns_64(self) -> None:
        self.assertEqual(ihash.best_match(0x1234, [0, 0]), 64)
        self.assertEqual(ihash.best_match_any([0], [0]), 64)

    def test_planner_live_pair_collision_increments_together(self) -> None:
        d = self.root / "out" / "实况" / "2024"
        d.mkdir(parents=True, exist_ok=True)
        (d / "LP_20240101_120000.MOV").write_bytes(b"existing-mov")
        p1 = self.root / "a.JPG"
        v1 = self.root / "a.MOV"
        p1.write_bytes(b"p")
        v1.write_bytes(b"v")
        fp = self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,kind,taken_at,status) VALUES(?,?,?,?,?,?,?,?,?)",
            (str(p1), str(self.root), p1.name, ".jpg", 1, 1.0, "photo", "2024-01-01 12:00:00", "ok"),
        )
        fv = self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,kind,taken_at,status) VALUES(?,?,?,?,?,?,?,?,?)",
            (str(v1), str(self.root), v1.name, ".mov", 1, 1.0, "video", "2024-01-01 12:00:00", "ok"),
        )
        self.db.x(
            "INSERT INTO live_pairs(pair_key,photo_id,video_id,tier,score,evidence,decision) VALUES(?,?,?,?,?,?,?)",
            ("k1", fp, fv, "certain", 100, "[]", "confirmed"),
        )
        plan = Planner(self.db, self.cfg).plan_live(confirmed_only=True)
        self.assertEqual(len(plan.items), 2)
        stems = {Path(it.dst).stem for it in plan.items}
        self.assertEqual(len(stems), 1, f"实况双文件主干名必须一致：{stems}")
        self.assertTrue(next(iter(stems)).endswith("_1"))

    def test_redundant_dup_ids_still_excludes_after_keeper_placed(self) -> None:
        k = self.db.x("INSERT INTO files(path,dir,name,ext,size,mtime,kind,placed,status) VALUES('k.jpg','d','k.jpg','.jpg',10,1,'photo',1,'ok')")
        d = self.db.x("INSERT INTO files(path,dir,name,ext,size,mtime,kind,placed,status) VALUES('d.jpg','d','d.jpg','.jpg',10,1,'photo',0,'ok')")
        g = self.db.x("INSERT INTO dup_groups(kind,sha256,keeper_id,signature,created_at) VALUES('photo','abc',?,'abc','2026-01-01')", (k,))
        self.db.x("INSERT INTO dup_members(group_id,file_id) VALUES(?,?)", (g, k))
        self.db.x("INSERT INTO dup_members(group_id,file_id) VALUES(?,?)", (g, d))
        self.assertIn(d, redundant_dup_ids(self.db))

    def test_ollama_parse_json_multi_braces(self) -> None:
        raw = '前置说明 {"kind":"meme","caption":true} 尾注 {"extra": 1}'
        obj = ollama.parse_json(raw)
        self.assertEqual(obj["kind"], "meme")

    def test_probe_xmp_item_pairing_with_primary_no_length(self) -> None:
        xmp = (
            b'<x:xmpmeta><rdf:RDF><Container:Directory><rdf:Seq>'
            b'<rdf:li><Container:Item Item:Mime="image/jpeg" Item:Semantic="Primary"/></rdf:li>'
            b'<rdf:li><Container:Item Item:Mime="video/mp4" Item:Semantic="MotionPhoto" Item:Length="5000"/></rdf:li>'
            b'</rdf:Seq></Container:Directory></rdf:RDF></x:xmpmeta>'
        )
        off, length = probe.find_motion_photo(xmp, 20000)
        self.assertEqual((off, length), (15000, 5000))

    def test_web_api_auth_host_range_and_keeper_validation(self) -> None:
        media_f = self.root / "sample.mp4"
        media_f.write_bytes(b"0123456789")
        fid = self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,kind,status) VALUES(?,?,?,?,?,?,?,?)",
            (str(media_f), str(self.root), media_f.name, ".mp4", 10, 1.0, "video", "ok"),
        )
        srv = LocalWebServer(cfg=self.cfg, db=self.db, port=0)
        srv.start()
        try:
            base = f"http://127.0.0.1:{srv.port}"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            hdrs = {"X-LP-Token": srv.state.token}

            # 无 Token 返回 403
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(f"{base}/api/overview", timeout=5)
            self.assertEqual(ctx.exception.code, 403)

            # 伪造 Host 返回 403
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                opener.open(urllib.request.Request(f"{base}/api/overview", headers={**hdrs, "Host": "evil.com"}), timeout=5)
            self.assertEqual(ctx2.exception.code, 403)

            # 后缀 Range bytes=-4 必须返回末尾 4 字节
            with opener.open(urllib.request.Request(f"{base}/api/media?id={fid}", headers={**hdrs, "Range": "bytes=-4"}), timeout=5) as r:
                self.assertEqual(r.status, 206)
                self.assertEqual(r.read(), b"6789")

            # 越界 Range 返回 416
            with self.assertRaises(urllib.error.HTTPError) as ctx3:
                opener.open(urllib.request.Request(f"{base}/api/media?id={fid}", headers={**hdrs, "Range": "bytes=99-120"}), timeout=5)
            self.assertEqual(ctx3.exception.code, 416)

            # /api/dups/keeper 拒绝不属于该组的 file_id
            req_k = urllib.request.Request(
                f"{base}/api/dups/keeper",
                data=json.dumps({"group_id": 999, "file_id": fid}).encode("utf-8"),
                headers={**hdrs, "Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx4:
                opener.open(req_k, timeout=5)
            self.assertEqual(ctx4.exception.code, 400)
        finally:
            srv.stop()



    def test_vlm_caption_on_casual_photo_not_misclassified_as_meme(self) -> None:
        from app.ai import vlm
        from app.config import LABEL_SELF
        lab, _conf, _why = vlm.decide({
            "ui": False, "caption": True, "kind": "随手拍照片", "confident": True, "why": "旅行照带水印文字"
        })
        self.assertEqual(lab, LABEL_SELF)

    def test_exiftool_creation_date_and_tz_fallback(self) -> None:
        from app.media import exiftool
        fields = exiftool.to_probe_fields({
            "DateTimeOriginal": "0000:00:00 00:00:00",
            "CreationDate": "2024:05:01 18:30:00+08:00",
        })
        self.assertEqual(fields.get("taken_at"), "2024-05-01 18:30:00")
        self.assertEqual(fields.get("tz_offset"), 480)

    def test_ollama_schema_passed_to_format(self) -> None:
        from app.ai import vlm
        captured = {}
        def fake_post(url, payload, timeout):
            captured.update(payload)
            return {"message": {"content": '{"ui":false,"caption":false,"kind":"随手拍照片","confident":true,"why":"ok"}'}}
        with mock.patch("app.ai.ollama._post", side_effect=fake_post):
            res = ollama.ask_json("gemma4:e4b", "test", schema=vlm.PHOTO_SCHEMA)
        self.assertEqual(captured.get("format"), vlm.PHOTO_SCHEMA)
        self.assertEqual(res["kind"], "随手拍照片")


if __name__ == "__main__":
    unittest.main()
