"""照片整理 LP 的 exe 启动器。

它只做一件事：把同目录 runtime\\pythonw.exe 叫起来跑 app.main。
不打包应用依赖，Qt / pillow_heif / ONNX 的 DLL 全部沿用绿色目录里现成的，
避免 PyInstaller 漏带原生库。用 PyInstaller --noconsole --onefile 打成单个 exe。

    pyinstaller --noconsole --onefile --icon app.ico --name 照片整理LP launcher.py
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

APP_NAME = "照片整理 LP"
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _log(here: Path, text: str) -> None:
    try:
        with open(here / "启动器.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {text}\n")
    except OSError:
        pass


def _message(text: str) -> None:
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, APP_NAME, 0x10)
    except Exception:
        pass


def main() -> int:
    # onefile 模式下 sys.executable 仍是原始 exe 的路径；源码直跑时取脚本所在目录
    here = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    runtime = here / "runtime" / "pythonw.exe"

    # 自检：只写日志，不弹窗口，用来验证 exe 本身能不能跑
    if "--probe" in sys.argv:
        _log(here, f"PROBE exe={sys.executable} runtime={runtime.exists()} here={here}")
        return 0 if runtime.exists() else 2

    if not runtime.exists():
        _message("没找到 runtime\\pythonw.exe。请把整个文件夹一起拷过来。")
        _log(here, "FAIL runtime not found")
        return 1

    try:
        proc = subprocess.Popen(
            [str(runtime), "-m", "app.main", *sys.argv[1:]],
            cwd=str(here),
            creationflags=NO_WINDOW,
            close_fds=True,
        )
        _log(here, f"OK pid={proc.pid}")
    except Exception as e:
        _log(here, f"FAIL {type(e).__name__}: {e}")
        _message(f"启动失败：{e}\n详情见 启动器.log 和 logs\\启动.log")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
