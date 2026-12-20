"""读视图与列表查询 Mixin（总览、去重、实况、照片、视频、历史与设置）。"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

from .. import naming, vision
from ..analysis import classify, dedupe, livepair, vidclass
from ..config import (
    LABEL_LIVE, LABEL_MEME, LABEL_SCREENSHOT, LABEL_SELF, LABEL_UNCONFIRMED,
    LABEL_WEB, VIDEO_LABEL_NAMES, VIDEO_LABEL_ORDER,
)
from ..executor import Executor
from ..media import thumbs
from ..paths import app_data_dir, dir_size, drive_of, human_size, thumbs_dir
from ..planner import active_live_photo_ids, active_live_video_ids, plan_label_counts
from ..version import APP_NAME, APP_VERSION
from .helpers import (
    BATCH_KIND_NAMES, BATCH_STATUS_NAMES, PHOTO_LABEL_NAMES, TIME_SRC_NAMES,
    _fmt_dur, _fmt_epoch, _keeper_reason, _row_meta,
)


class QueryMixin:
    def get_overview(self) -> dict[str, Any]:
        db, cfg = self.db, self.cfg
        dup_rows = db.q(
            "SELECT f.kind, g.id AS gid, f.size FROM dup_members m "
            "JOIN files f ON f.id=m.file_id JOIN dup_groups g ON g.id=m.group_id "
            "WHERE f.id!=g.keeper_id AND f.status='ok' AND COALESCE(f.placed,0)=0"
        )
        dup_groups, dup_photo, dup_video = set(), set(), set()
        dup_bytes = 0
        for r in dup_rows:
            dup_groups.add(r["gid"])
            (dup_video if r["kind"] == "video" else dup_photo).add(r["gid"])
            dup_bytes += int(r["size"] or 0)

        # 单次 JOIN 聚合 live_pairs 统计，取代原先 5 次独立子查询扫描
        lp_agg = db.q1(
            "SELECT "
            "SUM(CASE WHEN lp.decision='pending' AND lp.tier IN (?,?) AND p.id IS NOT NULL "
            "    AND (lp.video_id IS NULL OR v.id IS NOT NULL) THEN 1 ELSE 0 END) AS c_certain, "
            "SUM(CASE WHEN lp.decision='pending' AND lp.tier IN (?,?,?) AND p.id IS NOT NULL "
            "    AND (lp.video_id IS NULL OR v.id IS NOT NULL) THEN 1 ELSE 0 END) AS c_need, "
            "SUM(CASE WHEN lp.decision='confirmed' AND p.id IS NOT NULL "
            "    AND (lp.video_id IS NULL OR v.id IS NOT NULL) THEN 1 ELSE 0 END) AS c_confirmed, "
            "SUM(CASE WHEN lp.decision='moved' THEN 1 ELSE 0 END) AS c_moved, "
            "SUM(CASE WHEN p.id IS NOT NULL AND (lp.video_id IS NULL OR v.id IS NOT NULL) "
            "    AND ((lp.decision='pending' AND lp.tier=?) OR (lp.decision='confirmed' AND lp.video_id IS NULL)) "
            "    THEN 1 ELSE 0 END) AS c_single_ready "
            "FROM live_pairs lp "
            "LEFT JOIN files p ON p.id=lp.photo_id AND p.status='ok' AND COALESCE(p.placed,0)=0 "
            "LEFT JOIN files v ON v.id=lp.video_id AND v.status='ok' AND COALESCE(v.placed,0)=0",
            (
                livepair.TIER_CERTAIN, livepair.TIER_SINGLE,
                livepair.TIER_STRONG, livepair.TIER_POSSIBLE, livepair.TIER_CONFLICT,
                livepair.TIER_SINGLE,
            ),
        )
        live_certain = int((lp_agg["c_certain"] if lp_agg else 0) or 0)
        live_need = int((lp_agg["c_need"] if lp_agg else 0) or 0)
        live_confirmed = int((lp_agg["c_confirmed"] if lp_agg else 0) or 0)
        live_moved = int((lp_agg["c_moved"] if lp_agg else 0) or 0)
        live_single_ready = int((lp_agg["c_single_ready"] if lp_agg else 0) or 0)
        live_pending = live_certain + live_need

        pcounts = plan_label_counts(db)
        photo_wait = pcounts.get(LABEL_UNCONFIRMED, 0)
        photo_ready = sum(v for k, v in pcounts.items() if k != LABEL_UNCONFIRMED)
        in_live_p = active_live_photo_ids(db)

        # 单次扫描 files 表汇总所有计数，替代原先 4 次全表 COUNT
        f_agg = db.q1(
            "SELECT "
            "SUM(CASE WHEN kind='photo' AND status='ok' AND COALESCE(placed,0)=0 THEN 1 ELSE 0 END) AS photo_unplaced, "
            "SUM(CASE WHEN COALESCE(placed,0)=1 THEN 1 ELSE 0 END) AS placed_total, "
            "SUM(CASE WHEN kind IN ('photo','video') AND status IN ('ok','deleted') THEN 1 ELSE 0 END) AS total_files, "
            "SUM(CASE WHEN status IN ('corrupt','unreadable','missing') THEN 1 ELSE 0 END) AS failed_files "
            "FROM files"
        )
        photo_all_unplaced = int((f_agg["photo_unplaced"] if f_agg else 0) or 0)
        placed_total = int((f_agg["placed_total"] if f_agg else 0) or 0)
        total_files = int((f_agg["total_files"] if f_agg else 0) or 0)
        failed_files = int((f_agg["failed_files"] if f_agg else 0) or 0)

        photo_non_live = max(0, photo_all_unplaced - len(in_live_p))
        photo_unlabeled = max(0, photo_non_live - photo_ready - photo_wait)
        photo_wait_total = photo_wait + photo_unlabeled

        unpaired_vids = vidclass.unpaired_videos(db)
        vstats = vidclass.label_stats(db)
        video_ready = sum(vstats.values())
        video_total = len(unpaired_vids)
        video_wait = max(0, video_total - video_ready)

        ready_files = photo_ready + video_ready + (live_certain + live_confirmed) * 2 - live_single_ready
        remaining_files = max(0, total_files - placed_total)
        wait_files = max(0, remaining_files - ready_files)

        free_bytes = 0
        if cfg.target and self.drive_reachable(cfg.target):
            try:
                free_bytes = shutil.disk_usage(cfg.target).free
            except OSError:
                free_bytes = 0

        can_undo, undo_reason = Executor(db, cfg).can_undo()
        unfinished = Executor.unfinished(db)

        def _source_online(src_path: str) -> bool:
            if not src_path or not self.drive_reachable(src_path):
                return False
            try:
                return os.path.isdir(src_path)
            except OSError:
                return False

        sources = [
            {**s, "online": _source_online(s.get("path", ""))}
            for s in cfg.sources
        ]

        return {
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
            "cache_epoch": self._ensure_cache_epoch(),
            "sources": sources,
            "photo_categories": cfg.photo_categories,
            "target": cfg.target,
            "target_free": free_bytes,
            "target_free_text": human_size(free_bytes) if free_bytes else "",
            "dup_action": cfg.get("dup_action", "recycle"),
            "last_run": db.get_meta("last_run") or "",
            "progress": {
                "total": total_files,
                "placed": placed_total,
                "ready": min(ready_files, remaining_files),
                "wait": wait_files,
                "remaining": remaining_files,
                "failed": failed_files,
                "pct": int(placed_total * 100 // total_files) if total_files else 0,
            },
            "modules": {
                "dups": {
                    "groups": len(dup_groups),
                    "photo_groups": len(dup_photo),
                    "video_groups": len(dup_video),
                    "copies": len(dup_rows),
                    "bytes": dup_bytes,
                    "bytes_text": human_size(dup_bytes) if dup_bytes else "0 B",
                },
                "live": {
                    "pending": live_pending,
                    "certain": live_certain,
                    "need": live_need,
                    "confirmed": live_confirmed,
                    "moved": live_moved,
                    "ready": live_certain + live_confirmed,
                },
                "photos": {
                    "total": photo_non_live,
                    "ready": photo_ready,
                    "wait": photo_wait_total,
                    "by_label": pcounts,
                },
                "videos": {
                    "total": video_total,
                    "ready": video_ready,
                    "wait": video_wait,
                    "by_label": vstats,
                },
            },
            "ollama": self.ollama_status(),
            "can_undo": can_undo,
            "undo_reason": undo_reason,
            "unfinished": unfinished,
        }

    # ---------------------------------------------------------------- 重复文件
    def get_dups(self, kind: str = "all", q: str = "", sort: str = "size",
                 page: int = 1, page_size: int = 40) -> dict[str, Any]:
        db = self.db
        target_drive = drive_of(self.cfg.target) if self.cfg.target else ""
        rows = db.q(
            "SELECT f.*, g.id AS gid, g.kind AS gkind, g.sha256 AS gsha, g.keeper_id "
            "FROM dup_members m JOIN files f ON f.id=m.file_id "
            "JOIN dup_groups g ON g.id=m.group_id "
            "WHERE f.status='ok' AND COALESCE(f.placed,0)=0 "
            "ORDER BY g.id, f.id"
        )
        by_gid: dict[int, dict[str, Any]] = {}
        for r in rows:
            gid = r["gid"]
            g = by_gid.setdefault(gid, {
                "id": gid,
                "kind": r["gkind"] or r["kind"] or "photo",
                "sha": (r["gsha"] or "")[:8],
                "sha256": r["gsha"] or "",
                "keeper_id": r["keeper_id"],
                "raw": [],
            })
            g["raw"].append(r)

        groups = []
        counts = {"all": 0, "photo": 0, "video": 0}
        kw = q.strip().lower()
        for g in by_gid.values():
            if len(g["raw"]) < 2:
                continue
            keeper = next((x for x in g["raw"] if x["id"] == g["keeper_id"]), g["raw"][0])
            g["keeper_id"] = keeper["id"]
            other_sample = next((x for x in g["raw"] if x["id"] != keeper["id"]), keeper)
            reason = _keeper_reason(keeper, other_sample, target_drive)

            counts["all"] += 1
            if g["kind"] == "video":
                counts["video"] += 1
            else:
                counts["photo"] += 1

            if kind in ("photo", "video") and g["kind"] != kind:
                continue
            if kw and not any(
                kw in (x["name"] or "").lower() or kw in (x["path"] or "").lower()
                for x in g["raw"]
            ):
                continue

            reclaim = sum(int(x["size"] or 0) for x in g["raw"] if x["id"] != keeper["id"])
            items = []
            for x in g["raw"]:
                m = _row_meta(x)
                m["is_keeper"] = (x["id"] == keeper["id"])
                m["reason"] = reason if m["is_keeper"] else ""
                items.append(m)
            # 保留者排在第一个，方便左右并排一眼看清
            items.sort(key=lambda it: (0 if it["is_keeper"] else 1, it["id"]))
            groups.append({
                "id": g["id"],
                "kind": g["kind"],
                "sha": g["sha"],
                "sha256": g["sha256"],
                "keeper_id": g["keeper_id"],
                "size": int(keeper["size"] or 0),
                "size_text": human_size(keeper["size"] or 0),
                "reclaim_bytes": reclaim,
                "reclaim_text": human_size(reclaim),
                "copy_count": len(items) - 1,
                "items": items,
            })

        if sort == "name":
            groups.sort(key=lambda g: g["items"][0]["name"].casefold())
        else:
            groups.sort(key=lambda g: (-g["reclaim_bytes"], g["id"]))

        all_ids = [g["id"] for g in groups]
        total = len(groups)
        page_size = max(1, min(200, page_size))
        max_page = max(1, (total + page_size - 1) // page_size)
        page = max(1, min(page, max_page))
        start = (page - 1) * page_size
        return {
            "counts": counts,
            "total": total,
            "page": page,
            "page_size": page_size,
            "all_ids": all_ids,
            "dup_action": self.cfg.get("dup_action", "recycle"),
            "groups": groups[start:start + page_size],
        }

    def dup_file_ids_for_groups(self, group_ids: list[int]) -> list[int]:
        if not group_ids:
            return []
        out: list[int] = []
        for i in range(0, len(group_ids), 500):
            chunk = group_ids[i:i + 500]
            q = ",".join("?" for _ in chunk)
            rows = self.db.q(
                f"SELECT f.id FROM dup_members m JOIN files f ON f.id=m.file_id "
                f"JOIN dup_groups g ON g.id=m.group_id "
                f"WHERE g.id IN ({q}) AND f.id!=g.keeper_id "
                "AND f.status='ok' AND COALESCE(f.placed,0)=0",
                tuple(chunk),
            )
            out.extend(r["id"] for r in rows)
        return out

    # ---------------------------------------------------------------- 动态照片
    def get_live(self, tier: str = "certain", q: str = "",
                 page: int = 1, page_size: int = 50) -> dict[str, Any]:
        db = self.db
        tier_map = {
            "certain": (livepair.TIER_CERTAIN, livepair.TIER_SINGLE),
            "strong": (livepair.TIER_STRONG,),
            "possible": (livepair.TIER_POSSIBLE,),
            "conflict": (livepair.TIER_CONFLICT,),
        }
        # 单次 JOIN GROUP BY 统计各档数量，取代 4 次相关子查询
        cnt_rows = db.q(
            "SELECT lp.tier, COUNT(*) AS cnt "
            "FROM live_pairs lp "
            "JOIN files p ON p.id=lp.photo_id AND p.status='ok' AND COALESCE(p.placed,0)=0 "
            "LEFT JOIN files v ON v.id=lp.video_id AND v.status='ok' AND COALESCE(v.placed,0)=0 "
            "WHERE lp.decision IN ('pending','confirmed') "
            "AND (lp.video_id IS NULL OR v.id IS NOT NULL) "
            "GROUP BY lp.tier"
        )
        raw_cnt = {r["tier"]: int(r["cnt"] or 0) for r in cnt_rows}
        counts = {
            k: sum(raw_cnt.get(t, 0) for t in ts)
            for k, ts in tier_map.items()
        }

        wanted_tiers = tier_map.get(tier, tier_map["certain"])
        qq = ",".join("?" for _ in wanted_tiers)
        # 单次 JOIN 取出配对 + 照片 + 视频，彻底消灭 2*N 次 N+1 查询
        rows = db.q(
            "SELECT lp.id AS lp_id, lp.tier AS lp_tier, lp.score AS lp_score, "
            "lp.decision AS lp_decision, lp.evidence AS lp_evidence, lp.video_id AS lp_video_id, "
            "p.id AS p_id, p.name AS p_name, p.path AS p_path, p.dir AS p_dir, p.ext AS p_ext, "
            "p.kind AS p_kind, p.size AS p_size, p.mtime AS p_mtime, p.ctime AS p_ctime, "
            "p.width AS p_width, p.height AS p_height, p.duration AS p_duration, "
            "p.taken_at AS p_taken_at, p.taken_src AS p_taken_src, p.tz_offset AS p_tz_offset, p.device AS p_device, "
            "p.make AS p_make, p.model AS p_model, p.sha256 AS p_sha256, p.source_root AS p_source_root, "
            "p.status AS p_status, p.note AS p_note, "
            "p.disk AS p_disk, p.apple_id AS p_apple_id, p.micro_id AS p_micro_id, "
            "p.motion_offset AS p_motion_offset, p.motion_length AS p_motion_length, "
            "v.id AS v_id, v.name AS v_name, v.path AS v_path, v.dir AS v_dir, v.ext AS v_ext, "
            "v.kind AS v_kind, v.size AS v_size, v.mtime AS v_mtime, v.ctime AS v_ctime, "
            "v.width AS v_width, v.height AS v_height, v.duration AS v_duration, "
            "v.taken_at AS v_taken_at, v.taken_src AS v_taken_src, v.tz_offset AS v_tz_offset, v.device AS v_device, "
            "v.make AS v_make, v.model AS v_model, v.sha256 AS v_sha256, v.source_root AS v_source_root, "
            "v.status AS v_status, v.note AS v_note, "
            "v.disk AS v_disk, v.apple_id AS v_apple_id, v.micro_id AS v_micro_id, "
            "v.motion_offset AS v_motion_offset, v.motion_length AS v_motion_length "
            "FROM live_pairs lp "
            "JOIN files p ON p.id=lp.photo_id AND p.status='ok' AND COALESCE(p.placed,0)=0 "
            "LEFT JOIN files v ON v.id=lp.video_id AND v.status='ok' AND COALESCE(v.placed,0)=0 "
            f"WHERE lp.tier IN ({qq}) AND lp.decision IN ('pending','confirmed') "
            "AND (lp.video_id IS NULL OR v.id IS NOT NULL) "
            "ORDER BY lp.score DESC, lp.id",
            wanted_tiers,
        )
        kw = q.strip().lower()
        if kw:
            matched = [
                r for r in rows
                if kw in f"{r['p_name'] or ''} {r['p_path'] or ''} {r['v_name'] or ''}".lower()
            ]
        else:
            matched = rows

        total = len(matched)
        all_ids = [r["lp_id"] for r in matched]
        page_size = max(1, min(200, page_size))
        max_page = max(1, (total + page_size - 1) // page_size)
        page = max(1, min(page, max_page))
        start = (page - 1) * page_size
        live_dir_name = self.cfg.label_dirs.get(LABEL_LIVE, "实况")
        tpl_live = self.cfg.template_live

        def _build_live_item(r) -> dict[str, Any]:
            photo = {
                "id": r["p_id"], "name": r["p_name"], "path": r["p_path"], "dir": r["p_dir"],
                "ext": r["p_ext"], "kind": r["p_kind"], "size": r["p_size"],
                "mtime": r["p_mtime"], "ctime": r["p_ctime"], "width": r["p_width"],
                "height": r["p_height"], "duration": r["p_duration"],
                "taken_at": r["p_taken_at"], "taken_src": r["p_taken_src"], "tz_offset": r["p_tz_offset"],
                "device": r["p_device"], "make": r["p_make"], "model": r["p_model"],
                "sha256": r["p_sha256"], "source_root": r["p_source_root"],
                "status": r["p_status"], "note": r["p_note"],
                "disk": r["p_disk"], "apple_id": r["p_apple_id"],
                "micro_id": r["p_micro_id"], "motion_offset": r["p_motion_offset"],
                "motion_length": r["p_motion_length"],
            }
            video = None
            if r["v_id"] is not None:
                video = {
                    "id": r["v_id"], "name": r["v_name"], "path": r["v_path"], "dir": r["v_dir"],
                    "ext": r["v_ext"], "kind": r["v_kind"], "size": r["v_size"],
                    "mtime": r["v_mtime"], "ctime": r["v_ctime"], "width": r["v_width"],
                    "height": r["v_height"], "duration": r["v_duration"],
                    "taken_at": r["v_taken_at"], "taken_src": r["v_taken_src"], "tz_offset": r["v_tz_offset"],
                    "device": r["v_device"], "make": r["v_make"], "model": r["v_model"],
                    "sha256": r["v_sha256"], "source_root": r["v_source_root"],
                    "status": r["v_status"], "note": r["v_note"],
                    "disk": r["v_disk"], "apple_id": r["v_apple_id"],
                    "micro_id": r["v_micro_id"], "motion_offset": r["v_motion_offset"],
                    "motion_length": r["v_motion_length"],
                }
            try:
                ev = json.loads(r["lp_evidence"] or "[]")
            except Exception:
                ev = []
            ctx = naming.build_context(photo, live_dir_name)
            stem = naming.render(tpl_live, ctx)
            yr = naming.year_of(photo)
            return {
                "id": r["lp_id"],
                "tier": r["lp_tier"],
                "score": int(r["lp_score"] or 0),
                "decision": r["lp_decision"],
                "evidence": ev,
                "photo": _row_meta(photo),
                "video": _row_meta(video) if video else None,
                "is_single": video is None,
                "preview_dst": f"实况\\{yr}\\{stem}{photo['ext']}",
            }

        folded = int(db.get_meta("last_folded", "0") or 0)
        if tier == "conflict":
            all_built = [_build_live_item(r) for r in matched]
            page_items = all_built[start:start + page_size]
            conflict_groups = self._build_conflict_groups(all_built)
        else:
            page_items = [_build_live_item(r) for r in matched[start:start + page_size]]
            conflict_groups = []
        return {
            "counts": counts,
            "total": total,
            "page": page,
            "page_size": page_size,
            "all_ids": all_ids,
            "folded": folded,
            "items": page_items,
            "conflict_groups": conflict_groups,
        }

    @staticmethod
    def _annotate_live_candidates(cands: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
        """按分辨率（像素总数）优先、文件体积次之排序，并为候选打上高亮推荐 / 降质警示标签。"""
        ranked = [dict(c) for c in cands]
        ranked.sort(
            key=lambda x: (
                -(int(x.get("width") or 0) * int(x.get("height") or 0)),
                -int(x.get("size") or 0),
                int(x.get("id") or 0),
            )
        )
        if not ranked:
            return ranked
        if len(ranked) == 1:
            ranked[0]["is_recommended"] = True
            ranked[0]["quality_badge"] = ""
            ranked[0]["quality_level"] = "single"
            return ranked

        best = ranked[0]
        second = ranked[1]
        best_px = int(best.get("width") or 0) * int(best.get("height") or 0)
        sec_px = int(second.get("width") or 0) * int(second.get("height") or 0)
        best_sz = int(best.get("size") or 0)
        sec_sz = int(second.get("size") or 0)

        best["is_recommended"] = True
        best["quality_level"] = "best"
        if best_px > 0 and sec_px > 0 and best_px > sec_px:
            best["quality_badge"] = "推荐 · 最高分辨率"
        elif best_sz > sec_sz and best_sz > 0:
            best["quality_badge"] = "推荐 · 原图大体积" if kind == "photo" else "推荐 · 高码率大体积"
        else:
            best["quality_badge"] = "推荐优先"

        for cand in ranked[1:]:
            cand["is_recommended"] = False
            c_px = int(cand.get("width") or 0) * int(cand.get("height") or 0)
            c_sz = int(cand.get("size") or 0)
            if best_px > 0 and c_px > 0 and c_px < best_px:
                pct = max(1, round(c_px * 100 / best_px))
                cand["quality_badge"] = (
                    f"缩放小图 · 像素仅 {pct}%" if kind == "photo" else f"较低清晰度 · 像素仅 {pct}%"
                )
                cand["quality_level"] = "warn"
            elif best_sz > 0 and c_sz < best_sz * 0.85:
                pct = max(1, round(c_sz * 100 / best_sz))
                cand["quality_badge"] = f"压缩/较小版本 · 体积 {pct}%"
                cand["quality_level"] = "warn"
            else:
                cand["quality_badge"] = "同画质备选"
                cand["quality_level"] = "neutral"
        return ranked

    def _build_conflict_groups(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """将共享同一照片、同一视频或同一苹果实况编号的冲突记录聚合成「冲突大组」，支持自由交叉匹配。"""
        if not items:
            return []
        n = len(items)
        parent = list(range(n))

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        by_photo: dict[int, int] = {}
        by_video: dict[int, int] = {}
        by_aid: dict[str, int] = {}
        for idx, it in enumerate(items):
            pid = it["photo"]["id"]
            if pid in by_photo:
                union(idx, by_photo[pid])
            else:
                by_photo[pid] = idx

            if it["video"]:
                vid = it["video"]["id"]
                if vid in by_video:
                    union(idx, by_video[vid])
                else:
                    by_video[vid] = idx

            for fmeta in (it["photo"], it["video"]):
                if not fmeta:
                    continue
                aid = (fmeta.get("apple_id") or "").strip()
                if aid and aid != "—":
                    if aid in by_aid:
                        union(idx, by_aid[aid])
                    else:
                        by_aid[aid] = idx

        buckets: dict[int, list[dict[str, Any]]] = {}
        for idx, it in enumerate(items):
            buckets.setdefault(find(idx), []).append(it)

        groups: list[dict[str, Any]] = []
        for grp_items in buckets.values():
            photos_map: dict[int, dict[str, Any]] = {}
            videos_map: dict[int, dict[str, Any]] = {}
            existing_pairs: dict[str, dict[str, Any]] = {}
            preview_dst_by_photo: dict[str, str] = {}
            aids: set[str] = set()
            pair_ids: list[int] = []

            for it in grp_items:
                pair_ids.append(it["id"])
                p = it["photo"]
                v = it["video"]
                photos_map[p["id"]] = p
                preview_dst_by_photo[str(p["id"])] = it["preview_dst"]
                p_aid = (p.get("apple_id") or "").strip()
                if p_aid and p_aid != "—":
                    aids.add(p_aid)
                if v:
                    videos_map[v["id"]] = v
                    v_aid = (v.get("apple_id") or "").strip()
                    if v_aid and v_aid != "—":
                        aids.add(v_aid)
                    existing_pairs[f"{p['id']}-{v['id']}"] = {
                        "id": it["id"],
                        "score": it["score"],
                        "evidence": it["evidence"],
                    }

            photos_ranked = self._annotate_live_candidates(list(photos_map.values()), "photo")
            videos_ranked = self._annotate_live_candidates(list(videos_map.values()), "video")
            if not photos_ranked or not videos_ranked:
                continue

            aid_short = sorted(aids)[0][:8] if aids else ""
            np_cnt, nv_cnt = len(photos_ranked), len(videos_ranked)
            if aid_short:
                if np_cnt > 1 and nv_cnt > 1:
                    reason = f"同苹果编号 {aid_short} · {np_cnt} 张照片 × {nv_cnt} 个视频（可自由交叉选最佳组合）"
                elif np_cnt > 1:
                    reason = f"同苹果编号 {aid_short} · {np_cnt} 个不同画质/版本照片竞争同一视频"
                else:
                    reason = f"同苹果编号 {aid_short} · {nv_cnt} 个不同画质/码率视频竞争同一照片"
            else:
                reason = f"候选打分/画面接近 · {np_cnt} 张照片 × {nv_cnt} 个视频，请左右各选正确文件"

            min_pid = min(pair_ids)
            groups.append({
                "group_key": f"cg-{min_pid}",
                "min_pair_id": min_pid,
                "apple_id": aid_short,
                "reason": reason,
                "pair_ids": sorted(pair_ids),
                "photos": photos_ranked,
                "videos": videos_ranked,
                "default_photo_id": photos_ranked[0]["id"],
                "default_video_id": videos_ranked[0]["id"],
                "existing_pairs": existing_pairs,
                "preview_dst_by_photo": preview_dst_by_photo,
                "can_cross": (np_cnt > 1 and nv_cnt > 1),
            })

        groups.sort(key=lambda g: (0 if g["apple_id"] else 1, g["min_pair_id"]))
        return groups

    # ---------------------------------------------------------------- 照片分类
    def get_photos(self, cat: str = "unconfirmed", q: str = "", sort: str = "taken",
                   order: str = "desc", batch_only: bool = False,
                   year: str = "", device: str = "", ext: str = "",
                   page: int = 1, page_size: int = 60) -> dict[str, Any]:
        db = self.db
        in_live = active_live_photo_ids(db)
        rows = db.q(
            "SELECT f.*, l.label AS l_label, l.confidence AS l_conf, "
            "l.source AS l_source, l.evidence AS l_ev, l.engine AS l_engine "
            "FROM files f LEFT JOIN labels l ON l.file_id=f.id "
            "WHERE f.status='ok' AND COALESCE(f.placed,0)=0 AND f.kind='photo' "
            "ORDER BY f.id"
        )

        categories = self.cfg.photo_categories
        label_names = self.cfg.photo_label_names()
        counts: dict[str, int] = {LABEL_UNCONFIRMED: 0, "all": 0}
        for c in categories:
            counts[c["key"]] = 0
        batch_set = set(self.tasks.snapshot()["ai"]["last_batch_ids"]) if batch_only else None
        kw = q.strip().lower()
        year_f = (year or "").strip()
        dev_f = (device or "").strip().lower()
        ext_f = (ext or "").strip().lower()
        if ext_f and not ext_f.startswith("."):
            ext_f = "." + ext_f

        year_counts: dict[str, int] = {}
        device_counts: dict[str, int] = {}
        ext_counts: dict[str, int] = {}
        matched_rows: list[tuple[Any, str, str]] = []

        # 仅用轻量字段筛选与排序，延迟到当前页再构造完整 _row_meta()，5 万张图翻页省 95% CPU
        for r in rows:
            fid = r["id"]
            if fid in in_live:
                continue
            lab = r["l_label"] or LABEL_UNCONFIRMED
            if lab not in counts:
                lab = LABEL_UNCONFIRMED
            counts["all"] += 1
            counts[lab] += 1

            if batch_set is not None:
                if fid not in batch_set:
                    continue
            elif cat != "all" and lab != cat:
                continue

            taken_raw = r["taken_at"] or ""
            yr = taken_raw[:4] if len(taken_raw) >= 4 and taken_raw[:4].isdigit() else ""
            if yr:
                year_counts[yr] = year_counts.get(yr, 0) + 1
            dev_raw = (r["device"] or "").strip()
            if dev_raw:
                device_counts[dev_raw] = device_counts.get(dev_raw, 0) + 1
            ext_raw = (r["ext"] or "").strip().lower()
            if ext_raw:
                ext_counts[ext_raw] = ext_counts.get(ext_raw, 0) + 1

            if year_f and yr != year_f:
                continue
            if dev_f and dev_raw.lower() != dev_f:
                continue
            if ext_f and ext_raw != ext_f:
                continue

            ev = r["l_ev"] or ("尚未分析，可点 AI 识别或手动改类" if not r["l_label"] else "")
            if kw:
                hay = f"{r['name']} {r['path']} {ev} {dev_raw}".lower()
                if kw not in hay:
                    continue

            matched_rows.append((r, lab, ev))

        rev = (order.lower() != "asc")
        label_ord = {c["key"]: idx for idx, c in enumerate(categories, 1)}
        label_ord[LABEL_UNCONFIRMED] = len(categories) + 1
        if sort == "size":
            matched_rows.sort(key=lambda x: int(x[0]["size"] or 0), reverse=rev)
        elif sort == "conf":
            matched_rows.sort(key=lambda x: float(x[0]["l_conf"] or 0.0), reverse=rev)
        elif sort == "name":
            matched_rows.sort(key=lambda x: (x[0]["name"] or "").casefold(), reverse=rev)
        elif sort == "label":
            matched_rows.sort(key=lambda x: (label_ord.get(x[1], 99), (x[0]["name"] or "").casefold()), reverse=rev)
        elif sort == "dims":
            matched_rows.sort(key=lambda x: int(x[0]["width"] or 0) * int(x[0]["height"] or 0), reverse=rev)
        else:
            matched_rows.sort(key=lambda x: (x[0]["taken_at"] or "", x[0]["id"]), reverse=rev)

        cur_engine = self.cfg.get("vision_engine") or vision.DEFAULT_MODEL
        stale = db.scalar(
            "SELECT COUNT(*) FROM labels l JOIN files f ON f.id=l.file_id "
            "WHERE f.status='ok' AND COALESCE(f.placed,0)=0 AND f.kind='photo' "
            "AND l.source!='user' AND l.engine!=?",
            (cur_engine,),
        ) or 0

        total = len(matched_rows)
        all_ids = [x[0]["id"] for x in matched_rows]
        page_size = max(1, min(200, page_size))
        max_page = max(1, (total + page_size - 1) // page_size)
        page = max(1, min(page, max_page))
        start = (page - 1) * page_size

        page_items = []
        for r, lab, ev in matched_rows[start:start + page_size]:
            meta = _row_meta(r)
            meta.update({
                "label": lab,
                "label_name": label_names.get(lab, lab),
                "confidence": float(r["l_conf"] or 0),
                "conf_text": f"{float(r['l_conf']):.2f}" if r["l_conf"] else "—",
                "source": r["l_source"] or "none",
                "evidence": ev,
                "engine": r["l_engine"] or "—",
            })
            page_items.append(meta)

        facets = {
            "years": [
                {"value": k, "count": v}
                for k, v in sorted(year_counts.items(), key=lambda kv: kv[0], reverse=True)[:15]
            ],
            "devices": [
                {"value": k, "count": v}
                for k, v in sorted(device_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
            ],
            "exts": [
                {"value": k, "count": v}
                for k, v in sorted(ext_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
            ],
        }

        return {
            "counts": counts,
            "categories": categories,
            "facets": facets,
            "stale": stale,
            "total": total,
            "page": page,
            "page_size": page_size,
            "all_ids": all_ids,
            "items": page_items,
        }

    def get_photo_clusters(self) -> list[dict[str, Any]]:
        in_live = active_live_photo_ids(self.db)
        rows = self.db.q(
            "SELECT f.* FROM files f LEFT JOIN labels l ON l.file_id=f.id "
            "WHERE f.status='ok' AND COALESCE(f.placed,0)=0 AND f.kind='photo' "
            "AND (l.label IS NULL OR (l.label=? AND l.source!='user'))",
            (LABEL_UNCONFIRMED,),
        )
        buckets: dict[tuple[str, str], list] = {}
        for r in rows:
            if r["id"] in in_live:
                continue
            sb = classify._size_bucket(r["width"] or 0, r["height"] or 0)
            key = (os.path.dirname(r["path"]), sb)
            buckets.setdefault(key, []).append(r)

        out = []
        for (dirpath, sb), items in buckets.items():
            sug = classify._suggest(sb)
            out.append({
                "dir": dirpath,
                "folder": os.path.basename(dirpath) or dirpath,
                "size_bucket": sb,
                "count": len(items),
                "file_ids": [x["id"] for x in items],
                "sample_ids": [x["id"] for x in items[:4]],
                "samples": [_row_meta(x) for x in items[:4]],
                "suggestion": sug,
                "suggestion_name": PHOTO_LABEL_NAMES.get(sug, "待确认"),
                "description": classify._describe(dirpath, sb, len(items)),
            })
        out.sort(key=lambda g: -g["count"])
        return out

    # ---------------------------------------------------------------- 视频分类
    def get_videos(self, cat: str = "all", q: str = "", sort: str = "duration",
                   order: str = "desc", page: int = 1, page_size: int = 60) -> dict[str, Any]:
        db = self.db
        labels = {
            r["file_id"]: r for r in db.q(
                "SELECT l.* FROM labels l JOIN files f ON f.id=l.file_id WHERE f.kind='video'"
            )
        }
        unpaired = vidclass.unpaired_videos(db)
        counts: dict[str, int] = {"all": 0, "unlabeled": 0}
        for k in VIDEO_LABEL_ORDER:
            counts[k] = 0

        kw = q.strip().lower()
        matched_vids: list[tuple[Any, Any, str, str]] = []
        for r in unpaired:
            lab_row = labels.get(r["id"])
            lab = lab_row["label"] if (lab_row and lab_row["label"] in VIDEO_LABEL_NAMES) else "unlabeled"
            counts["all"] += 1
            counts[lab] += 1
            if cat != "all" and lab != cat:
                continue
            ev = lab_row["evidence"] if lab_row else "尚未分析"
            if kw and kw not in (r["name"] or "").lower() and kw not in (r["path"] or "").lower():
                continue
            matched_vids.append((r, lab_row, lab, ev))

        rev = (order.lower() != "asc")
        if sort == "size":
            matched_vids.sort(key=lambda x: int(x[0]["size"] or 0), reverse=rev)
        elif sort == "name":
            matched_vids.sort(key=lambda x: (x[0]["name"] or "").casefold(), reverse=rev)
        elif sort == "taken":
            matched_vids.sort(key=lambda x: (x[0]["taken_at"] or "", x[0]["id"]), reverse=rev)
        else:
            matched_vids.sort(key=lambda x: float(x[0]["duration"] or 0.0), reverse=rev)

        total = len(matched_vids)
        all_ids = [x[0]["id"] for x in matched_vids]
        page_size = max(1, min(200, page_size))
        max_page = max(1, (total + page_size - 1) // page_size)
        page = max(1, min(page, max_page))
        start = (page - 1) * page_size
        page_items = []
        for r, lab_row, lab, ev in matched_vids[start:start + page_size]:
            meta = _row_meta(r)
            meta.update({
                "label": lab,
                "label_name": VIDEO_LABEL_NAMES.get(lab, "未分析"),
                "confidence": float(lab_row["confidence"] or 0) if lab_row else 0.0,
                "source": lab_row["source"] if lab_row else "none",
                "evidence": ev,
                "engine": lab_row["engine"] if lab_row else "—",
            })
            page_items.append(meta)
        return {
            "counts": counts,
            "total": total,
            "page": page,
            "page_size": page_size,
            "all_ids": all_ids,
            "items": page_items,
        }

    # ---------------------------------------------------------------- 搬动历史
    def get_history(self) -> dict[str, Any]:
        db, cfg = self.db, self.cfg
        rows = db.q("SELECT * FROM batches ORDER BY id DESC LIMIT 50")
        ex = Executor(db, cfg)
        can_undo, undo_reason = ex.can_undo()

        # 单次 GROUP BY 聚合所有批次的 journal 统计，取代 50×3=150 次 N+1 查询
        bids = [r["id"] for r in rows]
        j_stats: dict[int, tuple[int, int, int]] = {}
        if bids:
            qq = ",".join("?" for _ in bids)
            for jr in db.q(
                "SELECT batch_id, "
                "SUM(CASE WHEN state='done' THEN 1 ELSE 0 END) AS done_cnt, "
                "SUM(CASE WHEN state='reverted' THEN 1 ELSE 0 END) AS rev_cnt, "
                "COUNT(DISTINCT grp) AS grp_cnt "
                f"FROM journal WHERE batch_id IN ({qq}) GROUP BY batch_id",
                tuple(bids),
            ):
                j_stats[jr["batch_id"]] = (
                    int(jr["done_cnt"] or 0),
                    int(jr["rev_cnt"] or 0),
                    int(jr["grp_cnt"] or 0),
                )

        batches = []
        for r in rows:
            bid = r["id"]
            b_can_undo, b_undo_reason = ex.can_undo_batch(bid)
            done_cnt, rev_cnt, grp_cnt = j_stats.get(bid, (0, 0, 0))
            status = r["status"]
            if status == "done" and rev_cnt > 0 and done_cnt > 0:
                status_name = "部分已撤回"
            else:
                status_name = BATCH_STATUS_NAMES.get(status, status)
            batches.append({
                "id": bid,
                "kind": r["kind"],
                "kind_name": BATCH_KIND_NAMES.get(r["kind"], r["kind"]),
                "status": status,
                "status_name": status_name,
                "total": int(r["total"] or 0),
                "done": int(r["done"] or 0),
                "done_count": done_cnt,
                "reverted_count": rev_cnt,
                "group_count": grp_cnt,
                "failed": int(r["failed"] or 0),
                "note": r["note"] or "",
                "created_at": r["created_at"] or "",
                "finished_at": r["finished_at"] or "",
                "can_undo": b_can_undo,
                "undo_reason": b_undo_reason,
            })

        issues = [
            {"batch_id": r["batch_id"], "src": r["src"], "note": r["note"] or ""}
            for r in db.q(
                "SELECT batch_id, src, note FROM journal WHERE state='failed' "
                "ORDER BY batch_id DESC, seq LIMIT 30"
            )
        ]
        return {
            "batches": batches,
            "unfinished": Executor.unfinished(db),
            "can_undo": can_undo,
            "undo_reason": undo_reason,
            "issues": issues,
        }

    def get_batch_detail(self, batch_id: int) -> dict[str, Any]:
        """展开单个批次的按组（实况成对或单文件）明细，供单组独立撤回。"""
        db, cfg = self.db, self.cfg
        b = db.q1("SELECT * FROM batches WHERE id=?", (batch_id,))
        if not b:
            return {"ok": False, "error": "批次不存在"}
        ex = Executor(db, cfg)
        jrows = db.q(
            "SELECT j.*, f.kind AS fkind, f.width AS fwidth, f.height AS fheight "
            "FROM journal j LEFT JOIN files f ON f.id=j.file_id "
            "WHERE j.batch_id=? ORDER BY j.seq",
            (batch_id,),
        )
        grouped: dict[str, list[Any]] = {}
        order: list[str] = []
        for r in jrows:
            g = r["grp"] or f"row-{r['id']}"
            if g not in grouped:
                grouped[g] = []
                order.append(g)
            grouped[g].append(r)

        groups = []
        for grp in order:
            items = grouped[grp]
            g_can_undo, g_reason = ex.can_undo_group(batch_id, grp)
            states = {it["state"] for it in items}
            if states == {"done"}:
                g_state = "done"
            elif states == {"reverted"}:
                g_state = "reverted"
            elif "done" in states:
                g_state = "partial"
            else:
                g_state = items[0]["state"]

            is_live = grp.startswith("live-")
            files_out = []
            for it in items:
                src_p = it["src"] or ""
                dst_p = it["dst"] or ""
                w = int(it["fwidth"] or 0)
                h = int(it["fheight"] or 0)
                files_out.append({
                    "file_id": it["file_id"],
                    "kind": it["fkind"] or "",
                    "src_name": Path(src_p).name if src_p else "",
                    "dst_name": Path(dst_p).name if dst_p else "",
                    "src": src_p,
                    "dst": dst_p,
                    "size_text": human_size(int(it["size"] or 0)),
                    "dims": f"{w}×{h}" if w else "",
                    "state": it["state"],
                    "note": it["note"] or "",
                })
            if is_live and files_out:
                stem = Path(files_out[0]["dst_name"] or files_out[0]["src_name"]).stem
                title = f"实况 · {stem}（{len(files_out)} 个文件）"
            elif files_out:
                title = files_out[0]["dst_name"] or files_out[0]["src_name"] or grp
            else:
                title = grp
            groups.append({
                "grp": grp,
                "is_live": is_live,
                "title": title,
                "state": g_state,
                "can_undo": g_can_undo,
                "undo_reason": g_reason,
                "files": files_out,
            })

        return {
            "ok": True,
            "batch_id": batch_id,
            "kind": b["kind"],
            "groups": groups,
        }

    # ---------------------------------------------------------------- 设置
    def get_settings(self) -> dict[str, Any]:
        cfg = self.cfg
        ctx = naming.NameContext(
            label=cfg.label_dirs.get(LABEL_SELF, "拍摄文件"),
            taken_at="2024-10-26 16:38:05",
            device="iPhone 17 Pro",
            created="2024-10-26 16:38:05",
            modified="2024-10-26 16:38:05",
            original="IMG_20241026_163805.jpg",
            ext=".jpg",
        )
        sample_live = naming.safe_filename(naming.render(cfg.template_live, ctx), ".jpg")
        sample_other = naming.safe_filename(naming.render(cfg.template_other, ctx), ".jpg")
        from ..ai.openai_compat import mask_api_key

        vision.configure_from_cfg(cfg)
        t_size = thumbs.cache_size()
        engines = [
            {"name": i.name, "display": i.display, "kind": i.kind, "note": i.note}
            for i in vision.discover()
        ]
        raw_key = str(cfg.get("vision_api_key") or "").strip()
        cats = cfg.photo_categories
        enabled_count = sum(1 for c in cats if c.get("enabled", True))
        return {
            "sources": cfg.sources,
            "target": cfg.target,
            "dup_action": cfg.get("dup_action", "recycle"),
            "staging_dir": cfg.staging_dir,
            "template_live": cfg.template_live,
            "template_other": cfg.template_other,
            "sample_live": sample_live,
            "sample_other": sample_other,
            "structure": cfg.structure,
            "label_dirs": cfg.label_dirs,
            "photo_categories": cats,
            "warn_over_8_categories": enabled_count > 8,
            "vision_provider": cfg.get("vision_provider") or "ollama",
            "vision_base_url": cfg.get("vision_base_url") or "",
            "vision_api_key_set": bool(raw_key),
            "vision_api_key_masked": mask_api_key(raw_key),
            "vision_engine": cfg.get("vision_engine") or vision.DEFAULT_MODEL,
            "vision_enabled": bool(cfg.get("vision_enabled", True)),
            "ollama_url": cfg.get("ollama_url") or "http://127.0.0.1:11434",
            "engines": engines,
            "ollama": self.ollama_status(),
            "data_dir": str(app_data_dir()),
            "thumbs_bytes": t_size,
            "thumbs_size_text": human_size(t_size),
            "columns_photos": cfg.get("web_cols_photos") or [
                "label_name", "conf_text", "evidence", "dims", "size_text", "device", "taken_at", "folder"
            ],
        }

    def get_categories(self) -> dict[str, Any]:
        cats = self.cfg.photo_categories
        enabled_count = sum(1 for c in cats if c.get("enabled", True))
        return {
            "categories": cats,
            "enabled_count": enabled_count,
            "warn_over_8": enabled_count > 8,
        }

    def get_errors(self, limit: int = 200) -> dict[str, Any]:
        lim = max(1, min(1000, int(limit or 200)))
        total = int(self.db.scalar(
            "SELECT COUNT(*) FROM files WHERE status IN ('corrupt','unreadable','missing')"
        ) or 0)
        rows = self.db.q(
            "SELECT id, name, path, dir, ext, size, kind, status, note, source_root "
            "FROM files WHERE status IN ('corrupt','unreadable','missing') "
            "ORDER BY id DESC LIMIT ?",
            (lim,),
        )
        items = [
            {
                "id": r["id"],
                "name": r["name"],
                "path": r["path"],
                "dir": r["dir"],
                "ext": r["ext"],
                "size": int(r["size"] or 0),
                "size_text": human_size(int(r["size"] or 0)),
                "kind": r["kind"],
                "status": r["status"],
                "note": r["note"] or "",
                "source_root": r["source_root"] or "",
            }
            for r in rows
        ]
        return {"total": total, "items": items}

    # ---------------------------------------------------------------- 历史缓存加载与重新开始
