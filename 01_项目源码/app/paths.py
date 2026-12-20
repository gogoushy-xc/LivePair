"""路径解析：缓存目录必须放在用户本地应用数据目录，
绝不能落在来源目录或整理目标里（否则会被自己重复扫描）。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .version import APP_ID


def _local_appdata() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base)
    return Path.home() / "AppData" / "Local"


def app_data_dir() -> Path:
    """默认放系统盘用户目录。程序目录里有 portable.flag 时改为跟着程序走，
    方便把进度和审核决定一起拷到别的电脑。绝不放来源或目标目录。"""
    root = app_root()
    if (root / "portable.flag").exists():
        d = root / "data"
    else:
        d = _local_appdata() / APP_ID
    d.mkdir(parents=True, exist_ok=True)
    return d


def cache_root() -> Path:
    d = app_data_dir() / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def thumbs_dir() -> Path:
    d = cache_root() / "thumbs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path() -> Path:
    return app_data_dir() / "library.db"


def config_path() -> Path:
    return app_data_dir() / "config.json"


def logs_dir() -> Path:
    d = app_data_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def app_root() -> Path:
    """程序所在目录（打包后为 exe 目录，源码运行时为项目根）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def models_dir() -> Path:
    d = app_root() / "models"
    d.mkdir(parents=True, exist_ok=True)
    return d


def norm(p: str | os.PathLike) -> str:
    """统一路径字符串：绝对路径 + 反斜杠 + 去尾部斜杠，保留原始大小写供展示。"""
    s = os.path.abspath(str(p))
    s = os.path.normpath(s)
    return s


def norm_key(p: str | os.PathLike) -> str:
    """大小写无关的路径比较键（Windows/SMB 防 D:\Photos 与 d:\photos 双入库）。"""
    return os.path.normcase(norm(p))


def is_subpath(child: str, parent: str) -> bool:
    try:
        c = os.path.normcase(os.path.realpath(child))
        p = os.path.normcase(os.path.realpath(parent))
        return os.path.commonpath([c, p]) == p
    except (ValueError, OSError):
        return False


def dir_size(path: str | os.PathLike) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
    except OSError:
        pass
    return total


def human_size(n: int | float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def drive_of(p: str) -> str:
    try:
        return os.path.splitdrive(os.path.abspath(p))[0].upper()
    except Exception:
        return ""
