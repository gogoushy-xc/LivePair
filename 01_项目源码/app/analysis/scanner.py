"""扫描：遍历来源目录，把每个文件的元数据写进库。

按硬盘类型调度。机械盘一次只读一个文件，避免磁头来回跑；固态盘并发读。
但读盘和解码是两条流水线——机械盘那边读到的文件立刻交给后台去解析，
磁盘不等人，这样既护盘又不浪费 CPU。
"""

from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..config import Config
from ..db import Database, now_str
from ..paths import is_subpath, norm, norm_key
from ..version import ENGINE_VERSION
from ..media import probe
from ..media.exiftool import ExifTool


@dataclass
class ScanStats:
    total: int = 0
    new: int = 0
    reused: int = 0
    failed: int = 0
    skipped: int = 0
    missing: int = 0
    reused_exif: int = 0
    elapsed: float = 0.0
    by_kind: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)

    def summary(self) -> str:
        ex = f"（同哈希免读 Exif {self.reused_exif:,}）" if self.reused_exif else ""
        return (f"扫了 {self.total:,} 个，新增 {self.new:,}{ex}，"
                f"复用 {self.reused:,}，读不出 {self.failed:,}，用时 {self.elapsed:.0f} 秒")


class Scanner:
    def __init__(self, cfg: Config, db: Database,
                 on_progress: Callable[[int, int, str], None] | None = None,
                 should_stop: Callable[[], bool] | None = None):
        self.cfg = cfg
        self.db = db
        self.on_progress = on_progress or (lambda done, total, note: None)
        self.should_stop = should_stop or (lambda: False)
        self._et = ExifTool()
        self._skip_roots: list[str] = []

    # ---------- 准备 ----------
    def _build_skip_roots(self) -> None:
        """目标目录、暂存目录、缓存目录都不能扫，否则会把自己产出的东西再吃一遍。"""
        s: list[str] = []
        if self.cfg.target:
            s.append(norm(self.cfg.target))
        if self.cfg.staging_dir:
            s.append(norm(self.cfg.staging_dir))
        from ..paths import cache_root
        s.append(norm(cache_root()))
        self._skip_roots = s

    def _skip_dir(self, d: str) -> bool:
        name = os.path.basename(d)
        if self.cfg.get("skip_system_dirs", True) and Config.is_system_dir(name):
            return True
        for root in self._skip_roots:
            if is_subpath(d, root) or norm(d) == root:
                return True
        return False

    # ---------- 遍历 ----------
    def _walk(self, root: str, disk: str) -> list[tuple[str, os.stat_result]]:
        """返回 [(路径, stat)]。固态盘并行遍历，机械盘串行。"""
        out: list[tuple[str, os.stat_result]] = []

        def take(d: str) -> None:
            try:
                with os.scandir(d) as it:
                    for e in it:
                        if self.should_stop():
                            return
                        try:
                            if e.is_dir(follow_symlinks=False):
                                if not self._skip_dir(e.path):
                                    subdirs.append(e.path)
                            elif e.is_file(follow_symlinks=False):
                                st = e.stat()
                                out.append((e.path, st))
                        except OSError:
                            continue
            except OSError:
                return

        if disk == "ssd":
            subdirs: list[str] = [root]
            while subdirs:
                batch, subdirs = subdirs, []
                with ThreadPoolExecutor(max_workers=self.cfg.parallel_ssd) as pool:
                    list(pool.map(take, batch))
        else:
            subdirs: list[str] = [root]
            while subdirs and not self.should_stop():
                d = subdirs.pop(0)
                before = len(out)
                take(d)
                # take 里往 subdirs 追加，这里顺序取，天然是深度优先
                _ = before

        return out

    # ---------- 主流程 ----------
    def scan(self) -> ScanStats:
        t0 = time.time()
        stats = ScanStats()
        self._build_skip_roots()

        sources = self.cfg.sources
        if not sources:
            stats.notes.append("没有添加来源文件夹")
            return stats

        scan_id = self.db.x(
            "INSERT INTO scans(started_at,engine_version,sources,status) VALUES(?,?,?,?)",
            (now_str(), ENGINE_VERSION, ",".join(s["path"] for s in sources), "running"),
        )

        known = self._known_files()
        pending: list[tuple[str, os.stat_result, str, str]] = []   # 路径, stat, 来源根, 盘型
        reachable_roots: set[str] = set()

        # 第一遍：遍历，把没缓存的挑出来
        for src in sources:
            root, disk = src["path"], src.get("disk", "hdd")
            if not os.path.isdir(root):
                stats.notes.append(f"来源不存在：{root}")
                continue
            reachable_roots.add(norm_key(root))
            files = self._walk(root, disk)
            stats.total += len(files)
            for path, st in files:
                if probe.kind_of(Path(path)) == "other":
                    stats.skipped += 1
                    continue
                sig = (st.st_size, int(st.st_mtime))
                old = known.get(norm_key(path))
                if old and old["status"] not in ("missing", "deleted") and old["size"] == sig[0] \
                        and int(old["mtime"]) == sig[1] \
                        and old["engine_version"] == ENGINE_VERSION:
                    stats.reused += 1
                    continue
                pending.append((path, st, root, disk))
            self.on_progress(stats.total, len(pending), f"遍历 {os.path.basename(root) or root}")

        # 第二遍前：先按 (类型, 大小) 做两级快筛去重，同哈希副本免读 ExifTool
        sha_by_path: dict[str, str] = {}
        reused_probe_by_path: dict[str, probe.ProbeResult] = {}
        rep_siblings: dict[str, list[tuple[str, os.stat_result, str, str]]] = {}
        to_probe: list[tuple[str, os.stat_result, str, str]] = []

        if pending and not self.should_stop():
            sha_by_path, reused_probe_by_path, rep_siblings, to_probe = self._prededupe_pending(pending)

        # 第二遍：只对唯一文件及每组同哈希的 1 个代表调用 ExifTool，其余副本直接拷贝元数据
        self.on_progress(stats.total, len(pending), "读元数据")
        by_disk: dict[str, list] = {"hdd": [], "ssd": []}
        for item in to_probe:
            by_disk.setdefault(item[3], []).append(item)

        _UPSERT_SQL = (
            "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,width,height,"
            "taken_at,taken_src,tz_offset,make,model,device,duration,motion_offset,"
            "motion_length,apple_id,micro_id,has_still_image_time,source_root,disk,"
            "scan_id,engine_version,status,note,created_at,sha256) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(path) DO UPDATE SET size=excluded.size,mtime=excluded.mtime,"
            "kind=excluded.kind,width=excluded.width,height=excluded.height,"
            "taken_at=excluded.taken_at,taken_src=excluded.taken_src,tz_offset=excluded.tz_offset,"
            "make=excluded.make,model=excluded.model,device=excluded.device,"
            "duration=excluded.duration,motion_offset=excluded.motion_offset,"
            "motion_length=excluded.motion_length,apple_id=excluded.apple_id,"
            "micro_id=excluded.micro_id,has_still_image_time=excluded.has_still_image_time,"
            "source_root=excluded.source_root,disk=excluded.disk,"
            "scan_id=excluded.scan_id,engine_version=excluded.engine_version,"
            "status=excluded.status,note=excluded.note,"
            "sha256=COALESCE(NULLIF(excluded.sha256,''), CASE WHEN files.size!=excluded.size OR CAST(files.mtime AS INTEGER)!=CAST(excluded.mtime AS INTEGER) THEN NULL ELSE files.sha256 END),"
            "phash=CASE WHEN files.size!=excluded.size OR CAST(files.mtime AS INTEGER)!=CAST(excluded.mtime AS INTEGER) THEN NULL ELSE files.phash END,"
            "frames=CASE WHEN files.size!=excluded.size OR CAST(files.mtime AS INTEGER)!=CAST(excluded.mtime AS INTEGER) THEN NULL ELSE files.frames END,"
            "placed=CASE WHEN files.size!=excluded.size OR CAST(files.mtime AS INTEGER)!=CAST(excluded.mtime AS INTEGER) THEN 0 ELSE files.placed END"
        )

        done = 0
        was_stopped = False

        # 先落库直接命中历史库同哈希的副本（0 次 ExifTool）
        if reused_probe_by_path and not self.should_stop():
            reused_rows = []
            for path, st, root, disk in pending:
                rp = reused_probe_by_path.get(path)
                if rp is None:
                    continue
                stats.new += 1
                stats.reused_exif += 1
                stats.by_kind[rp.kind] = stats.by_kind.get(rp.kind, 0) + 1
                reused_rows.append(self._row(scan_id, path, st, rp, root, disk, sha256=sha_by_path.get(path)))
                done += 1
            if reused_rows:
                self.db.xmany(_UPSERT_SQL, reused_rows)
                self.on_progress(stats.total, max(0, len(pending) - done),
                                 f"复用同哈希元数据 {done:,}/{len(pending):,}")

        try:
            for disk, items in by_disk.items():
                chunk = 150 if disk == "hdd" else 300
                for i in range(0, len(items), chunk):
                    if self.should_stop():
                        was_stopped = True
                        break
                    part = items[i:i + chunk]
                    paths = [x[0] for x in part]
                    try:
                        results = probe.probe_many(paths, self._et)
                    except Exception as e:
                        stats.notes.append(f"探测出错：{e}")
                        results = {}

                    rows = []
                    for path, st, root, _d in part:
                        r = results.get(path) or results.get(str(Path(path))) or probe.probe_file(path)
                        if r.status != "ok":
                            stats.failed += 1
                        stats.new += 1
                        stats.by_kind[r.kind] = stats.by_kind.get(r.kind, 0) + 1
                        rows.append(self._row(scan_id, path, st, r, root, disk, sha256=sha_by_path.get(path)))
                        done += 1

                        # 同批次同哈希的其他副本直接拷贝代表的元数据，免再读 ExifTool
                        for sib_path, sib_st, sib_root, sib_disk in rep_siblings.get(path, ()):
                            sib_r = self._clone_probe_for_copy(r, sib_path, sib_st)
                            if sib_r.status != "ok":
                                stats.failed += 1
                            stats.new += 1
                            stats.reused_exif += 1
                            stats.by_kind[sib_r.kind] = stats.by_kind.get(sib_r.kind, 0) + 1
                            rows.append(self._row(scan_id, sib_path, sib_st, sib_r, sib_root, sib_disk, sha256=sha_by_path.get(sib_path)))
                            done += 1

                    if rows:
                        self.db.xmany(_UPSERT_SQL, rows)
                    self.on_progress(stats.total, max(0, len(pending) - done),
                                     f"读元数据 {done:,}/{len(pending):,}")
                if was_stopped:
                    break
        finally:
            self._et.close()

        if was_stopped:
            stats.elapsed = time.time() - t0
            self.db.x(
                "UPDATE scans SET finished_at=?,status=?,total_files=?,new_files=?,"
                "reused_files=?,failed_files=? WHERE id=?",
                (now_str(), "stopped", stats.total, stats.new, stats.reused, stats.failed, scan_id),
            )
            self.on_progress(stats.total, max(0, len(pending) - done), "扫描已停止")
            return stats

        # 标记消失的文件（跳过本次未挂载/不存在的离线来源盘，避免外接盘拔出后误标 missing）
        gone = self._mark_missing(reachable_roots)
        stats.missing = gone
        if gone:
            stats.notes.append(f"{gone} 个文件已经不在了，从队列里摘掉")

        stats.elapsed = time.time() - t0
        self.db.x(
            "UPDATE scans SET finished_at=?,status=?,total_files=?,new_files=?,"
            "reused_files=?,failed_files=? WHERE id=?",
            (now_str(), "done", stats.total, stats.new, stats.reused, stats.failed, scan_id),
        )
        self.db.mark_engine()
        self.on_progress(stats.total, 0, "扫描结束")
        return stats

    # ---------- 辅助 ----------
    def _prededupe_pending(
        self, pending: list[tuple[str, os.stat_result, str, str]]
    ) -> tuple[dict[str, str], dict[str, probe.ProbeResult], dict[str, list], list]:
        """先按 (类型, 大小) 分桶，仅对同大小 >= 2 或撞上历史库同大小的新文件做两级指纹。
        同哈希副本直接复用历史库或本批代表的 Exif，减少重复读盘。
        """
        from . import dedupe as _dedupe

        pending_keys = {norm_key(it[0]) for it in pending}
        known_by_ks: dict[tuple[str, int], list] = {}
        for r in self.db.q(
            "SELECT id,path,kind,size,sha256,width,height,taken_at,taken_src,tz_offset,"
            "make,model,device,duration,motion_offset,motion_length,apple_id,micro_id,"
            "has_still_image_time,disk FROM files WHERE status='ok' AND size>0 AND engine_version=?",
            (ENGINE_VERSION,),
        ):
            if norm_key(r["path"]) in pending_keys:
                continue
            known_by_ks.setdefault((r["kind"], int(r["size"])), []).append(r)

        pend_by_ks: dict[tuple[str, int], list] = {}
        for item in pending:
            kind = probe.kind_of(Path(item[0]))
            sz = int(item[1].st_size)
            pend_by_ks.setdefault((kind, sz), []).append(item)

        qh_entries: list[dict] = []
        cand_groups: list[tuple[tuple[str, int], list, list]] = []
        unique_pending: list = []

        idx_seq = 1
        for ks, pitems in pend_by_ks.items():
            klist = known_by_ks.get(ks, [])
            if ks[1] <= 0 or (len(pitems) < 2 and not klist):
                unique_pending.extend(pitems)
                continue
            p_wrapped = []
            for it in pitems:
                e = {"id": idx_seq, "path": it[0], "disk": it[3], "item": it, "known": None}
                idx_seq += 1
                p_wrapped.append(e)
                qh_entries.append(e)
            k_wrapped = []
            for kr in klist:
                e = {"id": idx_seq, "path": kr["path"], "disk": kr["disk"] or "hdd", "item": None, "known": kr}
                idx_seq += 1
                k_wrapped.append(e)
                qh_entries.append(e)
            cand_groups.append((ks, p_wrapped, k_wrapped))

        if not qh_entries:
            return {}, {}, {}, list(pending)

        qh_map = _dedupe.hash_items_by_disk(
            qh_entries, _dedupe.quick_hash_of,
            ssd_workers=self.cfg.parallel_ssd,
            on_progress=self.on_progress, should_stop=self.should_stop,
            note="预去重快筛",
        )
        if self.should_stop():
            return {}, {}, {}, list(pending)

        full_todo: list[dict] = []
        sha_by_eid: dict[int, str] = {}
        surviving_groups: list[tuple[list[dict], list[dict]]] = []

        for _ks, p_wrapped, k_wrapped in cand_groups:
            by_qh: dict[str, list[dict]] = {}
            for e in p_wrapped + k_wrapped:
                qh = qh_map.get(e["id"], "")
                if qh:
                    by_qh.setdefault(qh, []).append(e)
            matched_pids: set[int] = set()
            for grp in by_qh.values():
                p_in = [e for e in grp if e["item"] is not None]
                k_in = [e for e in grp if e["known"] is not None]
                if not p_in or len(grp) < 2:
                    continue
                surviving_groups.append((p_in, k_in))
                for e in p_in:
                    matched_pids.add(e["id"])
                    full_todo.append(e)
                for e in k_in:
                    if e["known"]["sha256"]:
                        sha_by_eid[e["id"]] = e["known"]["sha256"]
                    else:
                        full_todo.append(e)
            for e in p_wrapped:
                if e["id"] not in matched_pids:
                    unique_pending.append(e["item"])

        if full_todo and not self.should_stop():
            computed = _dedupe.hash_items_by_disk(
                full_todo, _dedupe.sha256_of,
                ssd_workers=self.cfg.parallel_ssd,
                on_progress=self.on_progress, should_stop=self.should_stop,
                note="预去重算哈希",
            )
            sha_by_eid.update(computed)

        sha_by_path: dict[str, str] = {}
        reused_probe_by_path: dict[str, probe.ProbeResult] = {}
        rep_siblings: dict[str, list] = {}
        to_probe: list = list(unique_pending)

        for p_in, k_in in surviving_groups:
            known_by_sha: dict[str, object] = {}
            for ke in k_in:
                s = sha_by_eid.get(ke["id"], "")
                if s and s not in known_by_sha:
                    known_by_sha[s] = ke["known"]

            p_by_sha: dict[str, list] = {}
            for pe in p_in:
                s = sha_by_eid.get(pe["id"], "")
                if not s:
                    to_probe.append(pe["item"])
                    continue
                sha_by_path[pe["item"][0]] = s
                if s in known_by_sha:
                    kr = known_by_sha[s]
                    reused_probe_by_path[pe["item"][0]] = self._probe_from_db_row(kr, pe["item"][0], pe["item"][1])
                else:
                    p_by_sha.setdefault(s, []).append(pe["item"])

            for _s, grp_items in p_by_sha.items():
                rep = grp_items[0]
                to_probe.append(rep)
                if len(grp_items) > 1:
                    rep_siblings[rep[0]] = grp_items[1:]

        return sha_by_path, reused_probe_by_path, rep_siblings, to_probe

    @staticmethod
    def _probe_from_db_row(row, path: str, st: os.stat_result) -> probe.ProbeResult:
        r = probe.ProbeResult(
            kind=row["kind"], status="ok",
            width=int(row["width"] or 0), height=int(row["height"] or 0),
            taken_at=row["taken_at"] or "", taken_src=row["taken_src"] or "",
            tz_offset=row["tz_offset"],
            make=row["make"] or "", model=row["model"] or "", device=row["device"] or "",
            duration=float(row["duration"] or 0.0),
            motion_offset=int(row["motion_offset"] or 0),
            motion_length=int(row["motion_length"] or 0),
            apple_id=row["apple_id"] or "", micro_id=row["micro_id"] or "",
            has_still_image_time=bool(row["has_still_image_time"]),
        )
        return Scanner._adjust_copy_time(r, path, st)

    @staticmethod
    def _clone_probe_for_copy(src: probe.ProbeResult, path: str, st: os.stat_result) -> probe.ProbeResult:
        r = probe.ProbeResult(
            kind=src.kind, status=src.status, note=src.note,
            width=src.width, height=src.height,
            taken_at=src.taken_at, taken_src=src.taken_src, tz_offset=src.tz_offset,
            make=src.make, model=src.model, device=src.device,
            duration=src.duration,
            motion_offset=src.motion_offset, motion_length=src.motion_length,
            apple_id=src.apple_id, micro_id=src.micro_id,
            has_still_image_time=src.has_still_image_time,
        )
        return Scanner._adjust_copy_time(r, path, st)

    @staticmethod
    def _adjust_copy_time(r: probe.ProbeResult, path: str, st: os.stat_result) -> probe.ProbeResult:
        if r.taken_src in ("mtime", "ctime", "filename", ""):
            from datetime import datetime
            guessed = probe.guess_taken_from_name(Path(path).name)
            if guessed:
                r.taken_at = guessed
                r.taken_src = "filename"
            else:
                r.taken_at = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                r.taken_src = "mtime"
            r.tz_offset = None
        return r

    def _row(self, scan_id: int, path: str, st: os.stat_result,
             r: probe.ProbeResult, root: str, disk: str,
             sha256: str | None = None) -> tuple:
        p = Path(path)
        return (
            norm(path), norm(str(p.parent)), p.name, p.suffix.lower(),
            st.st_size, st.st_mtime, st.st_ctime,
            r.kind, r.width, r.height,
            r.taken_at, r.taken_src, r.tz_offset,
            r.make, r.model, r.device, r.duration,
            r.motion_offset, r.motion_length,
            r.apple_id, r.micro_id, 1 if r.has_still_image_time else 0,
            norm(root), disk, scan_id, ENGINE_VERSION,
            r.status, r.note, now_str(),
            sha256 or None,
        )

    def _known_files(self) -> dict[str, dict]:
        rows = self.db.q(
            "SELECT path,size,mtime,engine_version,status FROM files"
        )
        return {norm_key(r["path"]): {"size": r["size"], "mtime": r["mtime"],
                                      "engine_version": r["engine_version"],
                                      "status": r["status"]} for r in rows}

    def _mark_missing(self, reachable_roots: set[str] | None = None) -> int:
        """把库里记着、但磁盘上已经没有的文件标出来。未挂载的离线来源盘跳过。"""
        missing_ids: list[tuple[int]] = []
        rows = self.db.q("SELECT id,path,source_root FROM files WHERE status='ok'")
        for r in rows:
            sr = r["source_root"] or ""
            if reachable_roots is not None and sr and norm_key(sr) not in reachable_roots:
                continue
            if not os.path.exists(r["path"]):
                missing_ids.append((r["id"],))
        if missing_ids:
            self.db.xmany("UPDATE files SET status='missing' WHERE id=?", missing_ids)
        return len(missing_ids)


def content_key(row) -> str:
    """内容指纹。有哈希用哈希，没有用大小+修改时间凑，保证改名不丢决定。"""
    try:
        sha = row["sha256"]
    except (KeyError, IndexError):
        sha = None
    if sha:
        return "sha256:" + sha
    return f"sig:{row['size']}:{int(row['mtime'])}"
