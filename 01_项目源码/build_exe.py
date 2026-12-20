"""重建绿色目录里的启动器 exe。

    python build_exe.py

只打一个约 10 MB 的启动器，不去碰 1.6 GB 的应用依赖。
产物拷到 dist/照片整理LP/照片整理LP.exe，双击即开，不需要 VBS 或脚本宿主。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BUNDLE = ROOT / "dist" / "照片整理LP"
DIST = ROOT / ".probe" / "exe_dist"
BUILD = ROOT / ".probe" / "exe_build"


def main() -> int:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("没装 PyInstaller。先跑：.venv\\Scripts\\python.exe -m pip install pyinstaller")
        return 1

    icon = BUNDLE / "app.ico"
    if not icon.exists():
        print(f"缺图标 {icon}，先跑 build_portable.py --refresh-launchers")
        return 1

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--log-level", "WARN", "--noconsole", "--onefile", "--clean",
        "--icon", str(icon),
        "--name", "照片整理LP",
        "--distpath", str(DIST),
        "--workpath", str(BUILD),
        "--specpath", str(ROOT / ".probe"),
        str(ROOT / "launcher.py"),
    ]
    print("打包中…")
    r = subprocess.run(cmd, cwd=str(ROOT))
    if r.returncode != 0:
        print("PyInstaller 失败，返回码", r.returncode)
        return r.returncode

    src = DIST / "照片整理LP.exe"
    if not src.exists():
        print("没生成 exe：", src)
        return 1
    dst = BUNDLE / "照片整理LP.exe"
    shutil.copy2(src, dst)
    print(f"完成：{dst}  {dst.stat().st_size / 1024 ** 2:.1f} MB")
    print("自检：\"" + str(dst) + "\" --probe")
    return 0


if __name__ == "__main__":
    sys.exit(main())
