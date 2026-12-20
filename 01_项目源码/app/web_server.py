"""向后兼容入口：原 2,500 行单体服务已按领域拆分为 `app.server` 包。

保留本模块对外 re-export，确保既有调用方与单元测试无需修改导入路径。
"""

from __future__ import annotations

from .server import (  # noqa: F401
    BATCH_KIND_NAMES,
    BATCH_STATUS_NAMES,
    PHOTO_LABEL_NAMES,
    TIME_SRC_NAMES,
    WEB_DIR,
    LocalWebServer,
    OllamaPullManager,
    WebAppState,
    _PooledHTTPServer,
    _exif_summary,
    _fmt_dur,
    _fmt_epoch,
    _keeper_reason,
    _make_handler,
    _placeholder_svg,
    _row_meta,
    detect_environment,
    detect_hardware,
    find_ollama_exe,
    launch_install,
    start_ollama_service,
)
