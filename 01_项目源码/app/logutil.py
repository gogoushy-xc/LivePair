"""日志：滚动写入 %LOCALAPPDATA%\\LPGallery\\logs\\app.log，便于诊断导出。"""

from __future__ import annotations

import logging
import logging.handlers
import sys
import threading
import traceback
from pathlib import Path

from .paths import logs_dir

_LOGGER: logging.Logger | None = None
_LOG_LOCK = threading.Lock()


def get_logger() -> logging.Logger:
    global _LOGGER
    if _LOGGER is not None:
        return _LOGGER
    with _LOG_LOCK:
        if _LOGGER is not None:
            return _LOGGER
        log = logging.getLogger("lpgallery")
        log.setLevel(logging.DEBUG)
        log.propagate = False
        if not log.handlers:
            try:
                fh = logging.handlers.RotatingFileHandler(
                    logs_dir() / "app.log", maxBytes=4 * 1024 * 1024, backupCount=3, encoding="utf-8"
                )
                fh.setLevel(logging.DEBUG)
                fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s"))
                log.addHandler(fh)
            except OSError:
                pass
            if sys.stderr is not None:
                sh = logging.StreamHandler(sys.stderr)
                sh.setLevel(logging.INFO)
                sh.setFormatter(logging.Formatter("%(levelname)-7s %(message)s"))
                log.addHandler(sh)
        _LOGGER = log
        return log


def log() -> logging.Logger:
    return get_logger()


def log_exception(msg: str, exc: BaseException | None = None) -> str:
    """记录异常并返回简短文本（用于写进任务失败原因）。"""
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)) if exc else ""
    get_logger().error("%s\n%s", msg, text)
    return f"{type(exc).__name__}: {exc}" if exc else msg


def install_excepthook() -> None:
    def _hook(etype, value, tb):
        get_logger().error("未捕获异常:\n%s", "".join(traceback.format_exception(etype, value, tb)))

    sys.excepthook = _hook


def tail_log(lines: int = 400) -> str:
    p = logs_dir() / "app.log"
    if not p.exists():
        return "(无日志)"
    try:
        content = p.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(content[-lines:])
    except OSError as e:
        return f"(读取日志失败: {e})"
