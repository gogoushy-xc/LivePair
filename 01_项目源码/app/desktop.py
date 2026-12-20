"""桌面外壳：启动本地 HTTP 服务，并以原生 Windows 桌面窗口呈现 v11 界面。

优先级：
1. 首选 pywebview（Windows 原生 Win32/WinForms 窗口 + 系统自带 WebView2 内核）：
   - 纯桌面软件形态，无地址栏、无标签页、无外部浏览器弹窗；
   - 选文件夹直接通过主窗口句柄在 STA UI 线程弹出 Windows 原生模态选目录框，
     永远置于主窗口正上方，绝不被遮挡；
   - 关闭窗口立即优雅退出后台服务，无孤儿进程。
2. 若显式传 `--browser` 或缺少 pywebview，再退回 Edge/Chrome 应用模式或默认浏览器。
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from . import logutil
from .config import Config
from .db import Database
from .paths import app_data_dir
from .version import APP_NAME
from .web_server import LocalWebServer

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_PICK_LOCK = threading.Lock()
_ERROR_ALREADY_EXISTS = 183


class _SingleInstanceLock:
    """按数据目录隔离的 Windows 单实例互斥锁，防止双击两次开出两个窗口。"""

    def __init__(self, key_path: Path) -> None:
        self._handle = None
        self.acquired = True
        if os.name != "nt":
            return
        try:
            tag = hashlib.sha1(str(key_path).lower().encode("utf-8")).hexdigest()[:16]
            name = f"Local\\LPGallery_UI_{tag}"
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
            k32.CreateMutexW.restype = ctypes.c_void_p
            handle = k32.CreateMutexW(None, False, name)
            err = ctypes.get_last_error()
            self._handle = handle
            if handle and err == _ERROR_ALREADY_EXISTS:
                self.acquired = False
        except Exception:
            self.acquired = True

    def focus_existing(self) -> None:
        """把已经打开的主窗口切回前台。"""
        if os.name != "nt":
            return
        try:
            u32 = ctypes.windll.user32
            u32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
            u32.FindWindowW.restype = ctypes.c_void_p
            u32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
            u32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            hwnd = u32.FindWindowW(None, APP_NAME)
            if hwnd:
                u32.ShowWindow(hwnd, 9)       # SW_RESTORE
                u32.SetForegroundWindow(hwnd)
        except Exception:
            pass

    def release(self) -> None:
        if self._handle and os.name == "nt":
            try:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self._handle))
            except Exception:
                pass
            self._handle = None


def _confirm_close_running(win, task_desc: str) -> bool:
    """后台任务仍在运行时，弹原生 Windows 二次确认框防手滑误关。"""
    if os.name != "nt":
        return True
    hwnd = 0
    try:
        from webview.platforms import winforms  # type: ignore
        form = winforms.BrowserView.instances.get(win.uid)
        if form is not None:
            hwnd = int(form.Handle.ToInt64())
    except Exception:
        hwnd = 0
    msg = (
        f"当前有任务正在运行（{task_desc}）。\n"
        "现在关闭会自动安全停止该任务，已完成进度与批次记录都会保留。\n\n"
        "确定要退出软件吗？"
    )
    # MB_YESNO (0x4) | MB_ICONWARNING (0x30) | MB_DEFBUTTON2 (0x100) | MB_TOPMOST (0x40000)
    res = ctypes.windll.user32.MessageBoxW(
        ctypes.c_void_p(hwnd), msg, APP_NAME, 0x04 | 0x30 | 0x100 | 0x40000,
    )
    return res == 6  # IDYES


def _console_python() -> str:
    """pythonw 没有标准输出，调起短生命周期子进程时优先用同目录 python.exe。"""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        cand = exe.parent / "python.exe"
        if cand.exists():
            return str(cand)
    return str(exe)


def _find_app_icon() -> str | None:
    """定位绿色目录根目录下的 app.ico。"""
    cand = Path(__file__).resolve().parent.parent / "app.ico"
    return str(cand) if cand.is_file() else None


def pick_folder_dialog(title: str = "选择文件夹") -> str:
    """兜底选文件夹弹窗（非 pywebview 模式下使用，零 PyQt 依赖，置顶防遮挡）。"""
    log = logutil.log()
    # Windows 原生 PowerShell STA 对话框（免 PyQt6 约 200MB 依赖）
    ps_title = title.replace("'", "''")
    ps_script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "Add-Type -AssemblyName System.Windows.Forms;"
        "$f=New-Object System.Windows.Forms.Form;"
        "$f.TopMost=$true;"
        "$d=New-Object System.Windows.Forms.FolderBrowserDialog;"
        f"$d.Description='{ps_title}';"
        "$d.UseDescriptionForTitle=$true;"
        "if($d.ShowDialog($f) -eq 'OK'){[Console]::Write($d.SelectedPath)}"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            creationflags=_CREATE_NO_WINDOW,
        )
        if r.returncode == 0:
            return (r.stdout or "").strip()
    except Exception:
        log.exception("PowerShell 选文件夹异常")
    return ""


def _pick_folder_webview(win, title: str = "选择文件夹",
                         initial_dir: str = "") -> str:
    """在 pywebview 原生 WinForms STA 主线程上弹出 Windows 原生选目录框。"""
    log = logutil.log()
    if not _PICK_LOCK.acquire(blocking=False):
        return ""
    try:
        start_dir = initial_dir if (initial_dir and os.path.isdir(initial_dir)) else str(Path.home())
        try:
            from webview.platforms import winforms  # type: ignore
            from System import Action  # type: ignore

            form = winforms.BrowserView.instances.get(win.uid)
            if form is not None:
                chosen: list[str] = []
                err: list[Exception] = []

                def _show() -> None:
                    try:
                        res = winforms.OpenFolderDialog.show(form, start_dir, False, title)
                        if res:
                            chosen.append(str(res[0]))
                    except Exception as e:
                        err.append(e)

                form.Invoke(Action(_show))
                if err:
                    raise err[0]
                return chosen[0] if chosen else ""
        except Exception:
            log.exception("原生 WebView2 选目录失败，退回备用弹窗")
        return pick_folder_dialog(title)
    finally:
        _PICK_LOCK.release()


def find_app_browser() -> str | None:
    """查找支持 --app 无地址栏模式的本地 Chromium 浏览器（备用模式）。"""
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(local) / "Microsoft" / "Edge" / "Application" / "msedge.exe" if local else None,
        Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe" if local else None,
    ]
    for p in candidates:
        if p and p.is_file():
            return str(p)
    for name in ("msedge", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _launch_app_browser(browser_exe: str, url: str) -> subprocess.Popen | None:
    """以独立 profile 启动无地址栏应用窗口（仅备用模式使用）。"""
    profile_dir = app_data_dir() / "browser_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        browser_exe,
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        "--window-size=1360,880",
        "--no-first-run",
        "--no-default-browser-check",
        "--proxy-bypass-list=127.0.0.1;localhost",
        "--disable-features=msEdgeSidebarV2",
    ]
    try:
        return subprocess.Popen(cmd, creationflags=_CREATE_NO_WINDOW)
    except OSError:
        return None


def _run_headless_probe(server: LocalWebServer) -> int:
    """自动化健康检查：起服务、拉总览与设置接口，然后干净退出。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    base = f"http://127.0.0.1:{server.port}"
    hdrs = {"X-LP-Token": server.state.token}
    with opener.open(urllib.request.Request(f"{base}/api/overview", headers=hdrs), timeout=5) as resp:
        if resp.status != 200:
            return 2
    with opener.open(urllib.request.Request(f"{base}/api/settings", headers=hdrs), timeout=5) as resp:
        if resp.status != 200:
            return 3
    return 0


def run_desktop(argv: list[str] | None = None,
                cfg: Config | None = None,
                db: Database | None = None) -> int:
    args = list(argv or [])
    browser_only = "--browser" in args
    no_open = "--no-open" in args
    headless_probe = "--headless-probe" in args
    port = 0
    if "--port" in args:
        idx = args.index("--port")
        if idx + 1 < len(args):
            try:
                port = int(args[idx + 1])
            except ValueError:
                port = 0

    log = logutil.log()
    inst_lock: _SingleInstanceLock | None = None
    if not headless_probe and not no_open:
        lock_root = cfg.path.parent if cfg is not None else app_data_dir()
        inst_lock = _SingleInstanceLock(lock_root)
        if not inst_lock.acquired:
            log.info("检测到已有实例在运行，唤起旧窗口并退出")
            inst_lock.focus_existing()
            inst_lock.release()
            return 0

    server: LocalWebServer | None = None
    try:
        server = LocalWebServer(
            cfg=cfg, db=db, folder_picker=pick_folder_dialog, port=port,
        )
        url = server.start()
        log.info("本地界面服务已启动：%s", f"http://127.0.0.1:{server.port}/")
        if headless_probe:
            return _run_headless_probe(server)

        if no_open:
            print(url, flush=True)
            while not server.state.shutdown_event.is_set():
                time.sleep(0.3)
            return 0

        # 1. 首选原生 WebView2 桌面窗口（pywebview）
        if not browser_only:
            try:
                # 防止本机 Clash/VPN 等系统代理拦截 127.0.0.1 本地请求
                extra = os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "")
                if "proxy-bypass-list" not in extra:
                    flag = "--proxy-bypass-list=127.0.0.1;localhost"
                    os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
                        f"{extra} {flag}".strip()
                    )

                import webview  # type: ignore

                webview.settings["ALLOW_DOWNLOADS"] = False
                webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True

                win = webview.create_window(
                    APP_NAME,
                    url,
                    width=1360,
                    height=880,
                    min_size=(1060, 680),
                    background_color="#FAF9F7",
                    text_select=True,
                )

                def _on_closing():
                    snap = server.state.tasks.snapshot()
                    running = []
                    if snap["main"].get("running"):
                        running.append(snap["main"].get("name") or "后台任务")
                    if snap["ai"].get("running"):
                        running.append("AI 视觉识别")
                    if not running:
                        return True
                    return _confirm_close_running(win, " / ".join(running))

                win.events.closing += _on_closing

                def _native_picker(title: str = "选择文件夹") -> str:
                    hint = ""
                    if server.cfg.sources:
                        hint = str(Path(server.cfg.sources[-1]["path"]).parent)
                    return _pick_folder_webview(win, title, initial_dir=hint)

                server.state.folder_picker = _native_picker

                ico = _find_app_icon()
                log.info("启动原生 WebView2 桌面窗口 (icon=%s)", ico or "default")
                webview.start(
                    gui="edgechromium",
                    icon=ico,
                    private_mode=True,
                    debug=False,
                )
                return 0
            except Exception:
                server.state.folder_picker = pick_folder_dialog
                log.exception("原生 WebView2 窗口启动失败，降级到浏览器模式")

        # 2. 备用：独立应用窗口模式（Edge / Chrome --app）
        proc: subprocess.Popen | None = None
        if not browser_only:
            browser = find_app_browser()
            if browser:
                proc = _launch_app_browser(browser, url)

        # 3. 兜底：系统默认浏览器
        if proc is None:
            webbrowser.open(url)

        started = time.time()
        while not server.state.shutdown_event.is_set():
            time.sleep(0.5)
            now = time.time()
            seen = server.state.client_seen
            idle = now - server.state.last_heartbeat
            proc_dead = (proc is not None and proc.poll() is not None)

            busy = server.state.tasks.main_running() or server.state.tasks.ai_running()
            if seen:
                if proc_dead and idle > 3.5 and not busy:
                    break
                if idle > 30.0 and not busy:
                    break
            else:
                if proc_dead and (now - started) > 5.0:
                    break
                if (now - started) > 60.0:
                    break

        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        if server is not None:
            server.stop()
        if inst_lock is not None:
            inst_lock.release()
        log.info("本地界面服务已关闭")
