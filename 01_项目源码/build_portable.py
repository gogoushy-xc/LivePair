"""构建精简绿色目录：一个文件夹拷走就能用，跨机开箱即用。

    python build_portable.py                 # 构建精简绿色版到 dist/照片整理LP
    python build_portable.py --refresh-launchers  # 只刷新源码、启动器并清理历史冗余
    python build_portable.py --verify-only   # 只验证已构建的目录

瘦身策略（v3）：
1. 彻底移除废弃 PyQt6（~200MB），全面使用系统原生 WebView2；
2. site-packages 改用精确白名单复制，不带入开发期/历史废弃包；
3. tools/ 默认跳过与 opencv-python-headless 重复的 ffmpeg.exe / ffprobe.exe（~120MB），
   仅保留必需的 ExifTool（约 10MB）；如需回退可加 --include-ffmpeg；
4. 视觉模型与显卡由本机 Ollama 管理，软件内置引导安装与模型拉取向导。
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_OUT = ROOT / "dist" / "照片整理LP"
BASE = Path(sys.base_prefix)
VENV_SITE = Path(sys.prefix) / "Lib" / "site-packages"

SKIP_LIB = {
    "site-packages", "__pycache__", "test", "tests", "idlelib", "tkinter",
    "turtledemo", "ensurepip", "lib2to3", "distutils", "venv", "pydoc_data",
    "unittest", "doctest.py", "turtle.py",
}

# 精确运行时白名单（顶层目录或文件名按小写前缀匹配），杜绝 PyQt6/PyInstaller/onnxruntime 等膨大包混入
ALLOWED_SITE_PREFIXES = (
    "pil",
    "pillow",
    "pillow_heif",
    "_pillow_heif",
    "cv2",
    "opencv_python_headless",
    "numpy",
    "numpy.libs",
    "webview",
    "pywebview",
    "bottle",
    "proxy_tools",
    "clr",
    "pythonnet",
    "clr_loader",
    "cffi",
    "_cffi_backend",
    "pycparser",
    "typing_extensions",
    "certifi",
    "charset_normalizer",
    "idna",
    "urllib3",
    "requests",
)

SKIP_SITE_SUBDIRS = {"__pycache__", "tests", "test", "doc", "docs", "examples", "include"}
SKIP_SUFFIX = {".pyc", ".pyo", ".pdb", ".log", ".tmp", ".pyi", ".c", ".h", ".cpp"}
LEGACY_PRUNE_SITE_PREFIXES = (
    "pyqt6", "onnxruntime", "nvidia", "pyinstaller", "_pyinstaller",
    "altgraph", "pefile", "protobuf", "google", "flatbuffers", "pip", "setuptools", "wheel",
)

NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def is_allowed_site_entry(name: str) -> bool:
    """判断 site-packages 顶层条目是否在运行时白名单内。"""
    low = name.lower()
    if low in ("__pycache__",) or low.endswith((".pyc", ".pyo")):
        return False
    for pref in ALLOWED_SITE_PREFIXES:
        if low == pref or low.startswith(pref + "-") or low.startswith(pref + ".") or low.startswith(pref + "_"):
            return True
    return False


def _skip(path: Path, names: set[str], extra: set[str] | None = None) -> bool:
    if path.name in names or path.name in (extra or set()):
        return True
    if path.suffix.lower() in SKIP_SUFFIX:
        return True
    return False


def copy_dir(src: Path, dst: Path, skip_names: set[str],
             skip_files: set[str] | None = None) -> tuple[int, int]:
    """逐文件复制，便于跳过缓存和大件。返回 (文件数, 字节数)。"""
    n = total = 0
    if not src.is_dir():
        return 0, 0
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in skip_names]
        rel = Path(root).relative_to(src)
        out_dir = dst / rel
        out_dir.mkdir(parents=True, exist_ok=True)
        for f in files:
            p = Path(root) / f
            if _skip(p, skip_names, skip_files):
                continue
            shutil.copy2(p, out_dir / f)
            n += 1
            total += p.stat().st_size
    return n, total


def copy_site_whitelist(src_site: Path, dst_site: Path) -> tuple[int, int]:
    """按精确白名单复制 site-packages，控制运行时体积极简。"""
    n = total = 0
    if not src_site.is_dir():
        return 0, 0
    dst_site.mkdir(parents=True, exist_ok=True)
    for entry in src_site.iterdir():
        if not is_allowed_site_entry(entry.name):
            continue
        target = dst_site / entry.name
        if entry.is_dir():
            dn, ds = copy_dir(entry, target, SKIP_SITE_SUBDIRS)
            n += dn
            total += ds
        elif entry.is_file() and entry.suffix.lower() not in SKIP_SUFFIX:
            shutil.copy2(entry, target)
            n += 1
            total += entry.stat().st_size
    return n, total


def prune_legacy_bloat(out: Path, include_ffmpeg: bool = False) -> int:
    """清理旧版绿色目录中残留的 PyQt6、废弃 app/ui 和重复 ffmpeg，立省 250~350MB。"""
    removed_bytes = 0
    targets: list[Path] = [out / "app" / "ui"]
    if not include_ffmpeg:
        targets.extend([out / "tools" / "ffmpeg.exe", out / "tools" / "ffprobe.exe"])
    site = out / "runtime" / "Lib" / "site-packages"
    if site.is_dir():
        for entry in site.iterdir():
            low = entry.name.lower()
            if any(low == p or low.startswith(p + "-") or low.startswith(p + "_") or low.startswith(p + ".")
                   for p in LEGACY_PRUNE_SITE_PREFIXES):
                targets.append(entry)
    for t in targets:
        if not t.exists():
            continue
        try:
            if t.is_dir():
                removed_bytes += sum(f.stat().st_size for f in t.rglob("*") if f.is_file())
                shutil.rmtree(t, ignore_errors=True)
            else:
                removed_bytes += t.stat().st_size
                t.unlink(missing_ok=True)
        except OSError:
            pass
    return removed_bytes


def build(out: Path, include_ffmpeg: bool = False) -> None:
    print(f"构建精简绿色版到 {out}")
    if out.exists():
        if not ((out / "runtime").exists() or (out / "app").exists()):
            raise RuntimeError(f"目标目录不像是构建产物，拒绝写入：{out}")
    out.mkdir(parents=True, exist_ok=True)
    runtime = out / "runtime"
    (runtime / "Lib" / "site-packages").mkdir(parents=True, exist_ok=True)

    # 先清掉旧版遗留臃肿包
    pruned = prune_legacy_bloat(out, include_ffmpeg=include_ffmpeg)
    if pruned:
        print(f"  已清理历史冗余文件：{pruned / 1024 ** 2:.1f} MB")

    # 1. Python 运行时
    py_ver_dll = f"python{sys.version_info.major}{sys.version_info.minor}.dll"
    for name in ("python.exe", "pythonw.exe", "python3.dll", py_ver_dll,
                 "vcruntime140.dll", "vcruntime140_1.dll"):
        p = BASE / name
        if p.exists():
            shutil.copy2(p, runtime / name)
    for name in ("msvcp140.dll", "msvcp140_1.dll", "msvcp140_2.dll",
                 "vcruntime140.dll", "vcruntime140_1.dll"):
        p = Path(os.environ.get("WINDIR", "C:/Windows")) / "System32" / name
        if p.exists() and not (runtime / name).exists():
            shutil.copy2(p, runtime / name)

    n1, s1 = copy_dir(BASE / "DLLs", runtime / "DLLs", {"__pycache__"})
    n2, s2 = copy_dir(BASE / "Lib", runtime / "Lib", SKIP_LIB)
    n3, s3 = copy_site_whitelist(VENV_SITE, runtime / "Lib" / "site-packages")
    print(f"  运行时：DLLs {n1} 个 / 标准库 {n2} 个 / 白名单依赖 {n3} 个，"
          f"共 {(s1 + s2 + s3) / 1024 ** 2:.1f} MB")

    # 2. 程序和必要外部工具（默认跳过重复的 ffmpeg.exe / ffprobe.exe）
    n4, s4 = copy_dir(ROOT / "app", out / "app", {"__pycache__"})
    skip_tool_files = set() if include_ffmpeg else {"ffmpeg.exe", "ffprobe.exe"}
    n, s = copy_dir(ROOT / "tools", out / "tools", {"__pycache__", "_tmp"}, skip_files=skip_tool_files)
    print(f"  tools/：{n} 个文件，{s / 1024 ** 2:.1f} MB（ffmpeg={'包含' if include_ffmpeg else '已精简跳过'}）")
    print(f"  app/：{n4} 个源码文件")
    print("  视觉模型与显卡由本机 Ollama 管理（软件内带一键安装/下载引导）")

    # 3. 启动器、图标、说明
    write_launchers(out)
    (out / "使用说明.txt").write_text(_readme(), encoding="utf-8-sig")
    cached_exe = ROOT / ".probe" / "exe_dist" / "照片整理LP.exe"
    if cached_exe.exists():
        shutil.copy2(cached_exe, out / "照片整理LP.exe")
        print("  已带回 照片整理LP.exe")
    print("  启动器、图标与说明已生成")


def write_launchers(out: Path) -> None:
    """三种入口：VBS（无黑框）、备用 bat（不依赖 WSH）、命令行。"""
    vbs = (
        "Option Explicit\n"
        "Dim fso, here, sh, exe, cmd\n"
        "On Error Resume Next\n"
        'Set fso = CreateObject("Scripting.FileSystemObject")\n'
        "If Err.Number <> 0 Then WScript.Quit 1\n"
        "here = fso.GetParentFolderName(WScript.ScriptFullName)\n"
        'exe = fso.BuildPath(here, "runtime\\pythonw.exe")\n'
        "If Not fso.FileExists(exe) Then\n"
        '    MsgBox "找不到 runtime\\pythonw.exe。请把整个文件夹一起拷过来。", 16, "照片整理 LP"\n'
        "    WScript.Quit 1\n"
        "End If\n"
        'Set sh = CreateObject("WScript.Shell")\n'
        "If Err.Number <> 0 Then WScript.Quit 1\n"
        "sh.CurrentDirectory = here\n"
        'cmd = """" & exe & """ -m app.main"\n'
        "Err.Clear\n"
        "sh.Run cmd, 0, False\n"
        "If Err.Number <> 0 Then\n"
        '    MsgBox "启动失败（错误 " & Err.Number & "）。详情见 logs\\启动.log", 16, "照片整理 LP"\n'
        "    WScript.Quit 1\n"
        "End If\n"
    )
    (out / "启动.vbs").write_bytes(vbs.encode("gbk"))

    bat = (
        "@echo off\r\n"
        'cd /d "%~dp0"\r\n'
        'if not exist "runtime\\pythonw.exe" (\r\n'
        "  echo 没找到 runtime\\pythonw.exe，请确认整个文件夹都拷过来了。\r\n"
        "  pause\r\n"
        "  exit /b 1\r\n"
        ")\r\n"
        'start "" "runtime\\pythonw.exe" -m app.main\r\n'
        "exit /b\r\n"
    )
    (out / "启动（备用）.bat").write_bytes(bat.encode("gbk"))

    (out / "命令行.bat").write_text(
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "cd /d \"%~dp0\"\r\n"
        "runtime\\python.exe -m app.cli %*\r\n"
        "pause\r\n",
        encoding="ascii",
    )
    (out / "检查视觉模型.bat").write_text(
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "cd /d \"%~dp0\"\r\n"
        "echo 视觉模型和显卡由本机 Ollama 管理，不需要另装 CUDA。\r\n"
        "echo 也可直接在软件左下角打开「AI 模型向导」一键安装与下载。\r\n"
        "echo.\r\n"
        "runtime\\python.exe -c \"from app import vision; ok,why=vision.cuda_status(); "
        "print(('Ollama 已连接：' if ok else 'Ollama 未连接：')+why)\"\r\n"
        "pause\r\n",
        encoding="utf-8",
    )
    _make_icon(out / "app.ico")


def _make_icon(path: Path) -> None:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except Exception:
        return
    S = 256
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((12, 12, 244, 244), radius=52, fill=(26, 86, 219, 255))
    d.rounded_rectangle((52, 58, 204, 176), radius=12,
                        outline=(255, 255, 255, 235), width=9)
    d.ellipse((72, 80, 108, 116), fill=(255, 255, 255, 235))
    d.polygon([(70, 158), (120, 108), (158, 146), (182, 126), (186, 158)],
              fill=(255, 255, 255, 235))
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/msyhbd.ttc", 68)
    except OSError:
        font = ImageFont.load_default()
    box = d.textbbox((0, 0), "LP", font=font)
    d.text(((S - (box[2] - box[0])) / 2 - box[0], 180), "LP",
           font=font, fill=(255, 255, 255, 255))
    img.save(path, format="ICO",
             sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])


def _readme() -> str:
    return """照片整理 LP · 精简绿色版（v3 暗房工作台）

【怎么打开】
双击「照片整理LP.exe」。不弹黑框，不用装 Python，也不依赖 PyQt。
它会启动本机离线服务并以原生 Windows 桌面窗口（WebView2）呈现界面；关闭窗口后后台服务立即退出。
请将整个文件夹一起拷走，不要单独只拷 exe。

【跨电脑即用与 AI 视觉引导】
1. 任何 Win10/Win11 电脑解压即可运行去重、实况配对、EXIF/屏幕规则分类与安全搬家。
2. 如需启用本地 AI 视觉分类，点击左下角 Ollama 状态条即可打开「AI 模型引导向导」：
   - 自动检测电脑显存/内存并推荐合适模型；
   - 未安装 Ollama 时提供一键安装与官网下载入口，已安装未启动时可一键拉起；
   - 支持在软件内直接流式下载模型（带实时进度条），无需敲命令行。

【数据存在哪】
默认在 %LOCALAPPDATA%\\LPGallery（升级程序直接覆盖文件夹即可，不丢进度与缓存）。
若本目录里存在 portable.flag（空文件），则数据保存在本目录 data\\ 下，拷走即可带走全部进度。
"""


def verify(out: Path) -> bool:
    """用绿色目录自带的 Python 跑一遍，确认零 PyQt 依赖且可独立启动。"""
    py = out / "runtime" / "python.exe"
    if not py.exists():
        print(f"  找不到 {py}")
        return False
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("PYTHONPATH", None)
    code = r'''
import json, sys, urllib.request
from pathlib import Path
root = Path.cwd()
import app
assert str(Path(app.__file__).resolve()).startswith(str(root)), app.__file__
for rel in ("app/web/index.html", "app/web/style.css", "app/web/app.js", "app/web/js/main.js"):
    assert (root / rel).is_file(), f"缺少前端资源: {rel}"
import PIL, cv2, numpy, pillow_heif, webview
from webview.platforms import winforms
assert winforms.renderer == "edgechromium", winforms.renderer
from app import vision
from app.config import Config
from app.db import Database
from app.server import LocalWebServer
(root / "_verify").mkdir(exist_ok=True)
cfg = Config(root / "_verify" / "config.json")
cfg.set_target(str(root / "_verify" / "out"))
db = Database(root / "_verify" / "t.db")
srv = LocalWebServer(cfg=cfg, db=db, port=0)
srv.start()
try:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor())
    base = f"http://127.0.0.1:{srv.port}"
    for p in (f"/?token={srv.state.token}", "/style.css", "/app.js", "/js/main.js",
              "/api/overview", "/api/settings", "/api/ollama/env"):
        with opener.open(base + p, timeout=8) as r:
            assert r.status == 200, (p, r.status)
            if p.startswith("/api/"):
                json.loads(r.read().decode("utf-8"))
finally:
    srv.stop()
print("VERIFY_OK", sys.version.split()[0], "web_port", srv.port,
      "engines", [i.name for i in vision.discover()])
'''
    r = subprocess.run(
        [str(py), "-c", code], cwd=str(out), env=env,
        capture_output=True, text=True, timeout=180,
        creationflags=NO_WINDOW,
    )
    print("  " + (r.stdout or "").strip().replace("\n", "\n  "))
    if r.returncode != 0:
        print("  验证失败：\n" + (r.stderr or "")[-2000:])
        return False
    shutil.rmtree(out / "_verify", ignore_errors=True)
    return "VERIFY_OK" in r.stdout


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, default=DEFAULT_OUT)
    p.add_argument("--verify-only", action="store_true")
    p.add_argument("--refresh-launchers", action="store_true",
                   help="只刷新启动器、图标、源码并清理旧冗余，不重建运行时")
    p.add_argument("--include-ffmpeg", action="store_true",
                   help="显式包含 tools/ffmpeg.exe（默认跳过以节省 ~120MB）")
    args = p.parse_args()
    out: Path = args.out.resolve()

    if args.refresh_launchers:
        pruned = prune_legacy_bloat(out, include_ffmpeg=args.include_ffmpeg)
        write_launchers(out)
        n, _ = copy_dir(ROOT / "app", out / "app", {"__pycache__"})
        (out / "使用说明.txt").write_text(_readme(), encoding="utf-8-sig")
        cached_exe = ROOT / ".probe" / "exe_dist" / "照片整理LP.exe"
        if cached_exe.exists() and not (out / "照片整理LP.exe").exists():
            shutil.copy2(cached_exe, out / "照片整理LP.exe")
        extra = f"，已清理历史冗余 {pruned / 1024 ** 2:.1f} MB" if pruned else ""
        print(f"  启动器、图标、说明与 {n} 个源码文件已刷新{extra}")
    elif not args.verify_only:
        build(out, include_ffmpeg=args.include_ffmpeg)
        size = sum(f.stat().st_size for f in out.rglob("*") if f.is_file())
        print(f"  精简绿色目录合计 {size / 1024 ** 2:.1f} MB ({size / 1024 ** 3:.2f} GB)")

    print("验证：")
    ok = verify(out)
    print("  绿色目录可以独立启动" if ok else "  绿色目录验证没过")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
