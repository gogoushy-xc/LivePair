"""应用运行时状态容器：管理配置、数据库、任务队列、磁盘探活与 Ollama 引导状态。"""

from __future__ import annotations

import concurrent.futures
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .. import vision
from ..config import Config
from ..db import Database
from ..paths import drive_of
from ..pipeline import Pipeline
from ..web_tasks import TaskManager
from .cache_ops import CacheMixin
from .ollama_setup import OllamaPullManager, detect_environment
from .queries import QueryMixin


class WebAppState(QueryMixin, CacheMixin):
    """HTTP 服务持有的业务上下文。"""

    def __init__(self, cfg: Config, db: Database,
                 folder_picker: Callable[[str], str] | None = None):
        self.cfg = cfg
        self.db = db
        self.tasks = TaskManager(on_thread_exit=lambda: self.db.close_thread())
        self.ollama_pull = OllamaPullManager()
        self.token = secrets.token_hex(16)
        self.folder_picker = folder_picker
        self.last_heartbeat = time.time()
        self.client_seen = False
        self.shutdown_event = threading.Event()
        self._ollama_cache: tuple[float, bool, str, list[str]] = (0.0, False, "", [])
        self._ollama_cache_provider: str = ""
        self._ollama_lock = threading.Lock()
        self._thumb_sem = threading.Semaphore(min(8, max(4, os.cpu_count() or 4)))
        self._drive_lock = threading.Lock()
        # root_key -> (expires_at, ok)
        self._drive_cache: dict[str, tuple[float, bool]] = {}
        # root_key -> (Event, [bool], Thread) 单飞探测，防止离线 SMB 盘把线程池拖死
        self._drive_probes: dict[str, tuple[threading.Event, list[bool], threading.Thread]] = {}
        vision.configure_from_cfg(self.cfg)
        self._lifecycle_lock = threading.RLock()
        self._state_cond = threading.Condition()
        self._inflight = 0
        self._switching = False
        self._cache_epoch = self._ensure_cache_epoch()

        # 老配置里残留已删 CLIP 引擎时自动换回默认模型（保留用户手选的 Ollama 模型如 qwen3-vl:8b）
        old_engine = self.cfg.get("vision_engine")
        if old_engine in ("clip", "clip-l14-336"):
            self.cfg.set("vision_engine", vision.DEFAULT_MODEL)

    def _ensure_cache_epoch(self) -> str:
        try:
            ep = (self.db.get_meta("cache_epoch") or "").strip()
        except Exception:
            ep = ""
        if not ep:
            ep = secrets.token_hex(6)
            try:
                self.db.set_meta("cache_epoch", ep)
            except Exception:
                pass
        self._cache_epoch = ep
        return ep

    def bump_cache_epoch(self) -> str:
        ep = secrets.token_hex(6)
        self._cache_epoch = ep
        try:
            self.db.set_meta("cache_epoch", ep)
        except Exception:
            pass
        return ep

    def enter_request(self) -> bool:
        with self._state_cond:
            if self._switching:
                return False
            self._inflight += 1
            return True

    def leave_request(self) -> None:
        with self._state_cond:
            self._inflight = max(0, self._inflight - 1)
            if self._inflight == 0:
                self._state_cond.notify_all()

    def _begin_switch(self, timeout: float = 5.0) -> None:
        deadline = time.time() + timeout
        with self._state_cond:
            self._switching = True
            # 当前请求自身已占 1 个 inflight，等待其他并发请求退出
            while self._inflight > 1:
                remain = deadline - time.time()
                if remain <= 0:
                    self._switching = False
                    self._state_cond.notify_all()
                    raise RuntimeError("当前仍有其他请求正在处理，请稍候再试")
                self._state_cond.wait(timeout=remain)

    def _end_switch(self) -> None:
        with self._state_cond:
            self._switching = False
            self._state_cond.notify_all()

    def drive_reachable(self, path: str, timeout: float = 1.5) -> bool:
        """带短超时与单飞缓存的磁盘根目录可达性检测，防止断连 NAS/SMB 盘拖死 HTTP 线程池。"""
        drv, _ = os.path.splitdrive(path or "")
        if not drv:
            return True
        root = drv + ("\\" if not drv.endswith("\\") else "")
        key = root.lower()
        now = time.time()
        with self._drive_lock:
            cached = self._drive_cache.get(key)
            if cached and cached[0] > now:
                return cached[1]
            probe = self._drive_probes.get(key)
            if probe is not None and not probe[0].is_set() and probe[2].is_alive():
                ev, box, _th = probe
            else:
                ev = threading.Event()
                box = [False]

                def _check() -> None:
                    ok_local = False
                    try:
                        ok_local = os.path.isdir(root)
                    except OSError:
                        ok_local = False
                    box[0] = ok_local
                    ev.set()
                    with self._drive_lock:
                        ttl = 3.0 if ok_local else 8.0
                        self._drive_cache[key] = (time.time() + ttl, ok_local)
                        cur = self._drive_probes.get(key)
                        if cur and cur[0] is ev:
                            self._drive_probes.pop(key, None)

                th = threading.Thread(target=_check, name="lp-drive-probe", daemon=True)
                self._drive_probes[key] = (ev, box, th)
                th.start()

        if ev.wait(timeout=timeout):
            return box[0]
        with self._drive_lock:
            self._drive_cache[key] = (time.time() + 8.0, False)
        return False

    def pipe(self, progress=None, stop=None, stage=None) -> Pipeline:
        return Pipeline(self.cfg, self.db, progress, stop, stage)

    def ollama_status(self, force: bool = False) -> dict[str, Any]:
        vision.configure_from_cfg(self.cfg)
        provider = str(self.cfg.get("vision_provider") or "ollama").strip().lower()
        provider = "openai_compat" if provider == "openai_compat" else "ollama"
        now = time.time()
        with self._ollama_lock:
            ts, ok, why, models = self._ollama_cache
            cached_prov = self._ollama_cache_provider
            need_probe = force or (cached_prov != provider) or (now - ts > 20.0)
        if need_probe:
            if provider == "openai_compat":
                from ..ai import openai_compat
                base_url = str(self.cfg.get("vision_base_url") or "").strip()
                api_key = str(self.cfg.get("vision_api_key") or "").strip()
                eng = str(self.cfg.get("vision_engine") or "").strip()
                ok, why = openai_compat.ping(base_url, api_key, eng)
                models = openai_compat.models(base_url, api_key) if ok else []
            else:
                from ..ai import ollama
                url = self.cfg.get("ollama_url") or ollama.DEFAULT_URL
                ok, why = ollama.ping(url)
                raw_models = ollama.models(url) if ok else []
                models = ollama.filter_vision_models(raw_models, url) if raw_models else []
            with self._ollama_lock:
                self._ollama_cache = (time.time(), ok, why, models)
                self._ollama_cache_provider = provider
        enabled = bool(self.cfg.get("vision_enabled", True))
        eng_name = self.cfg.get("vision_engine") or ("" if provider == "openai_compat" else vision.DEFAULT_MODEL)
        status_txt = (
            "视觉模型：已关闭，只按规则分类"
            if not enabled else f"视觉模型：{eng_name or '未选模型'}　{why}"
        )
        return {
            "provider": provider,
            "enabled": enabled,
            "engine": eng_name,
            "connected": ok,
            "message": why,
            "models": models,
            "status_text": status_txt,
        }

    # ---------------------------------------------------------------- 总览

    def ollama_env(self) -> dict[str, Any]:
        """返回跨电脑 Ollama 环境自检、硬件推荐与下载状态。"""
        base = self.cfg.get("ollama_url", "") or ""
        cur_model = self.cfg.get("vision_engine", "") or vision.DEFAULT_MODEL
        env = detect_environment(base, cur_model)
        env["pull"] = self.ollama_pull.snapshot()
        return env
