"""POST 写操作路由 Mixin（扫描/去重/实况/照片/视频/设置/缓存/Ollama 引导）。"""

from __future__ import annotations

import json
import os
import shutil
import time
import urllib.parse
from pathlib import Path
from typing import Any

from .. import logutil, vision
from ..analysis import classify, dedupe, livepair, vidclass
from ..config import (
    LABEL_LIVE, LABEL_MEME, LABEL_SCREENSHOT, LABEL_SELF, LABEL_UNCONFIRMED, LABEL_WEB,
    VIDEO_LABEL_NAMES, VIDEO_LABEL_ORDER,
)
from ..db import now_str
from ..executor import Executor
from ..media import thumbs
from ..paths import app_data_dir, drive_of, human_size, is_subpath, norm, thumbs_dir
from ..planner import Planner, active_live_photo_ids, active_live_video_ids


class PostRoutesMixin:
    # ---------- POST ----------
    def do_POST(self) -> None:
        if not self._check_host():
            self.close_connection = True
            self._json({"error": "非法 Host 头"}, 403)
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if not self._check_token():
            self.close_connection = True
            self._json({"error": "鉴权失败，请从软件窗口访问"}, 403)
            return

        if not self.app_state.enter_request():
            self.close_connection = True
            self._json({"error": "正在切换工作区缓存，请稍候重试"}, 503)
            return
        try:
            self._handle_api_post(path)
        finally:
            self.app_state.leave_request()

    def _handle_api_post(self, path: str) -> None:
        try:
            body = self._read_json()
        except ValueError as e:
            if str(e) == "PAYLOAD_TOO_LARGE":
                self._json({"ok": False, "error": "请求体超过 4MB 上限"}, 413)
                return
            body = {}
        try:
            if path == "/api/heartbeat":
                self.app_state.client_seen = True
                self.app_state.last_heartbeat = time.time()
                self._json({"ok": True})
                return

            if path == "/api/shutdown":
                self.app_state.shutdown_event.set()
                self._json({"ok": True})
                return

            if path == "/api/pick-folder":
                if self.app_state.folder_picker is None:
                    self._json({"ok": False, "error": "当前模式不支持弹出文件夹框，请手动输入路径"})
                    return
                chosen = self.app_state.folder_picker(str(body.get("title") or "选择文件夹"))
                self._json({"ok": True, "path": chosen or ""})
                return

            if path == "/api/sources/add":
                p = str(body.get("path") or "").strip()
                if not p or not os.path.isdir(p):
                    self._json({"ok": False, "error": "请选择真实存在的文件夹"}, 400)
                    return
                tgt = self.app_state.cfg.target
                if tgt and (is_subpath(p, tgt) or is_subpath(tgt, p) or os.path.normcase(norm(p)) == os.path.normcase(norm(tgt))):
                    self._json({"ok": False, "error": "来源文件夹不能与整理目标目录重合或互相包含"}, 400)
                    return
                disk = body.get("disk")
                if disk not in ("ssd", "hdd"):
                    disk = "hdd" if p.startswith("\\\\") or not drive_of(p) else "ssd"
                added = self.app_state.cfg.add_source(p, disk)
                self._json({"ok": added, "error": "" if added else "这个文件夹已在来源列表里"})
                return

            if path == "/api/sources/remove":
                self.app_state.cfg.remove_source(str(body.get("path") or ""))
                self._json({"ok": True})
                return

            if path == "/api/sources/disk":
                self.app_state.cfg.set_source_disk(str(body.get("path") or ""), str(body.get("disk") or "hdd"))
                self._json({"ok": True})
                return

            if path == "/api/target":
                d = str(body.get("path") or "").strip()
                if d:
                    for src in self.app_state.cfg.sources:
                        if (is_subpath(d, src["path"]) or is_subpath(src["path"], d)
                                or os.path.normcase(norm(d)) == os.path.normcase(norm(src["path"]))):
                            self._json({"ok": False, "error": "目标目录不能与来源文件夹重合或互相包含"}, 400)
                            return
                self.app_state.cfg.set_target(d)
                self._json({"ok": True, "target": self.app_state.cfg.target})
                return

            if path == "/api/scan":
                if not self.app_state.cfg.sources:
                    self._json({"ok": False, "error": "请先添加至少一个来源文件夹"}, 400)
                    return
                with_ai = bool(body.get("with_ai", False))

                def fn(progress, stop, stage):
                    p = self.app_state.pipe(progress, stop, stage)
                    out = [p.scan()]
                    if not stop():
                        out.append(p.dedupe())
                    if not stop():
                        out.append(p.pair())
                    if not stop():
                        # 无论是否勾 AI，都先把零成本规则分类（EXIF + 屏幕分辨率等）跑完
                        out.append(p.classify(use_vision=False, only_missing=False))
                    if with_ai and not stop():
                        # 只把仍为待确认/未分析的照片送进视觉模型，不重复重扫已分好的
                        out.append(p.classify(use_vision=True, only_missing=False, only_unconfirmed=True))
                    if with_ai and not stop():
                        out.append(p.videos(use_vision=True))
                    return out

                ok, err = self.app_state.tasks.start_main("scan", "一键增量更新", fn)
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return

            if path == "/api/scan-only":
                if not self.app_state.cfg.sources:
                    self._json({"ok": False, "error": "请先添加至少一个来源文件夹"}, 400)
                    return
                ok, err = self.app_state.tasks.start_main(
                    "scan_only", "仅扫描文件变动",
                    lambda p, s, st: [self.app_state.pipe(p, s, st).scan()],
                )
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return

            if path == "/api/dedupe-only":
                ok, err = self.app_state.tasks.start_main(
                    "dedupe_only", "重新检查重复",
                    lambda p, s, st: [self.app_state.pipe(p, s, st).dedupe()],
                )
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return

            if path == "/api/pair-only":
                ok, err = self.app_state.tasks.start_main(
                    "pair_only", "用最新规则重新配对",
                    lambda p, s, st: [self.app_state.pipe(p, s, st).pair(visual=True)],
                )
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return

            if path == "/api/tasks/stop":
                self.app_state.tasks.stop_main()
                self._json({"ok": True})
                return
            if path == "/api/ai/pause":
                self.app_state.tasks.pause_ai()
                self._json({"ok": True})
                return
            if path == "/api/ai/resume":
                self.app_state.tasks.resume_ai()
                self._json({"ok": True})
                return
            if path == "/api/ai/stop":
                self.app_state.tasks.stop_ai()
                self._json({"ok": True})
                return

            # 重复文件
            if path == "/api/dups/keeper":
                gid = int(body.get("group_id") or 0)
                fid = int(body.get("file_id") or 0)
                if not gid or not fid:
                    self._json({"ok": False, "error": "参数不完整"}, 400)
                    return
                valid = self.app_state.db.q1(
                    "SELECT 1 FROM dup_members m JOIN files f ON f.id=m.file_id "
                    "WHERE m.group_id=? AND m.file_id=? AND f.status='ok' AND COALESCE(f.placed,0)=0",
                    (gid, fid),
                )
                if not valid:
                    self._json({"ok": False, "error": "所选文件不属于该重复组或已不可用"}, 400)
                    return
                self.app_state.db.x("UPDATE dup_groups SET keeper_id=? WHERE id=?", (fid, gid))
                from ..analysis import livepair as _lp
                _lp.rebind_live_pairs_for_dup_group(self.app_state.db, gid, fid)
                self._json({"ok": True})
                return

            if path == "/api/dups/preview":
                gids = [int(x) for x in (body.get("group_ids") or [])]
                fids = self.app_state.dup_file_ids_for_groups(gids)
                action = self.app_state.cfg.get("dup_action", "recycle")
                samples = []
                total_bytes = 0
                if fids:
                    rows = []
                    for i in range(0, len(fids), 500):
                        part = fids[i:i + 500]
                        qq = ",".join("?" for _ in part)
                        rows.extend(self.app_state.db.q(
                            f"SELECT name, path, size FROM files WHERE id IN ({qq})", tuple(part),
                        ))
                    total_bytes = sum(int(r["size"] or 0) for r in rows)
                    samples = [f"{r['name']} ({human_size(r['size'] or 0)})" for r in rows[:12]]
                self._json({
                    "ok": True,
                    "action": action,
                    "group_count": len(gids),
                    "file_count": len(fids),
                    "bytes": total_bytes,
                    "bytes_text": human_size(total_bytes),
                    "samples": samples,
                })
                return

            if path == "/api/dups/exec":
                gids = [int(x) for x in (body.get("group_ids") or [])]
                fids = self.app_state.dup_file_ids_for_groups(gids)
                if not fids:
                    self._json({"ok": False, "error": "没有可处理的重复副本"}, 400)
                    return
                action = self.app_state.cfg.get("dup_action", "recycle")
                if action == "delete" and str(body.get("confirm_word") or "").strip() != "删除":
                    self._json({"ok": False, "error": "永久删除必须输入确认词「删除」"}, 400)
                    return
                if action == "stage" and not self.app_state.cfg.staging_dir:
                    self._json({"ok": False, "error": "移入暂存前请先设置整理目标或暂存目录"}, 400)
                    return
                title = {"stage": "重复副本移入暂存", "delete": "永久删除重复副本"}.get(action, "重复副本移入回收站")
                ok, err = self.app_state.tasks.start_main(
                    "dedupe", title,
                    lambda p, s, st: self.app_state.pipe(p, s, st).step_dedupe(only_ids=fids),
                )
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return

            # 动态照片
            if path == "/api/live/split":
                pids = [int(x) for x in (body.get("pair_ids") or [])]
                n = self.app_state.pipe().confirm_live(pids, "rejected")
                self._json({"ok": True, "count": n})
                return

            if path == "/api/live/skip":
                pids = [int(x) for x in (body.get("pair_ids") or [])]
                n = self.app_state.pipe().confirm_live(pids, "skipped")
                self._json({"ok": True, "count": n})
                return

            if path == "/api/live/preview":
                pids = [int(x) for x in (body.get("pair_ids") or [])]
                if not pids:
                    self._json({"ok": False, "error": "请先勾选至少一组实况"}, 400)
                    return
                if not self.app_state.cfg.target:
                    self._json({"ok": False, "error": "请先在总览或设置里选定整理目标目录"}, 400)
                    return
                sel_rows = []
                for i in range(0, len(pids), 500):
                    part = pids[i:i + 500]
                    qq = ",".join("?" for _ in part)
                    sel_rows.extend(self.app_state.db.q(
                        f"SELECT id, photo_id, video_id, tier FROM live_pairs WHERE id IN ({qq})",
                        tuple(part),
                    ))
                seen_p, seen_v = set(), set()
                for sr in sel_rows:
                    if sr["photo_id"] in seen_p or (sr["video_id"] and sr["video_id"] in seen_v):
                        self._json({
                            "ok": False,
                            "error": "同一张照片或视频不能同时勾选多组冲突配对，请只勾选正确的那一组（或先拆开多余项）",
                        }, 400)
                        return
                    if sr["photo_id"]:
                        seen_p.add(sr["photo_id"])
                    if sr["video_id"]:
                        seen_v.add(sr["video_id"])
                planner = Planner(self.app_state.db, self.app_state.cfg)
                plan = planner.plan_live(
                    confirmed_only=False, only_pair_ids=pids,
                    include_possible=True, include_conflict=True,
                )
                problems = planner.precheck(plan) if plan.items else []
                self._json({
                    "ok": True,
                    "file_count": len(plan.items),
                    "bytes": plan.total_bytes,
                    "bytes_text": human_size(plan.total_bytes),
                    "samples": [f"{Path(i.src).name}  →  {i.dst}" for i in plan.items[:15]],
                    "problems": problems,
                })
                return

            if path == "/api/live/move":
                pids = [int(x) for x in (body.get("pair_ids") or [])]
                if not pids:
                    self._json({"ok": False, "error": "请先勾选至少一组实况"}, 400)
                    return
                if not self.app_state.cfg.target:
                    self._json({"ok": False, "error": "请先设置整理目标目录"}, 400)
                    return
                sel_rows = []
                for i in range(0, len(pids), 500):
                    part = pids[i:i + 500]
                    qq = ",".join("?" for _ in part)
                    sel_rows.extend(self.app_state.db.q(
                        f"SELECT id, photo_id, video_id, tier FROM live_pairs WHERE id IN ({qq})",
                        tuple(part),
                    ))
                seen_p, seen_v = set(), set()
                for sr in sel_rows:
                    if sr["photo_id"] in seen_p or (sr["video_id"] and sr["video_id"] in seen_v):
                        self._json({
                            "ok": False,
                            "error": "同一张照片或视频不能同时勾选多组冲突配对，请只勾选正确的那一组",
                        }, 400)
                        return
                    if sr["photo_id"]:
                        seen_p.add(sr["photo_id"])
                    if sr["video_id"]:
                        seen_v.add(sr["video_id"])

                def fn(p, s, st):
                    pipe = self.app_state.pipe(p, s, st)
                    planner = Planner(self.app_state.db, self.app_state.cfg)
                    pre_plan = planner.plan_live(
                        confirmed_only=False, only_pair_ids=pids,
                        include_possible=True, include_conflict=True,
                    )
                    problems = planner.precheck(pre_plan) if pre_plan.items else ["没有可归位的实况文件"]
                    if problems:
                        raise RuntimeError("；".join(problems))
                    pipe.confirm_live(pids, "confirmed")
                    return pipe.step_live(auto_confirm=False, only_pair_ids=pids)

                ok, err = self.app_state.tasks.start_main("live_move", "实况成对归位", fn)
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return

            if path == "/api/live/cross-preview":
                ok_v, err_v, validated = self._validate_cross_selections(body)
                if not ok_v:
                    self._json({"ok": False, "error": err_v}, 400)
                    return
                if not self.app_state.cfg.target:
                    self._json({"ok": False, "error": "请先在总览或设置里选定整理目标目录"}, 400)
                    return
                planner = Planner(self.app_state.db, self.app_state.cfg)
                plan = planner.plan_custom_live([(p, v) for p, v, _ in validated])
                problems = planner.precheck(plan) if plan.items else []
                self._json({
                    "ok": True,
                    "group_count": len(validated),
                    "file_count": len(plan.items),
                    "bytes": plan.total_bytes,
                    "bytes_text": human_size(plan.total_bytes),
                    "samples": [f"{Path(i.src).name}  →  {i.dst}" for i in plan.items[:15]],
                    "problems": problems,
                })
                return

            if path == "/api/live/cross-move":
                ok_v, err_v, validated = self._validate_cross_selections(body)
                if not ok_v:
                    self._json({"ok": False, "error": err_v}, 400)
                    return
                if not self.app_state.cfg.target:
                    self._json({"ok": False, "error": "请先设置整理目标目录"}, 400)
                    return

                def fn(p, s, st):
                    db = self.app_state.db
                    pipe = self.app_state.pipe(p, s, st)
                    planner = Planner(db, self.app_state.cfg)
                    pre_plan = planner.plan_custom_live([(pid, vid) for pid, vid, _ in validated])
                    problems = planner.precheck(pre_plan) if pre_plan.items else ["没有可归位的实况文件"]
                    if problems:
                        raise RuntimeError("；".join(problems))

                    chosen_pair_ids: list[int] = []
                    for pid, vid, gpids in validated:
                        pk = f"{pid}-{vid}"
                        existing = db.q1("SELECT * FROM live_pairs WHERE pair_key=?", (pk,))
                        if existing:
                            chosen_id = existing["id"]
                            if existing["decision"] != "pending":
                                db.x(
                                    "UPDATE live_pairs SET decision='pending', decided_at=NULL WHERE id=?",
                                    (chosen_id,),
                                )
                        else:
                            ev = json.dumps(
                                [{"k": "人工交叉匹配（大组内自选最佳组合）", "ok": True, "w": 95}],
                                ensure_ascii=False,
                            )
                            chosen_id = db.x(
                                "INSERT INTO live_pairs(photo_id,video_id,pair_key,tier,score,evidence,decision) "
                                "VALUES(?,?,?,?,?,?,?)",
                                (pid, vid, pk, livepair.TIER_CONFLICT, 95, ev, "pending"),
                            )
                        chosen_pair_ids.append(chosen_id)

                        # 将同一冲突大组内其余未选中的候选全部置为 rejected，安全释放回照片/视频分类页
                        other_gpids = [gpid for gpid in gpids if gpid != chosen_id]
                        if other_gpids:
                            pipe.confirm_live(other_gpids, "rejected")

                    pipe.confirm_live(chosen_pair_ids, "confirmed")
                    return pipe.step_live(auto_confirm=False, only_pair_ids=chosen_pair_ids)

                ok, err = self.app_state.tasks.start_main("live_move", "实况交叉配对归位", fn)
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return

            # 照片分类
            if path == "/api/photos/relabel":
                fids = [int(x) for x in (body.get("file_ids") or [])]
                label = str(body.get("label") or "")
                valid_labels = set(self.app_state.cfg.photo_category_keys(include_disabled=True)) | {LABEL_UNCONFIRMED}
                if label not in valid_labels:
                    self._json({"ok": False, "error": "无效的分类"}, 400)
                    return
                n = self.app_state.pipe().set_group_label(fids, label)
                self._json({"ok": True, "count": n})
                return

            if path == "/api/photos/correct-rules":
                name = self.app_state.cfg.get("vision_engine") or vision.DEFAULT_MODEL

                def fn(p, s, st):
                    r = vision.correct_rules(self.app_state.db, name, on_progress=p, should_stop=s)
                    return f"规则校正完成：纠正 {r['changed']} 张旧错标"

                ok, err = self.app_state.tasks.start_main("correct", "规则校正旧结果", fn)
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return

            if path == "/api/photos/ai-start":
                if not self.app_state.cfg.get("vision_enabled", True):
                    self._json({"ok": False, "error": "视觉分类已在设置中关闭，请先开启"}, 400)
                    return
                req_model = str(body.get("model") or "").strip()
                name = req_model or self.app_state.cfg.get("vision_engine") or vision.DEFAULT_MODEL
                if name == vision.HEUR:
                    self._json({"ok": False, "error": "当前选的是内置算法，请先选择视觉模型"}, 400)
                    return
                vision.configure_from_cfg(self.app_state.cfg)
                eng = vision.load(name, prefer_cuda=True)
                if getattr(eng, "name", "") == vision.HEUR or not getattr(eng, "ready", False):
                    self._json({"ok": False, "error": getattr(eng, "error", "") or "视觉模型不可用"}, 400)
                    return

                scope = str(body.get("scope") or "unconfirmed").strip()
                req_ids = [int(x) for x in (body.get("file_ids") or [])] if scope == "selected" else None
                if scope == "selected" and not req_ids:
                    self._json({"ok": False, "error": "请先勾选要重新识别的照片"}, 400)
                    return

                in_live = active_live_photo_ids(self.app_state.db)
                cand_rows = self.app_state.db.q(
                    "SELECT f.id, f.make, f.model, f.width, f.height, f.name, f.ext, "
                    "l.label AS l_label, l.source AS l_source "
                    "FROM files f LEFT JOIN labels l ON l.file_id=f.id "
                    "WHERE f.status='ok' AND COALESCE(f.placed,0)=0 AND f.kind='photo'"
                )
                wanted_set = set(req_ids) if req_ids is not None else None
                total_hint = 0
                for r in cand_rows:
                    fid = r["id"]
                    if wanted_set is not None:
                        if fid not in wanted_set or r["l_source"] == "user":
                            continue
                        total_hint += 1
                    else:
                        if fid in in_live or r["l_source"] == "user":
                            continue
                        if r["l_label"] and r["l_label"] != LABEL_UNCONFIRMED:
                            continue
                        total_hint += 1

                if total_hint == 0:
                    msg = (
                        "选中的照片都是你手动改过类的，模型不会覆盖手动决定"
                        if scope == "selected"
                        else "当前没有待确认或未分析的照片，无需重跑"
                    )
                    self._json({"ok": False, "error": msg}, 400)
                    return

                def fn(progress, stop, wait_pause, on_batch, on_batch_ids):
                    vision.configure_from_cfg(self.app_state.cfg)
                    if (self.app_state.cfg.get("vision_provider") or "ollama") == "ollama":
                        from ..ai import ollama as _ollama
                        _ollama.unload_other_models(name, self.app_state.cfg.get("ollama_url") or _ollama.DEFAULT_URL)
                    pipe = self.app_state.pipe(progress, stop)
                    pipe._wait_if_paused = wait_pause
                    return pipe.classify(
                        use_vision=True,
                        only_missing=False,
                        only_unconfirmed=(scope != "selected"),
                        only_ids=req_ids,
                        on_batch=on_batch,
                        on_batch_ids=on_batch_ids,
                        model_name=name,
                    )

                ok, err = self.app_state.tasks.start_ai("photo", total_hint, fn)
                if ok and req_model:
                    self.app_state.cfg.set("vision_engine", req_model)
                self._json({"ok": ok, "error": err, "count": total_hint, "model": name}, 200 if ok else 409)
                return

            if path == "/api/photos/preview":
                fids = [int(x) for x in (body.get("file_ids") or [])]
                if not self.app_state.cfg.target:
                    self._json({"ok": False, "error": "请先设置整理目标目录"}, 400)
                    return
                planner = Planner(self.app_state.db, self.app_state.cfg)
                plan = planner.plan_labels(only_ids=fids if fids else None)
                problems = planner.precheck(plan) if plan.items else []
                by_cat: dict[str, int] = {}
                for it in plan.items:
                    by_cat[it.label] = by_cat.get(it.label, 0) + 1
                self._json({
                    "ok": True,
                    "selected_count": len(fids),
                    "file_count": len(plan.items),
                    "skipped_count": max(0, len(fids) - len(plan.items)) if fids else 0,
                    "bytes": plan.total_bytes,
                    "bytes_text": human_size(plan.total_bytes),
                    "by_cat": by_cat,
                    "samples": [f"{Path(i.src).name}  →  {i.dst}" for i in plan.items[:15]],
                    "problems": problems,
                })
                return

            if path == "/api/photos/move":
                fids = [int(x) for x in (body.get("file_ids") or [])]
                if not fids:
                    self._json({"ok": False, "error": "请先勾选要归位的照片"}, 400)
                    return
                if not self.app_state.cfg.target:
                    self._json({"ok": False, "error": "请先设置整理目标目录"}, 400)
                    return
                ok, err = self.app_state.tasks.start_main(
                    "photo_move", "照片分类归位",
                    lambda p, s, st: self.app_state.pipe(p, s, st).step_classify(
                        include_loose_videos=False, only_ids=fids),
                )
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return

            # 视频分类
            if path == "/api/videos/relabel":
                fids = [int(x) for x in (body.get("file_ids") or [])]
                label = str(body.get("label") or "")
                if label not in VIDEO_LABEL_NAMES:
                    self._json({"ok": False, "error": "无效的视频分类"}, 400)
                    return
                n = self.app_state.pipe().set_group_label(fids, label)
                self._json({"ok": True, "count": n})
                return

            if path == "/api/videos/ai-start":
                if not self.app_state.cfg.get("vision_enabled", True):
                    self._json({"ok": False, "error": "视觉分类已在设置中关闭"}, 400)
                    return
                req_model = str(body.get("model") or "").strip()
                name = req_model or self.app_state.cfg.get("vision_engine") or vision.DEFAULT_MODEL
                if name == vision.HEUR:
                    self._json({"ok": False, "error": "请先选择视觉模型"}, 400)
                    return
                vision.configure_from_cfg(self.app_state.cfg)
                eng = vision.load(name, prefer_cuda=True)
                if getattr(eng, "name", "") == vision.HEUR or not getattr(eng, "ready", False):
                    self._json({"ok": False, "error": getattr(eng, "error", "") or "视觉模型不可用"}, 400)
                    return

                scope = str(body.get("scope") or "pending").strip()
                req_ids = [int(x) for x in (body.get("file_ids") or [])] if scope == "selected" else None
                if scope == "selected" and not req_ids:
                    self._json({"ok": False, "error": "请先勾选要重新分析的视频"}, 400)
                    return

                unpaired = vidclass.unpaired_videos(self.app_state.db)
                old_v = {
                    r["file_id"]: r for r in self.app_state.db.q(
                        "SELECT l.* FROM labels l JOIN files f ON f.id=l.file_id WHERE f.kind='video'"
                    )
                }
                wanted_set = set(req_ids) if req_ids is not None else None
                total_hint = 0
                for r in unpaired:
                    fid = r["id"]
                    old = old_v.get(fid)
                    if old and old["source"] == "user":
                        continue
                    if wanted_set is not None:
                        if fid in wanted_set:
                            total_hint += 1
                    else:
                        if old and old["label"] in VIDEO_LABEL_NAMES and float(old["confidence"] or 0) > 0.1:
                            continue
                        total_hint += 1

                if total_hint == 0:
                    msg = (
                        "选中的视频都是手动改过类的，模型不会覆盖手动决定"
                        if scope == "selected"
                        else "当前没有未分析或模型没把握的视频（如需重跑特定视频，请勾选后点「AI 重判选中」）"
                    )
                    self._json({"ok": False, "error": msg}, 400)
                    return

                def fn(progress, stop, wait_pause, on_batch, _on_batch_ids):
                    if (self.app_state.cfg.get("vision_provider") or "ollama") == "ollama":
                        from ..ai import ollama as _ollama
                        _ollama.unload_other_models(name, self.app_state.cfg.get("ollama_url") or _ollama.DEFAULT_URL)
                    engine = vision.load(name, prefer_cuda=True)
                    st = vidclass.classify_videos(
                        self.app_state.db, engine, progress, stop,
                        wait_if_paused=wait_pause, on_batch=on_batch,
                        only_pending=(scope != "selected"),
                        only_ids=req_ids,
                    )
                    aborted = str(st.get("aborted_reason") or "")
                    if aborted:
                        raise RuntimeError(aborted)
                    parts = "、".join(
                        f"{VIDEO_LABEL_NAMES[k]} {st.get(k, 0)}" for k in VIDEO_LABEL_ORDER
                    )
                    return f"视频分类完成（{name}）：{parts}"

                ok, err = self.app_state.tasks.start_ai("video", total_hint, fn)
                if ok and req_model:
                    self.app_state.cfg.set("vision_engine", req_model)
                self._json({"ok": ok, "error": err, "count": total_hint, "model": name}, 200 if ok else 409)
                return

            if path == "/api/videos/preview":
                fids = [int(x) for x in (body.get("file_ids") or [])]
                if not self.app_state.cfg.target:
                    self._json({"ok": False, "error": "请先设置整理目标目录"}, 400)
                    return
                planner = Planner(self.app_state.db, self.app_state.cfg)
                plan = planner.plan_videos(only_ids=fids if fids else None)
                problems = planner.precheck(plan) if plan.items else []
                self._json({
                    "ok": True,
                    "selected_count": len(fids),
                    "file_count": len(plan.items),
                    "skipped_count": max(0, len(fids) - len(plan.items)) if fids else 0,
                    "bytes": plan.total_bytes,
                    "bytes_text": human_size(plan.total_bytes),
                    "samples": [f"{Path(i.src).name}  →  {i.dst}" for i in plan.items[:15]],
                    "problems": problems,
                })
                return

            if path == "/api/videos/move":
                fids = [int(x) for x in (body.get("file_ids") or [])]
                if not fids:
                    self._json({"ok": False, "error": "请先勾选要归位的视频"}, 400)
                    return
                if not self.app_state.cfg.target:
                    self._json({"ok": False, "error": "请先设置整理目标目录"}, 400)
                    return
                ok, err = self.app_state.tasks.start_main(
                    "video_move", "视频分类归位",
                    lambda p, s, st: self.app_state.pipe(p, s, st).step_classify(
                        include_loose_videos=True, only_ids=[], only_loose_ids=fids),
                )
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return

            # 一键托管可靠项
            if path == "/api/oneclick/exec":
                do_dup = bool(body.get("do_dup"))
                do_live = bool(body.get("do_live"))
                do_photo = bool(body.get("do_photo"))
                do_video = bool(body.get("do_video"))
                if not (do_dup or do_live or do_photo or do_video):
                    self._json({"ok": False, "error": "请至少勾选一项"}, 400)
                    return
                if (do_live or do_photo or do_video) and not self.app_state.cfg.target:
                    self._json({"ok": False, "error": "请先设置整理目标目录"}, 400)
                    return
                if do_dup and self.app_state.cfg.get("dup_action", "recycle") == "stage" and not self.app_state.cfg.staging_dir:
                    self._json({"ok": False, "error": "移入暂存区前，请先设置目标目录或暂存目录"}, 400)
                    return
                if do_dup and self.app_state.cfg.get("dup_action", "recycle") == "delete":
                    if str(body.get("confirm_word") or "").strip() != "删除":
                        self._json({"ok": False, "error": "永久删除必须输入确认词「删除」"}, 400)
                        return

                def fn(p, s, st):
                    pipe = self.app_state.pipe(p, s, st)
                    out = []
                    if do_dup and not s():
                        out.append(pipe.step_dedupe())
                    if do_live and not s():
                        out.append(pipe.step_live(auto_confirm=True, include_strong=False))
                    if (do_photo or do_video) and not s():
                        if do_photo and do_video:
                            out.append(pipe.step_classify(include_loose_videos=True))
                        elif do_photo:
                            out.append(pipe.step_classify(include_loose_videos=False))
                        else:
                            out.append(pipe.step_classify(include_loose_videos=True, only_ids=[]))
                    self.app_state.db.set_meta("last_run", now_str())
                    return out

                ok, err = self.app_state.tasks.start_main("oneclick", "一键整理可靠项", fn)
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return

            # 历史 / 撤回 / 续跑 / 回滚 / 报告
            if path == "/api/history/undo":
                raw_bid = body.get("batch_id")
                bid = int(raw_bid) if raw_bid not in (None, "", 0) else None
                grp = str(body.get("grp") or "").strip() or None
                ex_chk = Executor(self.app_state.db, self.app_state.cfg)
                if bid is not None and grp:
                    ok_chk, why_chk = ex_chk.can_undo_group(bid, grp)
                    if not ok_chk:
                        self._json({"ok": False, "error": why_chk}, 400)
                        return
                    title = f"撤回第 {bid} 批单项"
                    task_fn = lambda p, s, st: Executor(
                        self.app_state.db, self.app_state.cfg, p, s
                    ).undo_group(bid, grp)
                elif bid is not None:
                    ok_chk, why_chk = ex_chk.can_undo_batch(bid)
                    if not ok_chk:
                        self._json({"ok": False, "error": why_chk}, 400)
                        return
                    title = f"撤回第 {bid} 批"
                    task_fn = lambda p, s, st: Executor(
                        self.app_state.db, self.app_state.cfg, p, s
                    ).undo_batch(bid)
                else:
                    ok_chk, why_chk = ex_chk.can_undo()
                    if not ok_chk:
                        self._json({"ok": False, "error": why_chk}, 400)
                        return
                    title = "撤回最近一批"
                    task_fn = lambda p, s, st: Executor(
                        self.app_state.db, self.app_state.cfg, p, s
                    ).undo()
                ok, err = self.app_state.tasks.start_main("undo", title, task_fn)
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return

            if path == "/api/history/resume":
                bid = int(body.get("batch_id") or 0)
                if bid <= 0 or not self.app_state.db.q1("SELECT 1 FROM batches WHERE id=?", (bid,)):
                    self._json({"ok": False, "error": "批次不存在"}, 400)
                    return
                ok, err = self.app_state.tasks.start_main(
                    "resume", f"继续第 {bid} 批",
                    lambda p, s, st: Executor(self.app_state.db, self.app_state.cfg, p, s).resume(bid),
                )
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return

            if path == "/api/history/rollback":
                bid = int(body.get("batch_id") or 0)
                if bid <= 0 or not self.app_state.db.q1("SELECT 1 FROM batches WHERE id=?", (bid,)):
                    self._json({"ok": False, "error": "批次不存在"}, 400)
                    return
                ok, err = self.app_state.tasks.start_main(
                    "rollback", f"回滚第 {bid} 批",
                    lambda p, s, st: Executor(self.app_state.db, self.app_state.cfg, p, s).rollback_batch(bid),
                )
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return

            if path == "/api/history/report":
                bid = int(body.get("batch_id") or 0)
                if bid <= 0 or not self.app_state.db.q1("SELECT 1 FROM batches WHERE id=?", (bid,)):
                    self._json({"ok": False, "error": "批次不存在"}, 400)
                    return
                rep = Executor(self.app_state.db, self.app_state.cfg).write_report(bid)
                self._json({"ok": True, "path": str(rep)})
                return

            # 设置 & 缓存
            if path == "/api/settings":
                cfg = self.app_state.cfg
                if "target" in body:
                    d = str(body["target"] or "").strip()
                    if d:
                        err = self.app_state._target_conflicts_sources(d, cfg.sources)
                        if err:
                            self._json({"ok": False, "error": err}, 400)
                            return
                    cfg.set_target(d)
                if "dup_action" in body and body["dup_action"] in ("recycle", "stage", "delete"):
                    cfg.set("dup_action", body["dup_action"])
                if "staging_dir" in body:
                    cfg.set_staging_dir(str(body["staging_dir"] or ""))
                if "template_live" in body:
                    cfg.set("template_live", str(body["template_live"] or "").strip() or cfg.template_live)
                if "template_other" in body:
                    cfg.set("template_other", str(body["template_other"] or "").strip() or cfg.template_other)
                if "structure" in body and isinstance(body["structure"], dict):
                    for k, v in body["structure"].items():
                        cfg.set_structure(k, v)
                if "vision_provider" in body and body["vision_provider"] in ("ollama", "openai_compat"):
                    cfg.set("vision_provider", body["vision_provider"])
                if "vision_base_url" in body:
                    cfg.set("vision_base_url", str(body["vision_base_url"] or "").strip())
                if "vision_api_key" in body and body["vision_api_key"] is not None:
                    cfg.set("vision_api_key", str(body["vision_api_key"]).strip())
                if "vision_engine" in body:
                    cfg.set("vision_engine", str(body["vision_engine"] or vision.DEFAULT_MODEL))
                if "vision_enabled" in body:
                    cfg.set("vision_enabled", bool(body["vision_enabled"]))
                if "ollama_url" in body:
                    url = str(body["ollama_url"] or "http://127.0.0.1:11434").strip()
                    cfg.set("ollama_url", url)
                if "columns_photos" in body and isinstance(body["columns_photos"], list):
                    cfg.set("web_cols_photos", [str(x) for x in body["columns_photos"]])
                vision.configure_from_cfg(cfg)
                self.app_state.ollama_status(force=True)
                self._json({"ok": True, "settings": self.app_state.get_settings()})
                return

            if path == "/api/categories/add":
                try:
                    cat = self.app_state.cfg.add_photo_category(
                        name=str(body.get("name") or ""),
                        prompt=str(body.get("prompt") or ""),
                        structure=str(body.get("structure") or "year"),
                        color=str(body.get("color") or ""),
                    )
                except ValueError as e:
                    self._json({"ok": False, "error": str(e)}, 400)
                    return
                vision.configure_from_cfg(self.app_state.cfg)
                self._json({"ok": True, "category": cat, **self.app_state.get_categories()})
                return

            if path == "/api/categories/update":
                key = str(body.get("key") or "").strip()
                kwargs: dict[str, Any] = {}
                if "name" in body and body["name"] is not None:
                    kwargs["name"] = str(body["name"])
                if "prompt" in body and body["prompt"] is not None:
                    kwargs["prompt"] = str(body["prompt"])
                if "structure" in body and body["structure"] is not None:
                    kwargs["structure"] = str(body["structure"])
                if "color" in body and body["color"] is not None:
                    kwargs["color"] = str(body["color"])
                if "enabled" in body and body["enabled"] is not None:
                    kwargs["enabled"] = bool(body["enabled"])
                try:
                    cat = self.app_state.cfg.update_photo_category(key, **kwargs)
                except ValueError as e:
                    self._json({"ok": False, "error": str(e)}, 400)
                    return
                vision.configure_from_cfg(self.app_state.cfg)
                self._json({"ok": True, "category": cat, **self.app_state.get_categories()})
                return

            if path == "/api/categories/delete":
                key = str(body.get("key") or "").strip()
                try:
                    removed = self.app_state.cfg.delete_photo_category(key)
                except ValueError as e:
                    self._json({"ok": False, "error": str(e)}, 400)
                    return
                reverted = int(self.app_state.db.scalar(
                    "SELECT COUNT(*) FROM labels WHERE label=?", (key,)
                ) or 0)
                if reverted > 0:
                    res_x = self.app_state.db.x(
                        "UPDATE labels SET label='unconfirmed', source='engine', confidence=0.0, "
                        "evidence='自定义分类已删除，已回退待确认' WHERE label=?",
                        (key,),
                    )
                    if not isinstance(res_x, int):
                        reverted = int(reverted)
                vision.configure_from_cfg(self.app_state.cfg)
                self._json({
                    "ok": True,
                    "removed": removed,
                    "reverted": reverted,
                    **self.app_state.get_categories(),
                })
                return

            if path == "/api/vision/test":
                cfg = self.app_state.cfg
                raw_prov = str(body.get("provider") or cfg.get("vision_provider") or "ollama").strip().lower()
                provider = "openai_compat" if raw_prov == "openai_compat" else "ollama"
                t0 = time.perf_counter()
                if provider == "openai_compat":
                    from ..ai import openai_compat
                    base_url = str(
                        body.get("base_url") if "base_url" in body else (cfg.get("vision_base_url") or "")
                    ).strip()
                    if "api_key" in body and body["api_key"] is not None:
                        api_key = str(body["api_key"]).strip()
                    else:
                        api_key = str(cfg.get("vision_api_key") or "").strip()
                    model = str(
                        body.get("model") if "model" in body else (cfg.get("vision_engine") or "")
                    ).strip()
                    ok, msg = openai_compat.ping(base_url, api_key, model)
                    models = openai_compat.models(base_url, api_key) if ok else []
                else:
                    from ..ai import ollama
                    url = str(
                        body.get("base_url") or body.get("ollama_url") or cfg.get("ollama_url") or ollama.DEFAULT_URL
                    ).strip()
                    ok, msg = ollama.ping(url)
                    raw_models = ollama.models(url) if ok else []
                    models = ollama.filter_vision_models(raw_models, url) if raw_models else []
                latency_ms = int(round((time.perf_counter() - t0) * 1000))
                self._json({
                    "ok": ok,
                    "message": msg,
                    "latency_ms": latency_ms,
                    "models": models,
                    "provider": provider,
                })
                return

            if path == "/api/settings/reclassify":
                if not self.app_state.cfg.get("vision_enabled", True):
                    self._json({"ok": False, "error": "请先开启视觉分类开关"}, 400)
                    return
                name = self.app_state.cfg.get("vision_engine") or vision.DEFAULT_MODEL
                if name == vision.HEUR:
                    self._json({"ok": False, "error": "请先选择视觉模型"}, 400)
                    return
                vision.configure_from_cfg(self.app_state.cfg)
                eng = vision.load(name, prefer_cuda=True)
                if getattr(eng, "name", "") == vision.HEUR or not getattr(eng, "ready", False):
                    self._json({"ok": False, "error": getattr(eng, "error", "") or "模型不可用"}, 400)
                    return

                def fn(p, s, st):
                    r = vision.reclassify_pending(self.app_state.db, eng, on_progress=p, should_stop=s)
                    return f"重算 {r['total']} 张，改判 {r['changed']} 张（规则校正 {r['rules']} 张）"

                ok, err = self.app_state.tasks.start_main("reclassify", "重算待确认与低置信度", fn)
                self._json({"ok": ok, "error": err}, 200 if ok else 409)
                return

            if path == "/api/cache/clear-thumbs":
                n = thumbs.clear()
                ep = self.app_state.bump_cache_epoch()
                self._json({"ok": True, "removed": n, "cache_epoch": ep})
                return

            if path == "/api/cache/clear-scan":
                if self.app_state.tasks.main_running() or self.app_state.tasks.ai_running():
                    self._json({"ok": False, "error": "有任务正在运行，请先停止再清理缓存"}, 409)
                    return
                self.app_state.db.clear_scan_cache(keep_decisions=True)
                ep = self.app_state.bump_cache_epoch()
                self._json({"ok": True, "cache_epoch": ep})
                return

            if path == "/api/cache/load":
                raw_p = str(body.get("path") or "").strip()
                if not raw_p:
                    self._json({"ok": False, "error": "请选择要加载的历史缓存目录"}, 400)
                    return
                try:
                    res = self.app_state.load_history_cache(
                        raw_p,
                        load_config=bool(body.get("load_config", True)),
                        load_thumbs=bool(body.get("load_thumbs", True)),
                    )
                    self._json(res)
                except RuntimeError as e:
                    self._json({"ok": False, "error": str(e)}, 409)
                except ValueError as e:
                    self._json({"ok": False, "error": str(e)}, 400)
                return

            if path == "/api/cache/reset":
                try:
                    res = self.app_state.reset_workspace(
                        keep_settings=bool(body.get("keep_settings", False)),
                        clear_thumbs=bool(body.get("clear_thumbs", False)),
                    )
                    self._json(res)
                except RuntimeError as e:
                    self._json({"ok": False, "error": str(e)}, 409)
                return

            if path == "/api/open-file":
                fid = int(body.get("file_id") or 0)
                open_dir = bool(body.get("dir", False))
                target_path = ""
                if fid:
                    r = self.app_state.db.q1("SELECT path FROM files WHERE id=?", (fid,))
                    if r:
                        target_path = r["path"]
                elif body.get("path"):
                    cand = norm(str(body["path"]))
                    allowed_roots = [norm(app_data_dir())]
                    if self.app_state.cfg.target:
                        allowed_roots.append(norm(self.app_state.cfg.target))
                    for src in self.app_state.cfg.sources:
                        allowed_roots.append(norm(src["path"]))
                    if any(is_subpath(cand, rt) or cand == rt for rt in allowed_roots):
                        target_path = cand
                if not target_path or not os.path.exists(target_path):
                    self._json({"ok": False, "error": "文件或目录不存在"}, 404)
                    return
                if open_dir and os.path.isfile(target_path):
                    target_path = os.path.dirname(target_path)
                elif os.path.isfile(target_path):
                    from ..media.probe import PHOTO_EXT, VIDEO_EXT
                    ext = Path(target_path).suffix.lower()
                    in_data = is_subpath(norm(target_path), norm(app_data_dir()))
                    safe_report = in_data and ext in (".txt", ".md", ".log", ".csv", ".json")
                    if ext not in PHOTO_EXT and ext not in VIDEO_EXT and not safe_report:
                        # 白名单外文件一律只打开所在目录，绝不直接执行 .hta/.wsf/.reg/.jar/.exe 等
                        target_path = os.path.dirname(target_path)
                try:
                    os.startfile(target_path)
                except (OSError, AttributeError) as e:
                    self._json({"ok": False, "error": str(e)}, 500)
                    return
                self._json({"ok": True})
                return

            if path == "/api/ollama/start":
                from .ollama_setup import start_ollama_service
                base = self.app_state.cfg.get("ollama_url", "") or ""
                ok, msg = start_ollama_service(base)
                self.app_state.ollama_status(force=True)
                self._json({"ok": ok, "message": msg, "env": self.app_state.ollama_env()})
                return

            if path == "/api/ollama/install":
                from .ollama_setup import launch_install
                mode = str(body.get("mode") or "browser")
                ok, msg = launch_install(mode)
                self._json({"ok": ok, "message": msg})
                return

            if path == "/api/ollama/pull":
                model_name = str(body.get("model") or self.app_state.cfg.get("vision_engine", "") or vision.DEFAULT_MODEL).strip()
                base = self.app_state.cfg.get("ollama_url", "") or ""
                ok, msg = self.app_state.ollama_pull.start(model_name, base)
                self._json({"ok": ok, "message": msg, "pull": self.app_state.ollama_pull.snapshot()})
                return

            if path == "/api/ollama/pull/cancel":
                ok = self.app_state.ollama_pull.cancel()
                self._json({"ok": ok, "pull": self.app_state.ollama_pull.snapshot()})
                return

            self._json({"error": "接口不存在"}, 404)
        except Exception as e:
            logutil.log().exception("POST %s 异常", path)
            self._json({"error": str(e)}, 500)

    # ---------- 冲突大组交叉配对校验 ----------
    def _validate_cross_selections(
        self, body: dict[str, Any]
    ) -> tuple[bool, str, list[tuple[int, int, list[int]]]]:
        raw = body.get("selections")
        if not isinstance(raw, list) or not raw:
            return False, "请先选择至少一组要交叉配对的实况", []
        db = self.app_state.db
        seen_p: set[int] = set()
        seen_v: set[int] = set()
        validated: list[tuple[int, int, list[int]]] = []
        for item in raw:
            if not isinstance(item, dict):
                return False, "参数格式不正确", []
            try:
                pid = int(item.get("photo_id") or 0)
                vid = int(item.get("video_id") or 0)
                gpids = [int(x) for x in (item.get("group_pair_ids") or []) if int(x) > 0]
            except (TypeError, ValueError):
                return False, "文件或配对编号无效", []
            if pid <= 0 or vid <= 0 or not gpids:
                return False, "每个冲突大组都需要选定 1 张照片和 1 个视频", []
            if pid in seen_p or vid in seen_v:
                return False, "同一张照片或视频不能重复归入多组实况", []

            qq = ",".join("?" for _ in gpids)
            active_rows = db.q(
                f"SELECT id, photo_id, video_id FROM live_pairs "
                f"WHERE id IN ({qq}) AND decision IN ('pending','confirmed')",
                tuple(gpids),
            )
            if not active_rows:
                return False, "所选冲突大组已变更，请刷新列表后重试", []
            pool_p = {r["photo_id"] for r in active_rows if r["photo_id"]}
            pool_v = {r["video_id"] for r in active_rows if r["video_id"]}
            if pid not in pool_p or vid not in pool_v:
                return False, "所选照片与视频必须来自同一个冲突大组的候选列表", []

            p_row = db.q1(
                "SELECT id FROM files WHERE id=? AND kind='photo' AND status='ok' AND COALESCE(placed,0)=0",
                (pid,),
            )
            v_row = db.q1(
                "SELECT id FROM files WHERE id=? AND kind='video' AND status='ok' AND COALESCE(placed,0)=0",
                (vid,),
            )
            if not p_row or not v_row:
                return False, "所选照片或视频已不可用或已归位，请刷新列表", []

            seen_p.add(pid)
            seen_v.add(vid)
            validated.append((pid, vid, [r["id"] for r in active_rows]))
        return True, "", validated

    # ---------- 预演与媒体 ----------
    def _oneclick_preview(self) -> dict[str, Any]:
        ov = self.app_state.get_overview()
        cfg = self.app_state.cfg
        planner = Planner(self.app_state.db, cfg)
        p_plan = planner.plan_labels() if cfg.target else None
        v_plan = planner.plan_videos() if cfg.target else None
        dirs = cfg.label_dirs
        p_by = ov["modules"]["photos"]["by_label"]
        tree = [f"{cfg.target or '（尚未设置目标目录）'}\\"]
        tree += [
            f"├─ {dirs.get(LABEL_LIVE, '实况')}\\年\\        {ov['modules']['live']['ready']:,} 组",
            f"├─ {dirs.get(LABEL_SELF, '拍摄文件')}\\年\\    {p_by.get(LABEL_SELF, 0):,} 张",
            f"├─ {dirs.get(LABEL_SCREENSHOT, '截图')}\\       {p_by.get(LABEL_SCREENSHOT, 0):,} 张 · 平铺",
            f"├─ {dirs.get(LABEL_MEME, '表情包')}\\     {p_by.get(LABEL_MEME, 0):,} 张 · 平铺",
            f"├─ {dirs.get(LABEL_WEB, '网图')}\\       {p_by.get(LABEL_WEB, 0):,} 张 · 平铺",
            f"└─ 视频\\四类\\      {ov['modules']['videos']['ready']:,} 个 · 保留原名",
        ]
        return {
            "target": cfg.target,
            "target_free_text": ov["target_free_text"],
            "dup_action": cfg.get("dup_action", "recycle"),
            "dups": ov["modules"]["dups"],
            "live": ov["modules"]["live"],
            "photo_count": len(p_plan.items) if p_plan else ov["modules"]["photos"]["ready"],
            "video_count": len(v_plan.items) if v_plan else ov["modules"]["videos"]["ready"],
            "tree": "\n".join(tree),
        }

