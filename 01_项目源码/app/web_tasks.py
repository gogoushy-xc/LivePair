"""Web 界面统一后台任务调度。

把原来散落在多个界面里的后台线程收口到一处：
- 主任务（扫描、清理重复、搬动、撤回、规则校正）：同一时刻只跑一个，可随时停止。
- 渐进式 AI 识别（照片 100 张一批 / 视频 20 个一批）：独立线程，支持暂停/继续/停止，
  与搬动归档解耦（边跑模型边处理已确认的文件）。
"""

from __future__ import annotations

import threading
import time
import traceback
from typing import Any, Callable

from . import logutil


class TaskManager:
    def __init__(self, on_thread_exit: Callable[[], None] | None = None) -> None:
        self._lock = threading.RLock()
        self.log = logutil.log()
        self._on_thread_exit = on_thread_exit

        # 主任务
        self._main_thread: threading.Thread | None = None
        self._main_stop = threading.Event()
        self._main: dict[str, Any] = {
            "running": False,
            "kind": "",
            "name": "",
            "stage": "",
            "done": 0,
            "total": 0,
            "pct": 0,
            "note": "",
            "started_at": 0.0,
            "finished_at": 0.0,
            "ok": True,
            "summary": "",
            "error": "",
            "seq": 0,
            "finished_seq": 0,
        }

        # 渐进式 AI 任务
        self._ai_thread: threading.Thread | None = None
        self._ai_stop = threading.Event()
        self._ai_pause = threading.Event()
        self._ai_paused_at: float = 0.0
        self._ai_paused_total: float = 0.0
        self._ai: dict[str, Any] = {
            "running": False,
            "paused": False,
            "media": "",          # photo | video
            "done": 0,
            "total": 0,
            "pct": 0,
            "eta_sec": None,
            "batch_no": 0,
            "last_batch_ids": [],
            "note": "",
            "started_at": 0.0,
            "finished_at": 0.0,
            "summary": "",
            "error": "",
            "seq": 0,
            "finished_seq": 0,
        }

    # ---------------------------------------------------------------- 快照
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "main": dict(self._main),
                "ai": {
                    **self._ai,
                    "last_batch_ids": list(self._ai["last_batch_ids"]),
                },
            }

    def main_running(self) -> bool:
        with self._lock:
            return bool(self._main["running"])

    def ai_running(self) -> bool:
        with self._lock:
            return bool(self._ai["running"])

    # ---------------------------------------------------------------- 主任务
    def start_main(self, kind: str, name: str,
                   fn: Callable[[Callable, Callable, Callable], Any]) -> tuple[bool, str]:
        """启动一个主任务。扫描/清缓存类任务会与 AI 互斥，搬动任务与 AI 解耦。"""
        with self._lock:
            if self._main["running"]:
                return False, f"正在执行「{self._main['name']}」，先等它结束或点停止"
            if kind in ("scan", "clear", "correct", "reclassify") and self._ai["running"]:
                return False, "AI 识别正在进行中，先暂停/停止后再扫描或重算"
            self._main_stop.clear()
            seq = self._main["seq"] + 1
            self._main.update({
                "running": True,
                "kind": kind,
                "name": name,
                "stage": "准备中",
                "done": 0,
                "total": 0,
                "pct": 0,
                "note": "",
                "started_at": time.time(),
                "finished_at": 0.0,
                "ok": True,
                "summary": "",
                "error": "",
                "seq": seq,
            })

        def progress(total: int, left: int, note: str) -> None:
            with self._lock:
                if total > 0:
                    checked = max(0, total - left)
                    pct = max(0, min(100, checked * 100 // total))
                    self._main["total"] = total
                    self._main["done"] = checked
                    self._main["pct"] = pct
                elif note:
                    self._main["pct"] = 100
                if note:
                    self._main["note"] = note

        def stage(stage_name: str, state: str) -> None:
            with self._lock:
                self._main["stage"] = f"{stage_name} · {state}"

        def stopped() -> bool:
            return self._main_stop.is_set()

        def worker() -> None:
            try:
                res = fn(progress, stopped, stage)
                summary = self._extract_summary(res)
                biz_ok = True
                biz_err = ""
                if isinstance(res, list) and res and all(hasattr(x, "ok") for x in res):
                    biz_ok = all(bool(getattr(x, "ok", True)) for x in res)
                elif hasattr(res, "ok"):
                    biz_ok = bool(getattr(res, "ok", True))
                    if not biz_ok:
                        biz_err = str(getattr(res, "reason", "") or getattr(res, "text", "") or summary or "操作未成功")
                with self._lock:
                    was_stopped = stopped()
                    self._main.update({
                        "running": False,
                        "pct": self._main["pct"] if was_stopped else 100,
                        "finished_at": time.time(),
                        "finished_seq": self._main["finished_seq"] + 1,
                        "ok": biz_ok,
                        "error": "" if biz_ok else biz_err,
                        "summary": summary or f"{name}完成",
                        "stage": "已停止" if was_stopped else ("完成" if biz_ok else "未完成"),
                    })
            except Exception as e:
                tb = traceback.format_exc(limit=6)
                self.log.error("主任务 %s 失败\n%s", name, tb)
                with self._lock:
                    self._main.update({
                        "running": False,
                        "finished_at": time.time(),
                        "finished_seq": self._main["finished_seq"] + 1,
                        "ok": False,
                        "error": str(e) or type(e).__name__,
                        "stage": "出错",
                    })
            finally:
                if self._on_thread_exit:
                    try:
                        self._on_thread_exit()
                    except Exception:
                        pass

        t = threading.Thread(target=worker, name=f"lp-main-{kind}", daemon=True)
        with self._lock:
            self._main_thread = t
        t.start()
        return True, ""

    def stop_main(self) -> None:
        self._main_stop.set()
        with self._lock:
            if self._main["running"]:
                self._main["note"] = "正在停止，已完成的进度会保留…"

    # ---------------------------------------------------------------- AI 识别任务
    def start_ai(self, media: str, total_hint: int,
                 fn: Callable[[Callable, Callable, Callable, Callable, Callable], Any]) -> tuple[bool, str]:
        """启动渐进式 AI 识别。fn(progress, stopped, wait_if_paused, on_batch, on_batch_ids)。"""
        with self._lock:
            if self._ai["running"]:
                return False, "AI 识别已经在运行中"
            if self._main["running"] and self._main["kind"] in ("scan", "clear", "correct", "reclassify", "dedupe", "photo_move", "video_move", "live_move", "oneclick", "undo", "rollback", "resume"):
                return False, f"正在执行「{self._main['name']}」，完成后再开 AI 识别"
            self._ai_stop.clear()
            self._ai_pause.clear()
            self._ai_paused_at = 0.0
            self._ai_paused_total = 0.0
            seq = self._ai["seq"] + 1
            self._ai.update({
                "running": True,
                "paused": False,
                "media": media,
                "done": 0,
                "total": max(0, int(total_hint)),
                "pct": 0,
                "eta_sec": None,
                "batch_no": 0,
                "last_batch_ids": [],
                "note": "准备模型…",
                "started_at": time.time(),
                "finished_at": 0.0,
                "summary": "",
                "error": "",
                "seq": seq,
            })

        def progress(total: int, left: int, note: str) -> None:
            with self._lock:
                if total > 0:
                    checked = max(0, total - left)
                    self._ai["total"] = total
                    self._ai["done"] = checked
                    self._ai["pct"] = max(0, min(100, checked * 100 // total))
                    paused_extra = (time.time() - self._ai_paused_at) if self._ai_paused_at else 0.0
                    elapsed = max(0.0, time.time() - self._ai["started_at"] - self._ai_paused_total - paused_extra)
                    if checked >= 3 and elapsed > 0 and total > checked:
                        self._ai["eta_sec"] = int((elapsed / checked) * (total - checked))
                if note and not self._ai["paused"] and not self._ai_stop.is_set():
                    self._ai["note"] = note

        def on_batch(done: int, total: int) -> None:
            with self._lock:
                if total > 0:
                    self._ai["total"] = total
                    self._ai["done"] = done
                    self._ai["pct"] = max(0, min(100, done * 100 // total))
                    paused_extra = (time.time() - self._ai_paused_at) if self._ai_paused_at else 0.0
                    elapsed = max(0.0, time.time() - self._ai["started_at"] - self._ai_paused_total - paused_extra)
                    if done >= 3 and elapsed > 0 and total > done:
                        self._ai["eta_sec"] = int((elapsed / done) * (total - done))

        def on_batch_ids(ids: list[int]) -> None:
            if not ids:
                return
            with self._lock:
                self._ai["batch_no"] += 1
                self._ai["last_batch_ids"] = list(ids)

        def stopped() -> bool:
            return self._ai_stop.is_set()

        def wait_if_paused() -> None:
            while self._ai_pause.is_set() and not self._ai_stop.is_set():
                time.sleep(0.1)

        def worker() -> None:
            try:
                res = fn(progress, stopped, wait_if_paused, on_batch, on_batch_ids)
                summary = self._extract_summary(res)
                err_msg = self._extract_error(res)
                with self._lock:
                    was_stopped = self._ai_stop.is_set()
                    if err_msg and not was_stopped:
                        self._ai.update({
                            "running": False,
                            "paused": False,
                            "pct": self._ai["pct"],
                            "eta_sec": None,
                            "finished_at": time.time(),
                            "finished_seq": self._ai["finished_seq"] + 1,
                            "summary": summary,
                            "error": err_msg,
                            "note": "识别失败",
                        })
                    else:
                        self._ai.update({
                            "running": False,
                            "paused": False,
                            "pct": self._ai["pct"] if was_stopped else 100,
                            "eta_sec": 0 if not was_stopped else None,
                            "finished_at": time.time(),
                            "finished_seq": self._ai["finished_seq"] + 1,
                            "summary": summary or ("已停止，已完成的结果已落库" if was_stopped else "识别完成"),
                            "note": "已停止" if was_stopped else "识别完成",
                        })
            except Exception as e:
                tb = traceback.format_exc(limit=6)
                self.log.error("AI 识别任务失败\n%s", tb)
                with self._lock:
                    self._ai.update({
                        "running": False,
                        "paused": False,
                        "finished_at": time.time(),
                        "finished_seq": self._ai["finished_seq"] + 1,
                        "error": str(e) or type(e).__name__,
                        "note": "识别失败",
                    })
            finally:
                if self._on_thread_exit:
                    try:
                        self._on_thread_exit()
                    except Exception:
                        pass

        t = threading.Thread(target=worker, name=f"lp-ai-{media}", daemon=True)
        with self._lock:
            self._ai_thread = t
        t.start()
        return True, ""

    def pause_ai(self) -> None:
        self._ai_pause.set()
        with self._lock:
            if self._ai["running"] and not self._ai["paused"]:
                self._ai["paused"] = True
                self._ai_paused_at = time.time()
                self._ai["note"] = "已暂停，已完成进度已落库"

    def resume_ai(self) -> None:
        self._ai_pause.clear()
        with self._lock:
            if self._ai["running"] and self._ai["paused"]:
                if self._ai_paused_at:
                    self._ai_paused_total += max(0.0, time.time() - self._ai_paused_at)
                    self._ai_paused_at = 0.0
                self._ai["paused"] = False
                self._ai["note"] = "继续识别中…"

    def stop_ai(self) -> None:
        self._ai_stop.set()
        self._ai_pause.clear()
        with self._lock:
            if self._ai["running"]:
                self._ai["paused"] = False
                self._ai["note"] = "正在停止，已完成结果会保留…"

    # ---------------------------------------------------------------- 生命周期
    def shutdown(self, timeout: float = 3.0) -> None:
        self._main_stop.set()
        self._ai_stop.set()
        self._ai_pause.clear()
        for t in (self._main_thread, self._ai_thread):
            if t is not None and t.is_alive():
                t.join(timeout=timeout)

    @staticmethod
    def _extract_error(res: Any) -> str:
        if res is None:
            return ""
        if hasattr(res, "ok") and not getattr(res, "ok", True):
            return str(getattr(res, "error", "") or getattr(res, "text", "") or "识别失败")
        if isinstance(res, dict) and res.get("aborted_reason"):
            return str(res.get("aborted_reason") or "")
        if isinstance(res, list):
            errs = [TaskManager._extract_error(x) for x in res]
            return "；".join(e for e in errs if e)
        return ""

    @staticmethod
    def _extract_summary(res: Any) -> str:
        if res is None:
            return ""
        if isinstance(res, str):
            return res
        if hasattr(res, "summary") and callable(res.summary):
            return str(res.summary())
        if hasattr(res, "text"):
            return str(res.text)
        if isinstance(res, dict):
            return str(res.get("summary") or "")
        if isinstance(res, list):
            parts = [TaskManager._extract_summary(x) for x in res]
            return "；".join(p for p in parts if p)
        return str(res)
