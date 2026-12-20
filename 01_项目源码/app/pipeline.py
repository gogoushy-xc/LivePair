"""编排层：按「去重 → 实况 → 分类」把各模块串成一条流水线。

命令行和界面都调这里，避免两套流程走偏。
每一步都单独可跑、单独可停，跑完写进度，下次打开能接着来。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from . import logutil, naming, vision
from .analysis import classify, dedupe, livepair, vidclass
from .analysis.scanner import Scanner, content_key
from .config import Config
from .db import Database, now_str
from .executor import ExecResult, Executor
from .planner import Plan, Planner


@dataclass
class StageResult:
    name: str
    text: str = ""
    batch_id: int = 0
    ok: bool = True
    count: int = 0
    seconds: float = 0.0
    error: str = ""


@dataclass
class PipelineResult:
    stages: list[StageResult] = field(default_factory=list)
    stopped: bool = False

    def summary(self) -> str:
        return "　".join(s.text for s in self.stages if s.text)


class Pipeline:
    def __init__(self, cfg: Config, db: Database,
                 on_progress: Callable[[int, int, str], None] | None = None,
                 should_stop: Callable[[], bool] | None = None,
                 on_stage: Callable[[str, str], None] | None = None):
        self.cfg = cfg
        self.db = db
        self.progress = on_progress or (lambda d, t, n: None)
        self.stopped = should_stop or (lambda: False)
        self.on_stage = on_stage or (lambda name, state: None)
        self.log = logutil.log()
        self._pause = threading.Event()

    # ---------------------------------------------------------------- 暂停
    def pause(self) -> None:
        self._pause.set()

    def resume(self) -> None:
        self._pause.clear()

    def paused(self) -> bool:
        return self._pause.is_set()

    def _wait_if_paused(self) -> None:
        while self._pause.is_set() and not self.stopped():
            time.sleep(0.1)

    # ---------------------------------------------------------------- 决定回放
    def _content_key(self, row) -> str:
        """审核决定按内容指纹认，缺哈希就补算，别退回 mtime 那种弱指纹。"""
        if not row["sha256"]:
            try:
                digest = dedupe.sha256_of(row["path"])
                self.db.x("UPDATE files SET sha256=? WHERE id=?", (digest, row["id"]))
                row = self.db.q1("SELECT * FROM files WHERE id=?", (row["id"],))
            except OSError:
                return content_key(row)
        return content_key(row)

    def _pair_decision_key(self, photo, video=None) -> str:
        """实况确认/拆开按「照片指纹|视频指纹」记录，避免拆开错误候选后把整张照片锁死。"""
        pk = self._content_key(photo)
        if video is not None:
            return f"{pk}|{self._content_key(video)}"
        return f"{pk}|single"

    def apply_decisions(self) -> int:
        """重新扫描后，把按内容指纹存下的老决定贴回新文件。"""
        label_decisions = self.db.decisions("label")
        live_decisions = self.db.decisions("live")
        if not label_decisions and not live_decisions:
            return 0
        # 先在无锁状态下补算缺失的 SHA-256，避免在 db.batch() 持写锁期间做磁盘 I/O
        need_hash_ids: set[int] = set()
        if label_decisions:
            for r in self.db.q("SELECT id,path,sha256 FROM files WHERE status='ok' AND (sha256 IS NULL OR sha256='')"):
                need_hash_ids.add(r["id"])
        if live_decisions:
            for lp in self.db.q("SELECT photo_id,video_id FROM live_pairs WHERE decision='pending'"):
                need_hash_ids.add(lp["photo_id"])
                if lp["video_id"]:
                    need_hash_ids.add(lp["video_id"])
        if need_hash_ids:
            updates: list[tuple[str, int]] = []
            for fid in need_hash_ids:
                r = self.db.q1("SELECT id,path,sha256 FROM files WHERE id=?", (fid,))
                if r and not r["sha256"]:
                    try:
                        updates.append((dedupe.sha256_of(r["path"]), fid))
                    except OSError:
                        pass
            if updates:
                self.db.xmany("UPDATE files SET sha256=? WHERE id=?", updates)
        with self.db.batch():
            return self._apply_decisions()

    def _apply_decisions(self) -> int:
        applied = 0
        label_decisions = self.db.decisions("label")
        live_decisions = self.db.decisions("live")
        if not label_decisions and not live_decisions:
            return 0

        for row in self.db.q("SELECT * FROM files WHERE status='ok'"):
            key = self._content_key(row)
            lab = label_decisions.get(key)
            if lab:
                self.db.x(
                    "INSERT INTO labels(file_id,label,confidence,source,evidence,engine,updated_at) "
                    "VALUES(?,?,1.0,'user','沿用上次的决定',?,?) "
                    "ON CONFLICT(file_id) DO UPDATE SET label=excluded.label,"
                    "source='user',confidence=1.0,updated_at=excluded.updated_at "
                    "WHERE labels.source!='user'",
                    (row["id"], lab, "decision", now_str()),
                )
                applied += 1

        pending_pairs = self.db.q("SELECT * FROM live_pairs WHERE decision='pending'")
        by_photo_cnt: dict[int, int] = {}
        for lp in pending_pairs:
            by_photo_cnt[lp["photo_id"]] = by_photo_cnt.get(lp["photo_id"], 0) + 1

        touched_p: set[int] = set()
        touched_v: set[int] = set()
        for lp in pending_pairs:
            photo = self.db.q1("SELECT * FROM files WHERE id=?", (lp["photo_id"],))
            if not photo:
                continue
            video = self.db.q1("SELECT * FROM files WHERE id=?", (lp["video_id"],)) if lp["video_id"] else None
            pair_k = self._pair_decision_key(photo, video)
            photo_k = self._content_key(photo)
            d = live_decisions.get(pair_k)
            if d not in ("confirmed", "skipped", "rejected"):
                legacy = live_decisions.get(photo_k)
                if legacy == "skipped" or (legacy == "confirmed" and by_photo_cnt.get(lp["photo_id"], 0) == 1):
                    d = legacy
            if d in ("confirmed", "skipped", "rejected"):
                if d == "confirmed" and self._pair_already_occupied(lp["id"], lp["photo_id"], lp["video_id"]):
                    continue
                self.db.x("UPDATE live_pairs SET decision=?,decided_at=? WHERE id=?",
                          (d, now_str(), lp["id"]))
                if d == "confirmed":
                    self._reject_sibling_pairs(lp["id"], lp["photo_id"], lp["video_id"], persist=False)
                if lp["photo_id"]:
                    touched_p.add(lp["photo_id"])
                if lp["video_id"]:
                    touched_v.add(lp["video_id"])
                applied += 1
        if touched_p or touched_v:
            self._promote_resolved_conflicts(touched_p, touched_v)
        return applied

    def set_label(self, file_id: int, label: str) -> None:
        row = self.db.q1("SELECT * FROM files WHERE id=?", (file_id,))
        if not row:
            return
        self.db.set_decision(self._content_key(row), "label", label)
        self.db.x(
            "INSERT INTO labels(file_id,label,confidence,source,evidence,engine,updated_at) "
            "VALUES(?,?,1.0,'user','人工指定',?,?) "
            "ON CONFLICT(file_id) DO UPDATE SET label=excluded.label,"
            "confidence=1.0,source='user',evidence='人工指定',updated_at=excluded.updated_at",
            (file_id, label, "user", now_str()),
        )

    def set_group_label(self, file_ids: list[int], label: str) -> int:
        for fid in file_ids:
            self.set_label(fid, label)
        return len(file_ids)

    def _promote_resolved_conflicts(self, touched_photos: set[int], touched_videos: set[int]) -> None:
        """拆开或确认完冲突组后，若同照片/同视频只剩唯一一组活跃配对，自动解除 conflict 档位。"""
        livepair.promote_resolved_conflicts(self.db, touched_photos, touched_videos)

    def confirm_live(self, pair_ids: list[int], value: str = "confirmed") -> int:
        n = 0
        touched_p: set[int] = set()
        touched_v: set[int] = set()
        for pid in pair_ids:
            lp = self.db.q1("SELECT * FROM live_pairs WHERE id=?", (pid,))
            if not lp:
                continue
            photo = self.db.q1("SELECT * FROM files WHERE id=?", (lp["photo_id"],))
            video = self.db.q1("SELECT * FROM files WHERE id=?", (lp["video_id"],)) if lp["video_id"] else None
            if photo:
                if value == "skipped":
                    self.db.set_decision(self._content_key(photo), "live", "skipped")
                    self.db.x(
                        "UPDATE live_pairs SET decision='skipped',decided_at=? WHERE photo_id=? AND decision='pending'",
                        (now_str(), photo["id"]),
                    )
                else:
                    self.db.set_decision(self._pair_decision_key(photo, video), "live", value)
                    if value == "confirmed":
                        cnt = self.db.scalar("SELECT COUNT(*) FROM live_pairs WHERE photo_id=?", (photo["id"],)) or 0
                        if cnt <= 1:
                            self.db.set_decision(self._content_key(photo), "live", value)
            if value == "confirmed" and self._pair_already_occupied(pid, lp["photo_id"], lp["video_id"]):
                continue
            self.db.x("UPDATE live_pairs SET decision=?,decided_at=? WHERE id=?",
                      (value, now_str(), pid))
            if lp["photo_id"]:
                touched_p.add(lp["photo_id"])
            if lp["video_id"]:
                touched_v.add(lp["video_id"])
            if value == "confirmed":
                self._reject_sibling_pairs(pid, lp["photo_id"], lp["video_id"], persist=True)
            n += 1
        self._promote_resolved_conflicts(touched_p, touched_v)
        return n

    def _pair_already_occupied(self, pair_id: int, photo_id: int | None, video_id: int | None) -> bool:
        """检查照片或视频是否已被另一条 confirmed/moved 配对占用，防止双重确认。"""
        row = self.db.q1(
            "SELECT 1 FROM live_pairs WHERE id!=? AND decision IN ('confirmed','moved') "
            "AND (photo_id=? OR (video_id IS NOT NULL AND video_id=?)) LIMIT 1",
            (pair_id, photo_id or -1, video_id or -1),
        )
        return row is not None

    def _reject_sibling_pairs(self, pair_id: int, photo_id: int | None, video_id: int | None,
                              persist: bool = True) -> None:
        """任一配对确认后，将共享同一照片或视频的其余 pending 配对全部置为 rejected。"""
        sibs = self.db.q(
            "SELECT id, photo_id, video_id FROM live_pairs WHERE id!=? AND decision='pending' "
            "AND (photo_id=? OR (video_id IS NOT NULL AND video_id=?))",
            (pair_id, photo_id or -1, video_id or -1),
        )
        for sb in sibs:
            self.db.x("UPDATE live_pairs SET decision='rejected',decided_at=? WHERE id=?",
                      (now_str(), sb["id"]))
            if persist:
                sp = self.db.q1("SELECT * FROM files WHERE id=?", (sb["photo_id"],))
                sv = self.db.q1("SELECT * FROM files WHERE id=?", (sb["video_id"],)) if sb["video_id"] else None
                if sp:
                    self.db.set_decision(self._pair_decision_key(sp, sv), "live", "rejected")

    # ---------------------------------------------------------------- 单步
    def scan(self) -> StageResult:
        t0 = time.time()
        self.on_stage("扫描", "开始")
        st = Scanner(self.cfg, self.db, self.progress, self.stopped).scan()
        missing = getattr(st, "missing", 0)
        r = StageResult("扫描", st.summary() + (f"，{missing} 个文件已不在" if missing else ""),
                        ok=True, count=st.total, seconds=time.time() - t0)
        self.on_stage("扫描", "完成")
        return r

    def dedupe(self) -> StageResult:
        t0 = time.time()
        self.on_stage("去重", "开始")
        st = dedupe.find_duplicates(self.db, self.cfg.target, self.progress, self.stopped)
        r = StageResult("去重", st.summary(), count=st.groups, seconds=time.time() - t0)
        self.on_stage("去重", "完成")
        return r

    def pair(self, visual: bool = True) -> StageResult:
        t0 = time.time()
        self.on_stage("实况配对", "开始")
        from .media import probe as _probe
        refreshed = _probe.refresh_missed_motion_photos(
            self.db, on_progress=self.progress, should_stop=self.stopped,
        )
        st = livepair.LivePairer(self.db, self.cfg, self.progress,
                                 self.stopped, visual=visual).run()
        self.db.set_meta("last_folded", str(st.folded))
        n = self.apply_decisions()
        tiers = livepair.counts_by_tier(self.db)
        extra = "，".join(f"{livepair.TIER_NAMES.get(k, k)} {v}" for k, v in tiers.items())
        r = StageResult("实况配对", st.summary() + (f"（{extra}）" if extra else "")
                        + (f"，补检单文件实况 {refreshed} 张" if refreshed else "")
                        + (f"，沿用 {n} 条旧决定" if n else ""),
                        ok=True, count=st.certain + st.strong + st.single,
                        seconds=time.time() - t0)
        self.on_stage("实况配对", "完成")
        return r

    def classify(self, deep: bool = True, use_vision: bool = True,
                 only_missing: bool = True,
                 on_batch: Callable[[int, int], None] | None = None,
                 on_batch_ids: Callable[[list[int]], None] | None = None,
                 only_unconfirmed: bool = False,
                 only_ids: list[int] | None = None,
                 model_name: str = "") -> StageResult:
        """默认用视觉模型判断画面；没有模型就全部进待确认，不猜。

        only_missing=True 时跳过已经用当前引擎算过的文件，
        中断后重跑只补剩下的，不会从头再算一遍。
        """
        t0 = time.time()
        self.on_stage("分类", "开始")
        self.apply_decisions()
        engine = None
        fallback_err = ""
        if use_vision and not self.cfg.get("vision_enabled", True):
            use_vision = False           # 设置里关了视觉分类，全部按待确认处理
        if use_vision:
            name = (model_name or self.cfg.get("vision_engine", vision.HEUR) or vision.HEUR).strip()
            if name == vision.HEUR or name == "clip":
                # 没指定就用本地最强的模型；老配置里的基础版顺手升级
                best = vision.best_engine()
                if best is not None:
                    name = best.name
            if name != vision.HEUR:
                loaded = vision.load(
                    name, prefer_cuda=bool(self.cfg.get("prefer_cuda", True)))
                if getattr(loaded, "name", "") == vision.HEUR:
                    # Ollama 没启动或模型没装：不静默用像素启发式乱猜，规则外的全进待确认
                    fallback_err = getattr(loaded, "error", "") or "视觉模型不可用"
                    engine = None
                else:
                    engine = loaded
                    if engine.ready and self.cfg.get("vision_engine") != name:
                        # 状态栏要跟实际用的引擎一致，别让人以为模型没生效
                        self.cfg.set("vision_engine", name)
        skip = (engine.name if engine is not None and engine.ready else "") \
            if only_missing else ""
        st = classify.classify_all(
            self.db, self.progress, self.stopped, deep=deep, engine=engine,
            skip_engine=skip, on_batch=on_batch,
            on_batch_ids=on_batch_ids,
            wait_if_paused=self._wait_if_paused,
            only_unconfirmed=only_unconfirmed,
            only_ids=only_ids)
        if engine is not None and engine.ready:
            extra = f"，引擎 {engine.name}（{engine.provider}）"
        elif fallback_err:
            extra = f"，没有可用的视觉模型（{fallback_err}），判不准的都进待确认"
        else:
            extra = "，没有可用的视觉模型，判不准的都进待确认"
        aborted = str(getattr(st, "aborted_reason", "") or "")
        r = StageResult("分类", st.summary() + extra,
                        ok=(not aborted), count=st.selfshot,
                        seconds=time.time() - t0, error=aborted)
        self.on_stage("分类", "完成" if r.ok else "失败")
        return r

    # ---------------------------------------------------------------- 搬动
    def _execute(self, plan: Plan, kind: str, name: str) -> StageResult:
        if not plan.items:
            return StageResult(name, "这一步没有要搬的文件", ok=True)
        ex = Executor(self.db, self.cfg, self.progress, self.stopped)
        problems = Planner(self.db, self.cfg).precheck(plan)
        if problems:
            return StageResult(name, "拦下了：" + "；".join(problems), ok=False)
        try:
            result: ExecResult = ex.run(plan, kind=kind)
        except Exception as e:
            self.log.exception("执行 %s 失败", name)
            return StageResult(name, f"执行失败：{e}", ok=False)
        return StageResult(name, result.summary(), batch_id=result.batch_id,
                           ok=result.failed == 0 and not result.interrupted,
                           count=result.done)

    def step_stage(self, only_ids=None) -> StageResult:
        plan = Planner(self.db, self.cfg).plan_stage(only_ids=only_ids)
        return self._execute(plan, "stage", "重复副本进暂存")

    def step_dedupe(self, only_ids=None) -> StageResult:
        """哈希一致的副本：默认移进回收站；设置里可选暂存或永久删除。"""
        action = self.cfg.get("dup_action", "recycle")
        if action == "stage":
            return self.step_stage(only_ids=only_ids)
        permanent = action == "delete"
        ex = Executor(self.db, self.cfg, self.progress, self.stopped)
        r = ex.delete_duplicates(only_ids=only_ids, permanent=permanent)
        name = "永久删除重复副本" if permanent else "重复副本移入回收站"
        return StageResult(name, r.summary(), batch_id=r.batch_id,
                           ok=(r.failed == 0 and not r.interrupted),
                           count=r.done)

    def step_live(self, auto_confirm: bool = True,
                  include_strong: bool = False, only_pair_ids=None) -> StageResult:
        if auto_confirm:
            tiers = [livepair.TIER_CERTAIN, livepair.TIER_SINGLE]
            if include_strong:
                tiers.append(livepair.TIER_STRONG)
            q = ",".join("?" for _ in tiers)
            ids = [r["id"] for r in self.db.q(
                f"SELECT id FROM live_pairs WHERE tier IN ({q}) AND decision='pending'",
                tuple(tiers),
            )]
            self.confirm_live(ids)
        plan = Planner(self.db, self.cfg).plan_live(
            confirmed_only=True, only_pair_ids=only_pair_ids)
        r = self._execute(plan, "move", "实况搬进实况目录")
        if r.batch_id:
            self._mark_pairs_moved(r.batch_id)
        return r

    def _mark_pairs_moved(self, batch_id: int) -> None:
        """整组全部搬完的配对才标成「已搬走」，避免单侧失败时隐藏另一半。"""
        rows = self.db.q(
            "SELECT DISTINCT grp FROM journal WHERE batch_id=? AND state='done'",
            (batch_id,),
        )
        for row in rows:
            grp = row["grp"] or ""
            if not grp.startswith("live-"):
                continue
            incomplete = self.db.scalar(
                "SELECT COUNT(*) FROM journal WHERE batch_id=? AND grp=? AND state!='done'",
                (batch_id, grp),
            ) or 0
            if incomplete:
                continue
            try:
                pair_id = int(grp.split("-", 1)[1])
            except ValueError:
                continue
            self.db.x("UPDATE live_pairs SET decision='moved' WHERE id=?", (pair_id,))

    def step_classify(self, include_loose_videos: bool = True,
                      only_ids=None, only_loose_ids=None) -> StageResult:
        if only_ids is not None:
            only_ids = list(only_ids)
        if only_loose_ids is not None:
            only_loose_ids = list(only_loose_ids)
        planner = Planner(self.db, self.cfg)
        out: list[StageResult] = []
        if only_ids is None or len(only_ids) > 0:
            r1 = self._execute(planner.plan_labels(only_ids=only_ids), "move",
                               "分类搬进各自目录")
            out.append(r1)
        if include_loose_videos and (only_loose_ids is None or len(only_loose_ids) > 0):
            out.append(self._execute(
                planner.plan_videos(only_ids=only_loose_ids), "move",
                "视频归位"))
        if not out:
            return StageResult("分类归位", "这一步没有要搬的文件", ok=True)
        last_bid = next((x.batch_id for x in reversed(out) if x.batch_id), 0)
        return StageResult(
            "分类归位",
            "；".join(x.text for x in out),
            batch_id=last_bid,
            ok=all(x.ok for x in out),
            count=sum(x.count for x in out),
        )

    def videos(self, use_vision: bool = True) -> StageResult:
        """视频四分类：规则 + 三帧拼图。"""
        t0 = time.time()
        self.on_stage("视频分类", "开始")
        engine = None
        if use_vision and self.cfg.get("vision_enabled", True):
            name = self.cfg.get("vision_engine", vision.HEUR) or vision.HEUR
            if name == vision.HEUR or name == "clip":
                best = vision.best_engine()
                if best is not None:
                    name = best.name
            if name != vision.HEUR:
                loaded = vision.load(name, prefer_cuda=bool(self.cfg.get("prefer_cuda", True)))
                if getattr(loaded, "name", "") != vision.HEUR:
                    engine = loaded
                    if engine.ready and self.cfg.get("vision_engine") != name:
                        self.cfg.set("vision_engine", name)
        st = vidclass.classify_videos(
            self.db, engine, self.progress, self.stopped,
            wait_if_paused=self._wait_if_paused)
        text = "、".join(
            f"{vidclass.display_name(k)} {st.get(k, 0):,}"
            for k in vidclass.VIDEO_LABEL_ORDER)
        aborted = str(st.get("aborted_reason") or "")
        r = StageResult("视频分类", f"{text}，用时 {st.get('elapsed', 0):.0f} 秒"
                        + (f"；已中断：{aborted}" if aborted else ""),
                        ok=(not aborted), count=st.get("total", 0),
                        seconds=time.time() - t0, error=aborted)
        self.on_stage("视频分类", "完成" if r.ok else "失败")
        return r

    # ---------------------------------------------------------------- 全流程
    def _dry(self, name: str, plan: Plan) -> StageResult:
        """预演：把真实的目标路径列出来，一个文件都不动、一条决定都不写。"""
        from pathlib import Path
        sample = "；".join(Path(i.dst).name for i in plan.items[:3])
        text = f"预演：{plan.summary()}" if plan.items else "预演：这一步没有要搬的文件"
        if sample:
            text += f"　例如 {sample}"
        return StageResult(name, text, count=len(plan.items))

    def full(self, include_strong: bool = False, use_vision: bool = True,
             dry_run: bool = False, visual: bool = True) -> PipelineResult:
        out = PipelineResult()
        planner = Planner(self.db, self.cfg)
        action = self.cfg.get("dup_action", "recycle")
        dedupe_name = {"stage": "重复副本进暂存",
                       "delete": "永久删除重复副本"}.get(action, "重复副本移入回收站")
        if dry_run:
            def dry_dedupe() -> StageResult:
                if action == "stage":
                    return self._dry(dedupe_name, planner.plan_stage())
                plan = planner.plan_stage()
                where = "永久删除（不可恢复）" if action == "delete" else "移入回收站"
                return StageResult(
                    dedupe_name,
                    f"预演：将把 {len(plan.items):,} 个字节完全一致的副本{where}，"
                    "保留的一套不动")
            

            steps = [
                ("扫描", lambda: self.scan()),
                ("去重", lambda: self.dedupe()),
                (dedupe_name, dry_dedupe),
                ("实况配对", lambda: self.pair(visual=visual)),
                ("实况归位", lambda: self._dry("实况归位",
                                             planner.plan_live(confirmed_only=False))),
                ("分类", lambda: self.classify(use_vision=use_vision)),
                ("视频分类", lambda: self.videos(use_vision=use_vision)),
                ("分类归位", lambda: self._dry("分类归位", planner.plan_labels())),
                ("视频归位", lambda: self._dry("视频归位", planner.plan_videos())),
            ]
        else:
            steps = [
                ("扫描", lambda: self.scan()),
                ("去重", lambda: self.dedupe()),
                (dedupe_name, lambda: self.step_dedupe()),
                ("实况配对", lambda: self.pair(visual=visual)),
                ("实况归位", lambda: self.step_live(True, include_strong)),
                ("分类", lambda: self.classify(use_vision=use_vision)),
                ("视频分类", lambda: self.videos(use_vision=use_vision)),
                ("分类归位", lambda: self.step_classify()),
            ]
        for name, fn in steps:
            if self.stopped():
                out.stopped = True
                break
            t0 = time.time()
            self.on_stage(name, "开始")
            try:
                r = fn()
                r.seconds = r.seconds or time.time() - t0
            except Exception as e:
                self.log.exception("流程 %s 失败", name)
                r = StageResult(name, f"失败：{e}", ok=False, seconds=time.time() - t0)
            out.stages.append(r)
            self.on_stage(name, "完成" if r.ok else "有问题")
            if not r.ok and "失败" in r.text:
                break
        self.db.set_meta("last_run", now_str())
        return out

    # ---------------------------------------------------------------- 预览
    def preview_names(self, limit: int = 8) -> list[str]:
        """改模板时给界面看的真实改名示例。"""
        rows = self.db.q("SELECT * FROM files WHERE status='ok' LIMIT ?", (limit,))
        out = []
        for row in rows:
            ctx = naming.build_context(row, self.cfg.label_dirs.get("selfshot", "拍摄文件"))
            out.append(naming.safe_filename(naming.render(self.cfg.template_other, ctx),
                                            row["ext"] or ""))
        return out
