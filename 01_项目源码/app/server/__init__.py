"""模块化本地 HTTP 服务包（按职责拆分：状态、查询、缓存、GET/POST 路由、Ollama 引导）。"""

from .helpers import (
    BATCH_KIND_NAMES,
    BATCH_STATUS_NAMES,
    PHOTO_LABEL_NAMES,
    TIME_SRC_NAMES,
    WEB_DIR,
    _exif_summary,
    _fmt_dur,
    _fmt_epoch,
    _keeper_reason,
    _placeholder_svg,
    _row_meta,
)
from .http_server import LocalWebServer, _PooledHTTPServer, _make_handler
from .ollama_setup import (
    OLLAMA_DOWNLOAD_URL,
    RECOMMENDED_MODELS,
    OllamaPullManager,
    detect_environment,
    detect_hardware,
    find_ollama_exe,
    launch_install,
    start_ollama_service,
)
from .state import WebAppState

__all__ = [
    "BATCH_KIND_NAMES",
    "BATCH_STATUS_NAMES",
    "PHOTO_LABEL_NAMES",
    "TIME_SRC_NAMES",
    "WEB_DIR",
    "LocalWebServer",
    "OllamaPullManager",
    "OLLAMA_DOWNLOAD_URL",
    "RECOMMENDED_MODELS",
    "WebAppState",
    "_PooledHTTPServer",
    "_exif_summary",
    "_fmt_dur",
    "_fmt_epoch",
    "_keeper_reason",
    "_make_handler",
    "_placeholder_svg",
    "_row_meta",
    "detect_environment",
    "detect_hardware",
    "find_ollama_exe",
    "launch_install",
    "start_ollama_service",
]
