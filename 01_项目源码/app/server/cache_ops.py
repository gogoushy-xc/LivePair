"""工作区缓存加载、备份与重置 Mixin。"""

from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .. import logutil, vision
from ..config import Config
from ..db import Database
from ..media import thumbs
from ..paths import app_data_dir, dir_size, human_size, is_subpath, norm, thumbs_dir
from ..version import APP_ID
from .helpers import _fmt_epoch


class CacheMixin:
    @staticmethod
    def _target_conflicts_sources(target_dir: str, sources: list[dict]) -> str:
        """双向校验目标目录与来源目录是否重合或互相包含（不区分大小写）。"""
        d = os.path.normcase(norm(target_dir))
        for src in sources:
            s = os.path.normcase(norm(src.get("path", "")))
            if not s:
                continue
            if d == s or is_subpath(d, s) or is_subpath(s, d):
                return "目标目录不能与来源文件夹重合或互相包含"
        return ""

    def _cur_data_dir(self) -> Path:
        return self.db.path.parent

    @staticmethod
    def _resolve_cache_dir(raw_path: str | Path) -> Path | None:
        p = Path(str(raw_path).strip().strip('"').strip("'"))
        if p.is_file() and p.name.lower() == "library.db":
            return p.parent
        if (p / "library.db").is_file():
            return p
        if (p / "data" / "library.db").is_file():
            return p / "data"
        return None

    @staticmethod
    def _inspect_cache_dir(d: Path, title: str, kind: str) -> dict[str, Any] | None:
        db_file = d / "library.db"
        if not db_file.is_file():
            return None
        files_cnt = placed_cnt = dec_cnt = 0
        # 严格只读探测，绝不改动原历史缓存目录
        conn = None
        try:
            uri = f"file:{db_file.as_posix()}?mode=ro&immutable=1"
            conn = sqlite3.connect(uri, uri=True, timeout=3)
            cur = conn.cursor()
            try:
                files_cnt = int(cur.execute(
                    "SELECT COUNT(*) FROM files WHERE kind IN ('photo','video') AND status IN ('ok','deleted')"
                ).fetchone()[0] or 0)
                placed_cnt = int(cur.execute(
                    "SELECT COUNT(*) FROM files WHERE COALESCE(placed,0)=1"
                ).fetchone()[0] or 0)
            except Exception:
                pass
            try:
                dec_cnt = int(cur.execute("SELECT COUNT(*) FROM decisions").fetchone()[0] or 0)
            except Exception:
                pass
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        try:
            st = db_file.stat()
            mtime_text = _fmt_epoch(st.st_mtime)
            db_size = st.st_size
        except OSError:
            mtime_text, db_size = "—", 0

        tdir = d / "cache" / "thumbs"
        tsize = dir_size(tdir) if tdir.is_dir() else 0
        return {
            "path": str(d),
            "title": title,
            "kind": kind,
            "files": files_cnt,
            "placed": placed_cnt,
            "decisions": dec_cnt,
            "mtime_text": mtime_text,
            "db_size_text": human_size(db_size),
            "has_config": (d / "config.json").is_file(),
            "has_thumbs": tsize > 0,
            "thumbs_size_text": human_size(tsize) if tsize else "无",
        }

    def _backup_current(self, tag: str) -> str:
        """在覆盖加载或重新开始前，自动把当前数据库与配置存一份只读快照到 backups/。"""
        cur_dir = self._cur_data_dir()
        has_data = False
        try:
            f_cnt = self.db.scalar("SELECT COUNT(*) FROM files") or 0
            d_cnt = self.db.scalar("SELECT COUNT(*) FROM decisions") or 0
            b_cnt = self.db.scalar("SELECT COUNT(*) FROM batches") or 0
            has_data = (f_cnt + d_cnt + b_cnt) > 0 or bool(self.cfg.sources) or bool(self.cfg.target)
        except Exception:
            has_data = self.db.path.is_file()
        if not has_data:
            return ""

        ts = time.strftime("%Y%m%d_%H%M%S")
        bdir = cur_dir / "backups" / f"{tag}_{ts}"
        bdir.mkdir(parents=True, exist_ok=True)
        # 用 SQLite 原生 backup API 产出独立干净的单文件副本（含 WAL 中全部最新数据），显式关闭句柄
        dst_db = bdir / "library.db"
        dst_conn = None
        try:
            dst_conn = sqlite3.connect(str(dst_db))
            with self.db._write_lock:
                self.db.conn.backup(dst_conn)
        except Exception:
            if dst_conn is not None:
                try:
                    dst_conn.close()
                except Exception:
                    pass
                dst_conn = None
            if self.db.path.is_file():
                try:
                    with self.db._write_lock:
                        self.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except Exception:
                    pass
                shutil.copy2(self.db.path, dst_db)
                for ext in ("-wal", "-shm"):
                    sp = Path(str(self.db.path) + ext)
                    if sp.is_file():
                        try:
                            shutil.copy2(sp, Path(str(dst_db) + ext))
                        except OSError:
                            pass
        finally:
            if dst_conn is not None:
                try:
                    dst_conn.close()
                except Exception:
                    pass
        if self.cfg.path.is_file():
            try:
                shutil.copy2(self.cfg.path, bdir / "config.json")
            except OSError:
                pass
        return str(bdir)

    def list_history_caches(self) -> dict[str, Any]:
        cur_dir = self._cur_data_dir()
        cur_norm = norm(cur_dir)
        out: list[dict[str, Any]] = []
        seen: set[str] = {cur_norm}

        # 1. 系统默认历史缓存（%LOCALAPPDATA%\LPGallery）
        local_base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        sys_dir = Path(local_base) / APP_ID
        if norm(sys_dir) not in seen and (sys_dir / "library.db").is_file():
            info = self._inspect_cache_dir(sys_dir, "系统默认历史库", "system")
            if info:
                out.append(info)
                seen.add(norm(sys_dir))

        # 2. 本软件自动保存的快照（backups/*，最新的排前面）
        broot = cur_dir / "backups"
        if broot.is_dir():
            sub_dirs = sorted(
                (p for p in broot.iterdir() if p.is_dir()),
                key=lambda p: p.name,
                reverse=True,
            )[:20]
            for sub in sub_dirs:
                if norm(sub) in seen:
                    continue
                label = "重置前自动备份" if sub.name.startswith("reset_") else "加载前自动备份"
                info = self._inspect_cache_dir(sub, f"{label}（{sub.name}）", "backup")
                if info:
                    out.append(info)
                    seen.add(norm(sub))

        return {"current_dir": str(cur_dir), "candidates": out}

    def load_history_cache(self, raw_path: str, load_config: bool = True,
                           load_thumbs: bool = True) -> dict[str, Any]:
        with self._lifecycle_lock:
            if self.tasks.main_running() or self.tasks.ai_running():
                raise RuntimeError("有任务正在运行，请先停止后再加载历史缓存")
            src_dir = self._resolve_cache_dir(raw_path)
            if src_dir is None:
                raise ValueError("该文件夹里没有找到历史数据库 library.db")
            cur_dir = self._cur_data_dir()
            if norm(src_dir) == norm(cur_dir):
                raise ValueError("选中的就是当前正在使用的缓存目录")

            backup_dir = self._backup_current("before_load")
            db_target = self.db.path
            src_db = src_dir / "library.db"

            # 先把来源库及 WAL/SHM 复制到同目录临时文件并做完整性 quick_check，失败绝不碰当前库
            tmp_db = db_target.with_name(f".lp_load_{int(time.time() * 1000)}.tmp.db")
            tmp_files = [tmp_db, Path(str(tmp_db) + "-wal"), Path(str(tmp_db) + "-shm")]
            try:
                shutil.copy2(src_db, tmp_db)
                for ext in ("-wal", "-shm"):
                    sp = Path(str(src_db) + ext)
                    if sp.is_file():
                        try:
                            shutil.copy2(sp, Path(str(tmp_db) + ext))
                        except OSError:
                            pass
                chk_conn = sqlite3.connect(str(tmp_db))
                try:
                    chk = chk_conn.execute("PRAGMA quick_check").fetchone()
                    if not chk or str(chk[0]).lower() != "ok":
                        raise ValueError(f"历史数据库完整性校验未通过：{chk}")
                    chk_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                finally:
                    chk_conn.close()
            except Exception:
                for tf in tmp_files:
                    try:
                        tf.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise

            self._begin_switch()
            closed = False
            try:
                if self.tasks.main_running() or self.tasks.ai_running():
                    raise RuntimeError("有任务正在运行，请先停止后再加载历史缓存")
                self.db.close()
                closed = True
                for ext in ("-wal", "-shm"):
                    p = Path(str(db_target) + ext)
                    if p.exists():
                        try:
                            p.unlink()
                        except OSError:
                            pass
                try:
                    os.replace(tmp_db, db_target)
                except OSError as e:
                    raise RuntimeError(f"旧数据库文件被占用，无法切换：{e}") from e
                for ext in ("-wal", "-shm"):
                    tp = Path(str(tmp_db) + ext)
                    if tp.is_file():
                        try:
                            os.replace(tp, Path(str(db_target) + ext))
                        except OSError:
                            tp.unlink(missing_ok=True)
                self.db = Database(db_target)
            except Exception:
                for tf in tmp_files:
                    try:
                        tf.unlink(missing_ok=True)
                    except OSError:
                        pass
                if closed:
                    try:
                        self.db = Database(db_target)
                    except Exception:
                        pass
                raise
            finally:
                self._end_switch()
            try:
                self.db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass

            if load_config and (src_dir / "config.json").is_file():
                shutil.copy2(src_dir / "config.json", self.cfg.path)
                self.cfg.load()
                if self.cfg.get("vision_engine") in ("clip", "clip-l14-336"):
                    self.cfg.set("vision_engine", vision.DEFAULT_MODEL)
                if self.cfg.target and self._target_conflicts_sources(self.cfg.target, self.cfg.sources):
                    self.cfg.set_target("")

            thumbs_copied = 0
            thumbs_async = False
            src_thumbs = src_dir / "cache" / "thumbs"
            if load_thumbs and src_thumbs.is_dir():
                dst_thumbs = thumbs_dir()
                dst_thumbs.mkdir(parents=True, exist_ok=True)
                files = [f for f in src_thumbs.iterdir() if f.is_file() and f.suffix.lower() == ".jpg"]
                if len(files) <= 300:
                    for f in files:
                        dst_f = dst_thumbs / f.name
                        if not dst_f.exists():
                            try:
                                shutil.copy2(f, dst_f)
                                thumbs_copied += 1
                            except OSError:
                                pass
                else:
                    thumbs_async = True
                    def _copy_thumbs_bg(items=files, out_dir=dst_thumbs):
                        for f in items:
                            dst_f = out_dir / f.name
                            if not dst_f.exists():
                                try:
                                    shutil.copy2(f, dst_f)
                                except OSError:
                                    pass
                    threading.Thread(target=_copy_thumbs_bg, name="lp-copy-thumbs", daemon=True).start()

            self._ollama_cache = (0.0, False, "", [])
            ep = self.bump_cache_epoch()
            files_cnt = self.db.scalar(
                "SELECT COUNT(*) FROM files WHERE kind IN ('photo','video') AND status IN ('ok','deleted')"
            ) or 0
            dec_cnt = self.db.scalar("SELECT COUNT(*) FROM decisions") or 0
            return {
                "ok": True,
                "source_dir": str(src_dir),
                "backup_dir": backup_dir,
                "files": files_cnt,
                "decisions": dec_cnt,
                "thumbs_copied": thumbs_copied,
                "thumbs_async": thumbs_async,
                "cache_epoch": ep,
            }

    def reset_workspace(self, keep_settings: bool = False,
                        clear_thumbs: bool = False) -> dict[str, Any]:
        """重新开始：先自动备份当前状态，再清空当前库（绝不触碰任何照片/视频原件）。"""
        with self._lifecycle_lock:
            if self.tasks.main_running() or self.tasks.ai_running():
                raise RuntimeError("有任务正在运行，请先停止后再重新开始")
            backup_dir = self._backup_current("reset")
            db_target = self.db.path
            self._begin_switch()
            closed = False
            try:
                if self.tasks.main_running() or self.tasks.ai_running():
                    raise RuntimeError("有任务正在运行，请先停止后再重新开始")
                self.db.close()
                closed = True
                for ext in ("", "-wal", "-shm"):
                    p = Path(str(db_target) + ext)
                    if p.exists():
                        try:
                            p.unlink()
                        except OSError as e:
                            if ext == "":
                                raise RuntimeError(f"旧数据库文件被占用，无法清空：{e}") from e
                self.db = Database(db_target)
            except Exception:
                if closed:
                    try:
                        self.db = Database(db_target)
                    except Exception:
                        pass
                raise
            finally:
                self._end_switch()
            if not keep_settings:
                self.cfg.reset()
            thumbs_removed = thumbs.clear() if clear_thumbs else 0
            self._ollama_cache = (0.0, False, "", [])
            ep = self.bump_cache_epoch()
            return {
                "ok": True,
                "backup_dir": backup_dir,
                "thumbs_removed": thumbs_removed,
                "cache_epoch": ep,
            }


# ---------------------------------------------------------------- HTTP Handler
