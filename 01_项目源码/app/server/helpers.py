"""本地多线程 HTTP API 与静态前端服务（零第三方依赖）。

只监听 127.0.0.1 随机空闲端口，写操作必须携带启动时生成的随机 Token，
防止本机其他网页跨站调用。缩略图走缓存 JPEG，视频支持 HTTP Range 拖拽播放，
HEIC 实时转 JPEG 供内置灯箱预览。
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import io
import json
import mimetypes
import os
import secrets
import shutil
import sqlite3
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable

from .. import logutil, naming, vision
from ..analysis import classify, dedupe, livepair, vidclass
from ..config import (
    LABEL_LIVE, LABEL_MEME, LABEL_SCREENSHOT, LABEL_SELF, LABEL_UNCONFIRMED,
    LABEL_WEB, VIDEO_LABEL_NAMES, VIDEO_LABEL_ORDER, Config,
)
from ..db import Database, now_str
from ..executor import Executor
from ..media import thumbs
from ..paths import app_data_dir, dir_size, drive_of, human_size, is_subpath, norm, thumbs_dir
from ..pipeline import Pipeline
from ..planner import (
    Planner, active_live_photo_ids, active_live_video_ids, plan_label_counts,
)
from ..version import APP_ID, APP_NAME, APP_VERSION
from ..web_tasks import TaskManager

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

PHOTO_LABEL_NAMES = {
    LABEL_LIVE: "实况",
    LABEL_SELF: "拍摄文件",
    LABEL_SCREENSHOT: "截图",
    LABEL_MEME: "表情包",
    LABEL_WEB: "网图",
    LABEL_UNCONFIRMED: "待确认",
}

TIME_SRC_NAMES = {
    "exif": "EXIF",
    "quicktime": "视频时间",
    "filename": "文件名",
    "mtime": "修改时间",
    "ctime": "创建时间",
    "": "—",
}

BATCH_STATUS_NAMES = {
    "running": "进行中",
    "done": "完成",
    "partial": "部分失败",
    "interrupted": "已中断",
    "reverted": "已撤回",
}

BATCH_KIND_NAMES = {
    "move": "搬动归位",
    "delete": "清理重复副本",
    "stage": "移入暂存",
    "undo": "撤回",
}


def _fmt_epoch(value: Any) -> str:
    try:
        v = float(value or 0)
        if v <= 0:
            return "—"
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(v))
    except (TypeError, ValueError, OSError):
        return "—"


def _fmt_dur(sec: float) -> str:
    s = int(round(max(0.0, float(sec or 0))))
    h, rem = divmod(s, 3600)
    m, ss = divmod(rem, 60)
    if h:
        return f"{h:d}:{m:02d}:{ss:02d}"
    return f"{m:02d}:{ss:02d}"


def _exif_summary(row) -> str:
    parts = []
    dev = (row["device"] or "").strip()
    if dev:
        parts.append("设备 " + dev)
    if row["taken_at"]:
        parts.append("拍摄 " + str(row["taken_at"]))
    src = TIME_SRC_NAMES.get(row["taken_src"] or "", row["taken_src"] or "")
    if src and src != "—":
        parts.append("时间来自" + src)
    if row["tz_offset"]:
        parts.append(f"时区 {int(row['tz_offset']) / 60:+.0f}h")
    if row["apple_id"]:
        parts.append("实况编号 " + str(row["apple_id"])[:8])
    if row["duration"]:
        parts.append(f"时长 {float(row['duration']):.1f}s")
    if (row["motion_offset"] or 0) > 0:
        parts.append("内嵌视频")
    return " · ".join(parts) if parts else "无元数据"


def _keeper_reason(keeper, other, target_drive: str) -> str:
    if keeper is None:
        return "—"
    if target_drive:
        kd = drive_of(keeper["path"] or "")
        od = drive_of(other["path"] or "")
        if kd == target_drive and od != target_drive:
            return "目标盘优先"
    if (keeper["disk"] or "") == "ssd" and (other["disk"] or "") != "ssd":
        return "固态盘优先"
    if len(keeper["path"] or "") < len(other["path"] or ""):
        return "路径更短"
    if (keeper["disk"] or "") == "ssd":
        return "固态盘优先"
    return "默认保留"


def _row_meta(r) -> dict[str, Any]:
    path = r["path"] or ""
    return {
        "id": r["id"],
        "name": r["name"] or "",
        "dir": str(Path(path).parent) if path else "",
        "folder": Path(path).parent.name if path else "",
        "path": path,
        "ext": r["ext"] or "",
        "kind": r["kind"] or "",
        "size": int(r["size"] or 0),
        "size_text": human_size(r["size"] or 0),
        "width": int(r["width"] or 0),
        "height": int(r["height"] or 0),
        "dims": f"{r['width']}×{r['height']}" if r["width"] else "—",
        "duration": float(r["duration"] or 0),
        "dur_text": _fmt_dur(r["duration"] or 0) if r["duration"] else "—",
        "taken_at": r["taken_at"] or "—",
        "taken_src": TIME_SRC_NAMES.get(r["taken_src"] or "", r["taken_src"] or "—"),
        "created": _fmt_epoch(r["ctime"]),
        "modified": _fmt_epoch(r["mtime"]),
        "mtime_ts": int(r["mtime"] or 0),
        "device": (r["device"] or "").strip() or "—",
        "make": (r["make"] or "").strip() or "—",
        "model": (r["model"] or "").strip() or "—",
        "exif": _exif_summary(r),
        "apple_id": r["apple_id"] or r["micro_id"] or "—",
        "sha": (r["sha256"] or "")[:8] or "—",
        "sha256": r["sha256"] or "",
        "disk": "固态" if (r["disk"] or "") == "ssd" else "机械",
        "source_root": r["source_root"] or "—",
        "motion_offset": int(r["motion_offset"] or 0),
        "motion_length": int(r["motion_length"] or 0),
        "status": r["status"] or "",
        "note": r["note"] or "",
    }


def _placeholder_svg(text: str = "无预览") -> bytes:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="180" viewBox="0 0 240 180">'
        '<rect width="240" height="180" fill="#F3F0EB"/>'
        '<rect x="78" y="54" width="84" height="58" rx="8" fill="none" stroke="#C9C3BC" stroke-width="3"/>'
        '<circle cx="102" cy="74" r="7" fill="#C9C3BC"/>'
        '<path d="M84 106 L110 82 L130 98 L142 88 L156 106 Z" fill="#C9C3BC"/>'
        f'<text x="120" y="138" text-anchor="middle" fill="#6E6760" font-size="13" font-family="sans-serif">{text}</text>'
        '</svg>'
    )
    return svg.encode("utf-8")


