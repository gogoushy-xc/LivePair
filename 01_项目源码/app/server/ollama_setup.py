"""跨电脑 Ollama 引导服务：环境/硬件自检、一键启动/安装引导、软件内流式拉取模型。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

from ..ai import ollama

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
OLLAMA_DOWNLOAD_URL = "https://ollama.com/download/windows"

# 面向不同硬件配置的推荐视觉模型清单
RECOMMENDED_MODELS: list[dict[str, Any]] = [
    {
        "name": "qwen3.5:4b",
        "title": "Qwen 3.5 4B（默认推荐）",
        "size": "约 3.1 GB",
        "min_vram_gb": 4,
        "desc": "80 张公开基准实测综合准确率最高（81.2%，截图与无 EXIF 实拍均 100%），仅占 3.1GB 显存，4GB+ 显存即可流畅跑。",
    },
    {
        "name": "gemma4:e4b",
        "title": "Gemma 4 E4B（极速备选）",
        "size": "约 5.2 GB",
        "min_vram_gb": 6,
        "desc": "单张推理速度最快（约 0.36~0.45 秒/张），适合需要极速扫图的 8GB+ 显存电脑。",
    },
    {
        "name": "qwen3.5:9b",
        "title": "Qwen 3.5 9B（大显存备选）",
        "size": "约 5.7 GB",
        "min_vram_gb": 8,
        "desc": "适合 8GB 及以上独立显存作为高参数量备选，中文界面与文字细节辨识扎实。",
    },
]


def find_ollama_exe() -> str | None:
    """检测本机是否安装了 Ollama 可执行文件。"""
    found = shutil.which("ollama")
    if found:
        return found
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        cands = [
            Path(local) / "Programs" / "Ollama" / "ollama.exe" if local else None,
            Path(pf) / "Ollama" / "ollama.exe",
        ]
        for c in cands:
            if c and c.is_file():
                return str(c)
    return None


def detect_hardware() -> dict[str, Any]:
    """检测本机 GPU 显存与物理内存，给出模型推荐（纯只读、快超时、绝不阻塞）。"""
    gpu_name = ""
    vram_gb = 0.0
    ram_gb = 0.0

    # 1. NVIDIA GPU（nvidia-smi）
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            r = subprocess.run(
                [smi, "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3, creationflags=_NO_WINDOW,
            )
            if r.returncode == 0 and r.stdout.strip():
                line = r.stdout.strip().splitlines()[0]
                parts = [x.strip() for x in line.split(",")]
                if len(parts) >= 2:
                    gpu_name = parts[0]
                    vram_gb = round(float(parts[1]) / 1024.0, 1)
        except Exception:
            pass

    # 2. 物理内存
    if os.name == "nt":
        try:
            import ctypes

            class _MemStatus(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            st = _MemStatus()
            st.dwLength = ctypes.sizeof(_MemStatus)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                ram_gb = round(st.ullTotalPhys / (1024 ** 3), 1)
        except Exception:
            pass
    else:
        try:
            pages = os.sysconf("SC_PHYS_PAGES")
            pgsz = os.sysconf("SC_PAGE_SIZE")
            if pages > 0 and pgsz > 0:
                ram_gb = round((pages * pgsz) / (1024 ** 3), 1)
        except Exception:
            pass

    recommended = "qwen3.5:4b"
    return {
        "gpu_name": gpu_name or "未检测到独立 N 卡（将使用核显/CPU 推理）",
        "vram_gb": vram_gb,
        "ram_gb": ram_gb,
        "recommended_model": recommended,
    }


def detect_environment(base_url: str = ollama.DEFAULT_URL,
                       current_model: str = ollama.DEFAULT_MODEL) -> dict[str, Any]:
    """返回完整跨机 Ollama 引导状态。"""
    base = (base_url or ollama.DEFAULT_URL).rstrip("/")
    exe = find_ollama_exe()
    running, msg = ollama.ping(base)
    raw_models = ollama.models(base) if running else []
    installed_models = ollama.filter_vision_models(raw_models, base) if raw_models else []
    has_current = bool(
        running and (
            current_model in installed_models
            or (":" not in current_model and f"{current_model}:latest" in installed_models)
        )
    )
    hw = detect_hardware()
    has_winget = bool(os.name == "nt" and shutil.which("winget"))

    if not running and not exe:
        step = "install"
    elif not running and exe:
        step = "start"
    elif not installed_models or not has_current:
        step = "pull"
    else:
        step = "ready"

    return {
        "step": step,
        "installed": bool(exe or running),
        "exe_path": exe or "",
        "running": running,
        "message": msg,
        "base_url": base,
        "current_model": current_model,
        "has_current_model": has_current,
        "models": installed_models,
        "hardware": hw,
        "recommended_models": RECOMMENDED_MODELS,
        "download_url": OLLAMA_DOWNLOAD_URL,
        "has_winget": has_winget,
    }


def start_ollama_service(base_url: str = ollama.DEFAULT_URL) -> tuple[bool, str]:
    """尝试在后台拉起本机已安装的 Ollama 服务。"""
    running, msg = ollama.ping(base_url)
    if running:
        return True, msg
    exe = find_ollama_exe()
    if not exe:
        return False, "本机尚未安装 Ollama，请先点击安装或下载官方安装包"
    try:
        # Windows 优先尝试托盘应用 Ollama app.exe，否则直接 ollama serve
        app_exe = Path(exe).parent / "ollama app.exe"
        cmd = [str(app_exe)] if app_exe.is_file() else [exe, "serve"]
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_NO_WINDOW,
        )
    except Exception as e:
        return False, f"拉起 Ollama 失败：{e}"

    for _ in range(16):
        time.sleep(0.5)
        ok, m = ollama.ping(base_url)
        if ok:
            return True, m
    return False, "已发送启动指令，但服务尚未响应，请稍候 5 秒再点「重新检测」"


def launch_install(mode: str = "browser") -> tuple[bool, str]:
    """引导安装 Ollama：支持打开官方下载页或调用 Windows winget 安装。"""
    if mode == "winget" and os.name == "nt" and shutil.which("winget"):
        try:
            subprocess.Popen(
                ["cmd", "/c", "start", "安装 Ollama", "cmd", "/k",
                 "winget install --id Ollama.Ollama -e --accept-source-agreements --accept-package-agreements"],
            )
            return True, "已打开 Windows 安装窗口，完成后回到本软件点击「重新检测」"
        except Exception as e:
            return False, f"调用 winget 失败：{e}"
    try:
        webbrowser.open(OLLAMA_DOWNLOAD_URL)
        return True, "已打开 Ollama 官方下载页，安装完成后回到本软件点击「重新检测」"
    except Exception as e:
        return False, f"打开浏览器失败：{e}，请手动访问 {OLLAMA_DOWNLOAD_URL}"


class OllamaPullManager:
    """后台流式调用 Ollama `/api/pull`，向前端提供实时下载进度与取消能力。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._resp: Any = None
        self._state: dict[str, Any] = {
            "running": False,
            "model": "",
            "status": "",
            "completed": 0,
            "total": 0,
            "pct": 0.0,
            "speed_bps": 0,
            "done": False,
            "error": "",
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def cancel(self) -> bool:
        resp_to_close = None
        with self._lock:
            if not self._state["running"]:
                return False
            self._cancel.set()
            self._state["status"] = "正在取消下载…"
            resp_to_close = self._resp
        if resp_to_close is not None:
            try:
                resp_to_close.close()
            except Exception:
                pass
        return True

    def start(self, model: str, base_url: str = ollama.DEFAULT_URL) -> tuple[bool, str]:
        name = (model or "").strip()
        if not name:
            return False, "模型名不能为空"
        with self._lock:
            if self._state["running"]:
                return False, f"正在下载 {self._state['model']}，请等待完成或先取消"
            self._cancel.clear()
            self._state = {
                "running": True,
                "model": name,
                "status": "正在连接 Ollama 拉取模型…",
                "completed": 0,
                "total": 0,
                "pct": 0.0,
                "speed_bps": 0,
                "done": False,
                "error": "",
            }

        t = threading.Thread(
            target=self._run_pull,
            args=(name, (base_url or ollama.DEFAULT_URL).rstrip("/")),
            daemon=True,
        )
        t.start()
        return True, f"开始下载 {name}"

    def _run_pull(self, model: str, base: str) -> None:
        payload = json.dumps({"name": model, "stream": True}).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/api/pull",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        last_t = time.monotonic()
        last_bytes = 0
        saw_success = False
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                with self._lock:
                    self._resp = resp
                for raw_line in resp:
                    if self._cancel.is_set():
                        break
                    line = raw_line.decode("utf-8", "ignore").strip()
                    if not line:
                        continue
                    try:
                        chunk = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if chunk.get("error"):
                        raise RuntimeError(str(chunk["error"]))
                    st = str(chunk.get("status") or "")
                    comp = int(chunk.get("completed") or 0)
                    tot = int(chunk.get("total") or 0)
                    now = time.monotonic()
                    speed = 0
                    if tot > 0 and comp >= last_bytes and (now - last_t) >= 0.35:
                        speed = int((comp - last_bytes) / max(0.05, now - last_t))
                        last_t, last_bytes = now, comp
                    with self._lock:
                        self._state["status"] = st
                        if tot > 0:
                            self._state["completed"] = comp
                            self._state["total"] = tot
                            self._state["pct"] = round(min(100.0, comp * 100.0 / tot), 1)
                        if speed > 0:
                            self._state["speed_bps"] = speed
                        if st == "success":
                            saw_success = True
                            self._state["pct"] = 100.0
                            self._state["done"] = True
            if self._cancel.is_set():
                with self._lock:
                    self._state["running"] = False
                    self._state["status"] = "已取消下载"
                    self._state["error"] = "用户取消"
                return
            if not saw_success:
                raise RuntimeError("连接提前中断，未收到完成确认")
            with self._lock:
                self._state["running"] = False
                self._state["done"] = True
                self._state["pct"] = 100.0
                self._state["status"] = f"{model} 下载完成"
        except Exception as e:
            with self._lock:
                self._state["running"] = False
                if self._cancel.is_set():
                    self._state["status"] = "已取消下载"
                    self._state["error"] = "用户取消"
                else:
                    self._state["error"] = str(e)
                    self._state["status"] = f"下载失败：{e}"
        finally:
            with self._lock:
                self._resp = None
