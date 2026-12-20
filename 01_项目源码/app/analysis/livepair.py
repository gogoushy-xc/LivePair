"""实况配对：把一个照片和一个视频认成一对。

四种路，从硬到软：
1. 设备写的编号，两边一样 —— 这是设备给的，不是我推的
2. 单文件动图，视频就在照片文件里 —— 文件里实打实存在
3. 多条证据互相印证，比如画面吻合 + 时间对得上 + 文件名相同
4. 只有一两条弱证据 —— 标成可能，交给人判断

时间上有个坑：照片记的是本地时间，视频规范要求记 UTC，差 8 小时是常态。
所以时间差不设硬门槛，允许整小时偏移，那种情况标成「跨时区」。
"""

from __future__ import annotations

import bisect
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from ..db import Database, now_str
from ..media import hash as ihash

TIER_CERTAIN = "certain"
TIER_STRONG = "strong"
TIER_POSSIBLE = "possible"
TIER_CONFLICT = "conflict"
TIER_SINGLE = "single"

TIER_NAMES = {
    TIER_CERTAIN: "百分百确信",
    TIER_STRONG: "证据充分",
    TIER_POSSIBLE: "可能是一对",
    TIER_CONFLICT: "有冲突",
    TIER_SINGLE: "单文件实况",
}

# 打分权重
W_NAME = 20
W_NAME_FUZZY = 16
W_SAME_DIR = 8
W_TIME_UTC = 22
W_TIME_UTC_NEAR = 16
W_TIME_EXACT = 18
W_TIME_NEAR = 15
W_TIME_TZ_EXACT = 12
W_TIME_TZ = 6
W_SIZE = 8
W_DEVICE = 6
W_DURATION = 7
W_STILL_TIME = 20
W_VISUAL = 40

STRONG_LINE = 70
POSSIBLE_LINE = 45
# 时间和时长像实况（即使被改名且跨目录），只要基础分够 25 或时间窗命中就放进画面比对
VISUAL_MIN_SCORE = 25
VISUAL_MAX_DUR = 10.0
# 跨时间全局画面兜底（Pass 4）：仅对含实况静帧时间点轨的未配对视频生效
PASS4_MAX_DIST = ihash.PASS4_MAX_DIST
PASS4_MIN_MARGIN = ihash.PASS4_MIN_MARGIN
PASS4_STRONG_DIST = 3
PASS4_STRONG_MARGIN = 5

# 只有名字像的时候，视频不能太长
NAME_ONLY_MAX_DUR = 4.0
# 超过 10 秒就不走无编号打分配对了（规则 2.4：超 10 秒只能靠设备编号配）
MAX_DUR = 10.0
MAX_SIZE = 200 * 1024 * 1024


@dataclass
class PairStats:
    certain: int = 0
    strong: int = 0
    possible: int = 0
    conflict: int = 0
    single: int = 0
    unpaired_videos: int = 0
    folded: int = 0          # 同编号下按内容指纹折叠掉的重复副本
    elapsed: float = 0.0
    notes: list = field(default_factory=list)

    def summary(self) -> str:
        extra = f" · 折叠副本 {self.folded:,}" if self.folded else ""
        return (f"确信 {self.certain:,} 组 · 证据充分 {self.strong:,} · "
                f"可能 {self.possible:,} · 冲突 {self.conflict:,} · "
                f"单文件 {self.single:,} · 没配上 {self.unpaired_videos:,}"
                f"{extra}，用时 {self.elapsed:.0f} 秒")


def _content_key(row) -> str:
    """同一份内容的多个副本认成同一个逻辑文件。"""
    if row["sha256"]:
        return "sha256:" + row["sha256"]
    return f"sig:{row['size']}:{int(row['mtime'])}"


def _collapse(items: list, target_drive: str = "") -> tuple[list, int]:
    """按真实内容折叠，返回 (每份内容留一个代表, 折叠掉几个)。无 sha256 撞 (size,mtime) 时先复算真实哈希防误吞。"""
    from .dedupe import pick_keeper, sha256_of
    buckets: dict[str, list] = {}
    for it in items:
        buckets.setdefault(_content_key(it), []).append(it)
    kept: list = []
    folded = 0
    for key, group in buckets.items():
        if len(group) == 1:
            kept.append(group[0])
            continue
        if key.startswith("sha256:"):
            kept.append(pick_keeper(group, target_drive))
            folded += len(group) - 1
            continue
        # 无 sha256 仅撞 (size, mtime)：现场复算真实 SHA-256 细分，读不到则保留各自不折叠
        sub: dict[str, list] = {}
        for idx, it in enumerate(group):
            try:
                digest = sha256_of(it["path"])
            except OSError:
                digest = ""
            sub_k = f"real:{digest}" if digest else f"uniq:{it['id']}:{idx}"
            sub.setdefault(sub_k, []).append(it)
        for sg in sub.values():
            kept.append(pick_keeper(sg, target_drive))
            folded += len(sg) - 1
    return kept, folded


def _parse_dt(s: str) -> datetime | None:
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:19], fmt)
        except ValueError:
            continue
    return None


def time_gap_ts(a_ts: float | None, b_ts: float | None) -> tuple[float, bool]:
    """已经转成时间戳的版本。打分时每个视频要跟几十张照片比，别反复解析字符串。"""
    if a_ts is None or b_ts is None:
        return float("inf"), False
    diff = abs(a_ts - b_ts)
    if diff <= 120:
        return diff, False
    hours = diff / 3600.0
    if abs(hours - round(hours)) < 0.05 and 1 <= round(hours) <= 14:
        return diff, True
    return diff, False


def time_gap(a: str, b: str) -> tuple[float, bool]:
    """两个时间的差。返回 (秒, 是否像时区差)。"""
    da, db_ = _parse_dt(a), _parse_dt(b)
    if not da or not db_:
        return float("inf"), False
    return time_gap_ts(da.timestamp(), db_.timestamp())


_APPLE_EDITED_RE = re.compile(r"^(IMG|DSC|PXL)_[EO](\d+)$", re.IGNORECASE)
_COPY_TAIL_RE = re.compile(r"(?:\s*\(\d+\)|[-_]\d{1,2}|\s+copy)$", re.IGNORECASE)


def _norm_id(raw: str) -> str:
    return (raw or "").strip().upper()


def _stem(name: str) -> str:
    s = os.path.splitext(name)[0]
    for prefix in ("MVIMG_", "mvimg_", "LIVE_", "live_", "LP_", "lp_"):
        if s.startswith(prefix) and len(s) > len(prefix) + 3:
            s = s[len(prefix):]
            break
    m = _APPLE_EDITED_RE.match(s)
    if m:
        s = f"{m.group(1)}_{m.group(2)}"
    changed = True
    while changed:
        changed = False
        for suffix in (
            "_HDR", "_hdr", "_edited", "_EDITED", "_E", "_COVER", "_cover",
            ".MP", "_MP", "_live", "_LIVE", "_motion", "_MOTION",
        ):
            if s.endswith(suffix) and len(s) > len(suffix) + 1:
                s = s[: -len(suffix)]
                changed = True
    return s


def _base_stem(name: str) -> str:
    """在 _stem 基础上再剥掉导出工具常见的副本尾缀（如 (1)、-1）。"""
    s = _stem(name)
    stripped = _COPY_TAIL_RE.sub("", s).strip()
    return stripped if len(stripped) >= 4 else s


def _aspect_ratio(w: int, h: int) -> float:
    if not w or not h:
        return 0.0
    a, b = max(w, h), min(w, h)
    return a / b if b else 0.0


class LivePairer:
    def __init__(self, db: Database, cfg,
                 on_progress: Callable[[int, int, str], None] | None = None,
                 should_stop: Callable[[], bool] | None = None,
                 visual: bool = True):
        self.db = db
        self.cfg = cfg
        self.progress = on_progress or (lambda d, t, n: None)
        self.stopped = should_stop or (lambda: False)
        self.visual = visual
        self._photo_hash: dict[int, int] = {}
        self._photo_rot_hashes: dict[int, list[int]] = {}
        self._photo_crop_hash: dict[tuple[int, int], int] = {}
        self._photo_crop_rot_hashes: dict[tuple[int, int], list[int]] = {}
        self._video_frames: dict[int, list[int]] = {}
        self._ts: dict[int, float | None] = {}
        self._written = 0

    # ---------- 入口 ----------
    def run(self) -> PairStats:
        # 一轮配对能写几千到几万行，逐行 commit 会把进度卡在最后 2% 很久
        with self.db.batch():
            stats = self._run()
        return stats

    def _run(self) -> PairStats:
        t0 = time.time()
        stats = PairStats()

        self.db.x("DELETE FROM live_pairs WHERE decision='pending'")

        # 区分锁粒度：
        # - confirmed / moved / skipped：照片整体离队（confirmed/moved 的视频也离队）
        # - rejected（拆开）：只拉黑 (photo_id, video_id) 这一对，允许照片/视频再去配真正的那一半
        locked_p: set[int] = set()
        locked_v: set[int] = set()
        rejected_pairs: set[tuple[int, int | None]] = set()
        for r in self.db.q(
            "SELECT photo_id,video_id,decision FROM live_pairs WHERE decision!='pending'"
        ):
            dec = r["decision"]
            if dec == "rejected":
                rejected_pairs.add((r["photo_id"], r["video_id"]))
            else:
                if r["photo_id"] is not None:
                    locked_p.add(r["photo_id"])
                if r["video_id"] is not None and dec in ("confirmed", "moved"):
                    locked_v.add(r["video_id"])

        photos = self.db.q(
            "SELECT * FROM files WHERE status='ok' AND COALESCE(placed,0)=0 "
            "AND kind='photo'"
        )
        videos = self.db.q(
            "SELECT * FROM files WHERE status='ok' AND COALESCE(placed,0)=0 "
            "AND kind='video'"
        )
        photos = [p for p in photos if p["id"] not in locked_p]
        videos = [v for v in videos if v["id"] not in locked_v]
        # 时间只解析一次，后面每个视频要跟几十张照片比
        self._ts = {}
        for r in photos:
            dt = _parse_dt(r["taken_at"])
            self._ts[r["id"]] = dt.timestamp() if dt is not None else None
        for r in videos:
            dt = _parse_dt(r["taken_at"])
            self._ts[r["id"]] = dt.timestamp() if dt is not None else None
        if not photos and not videos:
            stats.elapsed = time.time() - t0
            return stats

        used_video: set[int] = set()
        used_photo: set[int] = set()

        # 1. 单文件动图
        for p in photos:
            if self.stopped():
                break
            if p["motion_offset"] and p["motion_offset"] > 0:
                if (p["id"], None) in rejected_pairs:
                    continue
                self._add(p["id"], None, TIER_SINGLE, 100,
                          [{"k": "视频就在这个文件里", "ok": True, "w": 100}])
                used_photo.add(p["id"])
                stats.single += 1

        # 2. 设备编号配对（忽略大小写与前后空白）
        by_id_photo: dict[str, list] = {}
        by_id_video: dict[str, list] = {}
        for p in photos:
            if p["apple_id"]:
                by_id_photo.setdefault(_norm_id(p["apple_id"]), []).append(p)
            elif p["micro_id"]:
                by_id_photo.setdefault(_norm_id(p["micro_id"]), []).append(p)
        for v in videos:
            if v["apple_id"]:
                by_id_video.setdefault(_norm_id(v["apple_id"]), []).append(v)

        from ..paths import drive_of
        target_drive = drive_of(self.cfg.target) if self.cfg.target else ""

        for key, plist in by_id_photo.items():
            if self.stopped():
                break
            vlist = by_id_video.get(key) or []
            if not vlist:
                continue
            all_p = [x for x in plist if x["id"] not in used_photo]
            all_v = [x for x in vlist if x["id"] not in used_video]
            if not all_p or not all_v:
                continue

            # 同一个编号下，字节完全相同的照片/视频只算一个逻辑文件。
            # 两套一模一样的 LP 不该被当成「一编号对两视频」扔进冲突档。
            free_p, n_p = _collapse(all_p, target_drive)
            free_v, n_v = _collapse(all_v, target_drive)
            stats.folded += n_p + n_v
            kept_p = {x["id"] for x in free_p}
            kept_v = {x["id"] for x in free_v}
            for x in all_p:
                if x["id"] not in kept_p:
                    used_photo.add(x["id"])
            for x in all_v:
                if x["id"] not in kept_v:
                    used_video.add(x["id"])

            # 剔除用户已经明确拆开（rejected）的那对组合，并按分辨率与体积优先排序，确保高清候选不被截断
            free_p_sorted = sorted(
                free_p,
                key=lambda x: (-int(x["width"] or 0) * int(x["height"] or 0), -int(x["size"] or 0), x["id"]),
            )
            free_v_sorted = sorted(
                free_v,
                key=lambda x: (-int(x["width"] or 0) * int(x["height"] or 0), -int(x["size"] or 0), x["id"]),
            )
            valid_pairs = [
                (p, v) for p in free_p_sorted for v in free_v_sorted
                if (p["id"], v["id"]) not in rejected_pairs
            ]
            if not valid_pairs:
                continue

            if len(valid_pairs) > 1:
                # 一个编号仍对多组候选：展开剩余候选供冲突大组视图交叉挑选，绝不静默吞文件
                emitted_pairs: list[tuple] = []
                desc = f"同编号存在 {len(valid_pairs)} 组候选配对，可在冲突大组内交叉选择最佳照片与视频"
                for p, v in valid_pairs:
                    if len(emitted_pairs) >= 24:
                        break
                    self._add(p["id"], v["id"], TIER_CONFLICT, 50,
                              [{"k": desc, "ok": False, "w": 0}])
                    emitted_pairs.append((p, v))
                    stats.conflict += 1
                for p, v in emitted_pairs:
                    used_photo.add(p["id"])
                    used_video.add(v["id"])
                continue

            p, v = valid_pairs[0]
            ev = [
                {"k": "照片与视频里的编号完全相同", "ok": True, "w": 100},
                {"k": f"设备：{p['device'] or '未知'}", "ok": True, "w": 0},
            ]
            if v["duration"]:
                ev.append({"k": f"视频 {v['duration']:.1f} 秒", "ok": True, "w": 0})
            self._add(p["id"], v["id"], TIER_CERTAIN, 100, ev)
            used_photo.add(p["id"])
            used_video.add(v["id"])
            stats.certain += 1

        if stats.folded:
            stats.notes.append("折叠了内容完全相同的副本，冲突档只留给同编号不同内容")

        if self.stopped():
            stats.elapsed = time.time() - t0
            return stats

        # 3. 剩下的按证据打分 + 画面比对（先高确定性后低确定性，杜绝同一照片被多视频抢配）
        rest_photos_raw = [p for p in photos if p["id"] not in used_photo
                           and not (p["motion_offset"] or 0)]
        rest_videos_raw = [v for v in videos if v["id"] not in used_video]

        # 折叠字节/签名完全相同的冗余副本，避免原图与 (1)/_1 副本互相抢配或制造假冲突
        rest_photos, n_fold_p = _collapse(rest_photos_raw, target_drive)
        rest_videos, n_fold_v = _collapse(rest_videos_raw, target_drive)
        if n_fold_p or n_fold_v:
            stats.folded += n_fold_p + n_fold_v
            kept_rp = {x["id"] for x in rest_photos}
            kept_rv = {x["id"] for x in rest_videos}
            for x in rest_photos_raw:
                if x["id"] not in kept_rp:
                    used_photo.add(x["id"])
            for x in rest_videos_raw:
                if x["id"] not in kept_rv:
                    used_video.add(x["id"])
            if not stats.notes:
                stats.notes.append("折叠了内容完全相同的副本，冲突档只留给不同内容候选")

        index = self._build_index(rest_photos)
        scored_videos: list[tuple[int, object, list]] = []
        pass4_videos: list = []

        def _eligible_pass4(vid_row) -> bool:
            try:
                has_still = bool(vid_row["has_still_image_time"])
            except (KeyError, IndexError):
                has_still = False
            vd = float(vid_row["duration"] or 0.0)
            return has_still and 0 < vd <= MAX_DUR

        for v in rest_videos:
            cands = self._candidates(v, index, rest_photos, rejected_pairs=rejected_pairs)
            if not cands:
                stats.unpaired_videos += 1
                if _eligible_pass4(v):
                    pass4_videos.append(v)
                continue
            scored_videos.append((cands[0][1], v, cands))
        # 基础分高的视频先配对，确保同名同目录优先拿到对应照片
        scored_videos.sort(key=lambda x: -x[0])

        total = len(scored_videos)
        done = 0
        last_prog_ts = 0.0
        for _top_score, v, raw_cands in scored_videos:
            if self.stopped():
                break
            done += 1
            now_ts = time.monotonic()
            if done == 1 or done == total or (now_ts - last_prog_ts) >= 0.4:
                last_prog_ts = now_ts
                vname = str(v["name"] or "")[:40]
                self.progress(total, total - done, f"配对中 · {vname}" if vname else "配对中")

            # 过滤掉已被更强视频领走的照片
            cands = [
                {"p": p, "score": sc, "ev": list(ev)}
                for p, sc, ev in raw_cands
                if p["id"] not in used_photo
            ]
            if not cands:
                stats.unpaired_videos += 1
                if _eligible_pass4(v):
                    pass4_videos.append(v)
                continue

            top_sc = cands[0]["score"]
            vdur = float(v["duration"] or 0.0)
            top_has_time = self._has_time_match(cands[0]["p"], v)
            close_tie = (
                len(cands) >= 2
                and cands[1]["score"] >= POSSIBLE_LINE
                and (top_sc - cands[1]["score"]) < 10
            )
            need_visual = (
                self.visual
                and (
                    (POSSIBLE_LINE <= top_sc < STRONG_LINE)
                    or (VISUAL_MIN_SCORE <= top_sc < STRONG_LINE and 0 < vdur <= VISUAL_MAX_DUR)
                    or (top_has_time and top_sc < STRONG_LINE and 0.2 <= vdur <= VISUAL_MAX_DUR)
                    or close_tie
                )
            )

            if need_visual:
                vframes = self._get_video_frames(v)
                if vframes:
                    # 对前 3 个高分候选（以及同分并列候选）逐一比画面，挑出真正帧吻合的那张
                    check_n = max(3, sum(1 for c in cands if c["score"] == top_sc))
                    for cand in cands[:min(len(cands), check_n)]:
                        if self.stopped():
                            break
                        dist, matched, is_crop = self._visual_match_with_frames(cand["p"], v, vframes)
                        if matched:
                            cand["score"] += W_VISUAL
                            label = "画面吻合（异画幅中心裁剪）" if is_crop else "画面吻合"
                            cand["ev"].append({"k": label, "ok": True, "w": W_VISUAL})
                        elif dist < 16:
                            cand["ev"].append({"k": "画面有点像但没对上", "ok": False, "w": 0})
                        else:
                            cand["ev"].append({"k": "画面不像", "ok": False, "w": 0})
                            cand["score"] -= 20
                    cands.sort(key=lambda c: -c["score"])

            best = cands[0]
            score = best["score"]
            if score < POSSIBLE_LINE:
                stats.unpaired_videos += 1
                if _eligible_pass4(v):
                    pass4_videos.append(v)
                continue

            # 规则 2.3：前两名候选都过线且分数咬得太紧（差 < 10 分）→ 进冲突档交给人工
            # 例外：若第 1 名达强匹配线且文件名主干精确一致，第 2 名仅靠去 (1) 副本尾缀模糊匹配，则不误判冲突
            if (
                len(cands) >= 2
                and cands[1]["score"] >= POSSIBLE_LINE
                and (score - cands[1]["score"]) < 10
                and not self._is_exact_vs_copy_tie(best, cands[1], v)
            ):
                for tie_cand in cands[:2]:
                    ev_tie = list(tie_cand["ev"]) + [
                        {"k": "存在另一张得分接近的候选照片，请人工确认", "ok": False, "w": 0}
                    ]
                    self._add(tie_cand["p"]["id"], v["id"], TIER_CONFLICT, tie_cand["score"], ev_tie)
                    stats.conflict += 1
                used_video.add(v["id"])
                continue

            if score >= STRONG_LINE:
                tier = TIER_STRONG
                stats.strong += 1
            else:
                tier = TIER_POSSIBLE
                stats.possible += 1

            self._add(best["p"]["id"], v["id"], tier, score, best["ev"])
            used_photo.add(best["p"]["id"])
            used_video.add(v["id"])

        # 4. 跨时间全局画面兜底（Pass 4）：仅限含实况静帧时间点轨的未配对视频，严格视觉阈值+唯一性间隔
        if self.visual and pass4_videos and not self.stopped():
            self._pass4_visual_fallback(
                pass4_videos, photos, used_photo, used_video,
                rejected_pairs, target_drive, stats,
            )

        self.progress(0, 0, "配对结束")
        stats.elapsed = time.time() - t0
        return stats

    # ---------- 索引与候选 ----------
    def _build_index(self, photos: list) -> dict:
        by_stem: dict[str, list] = {}
        by_base_stem: dict[str, list] = {}
        by_dir: dict[str, list] = {}
        timed: list[tuple[float, object]] = []
        for p in photos:
            st = _stem(p["name"]).lower()
            bst = _base_stem(p["name"]).lower()
            by_stem.setdefault(st, []).append(p)
            if bst != st:
                by_base_stem.setdefault(bst, []).append(p)
            by_dir.setdefault(os.path.normcase(p["dir"]), []).append(p)
            dt = _parse_dt(p["taken_at"])
            if dt is not None:
                timed.append((dt.timestamp(), p))
        timed.sort(key=lambda x: x[0])
        # 按时间排好序，候选只取附近一段，不再每个视频都扫全表
        return {
            "stem": by_stem,
            "base_stem": by_base_stem,
            "dir": by_dir,
            "times": [t for t, _ in timed],
            "timed": [p for _, p in timed],
        }

    def _candidates(self, v, index: dict, photos: list,
                    rejected_pairs: set[tuple[int, int | None]] | None = None) -> list:
        if v["duration"] and v["duration"] > MAX_DUR:
            return []
        try:
            if v["size"] and v["size"] > MAX_SIZE:
                return []
        except (KeyError, IndexError):
            pass

        rej = rejected_pairs or set()
        vid = v["id"]
        pool: dict[int, object] = {}
        stem = _stem(v["name"]).lower()
        bstem = _base_stem(v["name"]).lower()

        # 1. 同文件名主干优先入池
        for p in index["stem"].get(stem, []):
            if (p["id"], vid) not in rej:
                pool[p["id"]] = p
        for p in index["stem"].get(bstem, []):
            if (p["id"], vid) not in rej:
                pool.setdefault(p["id"], p)
        for p in index["base_stem"].get(bstem, []):
            if (p["id"], vid) not in rej:
                pool.setdefault(p["id"], p)

        # 2. 时间接近候选：按有效时间差 |Δt| 从小到大取最近的前 25 张，防止大目录把跨目录时间候选挤掉
        vts = self._ts.get(vid)
        if vts is not None:
            times, timed = index["times"], index["timed"]
            time_hits: list[tuple[float, object]] = []
            seen_t: set[int] = set()
            for window in (300, 14 * 3600):
                lo = bisect.bisect_left(times, vts - window)
                hi = bisect.bisect_right(times, vts + window)
                for p in timed[lo:hi]:
                    pid = p["id"]
                    if pid in pool or pid in seen_t or (pid, vid) in rej:
                        continue
                    gap, is_tz = time_gap_ts(self._ts.get(pid), vts)
                    if gap <= 300:
                        seen_t.add(pid)
                        time_hits.append((gap, p))
                    elif is_tz:
                        seen_t.add(pid)
                        eff_gap = abs(gap - round(gap / 3600.0) * 3600.0)
                        time_hits.append((eff_gap + 60.0, p))
            time_hits.sort(key=lambda x: x[0])
            for _d, p in time_hits[:25]:
                pool[p["id"]] = p

        # 3. 同目录候选：若都有时间则须在合理时间窗内；若缺时间则最多补 15 张，避免千张大目录 O(V*N)
        vdir = os.path.normcase(v["dir"])
        dir_added = 0
        for p in index["dir"].get(vdir, []):
            pid = p["id"]
            if pid in pool or (pid, vid) in rej:
                continue
            pts = self._ts.get(pid)
            if vts is not None and pts is not None:
                gap, is_tz = time_gap_ts(pts, vts)
                if gap > 300 and not is_tz:
                    continue
            pool[pid] = p
            dir_added += 1
            if len(pool) >= 45 or dir_added >= 15:
                break

        out = []
        for p in pool.values():
            score, ev = self._score(p, v, vdir)
            if score > 0:
                gap, is_tz = time_gap_ts(self._ts.get(p["id"]), vts)
                eff_gap = abs(gap - round(gap / 3600.0) * 3600.0) if is_tz else gap
                out.append((p, score, ev, eff_gap))
        # 同分时按有效时间差（跨时区看整点余数）从小到大排，避免 28798s 排在精确 28800s 前面
        out.sort(key=lambda x: (-x[1], x[3]))
        return [(p, score, ev) for p, score, ev, _ in out[:5]]

    def _score(self, p, v, vdir: str) -> tuple[int, list]:
        ev: list = []
        score = 0

        ps, vs = _stem(p["name"]).lower(), _stem(v["name"]).lower()
        if ps == vs:
            score += W_NAME
            ev.append({"k": "文件名主干相同", "ok": True, "w": W_NAME})
        elif _base_stem(p["name"]).lower() == _base_stem(v["name"]).lower():
            score += W_NAME_FUZZY
            ev.append({"k": "去副本尾缀后文件名相同", "ok": True, "w": W_NAME_FUZZY})
        else:
            ev.append({"k": "文件名不同", "ok": False, "w": 0})

        if os.path.normcase(p["dir"]) == vdir:
            score += W_SAME_DIR
            ev.append({"k": "在同一个文件夹", "ok": True, "w": W_SAME_DIR})
        else:
            ev.append({"k": "不在同一个文件夹", "ok": False, "w": 0})

        pts, vts = self._ts.get(p["id"]), self._ts.get(v["id"])
        gap, is_tz = time_gap_ts(pts, vts)
        utc_matched = False
        try:
            p_tz = p["tz_offset"]
            v_tz = v["tz_offset"]
        except (KeyError, IndexError):
            p_tz = v_tz = None
        if pts is not None and vts is not None and p_tz is not None:
            # 照片带明确时区偏移（如 +08:00），视频记 UTC（或自带时区）：换算到同一 UTC 轴精确比对
            p_utc = pts - int(p_tz) * 60
            v_utc = vts - (int(v_tz) * 60 if v_tz is not None else 0)
            utc_diff = abs(p_utc - v_utc)
            if utc_diff <= 3.0:
                utc_matched = True
                score += W_TIME_UTC
                ev.append({"k": f"时区换算后时间精确吻合（差 {utc_diff:.0f} 秒）", "ok": True, "w": W_TIME_UTC})
            elif utc_diff <= 15.0:
                utc_matched = True
                score += W_TIME_UTC_NEAR
                ev.append({"k": f"时区换算后时间接近（差 {utc_diff:.0f} 秒）", "ok": True, "w": W_TIME_UTC_NEAR})

        time_matched = utc_matched
        if not utc_matched:
            if gap <= 5.0:
                time_matched = True
                score += W_TIME_EXACT
                ev.append({"k": f"时间几乎一致（差 {int(gap)} 秒）", "ok": True, "w": W_TIME_EXACT})
            elif gap <= 60:
                time_matched = True
                score += W_TIME_NEAR
                ev.append({"k": f"时间差 {int(gap)} 秒", "ok": True, "w": W_TIME_NEAR})
            elif is_tz:
                time_matched = True
                tz_rem = abs(gap - round(gap / 3600.0) * 3600.0)
                if tz_rem <= 5.0:
                    score += W_TIME_TZ_EXACT
                    ev.append({"k": f"时间差整 {gap / 3600:.0f} 小时（余 {tz_rem:.0f} 秒），跨时区吻合", "ok": True, "w": W_TIME_TZ_EXACT})
                else:
                    score += W_TIME_TZ
                    ev.append({"k": f"时间差 {gap / 3600:.0f} 小时，像是时区问题", "ok": True, "w": W_TIME_TZ})
            elif gap != float("inf"):
                ev.append({"k": f"时间差 {gap / 3600:.1f} 小时，解释不通", "ok": False, "w": 0})

        # 实况静态图（如 4032×3024）和配套视频（如 1440×1080）常分辨率不同但画幅比例一致
        if p["width"] and p["height"] and v["width"] and v["height"]:
            if (p["width"], p["height"]) == (v["width"], v["height"]) or \
               (p["width"], p["height"]) == (v["height"], v["width"]):
                score += W_SIZE
                ev.append({"k": f"分辨率一致 {p['width']}×{p['height']}", "ok": True, "w": W_SIZE})
            else:
                rp = _aspect_ratio(p["width"], p["height"])
                rv = _aspect_ratio(v["width"], v["height"])
                if rp and rv and abs(rp - rv) <= 0.04:
                    score += W_SIZE
                    ev.append({"k": f"画幅比例一致 ({rp:.2f}:1)", "ok": True, "w": W_SIZE})
                else:
                    ev.append({"k": "画幅比例不同", "ok": False, "w": 0})

        # 拍摄设备一致加分（顺手清理历史库里的 \x00 尾随空字节）
        pdev = (p["device"] or "").replace("\x00", "").strip().lower()
        vdev = (v["device"] or "").replace("\x00", "").strip().lower()
        if pdev and vdev and pdev == vdev:
            clean_dev = (p["device"] or "").replace("\x00", "").strip()
            score += W_DEVICE
            ev.append({"k": f"同一设备：{clean_dev}", "ok": True, "w": W_DEVICE})

        # 视频含苹果实况专属 StillImageTime 轨
        try:
            has_still = bool(v["has_still_image_time"])
        except (KeyError, IndexError):
            has_still = False
        if has_still:
            score += W_STILL_TIME
            ev.append({"k": "视频含实况静帧时间点轨", "ok": True, "w": W_STILL_TIME})

        if v["duration"]:
            if 0.25 <= v["duration"] <= 6.0:
                score += W_DURATION
                ev.append({"k": f"视频 {v['duration']:.1f} 秒，符合实况长度", "ok": True, "w": W_DURATION})
            elif v["duration"] > NAME_ONLY_MAX_DUR:
                if time_matched or has_still:
                    # 6~10 秒偏长实况只要时间或静帧轨对得上，不倒扣分，交由画面比对裁决
                    ev.append({"k": f"视频 {v['duration']:.1f} 秒，偏长实况待画面复核", "ok": True, "w": 0})
                else:
                    ev.append({"k": f"视频 {v['duration']:.1f} 秒，超出实况常规长度", "ok": False, "w": 0})
                    score -= 10

        ev.append({"k": "没有编号", "ok": False, "w": 0})
        return score, ev

    # ---------- 辅助判定 ----------
    def _has_time_match(self, p, v) -> bool:
        pts, vts = self._ts.get(p["id"]), self._ts.get(v["id"])
        if pts is None or vts is None:
            return False
        try:
            p_tz = p["tz_offset"]
            v_tz = v["tz_offset"]
        except (KeyError, IndexError):
            p_tz = v_tz = None
        if p_tz is not None:
            p_utc = pts - int(p_tz) * 60
            v_utc = vts - (int(v_tz) * 60 if v_tz is not None else 0)
            if abs(p_utc - v_utc) <= 15.0:
                return True
        gap, is_tz = time_gap_ts(pts, vts)
        return gap <= 120.0 or is_tz

    @staticmethod
    def _is_exact_vs_copy_tie(best: dict, second: dict, v) -> bool:
        """仅当第 1 名强匹配且主干精确相同、第 2 名只是去 (1) 副本尾缀匹配时跳过冲突降级。"""
        if best["score"] < STRONG_LINE or best["score"] <= second["score"]:
            return False
        vs = _stem(v["name"]).lower()
        vbase = _base_stem(v["name"]).lower()
        ps1 = _stem(best["p"]["name"]).lower()
        ps2 = _stem(second["p"]["name"]).lower()
        pbase2 = _base_stem(second["p"]["name"]).lower()
        return ps1 == vs and ps2 != vs and pbase2 == vbase

    def _get_photo_hash(self, p, persist: bool = True) -> int:
        pid = p["id"]
        ph = self._photo_hash.get(pid)
        if ph is not None:
            return ph
        try:
            cached = p["phash"]
        except (KeyError, IndexError):
            cached = None
        if cached:
            ph = ihash.from_hex(cached)
            if ph:
                self._photo_hash[pid] = ph
                return ph
        try:
            ph = ihash.dhash_file(p["path"])
        except Exception:
            ph = 0
        self._photo_hash[pid] = ph
        if ph and persist:
            try:
                self.db.x("UPDATE files SET phash=? WHERE id=?", (ihash.to_hex(ph), pid))
            except Exception:
                pass
        return ph

    def _get_video_frames(self, v, persist: bool = True) -> list[int]:
        vid = v["id"]
        cached_mem = self._video_frames.get(vid)
        if cached_mem is not None:
            return cached_mem
        try:
            raw = v["frames"]
        except (KeyError, IndexError):
            raw = None
        if raw:
            frames = [h for h in ihash.deserialize(raw) if h]
            if frames:
                self._video_frames[vid] = frames
                return frames
        try:
            frames = ihash.video_frames(v["path"], count=7)
        except Exception:
            frames = []
        self._video_frames[vid] = frames
        if frames and persist:
            try:
                self.db.x("UPDATE files SET frames=? WHERE id=?", (ihash.serialize(frames), vid))
            except Exception:
                pass
        return frames

    # ---------- 画面比对 ----------
    def _visual_gap_with_frames(self, p, v, frames: list[int]) -> int:
        if not frames:
            return 64
        # 仅当照片与视频长短边方向相反时才启用 90°/270° 旋转容错，避免无端放宽
        pw, ph = int(p["width"] or 0), int(p["height"] or 0)
        vw, vh = int(v["width"] or 0), int(v["height"] or 0)
        orient_diff = bool(pw and ph and vw and vh and ((pw > ph) != (vw > vh)))
        if orient_diff:
            hashes = self._photo_rot_hashes.get(p["id"])
            if hashes is None:
                try:
                    hashes = ihash.dhash_rotations(p["path"])
                except Exception:
                    hashes = []
                self._photo_rot_hashes[p["id"]] = hashes
            return ihash.best_match_any(hashes, frames)

        phash = self._get_photo_hash(p)
        if not phash:
            return 64
        return ihash.best_match(phash, frames)

    def _visual_match_with_frames(self, p, v, frames: list[int]) -> tuple[int, bool, bool]:
        """返回 (最小汉明距, 是否判定吻合, 是否通过异画幅中心裁剪命中)。"""
        info_frames = [f for f in frames if ihash.is_informative(f)]
        if not info_frames:
            # 纯黑/纯白等低信息量视频帧不做「吻合」也不倒扣分，避免撞衫
            return 12, False, False
        dist = self._visual_gap_with_frames(p, v, info_frames)
        if dist <= ihash.SAME_THRESHOLD:
            ph_chk = self._photo_hash.get(p["id"], 0)
            if ph_chk and not ihash.is_informative(ph_chk):
                return 12, False, False
            return dist, True, False

        # 仅当照片与视频画幅比例明显不同（如 4:3 vs 16:9）时，启用更严格阈值的中心裁剪比对
        pw, ph = int(p["width"] or 0), int(p["height"] or 0)
        vw, vh = int(v["width"] or 0), int(v["height"] or 0)
        rp, rv = _aspect_ratio(pw, ph), _aspect_ratio(vw, vh)
        if not (rp and rv and abs(rp - rv) > 0.08):
            return dist, False, False

        ar_key = (p["id"], int(round(rv * 100)))
        orient_diff = bool((pw > ph) != (vw > vh))
        if orient_diff:
            chashes = self._photo_crop_rot_hashes.get(ar_key)
            if chashes is None:
                try:
                    chashes = ihash.dhash_center_crop_rotations(p["path"], rv)
                except Exception:
                    chashes = []
                self._photo_crop_rot_hashes[ar_key] = chashes
            info_ch = [h for h in chashes if ihash.is_informative(h)]
            cdist = ihash.best_match_any(info_ch, info_frames)
        else:
            ch = self._photo_crop_hash.get(ar_key)
            if ch is None:
                try:
                    ch = ihash.dhash_center_crop(p["path"], rv)
                except Exception:
                    ch = 0
                self._photo_crop_hash[ar_key] = ch
            cdist = ihash.best_match(ch, info_frames) if ihash.is_informative(ch) else 64

        best_d = min(dist, cdist)
        if cdist <= ihash.CROP_SAME_THRESHOLD:
            return cdist, True, True
        return best_d, False, False

    def _visual_gap(self, p, v) -> int:
        frames = self._get_video_frames(v)
        return self._visual_gap_with_frames(p, v, frames)

    # ---------- Pass 4：跨时间全局画面兜底 ----------
    def _pass4_visual_fallback(
        self,
        pass4_videos: list,
        all_photos: list,
        used_photo: set[int],
        used_video: set[int],
        rejected_pairs: set[tuple[int, int | None]],
        target_drive: str,
        stats: PairStats,
    ) -> None:
        """仅针对含实况静帧时间点轨、且因导出重写时间而漏配的短视频做全库视觉找回。

        四重防乱配门禁：
        1. 仅限 has_still_image_time=1 且时长 <= 10s 的视频（普通短视频绝不进入）
        2. 过滤纯黑/纯白/纯色天空等低信息量 dHash（is_informative）
        3. 画幅比例一致（误差 <= 0.08，或任一方缺宽高）
        4. 严格汉明距 <= 5 且与次优不同照片间隔 >= 4（不足间隔则进 conflict 交给人工）
        """
        unused_raw = [
            p for p in all_photos
            if p["id"] not in used_photo and not (p["motion_offset"] or 0)
        ]
        if not unused_raw:
            return
        # 折叠字节完全相同的副本照片，避免原图与 (1) 副本互相制造假冲突
        unused_photos, _ = _collapse(unused_raw, target_drive)

        # 预取所有未使用照片的有效指纹（优先读库里已缓存的 phash，新算的写回库供下次秒用）
        photo_entries: list[tuple[object, int, float]] = []
        total_p = len(unused_photos)
        for idx, p in enumerate(unused_photos):
            if self.stopped():
                return
            if idx % 50 == 0 and total_p > 50:
                self.progress(total_p, total_p - idx, "跨时间找回：计算照片指纹")
            ph = self._get_photo_hash(p, persist=True)
            if not ihash.is_informative(ph):
                continue
            rp = _aspect_ratio(int(p["width"] or 0), int(p["height"] or 0))
            photo_entries.append((p, ph, rp))

        if not photo_entries:
            return

        total_v = len(pass4_videos)
        for idx, v in enumerate(pass4_videos):
            if self.stopped():
                return
            vid = v["id"]
            if vid in used_video:
                continue
            if idx % 10 == 0:
                self.progress(total_v, total_v - idx, "跨时间画面找回中")

            vframes = [h for h in self._get_video_frames(v) if ihash.is_informative(h)]
            if not vframes:
                continue

            rv = _aspect_ratio(int(v["width"] or 0), int(v["height"] or 0))
            best_p = None
            best_dist = 64
            second_p = None
            second_dist = 64

            for p, ph, rp in photo_entries:
                pid = p["id"]
                if pid in used_photo or (pid, vid) in rejected_pairs:
                    continue
                if rp and rv and abs(rp - rv) > 0.08:
                    continue
                d = ihash.best_match(ph, vframes)
                if d < best_dist:
                    second_p, second_dist = best_p, best_dist
                    best_p, best_dist = p, d
                elif d < second_dist:
                    second_p, second_dist = p, d

            if best_p is None or best_dist > PASS4_MAX_DIST:
                continue

            margin = second_dist - best_dist
            if second_p is not None and margin < PASS4_MIN_MARGIN:
                for cand_p, cand_d in ((best_p, best_dist), (second_p, second_dist)):
                    ev = [
                        {"k": "视频含实况静帧时间点轨", "ok": True, "w": W_STILL_TIME},
                        {"k": f"跨时间画面高度相似（汉明距 {cand_d}），但存在近似照片请人工确认", "ok": False, "w": 0},
                    ]
                    self._add(cand_p["id"], vid, TIER_CONFLICT, 55, ev)
                    stats.conflict += 1
                used_video.add(vid)
                stats.unpaired_videos = max(0, stats.unpaired_videos - 1)
                continue

            if best_dist <= PASS4_STRONG_DIST and margin >= PASS4_STRONG_MARGIN:
                tier = TIER_STRONG
                score = 75
                stats.strong += 1
            else:
                tier = TIER_POSSIBLE
                score = 58
                stats.possible += 1

            margin_txt = f"，次优距 {second_dist}" if second_p is not None else ""
            ev = [
                {"k": "视频含实况静帧时间点轨", "ok": True, "w": W_STILL_TIME},
                {"k": f"跨时间画面高精度吻合（汉明距 {best_dist}{margin_txt}）", "ok": True, "w": W_VISUAL},
                {"k": "文件时间因导出等原因失真，按静帧轨与画面唯一吻合找回", "ok": True, "w": 0},
            ]
            self._add(best_p["id"], vid, tier, score, ev)
            used_photo.add(best_p["id"])
            used_video.add(vid)
            stats.unpaired_videos = max(0, stats.unpaired_videos - 1)

    # ---------- 写库 ----------
    def _add(self, photo_id: int, video_id: int | None, tier: str,
             score: int, evidence: list) -> None:
        import json
        key = f"single-{photo_id}" if video_id is None else f"{photo_id}-{video_id}"
        self.db.x(
            "INSERT INTO live_pairs(pair_key,photo_id,video_id,tier,score,evidence,"
            "decision,created_at) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(pair_key) DO UPDATE SET tier=excluded.tier,"
            "score=excluded.score,evidence=excluded.evidence",
            (key, photo_id, video_id, tier, score,
             json.dumps(evidence, ensure_ascii=False), "pending", now_str()),
        )
        self._written += 1
        if self._written % 500 == 0:
            self.db.flush()      # 分段落盘，别攒成一个太大的事务


def counts_by_tier(db: Database) -> dict[str, int]:
    """统计仍活跃（未搬走且双方文件有效未归位）的各档实况数量。"""
    rows = db.q(
        "SELECT lp.tier, COUNT(*) AS n FROM live_pairs lp "
        "JOIN files pf ON pf.id = lp.photo_id "
        "LEFT JOIN files vf ON vf.id = lp.video_id "
        "WHERE lp.decision IN ('pending','confirmed') "
        "AND pf.status='ok' AND COALESCE(pf.placed,0)=0 "
        "AND (lp.video_id IS NULL OR (vf.status='ok' AND COALESCE(vf.placed,0)=0)) "
        "GROUP BY lp.tier"
    )
    return {r["tier"]: r["n"] for r in rows}


def promote_resolved_conflicts(
    db: Database,
    touched_photos: set[int],
    touched_videos: set[int],
) -> int:
    """拆开、确认或删除重复文件后，若同照片/同视频只剩唯一一组活跃配对，自动解除 conflict 档位。"""
    if not touched_photos and not touched_videos:
        return 0
    import json
    cands = db.q(
        "SELECT lp.* FROM live_pairs lp "
        "JOIN files pf ON pf.id = lp.photo_id "
        "LEFT JOIN files vf ON vf.id = lp.video_id "
        "WHERE lp.tier=? AND lp.decision IN ('pending','confirmed') "
        "AND pf.status='ok' AND COALESCE(pf.placed,0)=0 "
        "AND (lp.video_id IS NULL OR (vf.status='ok' AND COALESCE(vf.placed,0)=0))",
        (TIER_CONFLICT,),
    )
    promoted = 0
    for lp in cands:
        pid, vid = lp["photo_id"], lp["video_id"]
        if pid not in touched_photos and vid not in touched_videos:
            continue
        sib_p = db.scalar(
            "SELECT COUNT(*) FROM live_pairs lp2 "
            "JOIN files pf2 ON pf2.id = lp2.photo_id "
            "LEFT JOIN files vf2 ON vf2.id = lp2.video_id "
            "WHERE lp2.photo_id=? AND lp2.id!=? AND lp2.decision IN ('pending','confirmed') "
            "AND pf2.status='ok' AND COALESCE(pf2.placed,0)=0 "
            "AND (lp2.video_id IS NULL OR (vf2.status='ok' AND COALESCE(vf2.placed,0)=0))",
            (pid, lp["id"]),
        ) or 0
        sib_v = (
            db.scalar(
                "SELECT COUNT(*) FROM live_pairs lp2 "
                "JOIN files pf2 ON pf2.id = lp2.photo_id "
                "JOIN files vf2 ON vf2.id = lp2.video_id "
                "WHERE lp2.video_id=? AND lp2.id!=? AND lp2.decision IN ('pending','confirmed') "
                "AND pf2.status='ok' AND COALESCE(pf2.placed,0)=0 "
                "AND vf2.status='ok' AND COALESCE(vf2.placed,0)=0",
                (vid, lp["id"]),
            ) or 0
        ) if vid else 0
        if sib_p == 0 and sib_v == 0:
            p_row = db.q1("SELECT apple_id, micro_id, device FROM files WHERE id=?", (pid,))
            v_row = db.q1("SELECT apple_id, duration FROM files WHERE id=?", (vid,)) if vid else None
            same_id = bool(
                p_row and v_row and p_row["apple_id"] and v_row["apple_id"]
                and p_row["apple_id"].strip().upper() == v_row["apple_id"].strip().upper()
            )
            sc = int(lp["score"] or 0)
            new_tier = (
                TIER_CERTAIN if (same_id or sc >= 95)
                else (TIER_STRONG if sc >= STRONG_LINE else TIER_POSSIBLE)
            )
            new_score = (
                100 if new_tier == TIER_CERTAIN
                else max(sc, 70 if new_tier == TIER_STRONG else 50)
            )
            new_ev = lp["evidence"]
            try:
                ev_list = json.loads(lp["evidence"] or "[]")
                cleaned = [
                    e for e in ev_list
                    if isinstance(e, dict)
                    and "候选配对" not in str(e.get("k", ""))
                    and "得分接近的候选照片" not in str(e.get("k", ""))
                ]
                if same_id and not any("编号" in str(e.get("k", "")) and e.get("ok") for e in cleaned):
                    cleaned.insert(0, {"k": "照片与视频里的编号完全相同", "ok": True, "w": 100})
                    if p_row and p_row["device"]:
                        cleaned.append({"k": f"设备：{p_row['device']}", "ok": True, "w": 0})
                    if v_row and v_row["duration"]:
                        cleaned.append({"k": f"视频 {float(v_row['duration']):.1f} 秒", "ok": True, "w": 0})
                if cleaned:
                    new_ev = json.dumps(cleaned, ensure_ascii=False)
            except Exception:
                pass
            db.x(
                "UPDATE live_pairs SET tier=?, score=?, evidence=? WHERE id=?",
                (new_tier, new_score, new_ev, lp["id"]),
            )
            promoted += 1
    return promoted


def _rebind_pair_row(db: Database, lp, new_pid: int, new_vid: int | None) -> str:
    """将单条活跃配对安全改绑到 (new_pid, new_vid)，避免 pair_key 唯一约束冲突。"""
    if lp["photo_id"] == new_pid and lp["video_id"] == new_vid:
        return "noop"
    new_key = f"single-{new_pid}" if new_vid is None else f"{new_pid}-{new_vid}"
    existing = db.q1(
        "SELECT * FROM live_pairs WHERE pair_key=? AND id!=?",
        (new_key, lp["id"]),
    )
    if existing is None:
        db.x(
            "UPDATE live_pairs SET pair_key=?, photo_id=?, video_id=? WHERE id=?",
            (new_key, new_pid, new_vid, lp["id"]),
        )
        return "rebound"
    ex_dec = existing["decision"] or "pending"
    lp_dec = lp["decision"] or "pending"
    if ex_dec in ("confirmed", "moved"):
        db.x("DELETE FROM live_pairs WHERE id=?", (lp["id"],))
        return "merged"
    if ex_dec == "pending":
        if lp_dec == "confirmed":
            best_score = max(int(existing["score"] or 0), int(lp["score"] or 0))
            db.x(
                "UPDATE live_pairs SET decision='confirmed', decided_at=?, score=? WHERE id=?",
                (lp["decided_at"] or now_str(), best_score, existing["id"]),
            )
        db.x("DELETE FROM live_pairs WHERE id=?", (lp["id"],))
        return "merged"
    # existing 是 rejected / skipped
    if lp_dec == "confirmed":
        db.x("DELETE FROM live_pairs WHERE id=?", (existing["id"],))
        db.x(
            "UPDATE live_pairs SET pair_key=?, photo_id=?, video_id=? WHERE id=?",
            (new_key, new_pid, new_vid, lp["id"]),
        )
        return "rebound"
    db.x("DELETE FROM live_pairs WHERE id=?", (lp["id"],))
    return "dropped"


def rebind_live_pairs_for_dup_group(
    db: Database,
    group_id: int,
    new_keeper_id: int,
) -> dict[str, int]:
    """切换重复组保留者后，将组内其他副本上挂着的活跃实况配对无缝改绑到新保留者。"""
    stats = {"rebound": 0, "merged": 0, "dropped": 0, "promoted": 0}
    keeper = db.q1(
        "SELECT id FROM files WHERE id=? AND status='ok' AND COALESCE(placed,0)=0",
        (new_keeper_id,),
    )
    if not keeper:
        return stats
    other_ids = {
        int(r["file_id"]) for r in db.q(
            "SELECT file_id FROM dup_members WHERE group_id=? AND file_id!=?",
            (group_id, new_keeper_id),
        )
    }
    if not other_ids:
        return stats
    oids = sorted(other_ids)
    q = ",".join("?" for _ in oids)
    rows = db.q(
        f"SELECT * FROM live_pairs WHERE decision IN ('pending','confirmed') "
        f"AND (photo_id IN ({q}) OR video_id IN ({q})) ORDER BY id",
        tuple(oids) + tuple(oids),
    )
    if not rows:
        return stats
    touched_p: set[int] = set()
    touched_v: set[int] = set()
    with db.batch():
        for lp in rows:
            old_pid, old_vid = lp["photo_id"], lp["video_id"]
            new_pid = new_keeper_id if old_pid in other_ids else old_pid
            new_vid = new_keeper_id if (old_vid is not None and old_vid in other_ids) else old_vid
            if old_pid is not None:
                touched_p.add(old_pid)
            if old_vid is not None:
                touched_v.add(old_vid)
            if new_pid is not None:
                touched_p.add(new_pid)
            if new_vid is not None:
                touched_v.add(new_vid)
            act = _rebind_pair_row(db, lp, new_pid, new_vid)
            if act in stats:
                stats[act] += 1
        stats["promoted"] = promote_resolved_conflicts(db, touched_p, touched_v)
    return stats


def sync_live_pairs_after_file_removed(
    db: Database,
    removed_ids: list[int] | set[int],
) -> dict[str, int]:
    """删除或暂存移走重复副本后，同步修复引用被移除文件的活跃实况配对：
    - 同重复组有有效保留者：无缝改绑到保留者（若与已有配对重合则自动合并）；
    - 无有效保留者：移除残废配对，释放活着的那一半；
    - 顺带检查并自动升格已解除冲突的配对。
    """
    stats = {"rebound": 0, "merged": 0, "dropped": 0, "removed": 0, "promoted": 0}
    removed = {int(x) for x in (removed_ids or []) if x}
    if not removed:
        return stats

    # 1. 为每个被移除文件寻找仍在原位有效的同内容保留者
    repl: dict[int, int] = {}
    for fid in removed:
        rep = db.q1(
            "SELECT g.keeper_id AS id FROM dup_members m "
            "JOIN dup_groups g ON g.id = m.group_id "
            "JOIN files k ON k.id = g.keeper_id "
            "WHERE m.file_id=? AND g.keeper_id!=? "
            "AND k.status='ok' AND COALESCE(k.placed,0)=0 LIMIT 1",
            (fid, fid),
        )
        if rep and int(rep["id"]) not in removed:
            repl[fid] = int(rep["id"])
            continue
        f_row = db.q1("SELECT kind, size, sha256 FROM files WHERE id=?", (fid,))
        if f_row and f_row["sha256"]:
            alts = db.q(
                "SELECT id FROM files WHERE kind=? AND size=? AND sha256=? "
                "AND status='ok' AND COALESCE(placed,0)=0 AND id!=? ORDER BY id",
                (f_row["kind"], f_row["size"], f_row["sha256"], fid),
            )
            for alt in alts:
                if int(alt["id"]) not in removed:
                    repl[fid] = int(alt["id"])
                    break

    # 2. 查出所有引用了被移除文件的活跃实况配对（分片防 SQLite 变量上限）
    rlist = sorted(removed)
    affected_by_id: dict[int, object] = {}
    for i in range(0, len(rlist), 400):
        chunk = rlist[i:i + 400]
        q = ",".join("?" for _ in chunk)
        for lp in db.q(
            f"SELECT * FROM live_pairs WHERE decision IN ('pending','confirmed') "
            f"AND (photo_id IN ({q}) OR video_id IN ({q})) ORDER BY id",
            tuple(chunk) + tuple(chunk),
        ):
            affected_by_id[lp["id"]] = lp
    if not affected_by_id:
        return stats

    touched_p: set[int] = set()
    touched_v: set[int] = set()
    with db.batch():
        for lp in affected_by_id.values():
            old_pid, old_vid = lp["photo_id"], lp["video_id"]
            new_pid = repl.get(old_pid, old_pid)
            new_vid = repl.get(old_vid, old_vid) if old_vid is not None else None
            if old_pid is not None:
                touched_p.add(old_pid)
            if old_vid is not None:
                touched_v.add(old_vid)

            p_dead = (new_pid in removed)
            v_dead = (new_vid is not None and new_vid in removed)
            if p_dead or v_dead:
                db.x("DELETE FROM live_pairs WHERE id=?", (lp["id"],))
                stats["removed"] += 1
                continue

            if new_pid is not None:
                touched_p.add(new_pid)
            if new_vid is not None:
                touched_v.add(new_vid)
            act = _rebind_pair_row(db, lp, new_pid, new_vid)
            if act in stats:
                stats[act] += 1
        stats["promoted"] = promote_resolved_conflicts(db, touched_p, touched_v)
    return stats
