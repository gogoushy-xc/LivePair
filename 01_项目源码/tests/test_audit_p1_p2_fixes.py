"""定向只读审计 7 条 P1 + 13 条 P2 全量修复回归测试。"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import executor, planner  # noqa: E402
from app.analysis import classify  # noqa: E402
from app.config import Config, LABEL_SELF, LABEL_UNCONFIRMED  # noqa: E402
from app.db import Database, now_str  # noqa: E402
from app.planner import Plan, PlanItem  # noqa: E402
from app.server import LocalWebServer  # noqa: E402


class TestAuditP1P2Fixes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cfg = Config(self.base / "config.json")
        self.cfg.set_target(str(self.base / "target"))
        self.db = Database(self.base / "t.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    # ---------- P1: classify.py 预取取消不卡死 ----------
    def test_classify_prefetch_cancel_does_not_deadlock(self) -> None:
        for i in range(3):
            p = self.base / f"slow_{i}.jpg"
            p.write_bytes(b"img")
            self.db.x(
                "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status,width,height) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (str(p), str(self.base), p.name, ".jpg", 3, 1.0, 1.0, "photo", "ok", 800, 800),
            )

        stop_flag = threading.Event()

        class _SlowVlm:
            name = "gemma4:e4b"
            ready = True
            last_failed = False

            def prepare_image(self, path: str) -> str:
                time.sleep(0.15)
                stop_flag.set()  # 在预取期间触发取消
                return "b64"

            def suggest(self, path: str, prepared_b64: str | None = None):
                return LABEL_SELF, 0.9, "ok"

        t0 = time.monotonic()
        classify.classify_all(self.db, engine=_SlowVlm(), deep=True, should_stop=stop_flag.is_set)
        self.assertLess(time.monotonic() - t0, 3.0, "取消预取时绝不能在 prefetch_q.get() 永久卡死")

    # ---------- P1: classify.py 预取路径 Ollama 故障熔断与旧标签保护 ----------
    def test_classify_prefetch_ollama_failure_protects_old_label_and_trips_breaker(self) -> None:
        ids = []
        for i in range(5):
            p = self.base / f"fail_{i}.jpg"
            p.write_bytes(b"img")
            self.db.x(
                "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status,width,height) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (str(p), str(self.base), p.name, ".jpg", 3, 1.0, 1.0, "photo", "ok", 800, 800),
            )
            fid = self.db.q1("SELECT id FROM files WHERE path=?", (str(p),))["id"]
            ids.append(fid)
        # 给第 0 张图预置有效旧分类，验证失败时不覆盖
        self.db.x(
            "INSERT INTO labels(file_id,label,confidence,source,evidence,engine,updated_at) VALUES(?,?,?,?,?,?,?)",
            (ids[0], LABEL_SELF, 0.9, "engine", "旧有效分类", "old-model", now_str()),
        )

        class _FailVlm:
            name = "gemma4:e4b"
            ready = True
            last_failed = False
            calls = 0

            def prepare_image(self, path: str) -> str:
                return "b64"

            def suggest(self, path: str, prepared_b64: str | None = None):
                self.calls += 1
                self.last_failed = True
                return LABEL_UNCONFIRMED, 0.0, "Ollama 连接超时"

        eng = _FailVlm()
        st = classify.classify_all(self.db, engine=eng, deep=True)
        self.assertEqual(eng.calls, 3, "预取路径连续失败 3 次必须触发熔断")
        self.assertTrue(any("熔断" in n for n in st.notes))
        r0 = self.db.q1("SELECT label, engine FROM labels WHERE file_id=?", (ids[0],))
        self.assertEqual(r0["label"], LABEL_SELF, "推理失败绝不能覆盖已有有效分类")
        r1 = self.db.q1("SELECT engine FROM labels WHERE file_id=?", (ids[1],))
        self.assertEqual(r1["engine"], "error", "失败行 engine 应标为 error 而非模型名")

    # ---------- P1 + P2: _copy_and_hash fsync + "xb" 防覆盖 ----------
    def test_copy_and_hash_fsync_and_exclusive_create(self) -> None:
        src = self.base / "a.bin"
        dst = self.base / "b.bin"
        src.write_bytes(b"hello-fsync")
        with mock.patch("os.fsync") as m_fsync:
            sz, _sha = executor._copy_and_hash(str(src), str(dst))
            self.assertEqual(sz, 11)
            self.assertEqual(m_fsync.call_count, 1)
        with self.assertRaises(FileExistsError):
            executor._copy_and_hash(str(src), str(dst))

    # ---------- P1: _mark_file_placed 清理旧 path='ok' 冲突行不抛 IntegrityError ----------
    def test_mark_file_placed_resolves_stale_ok_path_conflict(self) -> None:
        dst = self.base / "target" / "dup_path.jpg"
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"newfile")
        self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status) VALUES(?,?,?,?,?,?,?,?,?)",
            (str(dst), str(dst.parent), dst.name, ".jpg", 7, 1.0, 1.0, "photo", "ok"),
        )
        src = self.base / "src.jpg"
        self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status) VALUES(?,?,?,?,?,?,?,?,?)",
            (str(src), str(self.base), src.name, ".jpg", 7, 1.0, 1.0, "photo", "ok"),
        )
        new_id = self.db.q1("SELECT id FROM files WHERE path=?", (str(src),))["id"]
        ex = executor.Executor(self.db, self.cfg)
        ex._mark_file_placed({"file_id": new_id, "dst": str(dst)})
        row = self.db.q1("SELECT id, placed FROM files WHERE path=?", (str(dst),))
        self.assertEqual(row["id"], new_id)
        self.assertEqual(row["placed"], 1)

    # ---------- P1: 同组删源失败时，排在后面的同盘改名项必须还原 ----------
    def test_delete_source_failure_restores_trailing_same_drive_item(self) -> None:
        src1 = self.base / "f_drive" / "p1.heic"
        src2 = self.base / "d_drive" / "v1.mov"
        dst1 = self.base / "target" / "p1.heic"
        dst2 = self.base / "target" / "v1.mov"
        src1.parent.mkdir(parents=True)
        src2.parent.mkdir(parents=True)
        src1.write_bytes(b"photo-bytes")
        src2.write_bytes(b"video-bytes")

        for p, k in ((src1, "photo"), (src2, "video")):
            self.db.x(
                "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status) VALUES(?,?,?,?,?,?,?,?,?)",
                (str(p), str(p.parent), p.name, p.suffix, p.stat().st_size, 1.0, 1.0, k, "ok"),
            )
        fid1 = self.db.q1("SELECT id FROM files WHERE path=?", (str(src1),))["id"]
        fid2 = self.db.q1("SELECT id FROM files WHERE path=?", (str(src2),))["id"]
        plan = Plan(items=[
            PlanItem(file_id=fid1, src=str(src1), dst=str(dst1), size=11, group="live-1"),
            PlanItem(file_id=fid2, src=str(src2), dst=str(dst2), size=11, group="live-1"),
        ])

        def fake_drive(p: str) -> str:
            return "F:" if "f_drive" in p else "D:"

        real_remove = os.remove

        def fail_src1_remove(p):
            if str(p) == str(src1):
                raise PermissionError("模拟文件被占用")
            return real_remove(p)

        with mock.patch.object(executor, "drive_of", side_effect=fake_drive), \
             mock.patch("os.remove", side_effect=fail_src1_remove):
            res = executor.Executor(self.db, self.cfg).run(plan)

        self.assertEqual(res.failed, 2)
        self.assertTrue(src1.exists() and not dst1.exists(), "跨盘项应清理目标副本并保留源")
        self.assertTrue(src2.exists() and not dst2.exists(), "同盘改名项必须还原回原位，不能成孤儿")

    # ---------- P1: 跨盘撤回失败清理残片且保持 done 以便重试 ----------
    def test_cross_drive_undo_failure_cleans_fragment_and_keeps_done(self) -> None:
        src = self.base / "orig" / "x.jpg"
        dst = self.base / "target" / "x.jpg"
        dst.parent.mkdir(parents=True)
        dst.write_bytes(b"good-content")
        self.db.x(
            "INSERT INTO batches(kind,status,total,done,failed,created_at,finished_at) VALUES('move','done',1,1,0,?,?)",
            (now_str(), now_str()),
        )
        bid = self.db.scalar("SELECT MAX(id) FROM batches")
        self.db.x(
            "INSERT INTO journal(batch_id,seq,op,grp,src,dst,size,state,note,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (bid, 1, "move", "g1", str(src), str(dst), 12, "done", "完成", now_str()),
        )

        def fake_drive(p: str) -> str:
            return "D:" if "orig" in p else "Z:"

        def half_copy_fail(s, d, block=4096):
            Path(d).write_bytes(b"half")
            raise OSError("磁盘满")

        with mock.patch.object(executor, "drive_of", side_effect=fake_drive), \
             mock.patch.object(executor, "_copy_and_hash", side_effect=half_copy_fail):
            res = executor.Executor(self.db, self.cfg).undo(bid)

        self.assertEqual(res.failed, 1)
        self.assertFalse(src.exists(), "撤回半截失败必须清理原路径残片")
        self.assertTrue(dst.exists())
        j = self.db.q1("SELECT state FROM journal WHERE batch_id=?", (bid,))
        self.assertEqual(j["state"], "done", "撤回失败应保持 state='done' 以便后续重试")

    # ---------- P1: cache_ops 加载损坏历史库不清空当前工作区 ----------
    def test_load_corrupt_history_cache_preserves_current_db(self) -> None:
        self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status) VALUES(?,?,?,?,?,?,?,?,?)",
            ("C:/keep.jpg", "C:/", "keep.jpg", ".jpg", 10, 1.0, 1.0, "photo", "ok"),
        )
        bad_dir = self.base / "bad_cache"
        bad_dir.mkdir()
        (bad_dir / "library.db").write_bytes(b"not-a-valid-sqlite-database")

        srv = LocalWebServer(cfg=self.cfg, db=self.db, port=0)
        try:
            with self.assertRaises((ValueError, sqlite3.DatabaseError)):
                srv.state.load_history_cache(str(bad_dir))
            # 当前工作区数据必须毫发无损
            cnt = srv.state.db.scalar("SELECT COUNT(*) FROM files WHERE name='keep.jpg'")
            self.assertEqual(cnt, 1, "加载损坏缓存失败后绝不能清空当前工作区")
        finally:
            srv.stop()

    # ---------- P2: planner 磁盘可用空间为 0 或读取失败必须报错 ----------
    def test_planner_precheck_reports_zero_and_unknown_free_space(self) -> None:
        src = self.base / "s.jpg"
        src.write_bytes(b"x" * 100)
        dst = self.base / "target" / "s.jpg"
        plan = Plan(items=[PlanItem(file_id=1, src=str(src), dst=str(dst), size=100, group="g")])
        pl = planner.Planner(self.db, self.cfg)
        with mock.patch("app.paths.drive_of", side_effect=lambda p: "D:" if "target" not in p else "Z:"):
            with mock.patch.object(planner, "_free_space", return_value=0):
                probs0 = pl.precheck(plan)
                self.assertTrue(any("只剩" in p for p in probs0), "可用空间为 0 时必须报空间不足")
            with mock.patch.object(planner, "_free_space", return_value=None):
                probs_none = pl.precheck(plan)
                self.assertTrue(any("无法读取" in p for p in probs_none), "无法读取空间时必须提示")

    # ---------- P2: _begin_switch 超时复位 _switching 并抛异常 ----------
    def test_begin_switch_timeout_resets_switching_flag(self) -> None:
        srv = LocalWebServer(cfg=self.cfg, db=self.db, port=0)
        try:
            srv.state._inflight = 2
            with self.assertRaises(RuntimeError):
                srv.state._begin_switch(timeout=0.05)
            self.assertFalse(srv.state._switching, "切库等待超时必须复位 _switching")
        finally:
            srv.state._inflight = 0
            srv.stop()

    # ---------- P2: /api/settings 双向目标校验 + /api/open-file 白名单 ----------
    def test_settings_bidirectional_target_check_and_open_file_whitelist(self) -> None:
        src_dir = self.base / "photos" / "sub"
        src_dir.mkdir(parents=True)
        self.cfg.add_source(str(src_dir), "ssd")
        hta = src_dir / "evil.hta"
        hta.write_text("bad", encoding="utf-8")

        srv = LocalWebServer(cfg=self.cfg, db=self.db, port=0)
        srv.start()
        try:
            base = f"http://127.0.0.1:{srv.port}"
            hdrs = {"X-LP-Token": srv.state.token, "Content-Type": "application/json"}
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            # 目标设为来源父目录必须被拒绝（400）
            req = urllib.request.Request(
                base + "/api/settings",
                data=json.dumps({"target": str(self.base / "photos")}).encode("utf-8"),
                headers=hdrs, method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(req, timeout=5)
            self.assertEqual(ctx.exception.code, 400)

            # /api/open-file 对 .hta 不应直接执行，而是改为打开所在目录
            opened_targets: list[str] = []
            with mock.patch("os.startfile", side_effect=lambda p: opened_targets.append(p), create=True):
                req2 = urllib.request.Request(
                    base + "/api/open-file",
                    data=json.dumps({"path": str(hta)}).encode("utf-8"),
                    headers=hdrs, method="POST",
                )
                with opener.open(req2, timeout=5) as r:
                    self.assertEqual(r.status, 200)
            self.assertEqual(opened_targets, [str(src_dir)], "白名单外文件只能打开所在目录，绝不直接执行")
        finally:
            srv.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
