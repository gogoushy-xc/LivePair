"""搬动计划：算出每个文件从哪搬到哪，以及在哪儿会撞名。

这一步只算不动。真正动文件在 executor。
分成两步是因为要把结果给人看——搬之前得让他知道要去哪、会撞哪些名。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import (
    LABEL_LIVE, LABEL_MEME, LABEL_SCREENSHOT, LABEL_SELF, LABEL_UNCONFIRMED, LABEL_WEB,
)
from .db import Database
from . import naming
from .analysis import livepair


@dataclass
class PlanItem:
    file_id: int
    src: str
    dst: str
    op: str = "move"          # move | stage
    group: str = ""           # 事务组，实况成对的两个文件同组
    pair_id: int = 0          # 实况配对表里的组号，界面按组勾选
    size: int = 0
    label: str = ""
    note: str = ""


@dataclass
class Plan:
    items: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)   # [(dst, 原因)]
    skipped: int = 0
    total_bytes: int = 0

    def by_group(self, name: str) -> list:
        return [i for i in self.items if i.group == name]

    def limit(self, only_ids, by_group: bool = False) -> "Plan":
        """界面里只勾了一部分时，收窄计划。实况按事务组收窄，不拆散成对文件。"""
        if only_ids is None:
            return self
        wanted = set(only_ids)
        if by_group:
            groups = {i.group for i in self.items if i.file_id in wanted}
            self.items = [i for i in self.items if i.group in groups]
        else:
            self.items = [i for i in self.items if i.file_id in wanted]
        self.total_bytes = sum(i.size for i in self.items)
        return self

    def limit_pairs(self, pair_ids) -> "Plan":
        """实况按配对组收窄，选中的组里两个文件一起留着。"""
        wanted = set(pair_ids)
        groups = {i.group for i in self.items if i.pair_id in wanted}
        self.items = [i for i in self.items if i.group in groups]
        self.total_bytes = sum(i.size for i in self.items)
        return self

    def summary(self) -> str:
        dirs = {os.path.dirname(i.dst) for i in self.items}
        return (f"{len(self.items):,} 个文件 → {len(dirs)} 个目录 · "
                f"{self.total_bytes / 1024 ** 3:.1f} GB")


def active_live_photo_ids(db: Database) -> set[int]:
    """仍归实况管理的未归位照片 ID（含 possible/conflict 待审档，与动态照片页同口径）。
    已拆开（rejected）、跳过（skipped）、已归位（moved）或配对任一侧已删除/已归位的不再锁定。
    """
    return {
        r["photo_id"] for r in db.q(
            "SELECT lp.photo_id FROM live_pairs lp "
            "JOIN files pf ON pf.id = lp.photo_id "
            "LEFT JOIN files vf ON vf.id = lp.video_id "
            "WHERE lp.tier IN (?,?,?,?,?) "
            "AND lp.decision IN ('pending','confirmed') "
            "AND pf.status='ok' AND COALESCE(pf.placed,0)=0 "
            "AND (lp.video_id IS NULL OR (vf.status='ok' AND COALESCE(vf.placed,0)=0))",
            (livepair.TIER_CERTAIN, livepair.TIER_STRONG, livepair.TIER_POSSIBLE,
             livepair.TIER_SINGLE, livepair.TIER_CONFLICT),
        )
        if r["photo_id"] is not None
    }


def active_live_video_ids(db: Database) -> set[int]:
    """仍归实况管理的未归位视频 ID（含被折叠的同内容未清理副本）。
    已拆开、跳过或配对任一侧已失效的释放回视频分类。
    """
    direct = {
        r["video_id"] for r in db.q(
            "SELECT lp.video_id FROM live_pairs lp "
            "JOIN files pf ON pf.id = lp.photo_id "
            "JOIN files vf ON vf.id = lp.video_id "
            "WHERE lp.video_id IS NOT NULL "
            "AND lp.decision IN ('pending','confirmed') "
            "AND pf.status='ok' AND COALESCE(pf.placed,0)=0 "
            "AND vf.status='ok' AND COALESCE(vf.placed,0)=0"
        )
    }
    # 实况配对折叠掉的同内容副本视频（含已随实况归位 moved 的原视频之未清理同内容副本），
    # 也不应被当成普通独立视频搬进 视频\
    sha_rows = db.q(
        "SELECT DISTINCT vf.sha256 FROM live_pairs lp "
        "JOIN files pf ON pf.id = lp.photo_id "
        "JOIN files vf ON vf.id = lp.video_id "
        "WHERE lp.video_id IS NOT NULL "
        "AND vf.sha256 IS NOT NULL AND vf.sha256!='' "
        "AND ("
        "  (lp.decision IN ('pending','confirmed') "
        "   AND pf.status='ok' AND COALESCE(pf.placed,0)=0 "
        "   AND vf.status='ok' AND COALESCE(vf.placed,0)=0) "
        "  OR (lp.decision='moved' AND pf.status='ok' AND vf.status='ok')"
        ")"
    )
    shas = [r["sha256"] for r in sha_rows]
    if shas:
        for i in range(0, len(shas), 500):
            chunk = shas[i:i + 500]
            qs = ",".join("?" for _ in chunk)
            for r in db.q(
                f"SELECT id FROM files WHERE kind='video' AND status='ok' "
                f"AND COALESCE(placed,0)=0 AND sha256 IN ({qs})",
                tuple(chunk),
            ):
                direct.add(r["id"])
    return direct


def in_unfinished_batch_ids(db: Database) -> set[int]:
    """仍在未完成批次（planned/copied/verified）中的文件 ID。"""
    return {
        r["file_id"] for r in db.q(
            "SELECT file_id FROM journal WHERE file_id IS NOT NULL "
            "AND state IN ('planned','copied','verified')"
        )
    }


def redundant_dup_ids(db: Database) -> set[int]:
    """尚未清理的重复副本 ID（只要保留者有效存在，无论在原位还是已归位，归档计划都不把多余副本搬成 _1）。"""
    return {
        r["file_id"] for r in db.q(
            "SELECT m.file_id FROM dup_members m "
            "JOIN dup_groups g ON g.id=m.group_id "
            "JOIN files f ON f.id=m.file_id "
            "JOIN files k ON k.id=g.keeper_id "
            "WHERE m.file_id != g.keeper_id "
            "AND f.status='ok' AND COALESCE(f.placed,0)=0 "
            "AND k.status='ok'"
        )
    }


def plan_label_counts(db: Database) -> dict[str, int]:
    """统计真正可按分类归位的照片数（排除活跃实况、未清理重复副本和未完成批次，与 plan_labels 口径一致）。"""
    in_live = active_live_photo_ids(db)
    dup_skip = redundant_dup_ids(db)
    in_batch = in_unfinished_batch_ids(db)
    rows = db.q(
        "SELECT f.id, l.label FROM files f JOIN labels l ON l.file_id=f.id "
        "WHERE f.status='ok' AND COALESCE(f.placed,0)=0 AND f.kind='photo'"
    )
    counts: dict[str, int] = {}
    for r in rows:
        if r["id"] in in_live or r["id"] in dup_skip or r["id"] in in_batch:
            continue
        lab = r["label"]
        counts[lab] = counts.get(lab, 0) + 1
    return counts


class Planner:
    def __init__(self, db: Database, cfg):
        self.db = db
        self.cfg = cfg
        self.label_dirs = cfg.label_dirs
        self.structure = cfg.structure
        self._dir_cache: dict[str, set[str]] = {}

    # ---------- 工具 ----------
    def _dir_for(self, label: str, row) -> Path:
        base = Path(self.cfg.target) / self.label_dirs.get(label, label)
        if self.cfg.structure.get(label) == "year":
            return base / naming.year_of(row)
        return base

    def _dir_entries(self, d: Path) -> set[str]:
        """按目标目录缓存现有文件名（casefold 兼容 Windows 大小写不敏感），每目录至多 scandir 一次。"""
        dir_key = os.path.normcase(os.path.normpath(str(d)))
        cached = self._dir_cache.get(dir_key)
        if cached is not None:
            return cached
        existing: set[str] = set()
        try:
            with os.scandir(d) as it:
                for entry in it:
                    existing.add(entry.name.casefold())
        except OSError:
            pass
        self._dir_cache[dir_key] = existing
        return existing

    def _free_name(self, d: Path, stem: str, ext: str, used: set[str]) -> Path:
        """撞名就加 _1 _2，实况成对的由调用方保证同步。"""
        existing = self._dir_entries(d)
        name = naming.safe_filename(stem, ext)
        name_key = name.casefold()
        candidate = d / name
        key = str(candidate).casefold()
        if name_key not in existing and key not in used:
            existing.add(name_key)
            used.add(key)
            return candidate
        base, e = os.path.splitext(name)
        n = 1
        while n < 1000:
            cand_name = f"{base}_{n}{e}"
            name_key = cand_name.casefold()
            candidate = d / cand_name
            key = str(candidate).casefold()
            if name_key not in existing and key not in used:
                existing.add(name_key)
                used.add(key)
                return candidate
            n += 1
        cand_name = f"{base}_{os.urandom(3).hex()}{e}"
        existing.add(cand_name.casefold())
        candidate = d / cand_name
        used.add(str(candidate).casefold())
        return candidate

    def _free_pair_names(self, d: Path, stem: str, photo_ext: str,
                         video_ext: str, used: set[str]) -> tuple[Path, Path]:
        """为双文件实况同步分配主干名：任一撞名则同步加 _1、_2，保证同主干名。"""
        existing = self._dir_entries(d)
        p_full = naming.safe_filename(stem, photo_ext)
        base, p_e = os.path.splitext(p_full)
        v_e = video_ext if video_ext.startswith(".") else ("." + video_ext if video_ext else "")
        n = 0
        while n < 1000:
            cur_stem = base if n == 0 else f"{base}_{n}"
            p_name = f"{cur_stem}{p_e}"
            v_name = f"{cur_stem}{v_e}"
            pn_key, vn_key = p_name.casefold(), v_name.casefold()
            cp = d / p_name
            cv = d / v_name
            kp, kv = str(cp).casefold(), str(cv).casefold()
            if pn_key not in existing and vn_key not in existing and kp not in used and kv not in used:
                existing.add(pn_key)
                existing.add(vn_key)
                used.add(kp)
                used.add(kv)
                return cp, cv
            n += 1
        tag = os.urandom(3).hex()
        p_name = f"{base}_{tag}{p_e}"
        v_name = f"{base}_{tag}{v_e}"
        existing.add(p_name.casefold())
        existing.add(v_name.casefold())
        cp = d / p_name
        cv = d / v_name
        used.add(str(cp).casefold())
        used.add(str(cv).casefold())
        return cp, cv

    # ---------- 实况 ----------
    def plan_live(self, confirmed_only: bool = True, only_pair_ids=None,
                  include_possible: bool = False,
                  include_conflict: bool = False) -> Plan:
        wanted_pairs: set[int] | None = None
        if only_pair_ids is not None:
            wanted_pairs = set(only_pair_ids)
            if not wanted_pairs:
                return Plan()
        plan = Plan()
        used: set[str] = set()
        in_batch = in_unfinished_batch_ids(self.db)

        # 只搬人确认过的（任何档位手动确认都算数）。预演或命令行自测放开到未否定的候选。
        if confirmed_only:
            rows = self.db.q(
                "SELECT * FROM live_pairs WHERE decision='confirmed'"
            )
        else:
            tiers = [livepair.TIER_CERTAIN, livepair.TIER_STRONG, livepair.TIER_SINGLE]
            if include_possible:
                tiers.append(livepair.TIER_POSSIBLE)
            if include_conflict:
                tiers.append(livepair.TIER_CONFLICT)
            q = ",".join("?" for _ in tiers)
            rows = self.db.q(
                f"SELECT * FROM live_pairs WHERE tier IN ({q}) "
                "AND decision NOT IN ('rejected','skipped','moved')",
                tuple(tiers),
            )

        for lp in rows:
            if wanted_pairs is not None and lp["id"] not in wanted_pairs:
                continue
            if lp["photo_id"] in in_batch or (lp["video_id"] and lp["video_id"] in in_batch):
                continue
            photo = self.db.q1(
                "SELECT * FROM files WHERE id=? AND status='ok' AND COALESCE(placed,0)=0",
                (lp["photo_id"],),
            )
            if not photo:
                continue
            video = None
            if lp["video_id"]:
                video = self.db.q1(
                    "SELECT * FROM files WHERE id=? AND status='ok' AND COALESCE(placed,0)=0",
                    (lp["video_id"],),
                )
                if not video:
                    # 成对的另一个文件不在了，整组不动
                    continue

            d = self._dir_for(LABEL_LIVE, photo)
            ctx = naming.build_context(photo, self.label_dirs.get(LABEL_LIVE, "实况"))
            stem = naming.render(self.cfg.template_live, ctx)
            grp = f"live-{lp['id']}"

            if video:
                real_p_ext = Path(photo["path"]).suffix or photo["ext"]
                real_v_ext = Path(video["path"]).suffix or video["ext"]
                dst_photo, dst_video = self._free_pair_names(d, stem, real_p_ext, real_v_ext, used)
                plan.items.append(PlanItem(
                    file_id=photo["id"], src=photo["path"], dst=str(dst_photo),
                    group=grp, pair_id=lp["id"], size=photo["size"] or 0, label=LABEL_LIVE,
                ))
                plan.items.append(PlanItem(
                    file_id=video["id"], src=video["path"], dst=str(dst_video),
                    group=grp, pair_id=lp["id"], size=video["size"] or 0, label=LABEL_LIVE,
                ))
            else:
                dst_photo = self._free_name(d, stem, photo["ext"], used)
                plan.items.append(PlanItem(
                    file_id=photo["id"], src=photo["path"], dst=str(dst_photo),
                    group=grp, pair_id=lp["id"], size=photo["size"] or 0, label=LABEL_LIVE,
                ))

        plan.total_bytes = sum(i.size for i in plan.items)
        return plan if only_pair_ids is None else plan.limit_pairs(only_pair_ids)

    def plan_custom_live(self, pairs: list[tuple[int, int | None]]) -> Plan:
        """为冲突大组内人工交叉匹配的 (photo_id, video_id) 列表生成成对归位预览计划（只读不改库）。"""
        plan = Plan()
        used: set[str] = set()
        in_batch = in_unfinished_batch_ids(self.db)
        for idx, (pid, vid) in enumerate(pairs, 1):
            if pid in in_batch or (vid and vid in in_batch):
                continue
            photo = self.db.q1(
                "SELECT * FROM files WHERE id=? AND status='ok' AND COALESCE(placed,0)=0",
                (pid,),
            )
            if not photo:
                continue
            video = None
            if vid:
                video = self.db.q1(
                    "SELECT * FROM files WHERE id=? AND status='ok' AND COALESCE(placed,0)=0",
                    (vid,),
                )
                if not video:
                    continue

            d = self._dir_for(LABEL_LIVE, photo)
            ctx = naming.build_context(photo, self.label_dirs.get(LABEL_LIVE, "实况"))
            stem = naming.render(self.cfg.template_live, ctx)
            grp = f"cross-{idx}-{pid}-{vid or 0}"
            if video:
                real_p_ext = Path(photo["path"]).suffix or photo["ext"]
                real_v_ext = Path(video["path"]).suffix or video["ext"]
                dst_photo, dst_video = self._free_pair_names(d, stem, real_p_ext, real_v_ext, used)
                plan.items.append(PlanItem(
                    file_id=photo["id"], src=photo["path"], dst=str(dst_photo),
                    group=grp, size=photo["size"] or 0, label=LABEL_LIVE,
                ))
                plan.items.append(PlanItem(
                    file_id=video["id"], src=video["path"], dst=str(dst_video),
                    group=grp, size=video["size"] or 0, label=LABEL_LIVE,
                ))
            else:
                dst_photo = self._free_name(d, stem, photo["ext"], used)
                plan.items.append(PlanItem(
                    file_id=photo["id"], src=photo["path"], dst=str(dst_photo),
                    group=grp, size=photo["size"] or 0, label=LABEL_LIVE,
                ))

        plan.total_bytes = sum(i.size for i in plan.items)
        return plan

    # ---------- 分类 ----------
    def plan_labels(self, labels: tuple | None = None,
                    only_ids=None) -> Plan:
        wanted: set[int] | None = None
        if only_ids is not None:
            wanted = set(only_ids)
            if not wanted:
                return Plan()
        if labels is None:
            keys_fn = getattr(self.cfg, "photo_category_keys", None)
            if callable(keys_fn):
                labels = tuple(keys_fn(include_disabled=True))
            else:
                labels = (LABEL_SELF, LABEL_SCREENSHOT, LABEL_MEME, LABEL_WEB)
        plan = Plan()
        used: set[str] = set()

        # 已经进实况的，不再按分类搬；已拆开/跳过的实况照片释放回来按分类归位
        in_live = active_live_photo_ids(self.db)
        # 尚未删除的重复副本不搬进目标目录（防止搬出 _1 重复件）
        dup_skip = redundant_dup_ids(self.db)
        # 已经排进未完成批次的，不重复出计划
        in_batch = {r["file_id"] for r in self.db.q(
            "SELECT file_id FROM journal WHERE file_id IS NOT NULL "
            "AND state IN ('planned','copied','verified')"
        )}

        for label in labels:
            if label == LABEL_UNCONFIRMED:
                continue
            rows = self.db.q(
                "SELECT f.* FROM files f JOIN labels l ON l.file_id=f.id "
                "WHERE l.label=? AND f.status='ok' AND COALESCE(f.placed,0)=0",
                (label,),
            )
            for row in rows:
                if wanted is not None and row["id"] not in wanted:
                    continue
                if row["id"] in in_live or row["id"] in dup_skip or row["id"] in in_batch:
                    continue
                d = self._dir_for(label, row)
                ctx = naming.build_context(row, self.label_dirs.get(label, label))
                stem = naming.render(self.cfg.template_other, ctx)
                dst = self._free_name(d, stem, row["ext"], used)
                plan.items.append(PlanItem(
                    file_id=row["id"], src=row["path"], dst=str(dst),
                    group=f"file-{row['id']}", size=row["size"] or 0, label=label,
                ))

        plan.total_bytes = sum(i.size for i in plan.items)
        return plan

    # ---------- 视频四类 ----------
    def plan_videos(self, only_ids=None) -> Plan:
        wanted: set[int] | None = None
        if only_ids is not None:
            wanted = set(only_ids)
            if not wanted:
                return Plan()
        from .config import VIDEO_LABEL_NAMES

        plan = Plan()
        used: set[str] = set()
        # 只锁住还被认可的配对（含折叠副本）、未清理的重复副本和未完成批次
        used_ids = active_live_video_ids(self.db) | redundant_dup_ids(self.db) | in_unfinished_batch_ids(self.db)
        rows = self.db.q(
            "SELECT f.*, l.label AS vlabel FROM files f "
            "LEFT JOIN labels l ON l.file_id=f.id "
            "WHERE f.status='ok' AND f.kind='video' AND COALESCE(f.placed,0)=0 "
            "ORDER BY f.id"
        )
        for row in rows:
            if wanted is not None and row["id"] not in wanted:
                continue
            if row["id"] in used_ids:
                continue
            label = row["vlabel"]
            if label not in VIDEO_LABEL_NAMES:
                continue      # 还没分类的视频先留在原地
            d = Path(self.cfg.target) / "视频" / VIDEO_LABEL_NAMES[label]
            stem = os.path.splitext(row["name"])[0]
            dst = self._free_name(d, stem, row["ext"], used)
            plan.items.append(PlanItem(
                file_id=row["id"], src=row["path"], dst=str(dst),
                group=f"video-{row['id']}", size=row["size"] or 0, label=label,
            ))
        plan.total_bytes = sum(i.size for i in plan.items)
        return plan

    # ---------- 重复副本进暂存 ----------
    def plan_stage(self, only_ids=None) -> Plan:
        wanted: set[int] | None = None
        if only_ids is not None:
            wanted = set(only_ids)
            if not wanted:
                return Plan()
        plan = Plan()
        used: set[str] = set()
        staging = Path(self.cfg.staging_dir or os.path.join(self.cfg.target, "暂存")) / "重复"

        in_batch = in_unfinished_batch_ids(self.db)
        live_protected = active_live_photo_ids(self.db) | {
            r["video_id"] for r in self.db.q(
                "SELECT lp.video_id FROM live_pairs lp "
                "JOIN files pf ON pf.id = lp.photo_id "
                "JOIN files vf ON vf.id = lp.video_id "
                "WHERE lp.video_id IS NOT NULL "
                "AND lp.decision IN ('pending','confirmed') "
                "AND pf.status='ok' AND COALESCE(pf.placed,0)=0 "
                "AND vf.status='ok' AND COALESCE(vf.placed,0)=0"
            )
        }
        rows = self.db.q(
            "SELECT f.*, COALESCE(k.placed,0) AS k_placed FROM dup_members m "
            "JOIN files f ON f.id=m.file_id "
            "JOIN dup_groups g ON g.id=m.group_id "
            "JOIN files k ON k.id=g.keeper_id "
            "WHERE f.id != g.keeper_id AND f.status='ok' AND COALESCE(f.placed,0)=0 "
            "AND k.status='ok'"
        )
        for row in rows:
            if wanted is not None and row["id"] not in wanted:
                continue
            if row["id"] in in_batch:
                continue
            # 仅当保留者已不在原位时才保护挂在 live_pairs 上的副本；
            # 若保留者仍在原位有效，移入暂存后会自动把实况配对无缝改绑到保留者。
            if row["id"] in live_protected and row["k_placed"] != 0:
                continue
            dst = self._free_name(staging, os.path.splitext(row["name"])[0], row["ext"], used)
            plan.items.append(PlanItem(
                file_id=row["id"], src=row["path"], dst=str(dst),
                op="stage", group=f"dup-{row['id']}", size=row["size"] or 0,
                label="dup",
            ))
        plan.total_bytes = sum(i.size for i in plan.items)
        return plan

    # ---------- 检查 ----------
    def precheck(self, plan: Plan) -> list[str]:
        """搬之前的检查。返回问题清单，空表示可以动。"""
        problems: list[str] = []
        if not plan.items:
            problems.append("没有要搬的文件")
            return problems

        from .paths import drive_of, human_size

        if not self.cfg.target:
            problems.append("还没设整理目标目录")
            return problems
        if any(not os.path.isabs(it.dst) for it in plan.items):
            problems.append("目标路径不是绝对路径，先检查目标目录设置")
            return problems

        # 同盘搬动只是换个目录项，不占新空间；只有跨盘复制才吃目标盘容量
        need_by_drive: dict[str, int] = {}
        for it in plan.items:
            src_drive = drive_of(it.src)
            dst_drive = drive_of(it.dst)
            if os.path.normcase(src_drive) != os.path.normcase(dst_drive):
                need_by_drive[dst_drive] = need_by_drive.get(dst_drive, 0) + it.size

        for drive, need in need_by_drive.items():
            free = _free_space(drive)
            if free is None:
                problems.append(f"无法读取 {drive} 剩余空间，请检查磁盘或网络连接")
            elif need > free * 0.98:
                problems.append(
                    f"{drive} 只剩 {human_size(free)}，跨盘搬这批要 {human_size(need)}"
                )

        # 每个目标目录都要能写，抽样到不同的一级目录
        checked: set[str] = set()
        for it in plan.items:
            d = Path(os.path.dirname(it.dst))
            key = str(d).lower()
            if key in checked:
                continue
            checked.add(key)
            if len(checked) > 40:
                break
            try:
                d.mkdir(parents=True, exist_ok=True)
                probe_file = d / ".lp_write_test"
                probe_file.write_text("ok", encoding="utf-8")
                probe_file.unlink()
            except OSError as e:
                problems.append(f"目录写不进去：{d}（{e}）")
                break

        # 原地搬到原地没有意义，说明配置错了（全量检查）
        for it in plan.items:
            if os.path.normcase(os.path.dirname(it.dst)) == os.path.normcase(os.path.dirname(it.src)) \
                    and os.path.normcase(it.dst) == os.path.normcase(it.src):
                problems.append("有文件的目标位置就是原位置")
                break

        return problems


def _free_space(path: str) -> int | None:
    import shutil
    if not path:
        return None
    probe = path + os.sep if re.fullmatch(r"[A-Za-z]:", path) else path
    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return None
