"""去重：只做字节完全一致。

先比大小，大小不同直接排除；大小相同才算哈希，哈希相同才算重复。
这一步能省掉九成的读取——两万个文件里，同尺寸的往往只有几百个。

选出保留哪一份的优先级：目标盘 > 固态 > 本地 > 路径短。
"""

from __future__ import annotations

import hashlib
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

from ..db import Database, now_str
from ..paths import drive_of, human_size


@dataclass
class DupStats:
    candidates: int = 0        # 参与比对的文件数
    hashed: int = 0            # 实际算哈希的文件数
    groups: int = 0            # 重复组数
    redundant: int = 0         # 多出来的副本数
    reclaimable: int = 0       # 这些副本占多少字节
    elapsed: float = 0.0
    notes: list = field(default_factory=list)

    def summary(self) -> str:
        return (f"{self.groups:,} 组重复，多出 {self.redundant:,} 个文件，"
                f"占 {human_size(self.reclaimable)}，用时 {self.elapsed:.0f} 秒")


def quick_hash_of(path: str, block: int = 65536) -> str:
    """两级去重第一级：只读头尾各 64KB + 文件字节数，毫秒级筛掉凑巧同大小的不同文件。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        fsize = f.tell()
        h.update(str(fsize).encode("ascii") + b":")
        f.seek(0)
        if fsize <= block * 2:
            h.update(f.read())
        else:
            h.update(f.read(block))
            f.seek(fsize - block)
            h.update(f.read(block))
    return h.hexdigest()


def sha256_of(path: str, block: int = 4 * 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(block)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def hash_items_by_disk(
    items: list,
    hash_fn: Callable[[str], str],
    *,
    ssd_workers: int = 4,
    on_progress: Callable[[int, int, str], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    note: str = "算哈希",
) -> dict[int, str]:
    """按盘型调度哈希计算：机械盘/NAS 强制单线程顺序读护盘，SSD 并发读提速。"""
    import threading
    if not items:
        return {}
    progress = on_progress or (lambda d, t, n: None)
    stopped = should_stop or (lambda: False)
    total = len(items)
    done = 0
    done_lock = threading.Lock()
    out: dict[int, str] = {}

    hdd_items = [it for it in items if (it["disk"] if isinstance(it, dict) or hasattr(it, "keys") else "hdd") != "ssd"]
    ssd_items = [it for it in items if (it["disk"] if isinstance(it, dict) or hasattr(it, "keys") else "hdd") == "ssd"]

    def _run_one(item):
        nonlocal done
        if stopped():
            return None
        try:
            digest = hash_fn(item["path"])
        except OSError:
            digest = ""
        with done_lock:
            done += 1
            cur_done = done
        if cur_done == 1 or cur_done % 25 == 0 or cur_done == total:
            progress(total, total - cur_done, note)
        return (item["id"], digest)

    progress(total, total, note)
    # 1. 机械盘 / NAS：严格单线程顺序读，避免磁头来回寻道掉速
    for it in hdd_items:
        if stopped():
            break
        res = _run_one(it)
        if res and res[1]:
            out[res[0]] = res[1]

    # 2. 固态盘：多线程并发读
    if ssd_items and not stopped():
        with ThreadPoolExecutor(max_workers=max(1, ssd_workers)) as pool:
            for res in pool.map(_run_one, ssd_items):
                if res and res[1]:
                    out[res[0]] = res[1]

    return out


def find_duplicates(db: Database,
                    target_root: str = "",
                    on_progress: Callable[[int, int, str], None] | None = None,
                    should_stop: Callable[[], bool] | None = None,
                    workers: int = 4) -> DupStats:
    t0 = time.time()
    stats = DupStats()
    progress = on_progress or (lambda d, t, n: None)
    stopped = should_stop or (lambda: False)

    # 清掉上一轮的组
    db.x("DELETE FROM dup_members")
    db.x("DELETE FROM dup_groups")

    rows = db.q(
        "SELECT id,path,size,kind,sha256,disk,source_root FROM files "
        "WHERE status='ok' AND COALESCE(placed,0)=0 AND kind IN ('photo','video')"
    )
    if not rows:
        stats.elapsed = time.time() - t0
        return stats

    # 1. 按 (类型, 大小) 分桶
    buckets: dict[tuple, list] = {}
    for r in rows:
        buckets.setdefault((r["kind"], r["size"]), []).append(r)

    # 2. 只处理候选桶：大文件（>256KB）且有多份未算哈希时先头尾 64KB 快筛；小文件或仅 1 份未算时直接算 SHA-256
    cand_buckets: list[tuple[tuple, list]] = []
    qh_todo: list = []
    full_todo: list = []
    for key, items in buckets.items():
        if len(items) < 2 or key[1] <= 0:
            continue
        stats.candidates += len(items)
        unhashed = [it for it in items if not it["sha256"]]
        if not unhashed:
            continue
        if key[1] <= 256 * 1024 or (len(unhashed) == 1 and len(items) == 2):
            full_todo.extend(unhashed)
        else:
            cand_buckets.append((key, items))
            qh_todo.extend(items)

    # 3. 两级指纹（按盘型调度：机械盘/NAS 单线程顺序读，SSD 并发读）
    if qh_todo and not stopped():
        qh_map = hash_items_by_disk(
            qh_todo, quick_hash_of, ssd_workers=workers,
            on_progress=progress, should_stop=stopped, note="快筛指纹",
        )
        for _key, items in cand_buckets:
            by_qh: dict[str, list] = {}
            for it in items:
                qh = qh_map.get(it["id"], "")
                if qh:
                    by_qh.setdefault(qh, []).append(it)
            for grp in by_qh.values():
                if len(grp) < 2:
                    continue
                for it in grp:
                    if not it["sha256"]:
                        full_todo.append(it)

    if full_todo and not stopped():
        sha_map = hash_items_by_disk(
            full_todo, sha256_of, ssd_workers=workers,
            on_progress=progress, should_stop=stopped, note="算哈希",
        )
        updates = [(digest, fid) for fid, digest in sha_map.items()]
        if updates:
            db.xmany("UPDATE files SET sha256=? WHERE id=?", updates)
            stats.hashed += len(updates)

    if stopped():
        stats.elapsed = time.time() - t0
        progress(0, 0, "去重已停止")
        return stats

    # 4. 重新按 (kind, size, sha256) 分组兜底，防止尺寸不一致的脏哈希误合并
    rows = db.q(
        "SELECT id,path,size,kind,sha256,disk,source_root FROM files "
        "WHERE status='ok' AND COALESCE(placed,0)=0 "
        "AND sha256 IS NOT NULL AND sha256!=''"
    )
    by_hash: dict[tuple[str, int, str], list] = {}
    for r in rows:
        by_hash.setdefault((r["kind"], r["size"], r["sha256"]), []).append(r)

    target_drive = drive_of(target_root) if target_root else ""
    created = now_str()

    def _dedupe_physical_aliases(group: list) -> list:
        """剔除指向同一物理文件的路径别名（大小写不同、软链、映射盘 Z:\ 与 \\nas\share 混扫）。"""
        seen_real: set[str] = set()
        seen_ino: set[tuple[int, int]] = set()
        out: list = []
        for it in group:
            raw_p = it["path"]
            try:
                rp = os.path.normcase(os.path.realpath(raw_p))
            except OSError:
                rp = os.path.normcase(os.path.abspath(raw_p))
            if rp in seen_real:
                continue
            try:
                st = os.stat(raw_p)
                if st.st_ino and st.st_dev:
                    ino_k = (int(st.st_dev), int(st.st_ino))
                    if ino_k in seen_ino:
                        continue
                    seen_ino.add(ino_k)
            except OSError:
                pass
            seen_real.add(rp)
            out.append(it)
        return out

    with db.batch():
        for (_kind, _size, digest), raw_items in by_hash.items():
            if len(raw_items) < 2:
                continue
            items = _dedupe_physical_aliases(raw_items)
            if len(items) < 2:
                continue
            keeper = pick_keeper(items, target_drive)
            gid = db.x(
                "INSERT INTO dup_groups(kind,sha256,keeper_id,signature,created_at) VALUES(?,?,?,?,?)",
                (items[0]["kind"], digest, keeper["id"], digest[:8], created),
            )
            db.xmany(
                "INSERT OR IGNORE INTO dup_members(group_id,file_id) VALUES(?,?)",
                [(gid, it["id"]) for it in items],
            )
            stats.groups += 1
            stats.redundant += len(items) - 1
            stats.reclaimable += (len(items) - 1) * items[0]["size"]

    stats.elapsed = time.time() - t0
    progress(0, 0, "去重结束")
    return stats


def pick_keeper(items: list, target_drive: str):
    """决定哪一份留下。目标盘优先，其次固态，再其次路径短。"""

    def score(r) -> tuple:
        d = drive_of(r["path"])
        return (
            1 if target_drive and d == target_drive else 0,
            1 if (r["disk"] or "") == "ssd" else 0,
            -len(r["path"]),
        )

    return max(items, key=score)


def list_groups(db: Database, limit: int = 50, offset: int = 0) -> list[dict]:
    """取重复组，带上成员信息，给界面用。"""
    groups = db.q(
        "SELECT * FROM dup_groups ORDER BY id LIMIT ? OFFSET ?", (limit, offset)
    )
    out = []
    for g in groups:
        members = db.q(
            "SELECT f.* FROM dup_members m JOIN files f ON f.id=m.file_id "
            "WHERE m.group_id=? ORDER BY f.id",
            (g["id"],),
        )
        out.append({
            "id": g["id"],
            "kind": g["kind"],
            "signature": g["signature"],
            "keeper_id": g["keeper_id"],
            "size": members[0]["size"] if members else 0,
            "members": [dict(m) for m in members],
        })
    return out


def group_count(db: Database) -> int:
    return db.scalar("SELECT COUNT(*) FROM dup_groups") or 0


def redundant_total(db: Database) -> tuple[int, int]:
    """多出来的文件数、总字节数。"""
    n = db.scalar(
        "SELECT COALESCE(SUM(cnt-1),0) FROM ("
        "  SELECT COUNT(*) AS cnt FROM dup_members GROUP BY group_id)"
    ) or 0
    size = db.scalar(
        "SELECT COALESCE(SUM(f.size),0) FROM dup_members m "
        "JOIN files f ON f.id=m.file_id JOIN dup_groups g ON g.id=m.group_id "
        "WHERE f.id != g.keeper_id"
    ) or 0
    return int(n), int(size)
