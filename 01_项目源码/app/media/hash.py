"""画面指纹：判两张图「像不像」。

用差值哈希（dHash），不依赖任何模型。缩到 9×8 灰度，比相邻像素亮度，
得到 64 位。两张图汉明距离越小越像。

实况配对里，这是唯一一条完全不吃元数据的证据：文件被改名、被转存、
被重新封装，画面还是那个画面。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path

_log = logging.getLogger("livepair.hash")
VIDEO_FRAMES_TIMEOUT = 15.0   # 单条视频抽帧硬超时（防 NAS/损坏视频导致 OpenCV C++ 无限阻塞）
MAX_SANE_FRAMES = 100_000     # 实况视频 <=10s，正常帧数 <1200；超 10 万帧说明容器帧数头损坏

SIZE = 8
# 同一张照片压成不同质量，距离一般在 6 以内；不同照片通常在 20 以上
SAME_THRESHOLD = 8
# 异画幅（如 4:3 照片 vs 16:9 视频）中心裁剪比对采用更严阈值，防误配
CROP_SAME_THRESHOLD = 7
# 跨时间兜底（Pass 4）严格视觉阈值与唯一性间隔
PASS4_MAX_DIST = 5
PASS4_MIN_MARGIN = 4


def dhash_image(img, size: int = SIZE) -> int:
    try:
        from PIL import Image
        g = img.convert("L").resize((size + 1, size), Image.Resampling.LANCZOS)
        px = list(g.get_flattened_data()) if hasattr(g, "get_flattened_data") else list(g.getdata())
    except Exception:
        return 0
    bits = 0
    for row in range(size):
        base = row * (size + 1)
        for col in range(size):
            left = px[base + col]
            right = px[base + col + 1]
            bits = (bits << 1) | (1 if left > right else 0)
    return bits


def dhash_file(path: str | Path, size: int = SIZE) -> int:
    from . import thumbs
    p = Path(path)
    # 1. 优先复用本地 SSD 已有缩略图缓存（命中则零 NAS 原图读取）
    try:
        cp = thumbs.cache_path(p, thumbs.THUMB_SIZE)
        if cp.exists() and cp.stat().st_size > 0:
            from PIL import Image
            with Image.open(cp) as img:
                return dhash_image(img, size)
    except Exception:
        pass
    # 2. 无缓存且为 JPEG：使用 libjpeg DCT 快速降采样解码，同时保留 exif_transpose 方向一致
    if p.suffix.lower() in (".jpg", ".jpeg", ".jpe"):
        try:
            from PIL import Image, ImageOps
            with Image.open(p) as img:
                img.draft("L", (256, 256))
                img = ImageOps.exif_transpose(img)
                return dhash_image(img, size)
        except Exception:
            pass
    # 3. 其余格式（HEIC/PNG/WebP 等）走统一取图通道
    img = thumbs.load_image(p, 256)
    if img is None:
        return 0
    return dhash_image(img, size)


def is_informative(h: int, min_bits: int = 8) -> bool:
    """过滤纯黑/纯白/纯色天空等低信息量指纹，防止跨时间兜底撞衫。"""
    if not h:
        return False
    ones = bin(h).count("1")
    return min_bits <= ones <= (64 - min_bits)


def _center_crop_to_aspect(img, target_aspect: float):
    """按目标长短边比（>=1.0）对图片做中心裁剪，保持图片原有横竖屏方向。"""
    w, h = img.size
    if not w or not h or target_aspect <= 0:
        return img
    cur = max(w, h) / min(w, h)
    if abs(cur - target_aspect) <= 0.04:
        return img
    if w >= h:
        # 横图：目标宽高比 = target_aspect
        if w / h > target_aspect:
            nw = max(1, int(round(h * target_aspect)))
            left = (w - nw) // 2
            return img.crop((left, 0, left + nw, h))
        nh = max(1, int(round(w / target_aspect)))
        top = (h - nh) // 2
        return img.crop((0, top, w, top + nh))
    # 竖图：目标高宽比 = target_aspect
    if h / w > target_aspect:
        nh = max(1, int(round(w * target_aspect)))
        top = (h - nh) // 2
        return img.crop((0, top, w, top + nh))
    nw = max(1, int(round(h / target_aspect)))
    left = (w - nw) // 2
    return img.crop((left, 0, left + nw, h))


def dhash_center_crop(path: str | Path, target_aspect: float, size: int = SIZE) -> int:
    """按视频画幅比例对照片做中心裁剪后再算 dHash（用于安卓 4:3 照片 + 16:9 视频）。"""
    from . import thumbs
    img = thumbs.load_image(path, 256)
    if img is None:
        return 0
    return dhash_image(_center_crop_to_aspect(img, target_aspect), size)


def dhash_center_crop_rotations(path: str | Path, target_aspect: float, size: int = SIZE) -> list[int]:
    """异画幅 + 横竖屏旋转容错。"""
    from . import thumbs
    img = thumbs.load_image(path, 256)
    if img is None:
        return []
    cropped = _center_crop_to_aspect(img, target_aspect)
    out: list[int] = []
    for angle in (0, 90, 270):
        im = cropped if angle == 0 else cropped.rotate(angle, expand=True)
        h = dhash_image(im, size)
        if h:
            out.append(h)
    return out


def dhash_rotations(path: str | Path, size: int = SIZE) -> list[int]:
    """返回原图 0°、90°、270° 的指纹，用于横竖屏旋转元信息不一致的视频帧比对。"""
    from . import thumbs
    img = thumbs.load_image(path, 256)
    if img is None:
        return []
    out: list[int] = []
    for angle in (0, 90, 270):
        im = img if angle == 0 else img.rotate(angle, expand=True)
        h = dhash_image(im, size)
        if h:
            out.append(h)
    return out


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def is_same(a: int, b: int, threshold: int = SAME_THRESHOLD) -> bool:
    if a == 0 or b == 0:
        return False
    return hamming(a, b) <= threshold


def _video_frames_sync(path: str | Path, count: int, size: int, deadline: float) -> list[int]:
    out: list[int] = []
    cap = None
    try:
        import cv2
        cap = cv2.VideoCapture(str(path))
        if not cap.isOpened():
            return out
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total <= 0 or total > MAX_SANE_FRAMES:
            # 损坏容器常报 0 或数百万虚高帧数，避免随机 seek 触发全文件死循环解码，只顺序读首帧兜底
            if time.monotonic() <= deadline:
                ok, frame = cap.read()
                if ok and frame is not None:
                    h = _frame_hash(frame, size)
                    if h:
                        out.append(h)
            return out
        if count == 7:
            ratios = [0.05, 0.2, 0.35, 0.5, 0.65, 0.8, 0.95]
        elif count > 1:
            ratios = [i / (count - 1) for i in range(count)]
        else:
            ratios = [0.5]
        for r in ratios:
            if time.monotonic() > deadline:
                _log.warning("视频抽帧达到单文件时间上限，提前返回已抽 %d 帧：%s", len(out), path)
                break
            pos = min(total - 1, max(0, int(total * r)))
            cap.set(cv2.CAP_PROP_POS_FRAMES, pos)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            h = _frame_hash(frame, size)
            if h:
                out.append(h)
    except Exception:
        return out
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass
    return out


def video_frames(path: str | Path, count: int = 7, size: int = SIZE,
                 timeout: float = VIDEO_FRAMES_TIMEOUT) -> list[int]:
    """从视频里按比例抓几帧，各算一个指纹（带单文件硬超时保护，防 NAS/损坏视频阻塞配对）。

    苹果实况是快门前后各约 1.5 秒，所以中段（35%~65%）采样更密，避免漏掉主帧。
    """
    t0 = time.monotonic()
    deadline = t0 + max(1.0, float(timeout or VIDEO_FRAMES_TIMEOUT))
    result: list[int] = []
    done_ev = threading.Event()

    def _worker() -> None:
        try:
            frames = _video_frames_sync(path, count, size, deadline)
            result.extend(frames)
        finally:
            done_ev.set()

    th = threading.Thread(target=_worker, name="lp-vframes", daemon=True)
    th.start()
    if not done_ev.wait(timeout=max(1.0, float(timeout or VIDEO_FRAMES_TIMEOUT))):
        _log.warning("视频抽帧超时（>%.1fs），跳过该文件防卡死：%s", timeout, path)
        return []
    cost = time.monotonic() - t0
    if cost >= 3.0:
        _log.warning("视频抽帧较慢（%.1fs，得 %d 帧）：%s", cost, len(result), path)
    return result


def _frame_hash(frame, size: int) -> int:
    try:
        from PIL import Image
        img = Image.fromarray(frame[:, :, ::-1])
        return dhash_image(img, size)
    except Exception:
        return 0


def best_match(photo_hash: int, video_hashes: list[int]) -> int:
    """照片和视频里最像的那一帧，返回汉明距离。越大越不像。"""
    if not photo_hash or not video_hashes:
        return 64
    return min((hamming(photo_hash, h) for h in video_hashes if h), default=64)


def best_match_any(photo_hashes: list[int], video_hashes: list[int]) -> int:
    """支持旋转容错的帧比对，取最小汉明距离。"""
    if not photo_hashes or not video_hashes:
        return 64
    return min(
        (
            hamming(ph, vh)
            for ph in photo_hashes if ph
            for vh in video_hashes if vh
        ),
        default=64,
    )


def to_hex(value: int) -> str:
    return f"{value:016x}"


def from_hex(text: str) -> int:
    try:
        return int(text, 16)
    except (TypeError, ValueError):
        return 0


def serialize(values: list[int]) -> str:
    return ",".join(to_hex(v) for v in values)


def deserialize(text: str) -> list[int]:
    if not text:
        return []
    return [from_hex(x) for x in text.split(",") if x]
