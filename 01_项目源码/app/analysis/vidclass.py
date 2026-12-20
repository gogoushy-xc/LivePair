"""视频分类：拍摄视频 / 录屏 / 短视频 / 其他视频。

视频不按年，平铺在 `视频\\<类别>\\` 下。
判定先用规则挡掉能确定的，剩下的抽 10%/50%/90% 三帧拼成一张图，
交给 Ollama 视觉模型看。模型没把握就进「其他视频」，不硬塞。
"""

from __future__ import annotations

import base64
import io
import time
from typing import Callable

from ..config import (
    LABEL_VIDEO_OTHER, LABEL_VIDEO_SCREEN, LABEL_VIDEO_SHOT,
    LABEL_VIDEO_SHORT, VIDEO_LABEL_NAMES, VIDEO_LABEL_ORDER,
)
from ..db import Database, now_str
from ..media import thumbs
from . import screens

PROMPT = """看这三帧拼图（同一个视频的 10%、50%、90%）。只输出 JSON：
{"ui": true/false, "portrait": true/false, "caption": true/false, "shot": true/false, "confident": true/false, "why": "十字以内"}

ui = 画面里有软件界面、桌面、鼠标或手机 App
portrait = 画面是竖屏
caption = 有明显字幕、贴纸或平台配字
shot = 真实拍摄的场景（人、风景、实物）
"""


def _read_frames(path: str, height: int = 320):
    try:
        import cv2
        import numpy as np
    except Exception:
        return None
    cap = cv2.VideoCapture(str(path))
    frames = []
    try:
        if not cap.isOpened():
            return None
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        for pos in (0.1, 0.5, 0.9):
            if total > 0:
                cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, min(total - 1, int(total * pos))))
            ok, frame = cap.read()
            if not ok:
                continue
            h, w = frame.shape[:2]
            if h <= 0 or w <= 0:
                continue
            scale = height / h
            frames.append(cv2.resize(frame, (max(1, int(w * scale)), height)))
    finally:
        try:
            cap.release()
        except Exception:
            pass
    if not frames:
        return None
    gap = 8
    width = sum(f.shape[1] for f in frames) + gap * (len(frames) - 1)
    canvas = np.full((height, width, 3), 255, dtype=np.uint8)
    x = 0
    for f in frames:
        canvas[:, x:x + f.shape[1]] = f
        x += f.shape[1] + gap
    from PIL import Image
    return Image.fromarray(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB))


def _image_b64(path: str) -> str | None:
    img = _read_frames(path)
    if img is None:
        img = thumbs.load_image(path, 640)
    if img is None:
        return None
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("ascii")


VIDEO_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "ui": {"type": "boolean"},
        "portrait": {"type": "boolean"},
        "caption": {"type": "boolean"},
        "shot": {"type": "boolean"},
        "confident": {"type": "boolean"},
        "why": {"type": "string"},
    },
    "required": ["ui", "portrait", "caption", "shot", "confident", "why"],
}


def _flag(v) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    return str(v).strip().lower() in ("true", "1", "yes", "是", "有")


def decide_video(res: dict, width: int, height: int,
                 duration: float) -> tuple[str, float, str]:
    """把模型答案组合成四类。"""
    ui = _flag(res.get("ui"))
    portrait = _flag(res.get("portrait")) or (height > width if height and width else False)
    caption = _flag(res.get("caption"))
    shot = _flag(res.get("shot"))
    confident = _flag(res.get("confident"))
    why = str(res.get("why") or "").strip()
    if why in ("十字以内", "不超过十个字"):
        why = ""
    parts = [f"界面{'有' if ui else '无'}", f"竖屏{'是' if portrait else '否'}"]
    if caption:
        parts.append("有配字")
    if shot:
        parts.append("像实拍")
    if why:
        parts.append(why[:20])
    evidence = " · ".join(parts)

    if ui:
        return LABEL_VIDEO_SCREEN, 0.85, f"{evidence}（模型判定）"
    if shot:
        return LABEL_VIDEO_SHOT, 0.8, f"{evidence}（模型判定）"
    if portrait and (caption or duration <= 180):
        return LABEL_VIDEO_SHORT, 0.75, f"{evidence}（模型判定）"
    if not confident:
        return LABEL_VIDEO_OTHER, 0.0, f"{evidence}（模型没把握）"
    return LABEL_VIDEO_OTHER, 0.6, f"{evidence}（模型判定）"


def _v_get(row, key: str, default=None):
    try:
        v = row[key]
        return default if v is None else v
    except (KeyError, IndexError, TypeError):
        return default


def suggest(row, engine=None) -> tuple[str, float, str]:
    """返回 (视频类别, 置信度, 依据)。"""
    w = int(_v_get(row, "width", 0) or 0)
    h = int(_v_get(row, "height", 0) or 0)
    duration = float(_v_get(row, "duration", 0) or 0)
    make = str(_v_get(row, "make", "") or "").strip()
    model = str(_v_get(row, "model", "") or "").strip()

    # 1. 视频带相机/手机拍摄设备元数据（iPhone 实拍 MOV 有 Make/Model，iPhone 录屏没有）→ 直接判拍摄视频
    if make or model:
        dev = f"{make} {model}".strip()
        return LABEL_VIDEO_SHOT, 0.92, f"视频元数据含拍摄设备：{dev}"

    # 2. 竖屏 + 专属全面屏手机尺寸（排除 720p/1080p/4K 等标准 16:9 竖拍摄像分辨率）+ 时长 >= 30s → 手机录屏
    if h > w and screens.is_exclusive_screen(w, h) and duration >= 30:
        return (LABEL_VIDEO_SCREEN, 0.85,
                f"{w}×{h} 是专属手机屏幕尺寸，时长 {duration:.0f} 秒")

    # 3. 规则 4.4：横屏且时长 >= 10 分钟 → 直接归入其他视频（影视/长片），无需浪费模型抽帧
    if w and h and w > h and (w / max(1, h)) >= 1.65 and duration >= 600:
        return (LABEL_VIDEO_OTHER, 0.80,
                f"横屏 {w}×{h}，时长 {duration / 60:.0f} 分钟，按长视频归入其他视频")

    if (engine is not None and getattr(engine, "ready", False)
            and getattr(engine, "kind", "") == "ollama"
            and getattr(engine, "model", "")):
        try:
            img = _image_b64(row["path"])
            if not img:
                engine.last_failed = False
                return LABEL_VIDEO_OTHER, 0.0, "视频抽帧失败，暂按其他视频收着，可手动改"
            from ..ai import ollama
            res = ollama.ask_json(
                engine.model, PROMPT, [img],
                getattr(engine, "base_url", ollama.DEFAULT_URL),
                num_predict=256, retry=1, schema=VIDEO_SCHEMA)
            engine.last_failed = False
            engine.last_fatal = False
            label, conf, why = decide_video(res, w, h, duration)
            return label, conf, why
        except Exception as e:
            engine.last_failed = True
            engine.last_fatal = bool(getattr(e, "fatal", False))
            msg = str(e) if isinstance(e, ollama.OllamaError) else f"视觉模型没判出来：{type(e).__name__}"
            return LABEL_VIDEO_OTHER, 0.0, msg

    if h > w and 15 <= duration <= 180:
        return LABEL_VIDEO_SHORT, 0.5, "竖屏，时长像短视频；没连上模型"
    return LABEL_VIDEO_OTHER, 0.3, "没连上视觉模型，先按其他视频收着，可手动改"


UPSERT = (
    "INSERT INTO labels(file_id,label,confidence,source,evidence,engine,updated_at) "
    "VALUES(?,?,?,?,?,?,?) ON CONFLICT(file_id) DO UPDATE SET "
    "label=excluded.label, confidence=excluded.confidence, "
    "evidence=excluded.evidence, engine=excluded.engine, "
    "updated_at=excluded.updated_at WHERE labels.source!='user'"
)


def _active_live_video_ids(db: Database) -> set[int]:
    """仅返回仍在动态照片页活跃管理（双方文件有效且未归位）的视频 ID。"""
    return {
        r["video_id"] for r in db.q(
            "SELECT lp.video_id FROM live_pairs lp "
            "JOIN files pf ON pf.id = lp.photo_id "
            "JOIN files vf ON vf.id = lp.video_id "
            "WHERE lp.video_id IS NOT NULL "
            "AND lp.decision IN ('pending','confirmed') "
            "AND pf.status='ok' AND COALESCE(pf.placed,0)=0 "
            "AND vf.status='ok' AND COALESCE(vf.placed,0)=0"
        )
    }


def unpaired_videos(db: Database) -> list:
    """还没配成实况、也没搬走的视频。拆开/跳过或实况半边失效的配对会释放出来。"""
    used = _active_live_video_ids(db)
    rows = db.q(
        "SELECT * FROM files WHERE status='ok' AND kind='video' "
        "AND COALESCE(placed,0)=0 ORDER BY id")
    return [r for r in rows if r["id"] not in used]


def classify_videos(db: Database, engine=None,
                    on_progress: Callable[[int, int, str], None] | None = None,
                    should_stop: Callable[[], bool] | None = None,
                    wait_if_paused: Callable[[], None] | None = None,
                    batch_size: int = 20,
                    on_batch: Callable[[int, int], None] | None = None,
                    skip_engine: str = "",
                    only_pending: bool = False,
                    only_ids: list[int] | None = None) -> dict:
    """视频四分类。
    - only_pending=True：只分析「未分析」或「上次模型没把握(置信度<=0.1)」的视频，
      换更强模型时不重扫已经明确分类的视频。
    - only_ids=[...]：只分析用户明确勾选的视频（手动改过的仍受保护不覆盖）。
    """
    rows = unpaired_videos(db)
    wanted = set(only_ids) if only_ids is not None else None
    old_map = {
        r["file_id"]: r for r in db.q(
            "SELECT l.* FROM labels l JOIN files f ON f.id=l.file_id WHERE f.kind='video'"
        )
    }
    filtered = []
    for r in rows:
        fid = r["id"]
        if wanted is not None and fid not in wanted:
            continue
        old = old_map.get(fid)
        if old and old["source"] == "user":
            continue
        if only_pending:
            if old and old["label"] in VIDEO_LABEL_NAMES and float(old["confidence"] or 0) > 0.1:
                continue
        elif wanted is None and skip_engine and old and old["engine"] == skip_engine:
            continue
        filtered.append(r)

    rows = filtered
    total = len(rows)
    done = 0
    consec_err = 0
    pending = []
    counts: dict[str, int] = {k: 0 for k in VIDEO_LABEL_ORDER}
    progress = on_progress or (lambda d, l, n: None)
    stopped = should_stop or (lambda: False)
    wait = wait_if_paused or (lambda: None)
    batch_hit = on_batch or (lambda d, t: None)
    engine_name = getattr(engine, "name", "none") if engine is not None else "none"
    t0 = time.time()
    eff_batch = min(batch_size, 10) if total <= 100 else batch_size
    aborted_reason = ""
    last_err = ""
    for row in rows:
        wait()
        if stopped():
            break
        done += 1
        if total <= 100 or done == 1 or done % 5 == 0 or done == total:
            progress(total, total - done, "视频分类中")
        if engine is not None:
            engine.last_failed = False
            engine.last_fatal = False
        label, conf, why = suggest(row, engine)
        row_engine = engine_name
        if engine is not None and getattr(engine, "last_failed", False):
            row_engine = "error"
            consec_err += 1
            last_err = str(why or "模型调用失败")
            if getattr(engine, "last_fatal", False):
                aborted_reason = last_err
                break
            prev = db.q1("SELECT label, confidence FROM labels WHERE file_id=?", (row["id"],))
            if prev and prev["label"] and (prev["confidence"] or 0) > 0.1:
                if consec_err >= 3:
                    aborted_reason = f"连续 3 次调用视觉模型失败，已自动熔断暂停（{last_err}）"
                    break
                continue
        elif engine is not None:
            consec_err = 0
        counts[label] = counts.get(label, 0) + 1
        pending.append((row["id"], label, conf, "engine", why,
                        row_engine, now_str()))
        if len(pending) >= eff_batch:
            db.xmany(UPSERT, pending)
            pending.clear()
            batch_hit(done, total)
        if consec_err >= 3:
            aborted_reason = f"连续 3 次调用视觉模型失败，已自动熔断暂停（{last_err}）"
            break
    if pending:
        db.xmany(UPSERT, pending)
    batch_hit(done, total)
    progress(0, 0, "视频分类结束")
    counts["total"] = done
    counts["elapsed"] = time.time() - t0
    if aborted_reason:
        counts["aborted_reason"] = aborted_reason
    return counts


def label_stats(db: Database) -> dict[str, int]:
    """只统计未配成实况且未搬走的已分类视频，和视频页/归档计划保持一致。"""
    used = _active_live_video_ids(db)
    rows = db.q(
        "SELECT f.id, l.label FROM labels l "
        "JOIN files f ON f.id=l.file_id "
        "WHERE f.status='ok' AND COALESCE(f.placed,0)=0 AND f.kind='video'")
    out: dict[str, int] = {}
    for r in rows:
        if r["id"] in used or r["label"] not in VIDEO_LABEL_NAMES:
            continue
        out[r["label"]] = out.get(r["label"], 0) + 1
    return out


def display_name(label: str) -> str:
    return VIDEO_LABEL_NAMES.get(label, "其他视频")