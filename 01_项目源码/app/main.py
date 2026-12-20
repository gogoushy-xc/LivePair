"""软件启动入口。

绿色目录里用 pythonw.exe 跑这个模块，不开控制台窗口。
    pythonw.exe -m app.main
    python  -m app.main     # 调试用，会带控制台

pythonw 没有 stdout/stderr，一出错就表现为「双击没反应」。
所以这里先把输出和异常都落到 启动.log，任何一步失败都有据可查。
"""

from __future__ import annotations

import os
import sys
import time
import traceback


def _open_log():
    from .paths import logs_dir
    path = logs_dir() / "启动.log"
    f = open(path, "a", encoding="utf-8", buffering=1)
    f.write(
        f"\n=== 启动 {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n"
        f"exe: {sys.executable}\n"
        f"cwd: {os.getcwd()}\n"
        f"args: {sys.argv[1:]}\n"
    )
    # pythonw 下这两个是 None，不接住的话 Qt 打印警告会直接抛异常
    if getattr(sys, "stdout", None) is None:
        sys.stdout = f
    if getattr(sys, "stderr", None) is None:
        sys.stderr = f
    return f


def main() -> int:
    f = None
    try:
        f = _open_log()
        f.write("加载 Web 桌面界面…\n")
        from .desktop import run_desktop
        f.write("桌面服务已就绪，启动窗口\n")
        rc = run_desktop(sys.argv[1:])
        f.write(f"正常退出，code={rc}\n")
        return rc
    except SystemExit:
        raise
    except KeyboardInterrupt:
        return 0
    except BaseException:
        detail = traceback.format_exc()
        if f is not None:
            f.write("启动失败：\n" + detail + "\n")
            f.flush()
        else:
            # 连日志目录都建不起来，退回到程序目录旁边
            try:
                from pathlib import Path
                Path(app_root_log()).write_text(detail, encoding="utf-8")
            except Exception:
                pass
        # 用 pythonw 时没有控制台，弹一个看得见的提示
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                0, "启动失败，详情见 logs/启动.log", "照片整理 LP", 0x10)
        except Exception:
            pass
        return 1


def app_root_log() -> str:
    from .paths import app_root
    return str(app_root() / "启动失败.txt")


if __name__ == "__main__":
    sys.exit(main())
