"""缩略图：生成、缓存、取用。

三条要求：不卡界面、不重复算、HEIC 别去解全图。

HEIC 文件通常自带一张 512 像素左右的小图，直接抽出来比解码整张快六十倍。
没有内嵌图才解码，解码结果落盘，同一个文件下次直接读缓存。

缓存按「路径 + 大小 + 修改时间」认，文件变了自动失效。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from ..paths import thumbs_dir
from . import probe

THUMB_SIZE = 320       # 列表用
PREVIEW_SIZE = 1280    # 预览用
JPEG_QUALITY = 82

_HEIF_READY = False


def _ensure_heif() -> bool:
    """注册 HEIF 解码器。Pillow 不认识 .heic，必须先注册插件。"""
    global _HEIF_READY
    if _HEIF_READY:
        return True
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
        pillow_heif.options.THUMBNAILS = True
        _HEIF_READY = True
        return True
    except Exception:
        return False


def _key_known(path: str | Path, file_size: int, file_mtime: float, size: int) -> str:
    raw = f"{str(path)}|{int(file_size)}|{int(file_mtime)}|{size}"
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:24]


def _key(path: str | Path, size: int) -> str:
    p = str(path)
    try:
        st = os.stat(p)
        raw = f"{p}|{st.st_size}|{int(st.st_mtime)}|{size}"
    except OSError:
        raw = f"{p}|missing|{size}"
    return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()[:24]


def thumb_variant(motion: tuple[int, int] | None) -> str:
    """单文件动图的内嵌视频帧，和照片本身要用不同的缓存文件。"""
    if motion and motion[0] > 0:
        return f"motion-{motion[0]}-{motion[1]}"
    return ""


def cache_path(path: str | Path, size: int = THUMB_SIZE,
               variant: str = "") -> Path:
    base = _key(path, size)
    if variant:
        base += "-" + hashlib.sha1(variant.encode("utf-8")).hexdigest()[:8]
    return thumbs_dir() / f"{base}_{size}.jpg"


def cache_path_known(path: str | Path, file_size: int, file_mtime: float,
                     size: int = THUMB_SIZE, variant: str = "") -> Path:
    """利用数据库已记录的 (size, mtime) 计算缓存路径，命中本地 SSD 缓存时零 NAS stat 往返。"""
    base = _key_known(path, file_size, file_mtime, size)
    if variant:
        base += "-" + hashlib.sha1(variant.encode("utf-8")).hexdigest()[:8]
    return thumbs_dir() / f"{base}_{size}.jpg"


def exists(path: str | Path, size: int = THUMB_SIZE) -> bool:
    p = cache_path(path, size)
    try:
        return p.exists() and p.stat().st_size > 0
    except OSError:
        return False


# ---------------------------------------------------------------- 取图

def load_image(path: str | Path, size: int = THUMB_SIZE):
    """返回一张缩放到 size 的 PIL 图，失败返回 None。"""
    p = Path(path)
    kind = probe.kind_of(p)
    if kind == "video":
        return _from_video(p, size)
    if kind == "photo":
        return _from_photo(p, size)
    return None


def _from_photo(p: Path, size: int):
    # HEIC 先抽内嵌缩略图，抽不到再解全图
    if p.suffix.lower() in (".heic", ".heif", ".avif"):
        _ensure_heif()
        img = _heic_embedded(p, size)
        if img is not None:
            return img
    try:
        from PIL import Image, ImageOps
        if Image.MAX_IMAGE_PIXELS is not None and Image.MAX_IMAGE_PIXELS < 300_000_000:
            Image.MAX_IMAGE_PIXELS = 300_000_000
        ext = p.suffix.lower()
        with Image.open(p) as img:
            # JPEG 启用 libjpeg DCT 硬件级降采样（1/2、1/4、1/8），大 JPG 生成缩略图提速 5-8 倍
            if ext in (".jpg", ".jpeg", ".jpe"):
                try:
                    img.draft("RGB", (size * 2, size * 2))
                except Exception:
                    pass
            img = ImageOps.exif_transpose(img)
            if img.mode != "RGB":
                img = img.convert("RGB")
            resample = Image.Resampling.BILINEAR if size <= THUMB_SIZE else Image.Resampling.LANCZOS
            img.thumbnail((size, size), resample)
            return img
    except Exception:
        return None


def _heic_embedded(p: Path, size: int):
    """抽 HEIC 文件里自带的小图。"""
    try:
        if not _ensure_heif():
            return None
        import pillow_heif
        heif = pillow_heif.open_heif(str(p))
        # info["thumbnails"] 里存的是图片 ID，get_thumbnail 要的是位置索引 0、1……
        ids = heif.info.get("thumbnails") or []
        if not ids:
            return None
        first = heif[0].get_thumbnail(0)
        img = first.to_pillow() if hasattr(first, "to_pillow") else first
        from PIL import Image as _I
        img = img.convert("RGB")
        if max(img.size) < size // 2:
            # 内嵌图太小，还是解全图更清楚
            return None
        img.thumbnail((size, size), _I.Resampling.LANCZOS)
        return img
    except Exception:
        return None


def _from_video(p: Path, size: int):
    """从视频里抓一帧。抓 25% 处，避开开头的黑场。"""
    cap = None
    try:
        import cv2
        cap = cv2.VideoCapture(str(p))
        if not cap.isOpened():
            return _video_by_ffmpeg(p, size)
        total = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        if total > 4:
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(total * 0.25))
        ok, frame = cap.read()
        if not ok or frame is None:
            return _video_by_ffmpeg(p, size)
        return _cv_to_pil(frame, size)
    except Exception:
        return _video_by_ffmpeg(p, size)
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass


def _cv_to_pil(frame, size: int):
    try:
        from PIL import Image
        rgb = frame[:, :, ::-1]
        img = Image.fromarray(rgb)
        img.thumbnail((size, size), Image.Resampling.LANCZOS)
        return img
    except Exception:
        return None


def _video_by_ffmpeg(p: Path, size: int):
    """冷门编码兜底：让 ffmpeg 抽一帧到临时文件。"""
    import subprocess
    import tempfile
    from ..paths import app_root
    exe = app_root() / "tools" / "ffmpeg.exe"
    if not exe.exists():
        return None
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)
        flags = 0x08000000 if os.name == "nt" else 0
        ok_run = False
        for ss in ("0.5", "0"):
            r = subprocess.run(
                [str(exe), "-y", "-loglevel", "error", "-ss", ss, "-i", str(p),
                 "-frames:v", "1", "-vf", f"scale={size}:-2", tmp],
                capture_output=True, timeout=30, creationflags=flags,
            )
            if r.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                ok_run = True
                break
        if not ok_run:
            return None
        from PIL import Image
        with Image.open(tmp) as img:
            return img.convert("RGB")
    except Exception:
        return None
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def from_motion_video(path: str | Path, offset: int, length: int, size: int = THUMB_SIZE):
    """单文件动图：把内嵌视频抽出来抓一帧。"""
    if offset <= 0 or length <= 0:
        return None
    import tempfile
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            blob = f.read(length)
        if len(blob) < 2048:
            return None
        fd, tmp = tempfile.mkstemp(suffix=".mp4")
        try:
            with os.fdopen(fd, "wb") as t:
                t.write(blob)
            return _from_video(Path(tmp), size)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    except Exception:
        return None


# ---------------------------------------------------------------- 生成缓存

def ensure(path: str | Path, size: int = THUMB_SIZE, motion: tuple[int, int] | None = None,
           file_size: int | None = None, file_mtime: float | None = None) -> Path | None:
    """确保缓存里有这张图，返回缓存路径。失败返回 None。"""
    p = Path(path)
    variant = thumb_variant(motion)
    if file_size is not None and file_mtime is not None and file_size >= 0 and file_mtime > 0:
        cp = cache_path_known(p, file_size, file_mtime, size, variant)
    else:
        cp = cache_path(p, size, variant)
    if cp.exists():
        try:
            if cp.stat().st_size > 0:
                return cp
        except OSError:
            pass

    img = None
    if motion and motion[0] > 0:
        img = from_motion_video(p, motion[0], motion[1], size)
    if img is None:
        img = load_image(p, size)
    if img is None:
        return None

    tmp_path = None
    try:
        import tempfile
        cp.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=cp.stem + "_", suffix=".tmp", dir=str(cp.parent))
        os.close(fd)
        img.save(tmp_path, "JPEG", quality=JPEG_QUALITY, optimize=True)
        try:
            os.replace(tmp_path, cp)
            tmp_path = None
            return cp
        except OSError:
            # Windows 上并发请求同一张缩略图时，另一线程可能刚写完或正读取 cp
            if cp.exists():
                try:
                    if cp.stat().st_size > 0:
                        return cp
                except OSError:
                    pass
            return None
    except Exception:
        return None
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def clear(older_than_days: int | None = None) -> int:
    """清缩略图缓存，返回删掉的文件数。"""
    import time
    cutoff = None
    if older_than_days is not None:
        cutoff = time.time() - older_than_days * 86400
    n = 0
    d = thumbs_dir()
    for f in list(d.glob("*.jpg")) + list(d.glob("*.tmp")):
        try:
            if cutoff is not None and f.stat().st_mtime > cutoff:
                continue
            f.unlink()
            n += 1
        except OSError:
            pass
    return n


def cache_size() -> int:
    total = 0
    for f in thumbs_dir().glob("*.jpg"):
        try:
            total += f.stat().st_size
        except OSError:
            pass
    return total
