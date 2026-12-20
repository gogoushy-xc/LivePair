"""临时隔离环境启动 Livepair 本地 Web 服务，供浏览器自动验收使用（绝不触碰真实照片与真实数据库）。"""

from __future__ import annotations

import json
import signal
import sys
import tempfile
import time
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "01_项目源码"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from app.config import Config
from app.db import Database
from app.web_server import LocalWebServer
from tests import make_fixtures


def main() -> None:
    tmp = tempfile.TemporaryDirectory(prefix="lp-smoke-")
    root = Path(tmp.name)
    src = root / "src"
    dst = root / "dst"
    dst.mkdir(parents=True, exist_ok=True)
    make_fixtures.build(src)

    cfg = Config(root / "config.json")
    db = Database(root / "library.db")
    server = LocalWebServer(
        cfg=cfg,
        db=db,
        folder_picker=lambda _title: str(src),
        port=0,
    )
    server.start()

    info = {
        "url": f"http://127.0.0.1:{server.port}",
        "token": server.state.token,
        "src": str(src),
    }
    print("LP_SMOKE_READY:" + json.dumps(info, ensure_ascii=False), flush=True)

    stop_flag = False

    def _handle_stop(_signum, _frame):
        nonlocal stop_flag
        stop_flag = True

    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    try:
        while not stop_flag:
            time.sleep(0.2)
    finally:
        server.stop()
        tmp.cleanup()


if __name__ == "__main__":
    main()
