"""执行搬动：复制 → 校验 → 删源，全程记账，可撤回、可续跑。

几条不能破的规矩：
- 实况成对的两个文件是一个事务，都成功才删源，一个失败两个都留着。
- 目标位置已经有东西就跳过，绝不覆盖。
- 每一步都写 journal，关窗口、断电之后能接着来。
- 同盘用原子改名，跨盘才复制并校验指纹。
"""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import sqlite3
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import logutil
from .analysis.dedupe import sha256_of
from .analysis.scanner import content_key
from .config import Config
from .media.trash import permanent_delete, to_recycle_bin
from .db import Database, now_str
from .paths import drive_of, human_size, logs_dir
from .planner import Plan, PlanItem, Planner

DONE_STATES = ("done", "reverted")


@dataclass
class ExecResult:
    batch_id: int = 0
    total: int = 0
    done: int = 0
    failed: int = 0
    skipped: int = 0
    interrupted: bool = False
    bytes_moved: int = 0
    elapsed: float = 0.0
    notes: list = field(default_factory=list)
    issues: list = field(default_factory=list)   # [(路径, 原因)]

    def summary(self) -> str:
        tail = "，中途停下了" if self.interrupted else ""
        return (f"完成 {self.done:,} / {self.total:,}，失败 {self.failed:,}，"
                f"跳过 {self.skipped:,}，搬了 {human_size(self.bytes_moved)}{tail}")


@dataclass
class UndoResult:
    ok: bool = False
    done: int = 0
    failed: int = 0
    reason: str = ""
    issues: list = field(default_factory=list)

    def summary(self) -> str:
        if not self.ok:
            return f"没撤回：{self.reason}"
        return f"撤回 {self.done:,} 个，失败 {self.failed:,}"



def _copy_and_hash(src: str, dst: str, block: int = 4 * 1024 * 1024) -> tuple[int, str]:
    """4MB 分块流式独占创建复制 + fsync 落盘 + 同步算源 SHA-256（防 TOCTOU 覆盖与页缓存假验真）。"""
    h = hashlib.sha256()
    total = 0
    with open(src, "rb") as fin, open(dst, "xb") as fout:
        while True:
            chunk = fin.read(block)
            if not chunk:
                break
            fout.write(chunk)
            h.update(chunk)
            total += len(chunk)
        fout.flush()
        os.fsync(fout.fileno())
    try:
        shutil.copystat(src, dst)
    except OSError:
        pass
    return total, h.hexdigest()


class Executor:
    def __init__(self, db: Database, cfg: Config,
                 on_progress: Callable[[int, int, str], None] | None = None,
                 should_stop: Callable[[], bool] | None = None):
        self.db = db
        self.cfg = cfg
        # 全项目统一进度回调约定：(total, left, note)，已完成数 = max(0, total - left)
        self.progress = on_progress or (lambda total, left, note: None)
        self.stopped = should_stop or (lambda: False)
        self.log = logutil.log()
        self._created_dirs: set[str] = set()

    def _ensure_dir(self, parent: Path) -> None:
        key = os.path.normcase(os.path.normpath(str(parent)))
        if key not in self._created_dirs:
            parent.mkdir(parents=True, exist_ok=True)
            self._created_dirs.add(key)

    # ---------------------------------------------------------------- 准备
    def prepare(self, plan: Plan, kind: str = "move") -> int:
        """把计划写进 journal，但一个文件都不动。"""
        problems = Planner(self.db, self.cfg).precheck(plan)
        if problems:
            raise RuntimeError("；".join(problems))

        created = now_str()
        batch_id = self.db.x(
            "INSERT INTO batches(kind,status,total,done,failed,target_root,note,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (kind, "running", len(plan.items), 0, 0, self.cfg.target, "", created),
        )
        rows = [
            (batch_id, it.file_id, seq, it.group or f"one-{batch_id}-{seq}",
             it.op, it.src, it.dst, it.size, 0, "planned", it.note, created, created)
            for seq, it in enumerate(plan.items, 1)
        ]
        self.db.xmany(
            "INSERT INTO journal(batch_id,file_id,seq,grp,op,src,dst,size,mtime,"
            "state,note,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        self.log.info("批次 %s 建好，%s 个文件", batch_id, len(plan.items))
        return batch_id

    # ---------------------------------------------------------------- 执行
    def run(self, plan: Plan | None = None, batch_id: int | None = None,
            kind: str = "move") -> ExecResult:
        t0 = time.time()
        result = ExecResult()

        if plan is not None and batch_id is None:
            batch_id = self.prepare(plan, kind)
        if batch_id is None:
            raise ValueError("要么给计划，要么给一个已有批次号")

        batch = self.db.q1("SELECT * FROM batches WHERE id=?", (batch_id,))
        if not batch:
            raise ValueError(f"批次 {batch_id} 不存在")
        result.batch_id = batch_id
        self.db.x("UPDATE batches SET status='running' WHERE id=?", (batch_id,))

        jobs = self.db.q(
            "SELECT * FROM journal WHERE batch_id=? AND state NOT IN ('done','reverted') "
            "ORDER BY seq", (batch_id,)
        )
        result.total = len(jobs)
        if not jobs:
            self.db.x("UPDATE batches SET status='done',finished_at=? WHERE id=?",
                      (now_str(), batch_id))
            result.elapsed = time.time() - t0
            return result

        # 按事务组排，组内顺序不动
        groups: OrderedDict[str, list] = OrderedDict()
        for j in jobs:
            groups.setdefault(j["grp"] or f"one-{j['id']}", []).append(j)

        # 启动时读一次已有计数（兼容中断续跑），循环内用内存计数替代每组 2 次全批次 SELECT COUNT(*)
        counts_row = self.db.q1(
            "SELECT "
            "SUM(CASE WHEN state='done' THEN 1 ELSE 0 END) AS done_cnt, "
            "SUM(CASE WHEN state='failed' THEN 1 ELSE 0 END) AS failed_cnt "
            "FROM journal WHERE batch_id=?",
            (batch_id,),
        )
        batch_counts = [
            int((counts_row["done_cnt"] if counts_row else 0) or 0),
            int((counts_row["failed_cnt"] if counts_row else 0) or 0),
        ]
        self._created_dirs.clear()

        finished = 0
        self.progress(result.total, result.total, "开始搬动")
        for grp, items in groups.items():
            if self.stopped():
                result.interrupted = True
                break

            ok, moved, issue = self._run_group(
                items, batch_id=batch_id, batch_counts=batch_counts,
            )
            finished += len(items)
            if ok:
                result.done += len(items)
                result.bytes_moved += moved
            else:
                result.failed += len(items)
                result.issues.append((grp, issue))
                if len(items) == 1:
                    batch_counts[1] += 1
                else:
                    # 多文件事务组失败可能出现罕见半回滚（部分 done / 部分 failed），回读确保账实一致
                    c_row = self.db.q1(
                        "SELECT "
                        "SUM(CASE WHEN state='done' THEN 1 ELSE 0 END) AS done_cnt, "
                        "SUM(CASE WHEN state='failed' THEN 1 ELSE 0 END) AS failed_cnt "
                        "FROM journal WHERE batch_id=?",
                        (batch_id,),
                    )
                    batch_counts[0] = int((c_row["done_cnt"] if c_row else 0) or 0)
                    batch_counts[1] = int((c_row["failed_cnt"] if c_row else 0) or 0)
                self.db.x(
                    "UPDATE batches SET done=?, failed=? WHERE id=?",
                    (batch_counts[0], batch_counts[1], batch_id),
                )
            self.progress(result.total, result.total - finished,
                          os.path.basename(items[0]["src"]) if items else "")

        status = "interrupted" if result.interrupted else (
            "partial" if result.failed else "done"
        )
        self.db.x(
            "UPDATE batches SET status=?,finished_at=? WHERE id=? AND status!='reverted'",
            (status, now_str() if status != "interrupted" else None, batch_id),
        )
        # 重复副本移入暂存后，把挂在被移走副本上的活跃实况配对无缝改绑到保留者并解除冲突
        staged_ids = [
            int(r["file_id"]) for r in self.db.q(
                "SELECT file_id FROM journal WHERE batch_id=? AND op='stage' "
                "AND state='done' AND file_id IS NOT NULL",
                (batch_id,),
            )
        ]
        if staged_ids:
            from .analysis import livepair as _lp
            _lp.sync_live_pairs_after_file_removed(self.db, staged_ids)
        result.elapsed = time.time() - t0
        result.notes.append(f"批次 {batch_id}：{status}")
        self.log.info("批次 %s %s：%s", batch_id, status, result.summary())
        self.write_report(batch_id, result)
        return result

    def _run_group(
        self,
        items: list,
        batch_id: int | None = None,
        batch_counts: list[int] | None = None,
    ) -> tuple[bool, int, str]:
        """一个事务组。返回 (是否成功, 搬动字节, 失败原因)。"""
        placed: list[tuple] = []   # (journal行, 源是否已被改名移走)
        total_bytes = 0

        for j in items:
            src, dst = j["src"], j["dst"]
            if not os.path.exists(src):
                self._state(j["id"], "failed", "源文件已经不在了")
                self._rollback(placed)
                return False, 0, f"源文件不在了：{src}"

            try:
                self._ensure_dir(Path(dst).parent)
                same_drive = os.path.normcase(drive_of(src)) == os.path.normcase(drive_of(dst))
                src_gone = False
                if same_drive:
                    try:
                        # Windows 上 os.rename 遇已存在目标会原子抛 FileExistsError，省去多余 SMB exists() 往返；
                        # POSIX 上 os.rename 会静默覆盖，需先判重保护。
                        if os.name != "nt" and os.path.exists(dst):
                            raise FileExistsError(f"目标已存在：{dst}")
                        os.rename(src, dst)
                        placed.append((j, True))     # 先登记，回滚才找得到
                        src_gone = True
                        note = "同盘原子改名"
                    except OSError as e:
                        if e.errno != errno.EXDEV and getattr(e, "winerror", None) != 17:
                            raise
                        same_drive = False
                if not same_drive:
                    if os.path.exists(dst):
                        raise FileExistsError(f"目标已存在：{dst}")
                    copied_bytes, src_sha = _copy_and_hash(src, dst)
                    self._state(j["id"], "copied", "已复制")
                    if os.path.getsize(dst) != copied_bytes or sha256_of(dst) != src_sha:
                        raise OSError("复制后指纹对不上")
                    src_gone = False
                    note = "跨盘流式复制并校验指纹"
                if not src_gone or len(items) > 1:
                    self._state(j["id"], "verified", note)
                if not src_gone:
                    placed.append((j, False))
                total_bytes += j["size"] or 0
            except FileExistsError:
                self._state(j["id"], "failed", "目标位置已有同名文件")
                self._rollback(placed)
                return False, 0, f"目标已存在，没覆盖：{dst}"
            except (OSError, shutil.Error) as e:
                self._state(j["id"], "failed", str(e))
                self._rollback(placed)
                # 本次复制了一半的残片也要清掉
                try:
                    if os.path.exists(dst) and not os.path.exists(src):
                        pass
                    elif os.path.exists(dst):
                        os.remove(dst)
                except OSError:
                    pass
                return False, 0, f"{src}：{e}"

        # 整组都到位了，才删源；若中途删源失败，清理未删源项的目标副本并尽力回滚已删源项
        deleted_items: list[tuple] = []
        for idx, (j, src_gone) in enumerate(placed):
            if src_gone:
                deleted_items.append((j, True))
                continue
            try:
                os.remove(j["src"])
                deleted_items.append((j, False))
            except OSError as e:
                self._state(j["id"], "failed", f"删原件失败：{e}")
                for rem_j, rem_gone in placed[idx:]:
                    if rem_gone:
                        # 同盘改名项原位置已空，必须还原回原位；若还原失败则按 done 记账防成孤儿
                        restored = False
                        try:
                            if os.path.exists(rem_j["dst"]) and not os.path.exists(rem_j["src"]):
                                os.replace(rem_j["dst"], rem_j["src"])
                                restored = True
                        except OSError as r_err:
                            self.log.warning("同组还原同盘项 %s 失败：%s", rem_j["dst"], r_err)
                        if restored:
                            self._state(rem_j["id"], "failed", "同组删原件失败，同盘项已还原原位")
                        else:
                            self._state(rem_j["id"], "done", "同盘项已在目标位且还原失败（保持账实一致）")
                            self._mark_file_placed(rem_j)
                    else:
                        if os.path.exists(rem_j["src"]) and os.path.exists(rem_j["dst"]):
                            try:
                                os.remove(rem_j["dst"])
                            except OSError:
                                pass
                        if rem_j["id"] != j["id"]:
                            self._state(rem_j["id"], "failed", "同组删原件失败，已清理目标副本")
                for prev_j, prev_same_drive in reversed(deleted_items):
                    rolled = False
                    try:
                        if os.path.exists(prev_j["dst"]) and not os.path.exists(prev_j["src"]):
                            if prev_same_drive:
                                os.replace(prev_j["dst"], prev_j["src"])
                                rolled = True
                            else:
                                _rb_sz, dst_sha = _copy_and_hash(prev_j["dst"], prev_j["src"])
                                if os.path.getsize(prev_j["src"]) == _rb_sz and sha256_of(prev_j["src"]) == dst_sha:
                                    os.remove(prev_j["dst"])
                                    rolled = True
                                else:
                                    try:
                                        os.remove(prev_j["src"])
                                    except OSError:
                                        pass
                    except OSError as re_err:
                        if os.path.exists(prev_j["dst"]) and os.path.exists(prev_j["src"]):
                            try:
                                os.remove(prev_j["src"])
                            except OSError:
                                pass
                        self.log.warning("删源失败后回滚 %s 失败：%s", prev_j["dst"], re_err)
                    if rolled:
                        self._state(prev_j["id"], "failed", "同组删原件失败，已回滚原位")
                    else:
                        self._state(prev_j["id"], "done", "原件已删且目标已到位（同组另一文件删源失败）")
                        self._mark_file_placed(prev_j)
                return False, 0, f"删原件失败：{j['src']}"

        # 先在写锁外获取目标 mtime，再单事务合并提交 journal + files + batches
        mtimes: list[float] = []
        for j, _ in placed:
            if j["file_id"]:
                try:
                    mtimes.append(Path(j["dst"]).stat().st_mtime)
                except OSError:
                    mtimes.append(0.0)
            else:
                mtimes.append(0.0)

        with self.db.batch():
            for (j, _), mtime in zip(placed, mtimes):
                self._state(j["id"], "done", "完成")
                self._mark_file_placed(j, mtime=mtime)
            if batch_id is not None and batch_counts is not None:
                batch_counts[0] += len(placed)
                self.db.x(
                    "UPDATE batches SET done=?, failed=? WHERE id=?",
                    (batch_counts[0], batch_counts[1], batch_id),
                )

        return True, total_bytes, ""

    def _rollback(self, placed: list[tuple]) -> None:
        """组里有一个失败，整组回到动之前。"""
        for j, src_gone in reversed(placed):
            try:
                if src_gone and os.path.exists(j["dst"]):
                    os.replace(j["dst"], j["src"])
                elif os.path.exists(j["dst"]) and os.path.exists(j["src"]):
                    os.remove(j["dst"])
            except OSError as e:
                self.log.warning("回滚失败 %s：%s", j["dst"], e)
            self._state(j["id"], "failed", "同组有文件失败，整组回滚")

    def _state(self, jid: int, state: str, note: str = "") -> None:
        self.db.x("UPDATE journal SET state=?,note=?,updated_at=? WHERE id=?",
                  (state, note, now_str(), jid))

    def _mark_file_placed(self, j, mtime: float | None = None) -> None:
        """搬完了更新库里的路径，免得下次扫描把它当丢失文件。"""
        if not j["file_id"]:
            return
        dst = Path(j["dst"])
        if mtime is None:
            try:
                mtime = dst.stat().st_mtime
            except OSError:
                mtime = 0
        try:
            # 目标文件已落盘验真，同路径旧行（如用户手动删过旧归档）直接清理，防止 UNIQUE 冲突中断整批
            self.db.x(
                "DELETE FROM files WHERE path=? AND id!=?",
                (j["dst"], j["file_id"]),
            )
            self.db.x(
                "UPDATE files SET path=?,dir=?,name=?,ext=?,mtime=?,placed=1,status='ok' WHERE id=?",
                (j["dst"], str(dst.parent), dst.name, dst.suffix.lower(), mtime, j["file_id"]),
            )
        except sqlite3.Error as e:
            self.log.warning("更新已归位文件路径失败 (%s -> %s)：%s", j["file_id"], j["dst"], e)

    # ---------------------------------------------------------------- 删除重复副本
    @staticmethod
    def _same_bytes(row, keeper, verified_keepers: dict[int, str] | None = None) -> str:
        """删之前再确认一次：被删副本与保留者都要复算真实 SHA-256，绝不盲信旧库。"""
        if not keeper:
            return "保留者不在库里"
        if not row["sha256"] or not keeper["sha256"]:
            return "缺 SHA-256，不敢删"
        if row["sha256"] != keeper["sha256"]:
            return "与保留者的哈希不同"
        if not os.path.isfile(keeper["path"]):
            return "保留者文件已经不在了"
        try:
            if os.path.exists(row["path"]) and os.path.samefile(row["path"], keeper["path"]):
                return "副本与保留者指向同一个物理文件，拒绝删除"
        except OSError:
            pass
        try:
            if sha256_of(row["path"]) != keeper["sha256"]:
                return "删前复算副本哈希对不上"
        except OSError as e:
            return f"源文件读不出：{e}"

        # 复算保留者真实字节，防止扫描后保留者被外部改写导致误删唯一原版
        kid = keeper["id"]
        if verified_keepers is not None and kid in verified_keepers:
            k_real = verified_keepers[kid]
        else:
            try:
                k_real = sha256_of(keeper["path"])
            except OSError as e:
                return f"保留者文件读不出：{e}"
            if verified_keepers is not None:
                verified_keepers[kid] = k_real
        if k_real != keeper["sha256"]:
            return "保留者文件内容已被修改，不敢删副本"
        return ""

    def delete_duplicates(self, only_ids=None, permanent: bool = False) -> ExecResult:
        """把字节完全一致的重复副本删掉，留一套。

        默认移进 Windows 回收站，手滑能从回收站捞回来；permanent=True 才彻底删。
        调用方（界面）必须先弹确认框。这里负责二次校验哈希、逐条记账、写报告。
        """
        t0 = time.time()
        result = ExecResult()
        rows = self.db.q(
            "SELECT f.*, g.id AS group_id, g.keeper_id, g.sha256 AS group_sha "
            "FROM dup_members m JOIN files f ON f.id=m.file_id "
            "JOIN dup_groups g ON g.id=m.group_id "
            "WHERE f.id!=g.keeper_id AND f.status='ok' AND COALESCE(f.placed,0)=0 "
            "ORDER BY g.id, f.id"
        )
        if only_ids is not None:
            wanted = set(only_ids)
            rows = [r for r in rows if r["id"] in wanted]
        result.total = len(rows)
        if not rows:
            result.notes.append("没有哈希一致、可以删的副本")
            result.elapsed = time.time() - t0
            return result

        created = now_str()
        how = "哈希一致，永久删除" if permanent else "哈希一致，移入回收站"
        batch_id = self.db.x(
            "INSERT INTO batches(kind,status,total,done,failed,target_root,note,created_at) "
            "VALUES('delete','running',?,0,0,?,?,?)",
            (len(rows), self.cfg.target, how, created),
        )
        result.batch_id = batch_id
        self.db.xmany(
            "INSERT INTO journal(batch_id,file_id,seq,grp,op,src,dst,size,mtime,"
            "state,note,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(batch_id, r["id"], seq, f"dup-{r['group_id']}", "delete",
              r["path"], None, r["size"], r["mtime"], "planned",
              (r["sha256"] or "")[:16], created, created)
             for seq, r in enumerate(rows, 1)],
        )

        verified_keepers: dict[int, str] = {}
        deleted_ids: list[int] = []
        self.progress(result.total, result.total, "开始清理重复副本")
        for seq, r in enumerate(rows, 1):
            if self.stopped():
                result.interrupted = True
                break
            jid = self.db.scalar(
                "SELECT id FROM journal WHERE batch_id=? AND seq=?", (batch_id, seq))
            keeper = self.db.q1("SELECT * FROM files WHERE id=?", (r["keeper_id"],))
            why = self._same_bytes(r, keeper, verified_keepers=verified_keepers)
            if why:
                self._state(jid, "failed", why)
                result.failed += 1
                result.issues.append((r["path"], why))
                self.progress(result.total, result.total - seq, os.path.basename(r["path"]))
                continue
            ok, how_done = (permanent_delete(r["path"]) if permanent
                            else to_recycle_bin(r["path"]))
            if not ok:
                self._state(jid, "failed", how_done)
                result.failed += 1
                result.issues.append((r["path"], how_done))
                self.progress(result.total, result.total - seq, os.path.basename(r["path"]))
                continue
            digest = (r["sha256"] or "")[:16]
            self._state(jid, "done", f"sha256={digest} 与保留者一致，{how_done}")
            self.db.x(
                "UPDATE files SET placed=1,status='deleted',note=? WHERE id=?",
                (f"与保留者字节完全一致，{how_done}", r["id"]),
            )
            deleted_ids.append(int(r["id"]))
            result.done += 1
            self.progress(result.total, result.total - seq, os.path.basename(r["path"]))

        if deleted_ids:
            from .analysis import livepair as _lp
            _lp.sync_live_pairs_after_file_removed(self.db, deleted_ids)

        status = "interrupted" if result.interrupted else (
            "partial" if result.failed else "done")
        self.db.x(
            "UPDATE batches SET status=?,done=?,failed=?,finished_at=? WHERE id=?",
            (status, result.done, result.failed,
             None if result.interrupted else now_str(), batch_id),
        )
        result.elapsed = time.time() - t0
        self.log.info("删除副本批次 %s：%s", batch_id, result.summary())
        self.write_report(batch_id, result)
        return result

    # ---------------------------------------------------------------- 未完成批次
    @staticmethod
    def unfinished(db: Database) -> list[dict]:
        """打开软件时先看有没有上次没做完的。"""
        rows = db.q(
            "SELECT b.*, "
            " (SELECT COUNT(*) FROM journal j WHERE j.batch_id=b.id AND j.state='done') AS real_done, "
            " (SELECT COUNT(*) FROM journal j WHERE j.batch_id=b.id AND j.state='failed') AS real_failed "
            "FROM batches b WHERE b.status IN ('running','interrupted','partial') "
            "ORDER BY b.id DESC"
        )
        out = []
        for r in rows:
            done = int(r["real_done"] or 0)
            failed = int(r["real_failed"] or 0)
            out.append({
                "id": r["id"],
                "kind": r["kind"],
                "status": r["status"],
                "total": r["total"] or 0,
                "done": done,
                "failed": failed,
                "pending": max(0, (r["total"] or 0) - done - failed),
                "created_at": r["created_at"],
                "text": (f"第 {r['id']} 批：已完成 {done}，失败 {failed}，"
                         f"未开始 {max(0, (r['total'] or 0) - done - failed)}"),
            })
        return out

    def resume(self, batch_id: int) -> ExecResult:
        """把上次没做完的接着跑完。失败的行重置成 planned 再试一次。"""
        b = self.db.q1("SELECT kind, note FROM batches WHERE id=?", (batch_id,))
        if b and b["kind"] == "delete":
            # 严格只续跑该批次里尚未完成（state!='done'）的 file_id，绝不扩大到库里其他重复副本
            pending_ids = [
                r["file_id"] for r in self.db.q(
                    "SELECT file_id FROM journal WHERE batch_id=? "
                    "AND state!='done' AND file_id IS NOT NULL ORDER BY seq",
                    (batch_id,),
                )
            ]
            permanent = "永久删除" in (b["note"] or "")
            res = self.delete_duplicates(only_ids=pending_ids, permanent=permanent)
            # 旧中断批次已由新批次接管，标记完结避免一直挂在未完成列表
            if not res.interrupted:
                self.db.x(
                    "UPDATE batches SET status='done',finished_at=? WHERE id=?",
                    (now_str(), batch_id),
                )
            return res
        # 恢复上次中断的 copied/verified 行：避免 src 与 dst 同时存在导致续跑死锁，也防止残缺 copied 误标 done
        for j in self.db.q(
            "SELECT * FROM journal WHERE batch_id=? AND state IN ('copied','verified')",
            (batch_id,),
        ):
            src_exists = os.path.exists(j["src"])
            dst_exists = os.path.exists(j["dst"])
            if dst_exists and not src_exists:
                if j["state"] == "copied" and j["size"] and os.path.getsize(j["dst"]) != j["size"]:
                    self._state(j["id"], "failed", "上次复制不完整且原件已不在")
                else:
                    self._state(j["id"], "done", "上次已经搬到位")
                    self._mark_file_placed(j)
            elif src_exists and dst_exists:
                try:
                    os.remove(j["dst"])
                except OSError as e:
                    self._state(j["id"], "failed", f"清理上次残留目标失败：{e}")
                    continue
                self._state(j["id"], "planned", "清理上次残留副本后重试")
            elif src_exists and not dst_exists:
                self._state(j["id"], "planned", "重试")
            else:
                self._state(j["id"], "failed", "原件与目标均已不存在")
        self.db.x(
            "UPDATE journal SET state='planned',note='重试' WHERE batch_id=? AND state='failed'",
            (batch_id,),
        )
        res = self.run(batch_id=batch_id)
        if res.done > 0:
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
        return res

    def rollback_batch(self, batch_id: int) -> UndoResult:
        """把整个批次恢复到动之前，不动别的批次。"""
        b = self.db.q1("SELECT * FROM batches WHERE id=?", (batch_id,))
        if not b:
            return UndoResult(ok=False, reason="批次不存在")
        if b["kind"] == "delete":
            return UndoResult(ok=False, reason="删除批次无法自动回滚，请到回收站手动还原")
        if b["status"] == "reverted":
            return UndoResult(ok=False, reason="这批已经撤回了")
        rows = self.db.q(
            "SELECT dst FROM journal WHERE batch_id=? AND state='done'", (batch_id,)
        )
        for r in rows:
            later = self.db.q1(
                "SELECT 1 FROM journal WHERE batch_id>? AND lower(src)=lower(?) "
                "AND state='done' LIMIT 1",
                (batch_id, r["dst"]),
            )
            if later:
                return UndoResult(ok=False, reason="这批里的文件后来又被搬过，先撤后面那批")
        return self._undo(batch_id)

    # ---------------------------------------------------------------- 撤回
    def _has_later_move(self, batch_id: int, dst_list: list[str]) -> bool:
        for dst in dst_list:
            if not dst:
                continue
            later = self.db.q1(
                "SELECT 1 FROM journal WHERE batch_id>? AND lower(src)=lower(?) "
                "AND state='done' LIMIT 1",
                (batch_id, dst),
            )
            if later:
                return True
        return False

    def can_undo_batch(self, batch_id: int) -> tuple[bool, str]:
        """校验指定批次是否可独立撤回（不要求必须是最后一批，但文件不能已被后续批次再次搬走）。"""
        b = self.db.q1("SELECT * FROM batches WHERE id=?", (batch_id,))
        if not b:
            return False, "批次不存在"
        if b["kind"] == "delete":
            return False, "删除重复副本不能自动撤回；进了回收站的请到回收站手动还原"
        if b["kind"] not in ("move", "stage"):
            return False, "该批次类型不支持撤回"
        if b["status"] == "reverted":
            return False, "这批已经撤回了"
        rows = self.db.q(
            "SELECT dst FROM journal WHERE batch_id=? AND state='done'", (batch_id,)
        )
        if not rows:
            return False, "这批没有已完成的文件可撤"
        if self._has_later_move(batch_id, [r["dst"] for r in rows]):
            return False, "这批里的文件后来又被搬过，先撤后面那批"
        return True, ""

    def can_undo_group(self, batch_id: int, grp: str) -> tuple[bool, str]:
        """校验指定批次中的某一组（实况成对或单个文件）是否可独立撤回。"""
        if not grp:
            return False, "缺少条目组标识"
        b = self.db.q1("SELECT * FROM batches WHERE id=?", (batch_id,))
        if not b:
            return False, "批次不存在"
        if b["kind"] == "delete":
            return False, "删除重复副本不能自动撤回；进了回收站的请到回收站手动还原"
        if b["kind"] not in ("move", "stage"):
            return False, "该批次类型不支持撤回"
        rows = self.db.q(
            "SELECT dst FROM journal WHERE batch_id=? AND grp=? AND state='done'",
            (batch_id, grp),
        )
        if not rows:
            return False, "该项已撤回或没有可撤回的已完成文件"
        if self._has_later_move(batch_id, [r["dst"] for r in rows]):
            return False, "该项文件后来又被后续批次搬过，请先撤回后面那批"
        return True, ""

    def can_undo(self, batch_id: int | None = None) -> tuple[bool, str]:
        """默认只允许撤最近一批；如需独立撤回更早互不冲突的批次，调用 can_undo_batch / undo_batch。"""
        latest = self.db.q1("SELECT * FROM batches ORDER BY id DESC LIMIT 1")
        if latest and latest["kind"] == "delete":
            return False, ("最近一批是删除重复副本，不能自动撤回；"
                           "进了回收站的请到回收站手动还原")
        last = self.db.q1(
            "SELECT * FROM batches WHERE kind IN ('move','stage') "
            "AND status!='reverted' ORDER BY id DESC LIMIT 1"
        )
        if not last:
            return False, "没有可撤回的批次"
        bid = batch_id or last["id"]
        if bid != last["id"]:
            return False, "只能撤最近一批，更早的批次可能已被后续操作覆盖"
        return self.can_undo_batch(bid)

    def undo(self, batch_id: int | None = None) -> UndoResult:
        ok, why = self.can_undo(batch_id)
        if not ok:
            return UndoResult(ok=False, reason=why)
        return self._undo(batch_id or self._last_batch_id())

    def undo_batch(self, batch_id: int) -> UndoResult:
        """独立撤回指定批次（不要求是最后一批，但文件不能已被后续批次再次搬走）。"""
        ok, why = self.can_undo_batch(batch_id)
        if not ok:
            return UndoResult(ok=False, reason=why)
        return self._undo(batch_id)

    def undo_group(self, batch_id: int, grp: str) -> UndoResult:
        """只撤回指定批次内的某一个组（实况照片+视频成对退回，或普通单个文件退回）。"""
        ok, why = self.can_undo_group(batch_id, grp)
        if not ok:
            return UndoResult(ok=False, reason=why)
        return self._undo(batch_id, only_grp=grp)

    def _last_batch_id(self) -> int:
        return int(self.db.scalar(
            "SELECT MAX(id) FROM batches WHERE kind IN ('move','stage') "
            "AND status!='reverted'"
        ) or 0)

    @staticmethod
    def _parse_ts(ts_str: str | None) -> float | None:
        if not ts_str:
            return None
        try:
            return time.mktime(time.strptime(str(ts_str).strip(), "%Y-%m-%d %H:%M:%S"))
        except (ValueError, TypeError, OverflowError):
            return None

    def _clear_live_decision(self, photo, video=None) -> None:
        if not photo:
            return
        pk = content_key(photo)
        pair_k = f"{pk}|{content_key(video)}" if video is not None else f"{pk}|single"
        self.db.clear_decision(pair_k, "live")
        self.db.clear_decision(pk, "live")

    def _restore_live_pair_after_undo(self, pair_id: int) -> None:
        """实况搬动撤回后恢复配对状态：若当初有同组冲突候选被连带拒绝，一并恢复回冲突大组供重选。"""
        lp = self.db.q1("SELECT * FROM live_pairs WHERE id=?", (pair_id,))
        if not lp or lp["decision"] != "moved":
            return
        photo = self.db.q1("SELECT * FROM files WHERE id=?", (lp["photo_id"],))
        video = self.db.q1("SELECT * FROM files WHERE id=?", (lp["video_id"],)) if lp["video_id"] else None
        self._clear_live_decision(photo, video)

        seed_p: set[int] = {lp["photo_id"]} if lp["photo_id"] else set()
        seed_v: set[int] = {lp["video_id"]} if lp["video_id"] else set()
        seed_aids: set[str] = set()
        for frow in (photo, video):
            if frow and (frow["apple_id"] or "").strip():
                seed_aids.add(str(frow["apple_id"]).strip())
        base_ts = self._parse_ts(lp["decided_at"])

        # 所有双方仍完好未归位、且未被其他已确认/已搬走配对占用的 rejected 候选
        rej_rows = self.db.q(
            "SELECT lp.*, p.apple_id AS p_aid, v.apple_id AS v_aid "
            "FROM live_pairs lp "
            "JOIN files p ON p.id=lp.photo_id "
            "LEFT JOIN files v ON v.id=lp.video_id "
            "WHERE lp.id!=? AND lp.decision='rejected' "
            "AND p.status='ok' AND COALESCE(p.placed,0)=0 "
            "AND (lp.video_id IS NULL OR (v.status='ok' AND COALESCE(v.placed,0)=0))",
            (pair_id,),
        )
        occupied_p = {
            r["photo_id"] for r in self.db.q(
                "SELECT photo_id FROM live_pairs WHERE id!=? AND decision IN ('confirmed','moved')",
                (pair_id,),
            )
        }
        occupied_v = {
            r["video_id"] for r in self.db.q(
                "SELECT video_id FROM live_pairs WHERE id!=? AND video_id IS NOT NULL "
                "AND decision IN ('confirmed','moved')",
                (pair_id,),
            )
        }

        restore_rows: dict[int, object] = {}
        cur_p, cur_v, cur_aids = set(seed_p), set(seed_v), set(seed_aids)
        # 2 轮扩展：第 1 轮直连共享照片/视频/apple_id；第 2 轮把同次交叉确认连带拒绝的大组边（如 P2-V2）也找回
        for hop in range(2):
            added = False
            for r in rej_rows:
                rid = r["id"]
                if rid in restore_rows:
                    continue
                if r["photo_id"] in occupied_p or (r["video_id"] and r["video_id"] in occupied_v):
                    continue
                r_aids = {a for a in ((r["p_aid"] or "").strip(), (r["v_aid"] or "").strip()) if a}
                direct_hit = (
                    (r["photo_id"] in cur_p)
                    or (r["video_id"] is not None and r["video_id"] in cur_v)
                    or bool(r_aids & cur_aids)
                )
                if not direct_hit:
                    continue
                if hop > 0:
                    # 2 跳仅恢复同一次确认时间窗（<=30 秒）内被连带拒绝的记录，不误捞更早手动拆开的记录
                    r_ts = self._parse_ts(r["decided_at"])
                    if base_ts is None or r_ts is None or abs(r_ts - base_ts) > 30:
                        continue
                restore_rows[rid] = r
                if r["photo_id"]:
                    cur_p.add(r["photo_id"])
                if r["video_id"]:
                    cur_v.add(r["video_id"])
                cur_aids |= r_aids
                added = True
            if not added:
                break

        if restore_rows:
            for rid, r in restore_rows.items():
                self.db.x(
                    "UPDATE live_pairs SET decision='pending', tier='conflict', decided_at=NULL WHERE id=?",
                    (rid,),
                )
                rp = self.db.q1("SELECT * FROM files WHERE id=?", (r["photo_id"],))
                rv = self.db.q1("SELECT * FROM files WHERE id=?", (r["video_id"],)) if r["video_id"] else None
                self._clear_live_decision(rp, rv)
            self.db.x(
                "UPDATE live_pairs SET decision='pending', tier='conflict', decided_at=NULL WHERE id=?",
                (pair_id,),
            )
        else:
            self.db.x(
                "UPDATE live_pairs SET decision='confirmed', decided_at=NULL WHERE id=? AND decision='moved'",
                (pair_id,),
            )

    def _undo(self, batch_id: int, only_grp: str | None = None) -> UndoResult:
        result = UndoResult(ok=True)
        if only_grp:
            rows = self.db.q(
                "SELECT * FROM journal WHERE batch_id=? AND grp=? AND state='done' ORDER BY seq DESC",
                (batch_id, only_grp),
            )
        else:
            rows = self.db.q(
                "SELECT * FROM journal WHERE batch_id=? AND state='done' ORDER BY seq DESC",
                (batch_id,),
            )
        if not rows:
            result.ok = False
            result.reason = "没有已完成的文件可撤"
            return result

        total = len(rows)
        done_so_far = 0
        self.progress(total, total, f"准备撤回 {total} 个文件")
        reverted_live_groups: set[str] = set()
        for j in rows:
            dst, src = j["dst"], j["src"]
            if not os.path.exists(dst):
                result.failed += 1
                result.issues.append((dst, "目标文件已经不在了"))
                self._state(j["id"], "failed", "撤回时目标不存在")
                done_so_far += 1
                self.progress(total, total - done_so_far, f"撤回中 · {Path(dst).name}")
                continue
            if os.path.exists(src):
                src = self._with_restore_suffix(src)
            try:
                Path(src).parent.mkdir(parents=True, exist_ok=True)
                same_d = os.path.normcase(drive_of(dst)) == os.path.normcase(drive_of(src))
                if same_d:
                    try:
                        os.replace(dst, src)
                    except OSError as e:
                        if e.errno != errno.EXDEV and getattr(e, "winerror", None) != 17:
                            raise
                        same_d = False
                if not same_d:
                    try:
                        _u_sz, dst_sha = _copy_and_hash(dst, src)
                        if os.path.getsize(src) != _u_sz or sha256_of(src) != dst_sha:
                            raise OSError("撤回复制后指纹对不上")
                    except (OSError, shutil.Error):
                        if os.path.exists(dst) and os.path.exists(src):
                            try:
                                os.remove(src)
                            except OSError:
                                pass
                        raise
                    os.remove(dst)
                self._state(j["id"], "reverted", "已撤回")
                if j["file_id"]:
                    try:
                        self.db.x(
                            "DELETE FROM files WHERE path=? AND id!=?",
                            (src, j["file_id"]),
                        )
                        self.db.x(
                            "UPDATE files SET path=?,dir=?,name=?,ext=?,placed=0 WHERE id=?",
                            (src, str(Path(src).parent), Path(src).name,
                             Path(src).suffix.lower(), j["file_id"]),
                        )
                    except sqlite3.Error as db_err:
                        self.log.warning("撤回后更新文件路径失败 (%s -> %s)：%s", j["file_id"], src, db_err)
                grp = j["grp"] or ""
                if grp.startswith("live-"):
                    reverted_live_groups.add(grp)
                result.done += 1
            except (OSError, shutil.Error) as e:
                result.failed += 1
                result.issues.append((dst, str(e)))
                # 撤回失败时保持 state='done'，方便排除磁盘/网络问题后重试撤回
                self._state(j["id"], "done", f"撤回失败（可重试）：{e}")
            done_so_far += 1
            self.progress(total, total - done_so_far, f"撤回中 · {Path(src).name}")

        # 实况搬动撤回后，恢复对应配对及同冲突大组被连带拒绝的候选
        for grp in reverted_live_groups:
            still_done = self.db.scalar(
                "SELECT COUNT(*) FROM journal WHERE batch_id=? AND grp=? AND state='done'",
                (batch_id, grp),
            ) or 0
            if still_done:
                continue
            try:
                pair_id = int(grp.split("-", 1)[1])
            except ValueError:
                continue
            self._restore_live_pair_after_undo(pair_id)

        rem_done = self.db.scalar(
            "SELECT COUNT(*) FROM journal WHERE batch_id=? AND state='done'",
            (batch_id,),
        ) or 0
        rem_active = self.db.scalar(
            "SELECT COUNT(*) FROM journal WHERE batch_id=? AND state IN ('planned','copied','verified')",
            (batch_id,),
        ) or 0
        rem_failed = self.db.scalar(
            "SELECT COUNT(*) FROM journal WHERE batch_id=? AND state='failed'",
            (batch_id,),
        ) or 0
        if rem_done == 0 and rem_active == 0 and rem_failed == 0:
            new_status = "reverted"
        elif rem_active > 0 or rem_failed > 0:
            new_status = "partial"
        else:
            # 单组撤回后其余已完成项均正常，保持 done 避免误触发“未完成批次续跑”
            new_status = "done"
        self.db.x("UPDATE batches SET status=?,finished_at=? WHERE id=?",
                  (new_status, now_str(), batch_id))
        scope = f"第 {batch_id} 批（{only_grp}）" if only_grp else f"第 {batch_id} 批"
        self.log.info("撤回 %s：%s", scope, result.summary())
        return result

    @staticmethod
    def _with_restore_suffix(path: str) -> str:
        stem, ext = os.path.splitext(path)
        candidate = f"{stem}_恢复{ext}"
        n = 1
        while os.path.exists(candidate):
            candidate = f"{stem}_恢复_{n}{ext}"
            n += 1
        return candidate

    # ---------------------------------------------------------------- 报告
    @staticmethod
    def issues_of(db: Database, batch_id: int) -> list[tuple[str, str]]:
        rows = db.q(
            "SELECT src,note FROM journal WHERE batch_id=? AND state='failed' ORDER BY seq",
            (batch_id,),
        )
        return [(r["src"], r["note"] or "") for r in rows]

    @staticmethod
    def empty_dirs_of(db: Database, batch_id: int) -> list[str]:
        """搬空了的原文件夹，只列出来，不删。"""
        rows = db.q("SELECT DISTINCT src FROM journal WHERE batch_id=? AND state='done'",
                    (batch_id,))
        out = []
        for r in rows:
            d = os.path.dirname(r["src"])
            try:
                if os.path.isdir(d):
                    with os.scandir(d) as it:
                        if not any(it):
                            out.append(d)
            except OSError:
                pass
        return sorted(set(out))

    def write_report(self, batch_id: int, result: ExecResult | None = None) -> Path:
        # 报告写到当前数据库同级的 logs/ 目录：正式版即 app_data_dir()/logs，测试库自动隔离在临时目录
        d = (self.db.path.parent / "logs") if getattr(self.db, "path", None) else logs_dir()
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"批次{batch_id}.txt"
        issues = self.issues_of(self.db, batch_id)
        empties = self.empty_dirs_of(self.db, batch_id)
        lines = [
            f"照片整理 LP · 第 {batch_id} 批搬动报告",
            f"时间：{now_str()}",
            "",
            result.summary() if result else "",
            "",
            f"失败 / 跳过：{len(issues)} 条",
        ]
        for path, why in issues:
            lines.append(f"  {path}  —  {why}")
        lines += ["", f"搬空但保留的原文件夹：{len(empties)} 个"]
        for x in empties:
            lines.append(f"  {x}")
        unreadable = self.db.q(
            "SELECT path,note FROM files WHERE status!='ok' OR note LIKE '%读不出%' "
            "ORDER BY path"
        )
        lines += ["", f"读不出 / 跳过的文件：{len(unreadable)} 个"]
        for r in unreadable:
            lines.append(f"  {r['path']}  —  {r['note'] or '读不出来'}")
        lines += ["", "完整清单："]
        for r in self.db.q("SELECT seq,state,src,dst,note FROM journal WHERE batch_id=? "
                           "ORDER BY seq", (batch_id,)):
            lines.append(f"  {r['seq']:>5}  {r['state']:<9}  {r['src']}  →  {r['dst']}")
        p.write_text("\n".join(lines), encoding="utf-8")
        return p
