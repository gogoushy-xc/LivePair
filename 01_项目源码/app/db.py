"""SQLite 库：扫描缓存、审核决定、实况配对、搬动日志。

设计要点
- 只存「识别结果」和「人的决定」，不存文件内容。
- 审核决定按内容指纹（content_key）存，文件改名、换目录后决定仍然有效。
- 扫描缓存按「路径 + 大小 + 修改时间」认，文件变了就重算。
- 两层分开存，是因为它们的失效条件完全不同。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Sequence

from .paths import db_path
from .version import ENGINE_VERSION

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT,
    finished_at TEXT,
    engine_version TEXT,
    sources TEXT,
    total_files INTEGER DEFAULT 0,
    new_files INTEGER DEFAULT 0,
    reused_files INTEGER DEFAULT 0,
    failed_files INTEGER DEFAULT 0,
    status TEXT DEFAULT 'running',
    note TEXT
);

-- 扫描缓存：一个磁盘上的文件一行
CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,
    dir TEXT NOT NULL,
    name TEXT NOT NULL,
    ext TEXT NOT NULL,
    size INTEGER DEFAULT 0,
    mtime REAL DEFAULT 0,
    ctime REAL DEFAULT 0,
    kind TEXT DEFAULT 'unknown',        -- photo | video | other
    width INTEGER DEFAULT 0,
    height INTEGER DEFAULT 0,
    taken_at TEXT,                      -- 'YYYY-MM-DD HH:MM:SS'，文件里写的原始时间
    taken_src TEXT,                     -- exif | xmp | quicktime | filename | mtime | ctime
    tz_offset INTEGER,                  -- 分钟，正数表示东区；NULL 表示未知
    make TEXT,
    model TEXT,
    device TEXT,
    duration REAL DEFAULT 0,
    motion_offset INTEGER DEFAULT 0,    -- 单文件动图内嵌视频的起始字节
    motion_length INTEGER DEFAULT 0,
    apple_id TEXT,                      -- 苹果 Content Identifier
    micro_id TEXT,                      -- 安卓 MotionPhoto 编号
    has_still_image_time INTEGER DEFAULT 0, -- 视频是否含苹果实况 StillImageTime 轨
    sha256 TEXT,
    phash TEXT,                         -- 感知哈希，实况配对与分类用
    frames TEXT,                        -- 视频抽样帧的感知哈希，JSON 数组
    source_root TEXT,
    disk TEXT,                          -- hdd | ssd
    scan_id INTEGER,
    engine_version TEXT,
    status TEXT DEFAULT 'ok',           -- ok | corrupt | unreadable | missing
    placed INTEGER DEFAULT 0,           -- 已整理搬走，不再进任何计划
    note TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_files_sha ON files(sha256);
CREATE INDEX IF NOT EXISTS idx_files_size ON files(size);
CREATE INDEX IF NOT EXISTS idx_files_kind ON files(kind);
CREATE INDEX IF NOT EXISTS idx_files_root ON files(source_root);
CREATE INDEX IF NOT EXISTS idx_files_apple ON files(apple_id);
CREATE INDEX IF NOT EXISTS idx_files_active_kind ON files(kind, status, placed);
CREATE INDEX IF NOT EXISTS idx_files_taken ON files(kind, status, placed, taken_at, id);

-- 重复组：只做字节完全一致
CREATE TABLE IF NOT EXISTS dup_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                 -- photo | video
    sha256 TEXT NOT NULL,
    keeper_id INTEGER,
    signature TEXT,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS dup_members (
    group_id INTEGER NOT NULL,
    file_id INTEGER NOT NULL,
    PRIMARY KEY (group_id, file_id)
);
CREATE INDEX IF NOT EXISTS idx_dup_members_file ON dup_members(file_id);

-- 实况配对：五档置信度
CREATE TABLE IF NOT EXISTS live_pairs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pair_key TEXT UNIQUE NOT NULL,
    photo_id INTEGER,
    video_id INTEGER,                   -- 单文件动图为 NULL
    tier TEXT NOT NULL,                 -- certain | strong | possible | conflict | single
    score INTEGER DEFAULT 0,
    evidence TEXT,                      -- JSON：[{"k":"画面吻合","ok":true,"w":40}]
    decision TEXT DEFAULT 'pending',    -- pending | confirmed | skipped | rejected
    decided_at TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_live_tier ON live_pairs(tier);
CREATE INDEX IF NOT EXISTS idx_live_decision_tier ON live_pairs(decision, tier, score DESC, id);
CREATE INDEX IF NOT EXISTS idx_live_photo ON live_pairs(photo_id);
CREATE INDEX IF NOT EXISTS idx_live_video ON live_pairs(video_id);

-- 分类结果，文件级
CREATE TABLE IF NOT EXISTS labels (
    file_id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    confidence REAL DEFAULT 0,
    source TEXT DEFAULT 'engine',       -- engine | user
    evidence TEXT,
    engine TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_labels_label ON labels(label);

-- 人的决定，内容级：改名、搬走都不丢。
-- 主键必须带 kind：同一张照片可以同时有「分类决定」和「实况决定」。
CREATE TABLE IF NOT EXISTS decisions (
    key TEXT NOT NULL,                  -- content_key
    kind TEXT NOT NULL,                 -- label | live
    value TEXT NOT NULL,
    note TEXT,
    updated_at TEXT,
    PRIMARY KEY (key, kind)
);

CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                 -- move | stage | delete | undo
    status TEXT DEFAULT 'running',      -- running | done | partial | interrupted | reverted
    total INTEGER DEFAULT 0,
    done INTEGER DEFAULT 0,
    failed INTEGER DEFAULT 0,
    target_root TEXT,
    note TEXT,
    created_at TEXT,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL,
    file_id INTEGER,
    seq INTEGER NOT NULL,
    grp TEXT,                           -- 事务组，实况成对文件同组
    op TEXT NOT NULL,                   -- move | stage | delete | copy
    src TEXT NOT NULL,
    dst TEXT,
    size INTEGER DEFAULT 0,
    mtime REAL DEFAULT 0,
    state TEXT DEFAULT 'planned',        -- planned | copied | verified | done | failed | reverted
    note TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_journal_batch ON journal(batch_id);
CREATE INDEX IF NOT EXISTS idx_journal_batch_state ON journal(batch_id, state);
"""


def now_str() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class Database:
    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path else db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._write_lock = threading.RLock()
        self._conns: list[sqlite3.Connection] = []
        self._epoch = 0
        self._local.batch = 0
        self._init_schema()

    # ---------- 连接 ----------
    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        ep = getattr(self._local, "epoch", -1)
        if c is None or ep != self._epoch:
            c = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA busy_timeout=30000")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA temp_store=MEMORY")
            c.execute("PRAGMA cache_size=-65536")
            try:
                c.execute("PRAGMA mmap_size=268435456")
            except sqlite3.DatabaseError:
                pass
            self._local.conn = c
            with self._write_lock:
                self._local.epoch = self._epoch
                self._conns.append(c)
        return c

    def close_thread(self) -> None:
        """只关闭当前线程持有的连接，适合短生命周期 HTTP 工作线程退出前调用。"""
        c = getattr(self._local, "conn", None)
        if c is not None:
            self._local.conn = None
            self._local.epoch = -1
            with self._write_lock:
                try:
                    self._conns.remove(c)
                except ValueError:
                    pass
            try:
                c.close()
            except Exception:
                pass

    def close(self) -> None:
        self._local.conn = None
        self._local.epoch = -1
        with self._write_lock:
            self._epoch += 1
            conns = list(self._conns)
            self._conns.clear()
        for c in conns:
            try:
                c.close()
            except Exception:
                pass

    def _init_schema(self) -> None:
        with self._write_lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self._migrate_decisions()
            self.conn.executescript(SCHEMA)
            self._add_columns()
            self.conn.commit()

    def _add_columns(self) -> None:
        """老库补列。CREATE TABLE IF NOT EXISTS 不会改已有表结构。"""
        wanted = {
            "files": {
                "placed": "INTEGER DEFAULT 0",
                "has_still_image_time": "INTEGER DEFAULT 0",
            },
            "journal": {"file_id": "INTEGER"},
        }
        for table, cols in wanted.items():
            exists = {r["name"] for r in self.q(f"PRAGMA table_info({table})")}
            for name, ddl in cols.items():
                if name not in exists:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    def _migrate_decisions(self) -> None:
        """旧版 decisions 表主键只有 key，会让分类决定覆盖实况决定。重建它。"""
        row = self.q1("SELECT sql FROM sqlite_master WHERE type='table' AND name='decisions'")
        if not row or "PRIMARY KEY (key, kind)" in (row["sql"] or ""):
            return
        cols = {r["name"] for r in self.q("PRAGMA table_info(decisions)")}
        if not {"key", "kind", "value"} <= cols:
            return
        note_col = "note" if "note" in cols else "''"
        upd_col = "updated_at" if "updated_at" in cols else "''"
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("ALTER TABLE decisions RENAME TO decisions_old")
            self.conn.execute(
                "CREATE TABLE decisions ("
                "  key TEXT NOT NULL, kind TEXT NOT NULL, value TEXT NOT NULL,"
                "  note TEXT, updated_at TEXT, PRIMARY KEY (key, kind))"
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO decisions(key,kind,value,note,updated_at) "
                f"SELECT key,kind,value,{note_col},{upd_col} FROM decisions_old"
            )
            self.conn.execute("DROP TABLE decisions_old")
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    # ---------- 查询 ----------
    def q(self, sql: str, args: Sequence[Any] | None = None) -> list[sqlite3.Row]:
        cur = self.conn.execute(sql, args or ())
        rows = cur.fetchall()
        cur.close()
        return rows

    def q1(self, sql: str, args: Sequence[Any] | None = None) -> sqlite3.Row | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def scalar(self, sql: str, args: Sequence[Any] | None = None) -> Any:
        r = self.q1(sql, args)
        return r[0] if r else None

    @contextmanager
    def batch(self):
        """批量写：期间持有写锁并延迟 commit，正常退出时提交、异常时回滚。

        配对、分类这类几万行的回填，逐行 fsync 会让进度卡在 99% 十几分钟。
        journal 这种必须立刻落盘的记录不要放进 batch。
        """
        depth = getattr(self._local, "batch", 0)
        if depth == 0:
            self._write_lock.acquire()
        self._local.batch = depth + 1
        try:
            yield self
        except BaseException:
            if depth == 0:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
            raise
        else:
            if depth == 0:
                self.conn.commit()
        finally:
            self._local.batch = depth
            if depth == 0:
                self._write_lock.release()

    def flush(self) -> None:
        with self._write_lock:
            self.conn.commit()

    def x(self, sql: str, args: Sequence[Any] | None = None) -> int:
        with self._write_lock:
            cur = self.conn.execute(sql, args or ())
            if getattr(self._local, "batch", 0) == 0:
                self.conn.commit()
            return cur.lastrowid or cur.rowcount

    def xmany(self, sql: str, rows: Iterable[Sequence[Any]]) -> None:
        with self._write_lock:
            self.conn.executemany(sql, rows)
            if getattr(self._local, "batch", 0) == 0:
                self.conn.commit()

    # ---------- meta ----------
    def get_meta(self, key: str, default: str = "") -> str:
        r = self.q1("SELECT value FROM meta WHERE key=?", (key,))
        return r["value"] if r else default

    def set_meta(self, key: str, value: str) -> None:
        self.x(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    def needs_reprobe(self) -> bool:
        """识别引擎升级过，旧结果需要补查。"""
        return self.get_meta("engine_version", "") != ENGINE_VERSION

    def mark_engine(self) -> None:
        self.set_meta("engine_version", ENGINE_VERSION)

    # ---------- 决定（内容级持久） ----------
    def get_decision(self, key: str, kind: str) -> str | None:
        r = self.q1("SELECT value FROM decisions WHERE key=? AND kind=?", (key, kind))
        return r["value"] if r else None

    def set_decision(self, key: str, kind: str, value: str, note: str = "") -> None:
        self.x(
            "INSERT INTO decisions(key,kind,value,note,updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(key,kind) DO UPDATE SET value=excluded.value, "
            "note=excluded.note, updated_at=excluded.updated_at",
            (key, kind, value, note, now_str()),
        )

    def clear_decision(self, key: str, kind: str) -> None:
        self.x("DELETE FROM decisions WHERE key=? AND kind=?", (key, kind))

    def decisions(self, kind: str) -> dict[str, str]:
        return {r["key"]: r["value"] for r in self.q("SELECT key,value FROM decisions WHERE kind=?", (kind,))}

    # ---------- 统计 ----------
    def stats(self) -> dict[str, int]:
        return {
            "photos": self.scalar("SELECT COUNT(*) FROM files WHERE kind='photo'") or 0,
            "videos": self.scalar("SELECT COUNT(*) FROM files WHERE kind='video'") or 0,
            "total": self.scalar("SELECT COUNT(*) FROM files") or 0,
            "failed": self.scalar(
                "SELECT COUNT(*) FROM files WHERE status IN "
                "('corrupt','unreadable','missing')") or 0,
            "deleted": self.scalar(
                "SELECT COUNT(*) FROM files WHERE status='deleted'") or 0,
            "dup_groups": self.scalar("SELECT COUNT(*) FROM dup_groups") or 0,
            "live_pairs": self.scalar(
                "SELECT COUNT(*) FROM live_pairs WHERE decision!='moved'") or 0,
        }

    # ---------- 清理 ----------
    def clear_scan_cache(self, keep_decisions: bool = True) -> None:
        """清扫描缓存，审核决定默认保留。"""
        with self._write_lock:
            self.conn.execute("DELETE FROM dup_members")
            self.conn.execute("DELETE FROM dup_groups")
            # 配对记录全清：files 都删了，留着已确认的配对就是空壳，
            # 界面上会看到上一轮的记录。人工决定在 decisions 表里，重扫会贴回来。
            self.conn.execute("DELETE FROM live_pairs")
            # files 都没了，labels 留着也是孤儿；人工决定在 decisions 表里
            self.conn.execute("DELETE FROM labels")
            self.conn.execute("DELETE FROM files")
            if not keep_decisions:
                self.conn.execute("DELETE FROM decisions")
            self.conn.commit()
