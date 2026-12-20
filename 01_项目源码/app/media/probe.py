"""读文件的元数据：拍照时间、设备、实况编号、内嵌视频、时长。

实况配对全靠这里挖出来的东西，所以这块要稳。

两种物理形态：
- 苹果 / vivo：照片和视频是两个文件，靠文件里同一串编号关联
- 安卓主流：视频接在照片文件末尾，照片后缀不变
"""

from __future__ import annotations

import os
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path

PHOTO_EXT = {
    ".jpg", ".jpeg", ".jpe", ".png", ".heic", ".heif", ".webp",
    ".bmp", ".tif", ".tiff", ".gif", ".avif", ".dng", ".cr2", ".nef", ".arw",
}
VIDEO_EXT = {
    ".mp4", ".mov", ".m4v", ".avi", ".mkv", ".3gp", ".wmv", ".flv", ".mts", ".m2ts", ".webm",
}

# 实况里的短视频一般不超过 15 秒
MOTION_MIN_DUR = 0.5
MOTION_MAX_DUR = 20.0

# 内嵌视频一般不超过 30 MB，扫尾部这个范围就够
TAIL_SCAN = 24 * 1024 * 1024
MAX_EMBEDDED_VIDEO_BYTES = 64 * 1024 * 1024

_UUID_RE = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")


@dataclass
class ProbeResult:
    kind: str = "other"           # photo | video | other
    status: str = "ok"            # ok | corrupt | unreadable | unsupported
    note: str = ""
    width: int = 0
    height: int = 0
    taken_at: str = ""            # 'YYYY-MM-DD HH:MM:SS'，文件里写的原始值，不做时区换算
    taken_src: str = ""           # exif | xmp | quicktime | heic | filename | mtime | ctime
    tz_offset: int | None = None  # 分钟，东区为正；None 表示文件没写时区
    make: str = ""
    model: str = ""
    device: str = ""
    duration: float = 0.0
    motion_offset: int = 0        # 内嵌视频起始字节，0 表示没有
    motion_length: int = 0
    apple_id: str = ""            # 苹果内容编号
    micro_id: str = ""            # 安卓 MotionPhoto 编号
    has_still_image_time: bool = False  # 视频里有没有「静帧时间点」轨
    extra: dict = field(default_factory=dict)


# ---------------------------------------------------------------- 工具

def ext_of(path: Path) -> str:
    return path.suffix.lower()


def kind_of(path: Path) -> str:
    e = ext_of(path)
    if e in PHOTO_EXT:
        return "photo"
    if e in VIDEO_EXT:
        return "video"
    return "other"


def _read_head(path: Path, size: int = 1024 * 1024) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read(size)
    except OSError:
        return b""


def _read_tail(path: Path, size: int) -> bytes:
    try:
        fsize = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, fsize - size))
            return f.read()
    except OSError:
        return b""


def _read_range(path: Path, offset: int, size: int) -> bytes:
    try:
        with open(path, "rb") as f:
            f.seek(max(0, offset))
            return f.read(size)
    except OSError:
        return b""


# ---------------------------------------------------------------- XMP

def find_xmp(data: bytes) -> str:
    """从字节流里抠出 XMP 包。不依赖解析库，直接找标签。"""
    for start_tag in (b"<x:xmpmeta", b"<?xpacket begin"):
        start = data.find(start_tag)
        if start < 0:
            continue
        end = data.find(b"</x:xmpmeta>", start)
        if end > 0:
            return data[start:end + len(b"</x:xmpmeta>")].decode("utf-8", "ignore")
        end = data.find(b"<?xpacket end", start)
        if end > 0:
            return data[start:end].decode("utf-8", "ignore")
    return ""


def _xmp_time(xmp: str) -> tuple[str, int | None]:
    """从 XMP 里取拍摄时间。优先带时区的字段。"""
    m = re.search(r'exif:DateTimeOriginal\s*=\s*"([^"]+)"', xmp)
    if m:
        raw = m.group(1)
        tz = _parse_offset(raw)
        return _normalize_dt(raw), tz
    m = re.search(r'photoshop:DateCreated\s*=\s*"([^"]+)"', xmp)
    if m:
        raw = m.group(1)
        return _normalize_dt(raw), _parse_offset(raw)
    return "", None


def _parse_offset(text: str) -> int | None:
    m = re.search(r"([+-])(\d{2}):?(\d{2})\s*$", text.strip())
    if not m:
        return None
    sign = 1 if m.group(1) == "+" else -1
    return sign * (int(m.group(2)) * 60 + int(m.group(3)))


def _normalize_dt(raw: str) -> str:
    """把各种写法统一成 'YYYY-MM-DD HH:MM:SS'。"""
    s = raw.strip().replace("T", " ")
    s = re.sub(r"([+-]\d{2}:?\d{2}|Z)$", "", s).strip()
    s = s.replace(":", "-", 2) if s.count(":") >= 2 and s[4:5] == ":" else s
    m = re.match(r"(\d{4})[-:/](\d{2})[-:/](\d{2})[ T](\d{2}):(\d{2}):(\d{2})", s)
    if m:
        return "{}-{}-{} {}:{}:{}".format(*m.groups())
    m = re.match(r"(\d{4})[-:/](\d{2})[-:/](\d{2})", s)
    if m:
        return "{}-{}-{} 00:00:00".format(*m.groups())
    return ""


# ---------------------------------------------------------------- 内嵌视频

_MP4_BRANDS = (
    b"isom", b"iso2", b"mp41", b"mp42", b"M4V ", b"M4A ",
    b"qt  ", b"3gp4", b"3gp5", b"avc1", b"mp71",
)
_HUAWEI_LIVE_RE = re.compile(rb"LIVE_(\d{4,10})\s*$")


def _align_mp4_offset(tail: bytes, base: int, total_size: int,
                      approx_off: int, length: int) -> tuple[int, int]:
    """校验或微调内嵌 MP4 起始位置，兼容厂商在 MP4 后附加短尾标（如 OPPO jxrs、华为 LIVE_）。"""
    if approx_off <= 0 or approx_off >= total_size:
        return 0, 0
    rel = approx_off - base
    if 0 <= rel and rel + 8 <= len(tail):
        if tail[rel + 4:rel + 8] == b"ftyp":
            return approx_off, min(length, total_size - approx_off)
        lo = max(0, rel - 4096)
        hi = min(len(tail), rel + 4096)
        idx = tail.find(b"ftyp", lo, hi)
        while idx >= 4:
            box_size = int.from_bytes(tail[idx - 4:idx], "big")
            brand = tail[idx + 4:idx + 8]
            if 8 <= box_size <= 64 and brand in _MP4_BRANDS:
                start = base + idx - 4
                if 0 < start < total_size and (total_size - start) <= MAX_EMBEDDED_VIDEO_BYTES:
                    return start, min(length, total_size - start)
            idx = tail.find(b"ftyp", idx + 4, hi)
    return approx_off, min(length, total_size - approx_off)


def find_motion_photo(data: bytes, total_size: int) -> tuple[int, int]:
    """在照片文件里找内嵌视频。返回 (起始字节, 长度)，找不到返回 (0, 0)。

    四条路，按可靠性排：
    1. 新版 MotionPhoto 目录：按单标签精确配对 Item:Semantic="MotionPhoto" 与 Item:Length
    2. 旧版 MicroVideoOffset / VideoLength
    3. 华为/荣耀 LIVE_<len> 与三星 MotionPhoto_Data 尾标
    4. 直接扫文件尾部的 MP4 文件头
    """
    tail = data if len(data) <= TAIL_SCAN else data[-TAIL_SCAN:]
    base = total_size - len(tail)

    xmp = find_xmp(data)
    if xmp:
        # 新版：标签名禁止跨空白，避免贪婪匹配吞掉 Item:Semantic 误取前面 GainMap 的 Item:Length
        for item_m in re.finditer(r'<[^\s/>]*:?Item\b([^>]*)/?>', xmp, re.S):
            attrs = item_m.group(1)
            sm = re.search(r'Item:Semantic\s*=\s*"([^"]+)"', attrs)
            lm = re.search(r'Item:Length\s*=\s*"(\d+)"', attrs)
            if sm and lm and sm.group(1) == "MotionPhoto":
                length = int(lm.group(1))
                if 0 < length < total_size and length <= MAX_EMBEDDED_VIDEO_BYTES:
                    return _align_mp4_offset(tail, base, total_size, total_size - length, length)
        # 老版：仅在不存在 Item:Semantic 结构时兜底单个长度字段，防止误抓取 GainMap 长度
        if "MotionPhoto" in xmp and "Item:Semantic" not in xmp:
            m = re.search(r'(?:Item:Length|Directory)\D*?(\d{4,})', xmp)
            if m:
                length = int(m.group(1))
                if 0 < length < total_size and length <= MAX_EMBEDDED_VIDEO_BYTES:
                    return _align_mp4_offset(tail, base, total_size, total_size - length, length)

        # 旧版 GCamera
        m = re.search(r'MicroVideoOffset\s*=\s*"(\d+)"', xmp)
        if m:
            offset = int(m.group(1))
            if 0 < offset < total_size and offset <= MAX_EMBEDDED_VIDEO_BYTES:
                return _align_mp4_offset(tail, base, total_size, total_size - offset, offset)

        m = re.search(r'VideoLength\s*=\s*"(\d+)"', xmp)
        if m:
            length = int(m.group(1))
            if 0 < length < total_size and length <= MAX_EMBEDDED_VIDEO_BYTES:
                return _align_mp4_offset(tail, base, total_size, total_size - length, length)

    # 华为 / 荣耀单文件实况：末尾带 40 字节尾标 "...LIVE_<视频字节数>"
    hw_m = _HUAWEI_LIVE_RE.search(tail[-128:])
    if hw_m:
        hw_len = int(hw_m.group(1))
        if 0 < hw_len < total_size and hw_len <= MAX_EMBEDDED_VIDEO_BYTES:
            approx = max(0, total_size - hw_len - 40)
            off, ln = _align_mp4_offset(tail, base, total_size, approx, hw_len)
            if off > 0:
                return off, ln

    # 三星 / 部分老款安卓单文件动图：在 MP4 前紧贴 "MotionPhoto_Data" 标记
    sam_idx = tail.rfind(b"MotionPhoto_Data")
    if sam_idx >= 0:
        after = sam_idx + len(b"MotionPhoto_Data")
        if after + 12 < len(tail) and tail[after + 4:after + 8] == b"ftyp":
            start = base + after
            if 0 < start < total_size and (total_size - start) <= MAX_EMBEDDED_VIDEO_BYTES:
                return start, total_size - start

    # 扫文件尾部找 MP4 头（仅匹配已知 MP4/QuickTime major brand，防误命中）
    idx = tail.rfind(b"ftyp")
    while idx > 8:
        box_size = int.from_bytes(tail[idx - 4:idx], "big")
        brand = tail[idx + 4:idx + 8]
        if 8 <= box_size <= 64 and brand in _MP4_BRANDS:
            start = base + idx - 4
            if 0 < start < total_size and (total_size - start) <= MAX_EMBEDDED_VIDEO_BYTES:
                return start, total_size - start
        idx = tail.rfind(b"ftyp", 0, idx)
    return 0, 0


def motion_identifier(xmp: str) -> str:
    """安卓实况的编号。各家写法不同，能抓到就抓。"""
    for pat in (
        r'MotionPhotoOwner\s*=\s*"([^"]+)"',
        r'GCamera:MotionPhoto\s*=\s*"([^"]+)"',
        r'MicroVideo\s*=\s*"1"',
    ):
        m = re.search(pat, xmp)
        if m:
            val = m.group(1) if m.lastindex else "mv"
            if val not in ("0", ""):
                return "android:" + val
    return ""


# ---------------------------------------------------------------- 图片

def probe_photo(path: Path, r: ProbeResult) -> None:
    size = path.stat().st_size if path.exists() else 0
    whole = b""
    if size <= TAIL_SCAN:
        whole = _read_head(path, size + 1)
    else:
        whole = _read_head(path, 1024 * 1024) + _read_tail(path, TAIL_SCAN)

    try:
        from PIL import Image
        if Image.MAX_IMAGE_PIXELS is not None and Image.MAX_IMAGE_PIXELS < 300_000_000:
            Image.MAX_IMAGE_PIXELS = 300_000_000
        try:
            import pillow_heif  # noqa: F401
            pillow_heif.register_heif_opener()
        except Exception:
            pass
        with Image.open(path) as img:
            r.width, r.height = img.size
            exif = img.getexif()
            if exif:
                _fill_from_exif(r, exif)
    except Exception as e:
        r.status = "corrupt"
        r.note = f"{type(e).__name__}: {e}"[:200]

    # XMP 兜底：有些文件 Pillow 读不到，但 XMP 里写着
    xmp = find_xmp(whole)
    if xmp:
        if not r.taken_at:
            t, tz = _xmp_time(xmp)
            if t:
                r.taken_at, r.taken_src, r.tz_offset = t, "xmp", tz
        mid = motion_identifier(xmp)
        if mid:
            r.micro_id = mid

    # 内嵌视频（>TAIL_SCAN 时先用头部 XMP 查偏移，再退回尾部扫描，不丢文件头 XMP）
    off, length = find_motion_photo(whole if len(whole) <= TAIL_SCAN else (whole[:1024 * 1024] + whole[-TAIL_SCAN:]), size)
    if off > 0:
        dur, w, h = _embedded_video_size(path, off, length)
        if dur > 0:
            r.motion_offset = off
            r.motion_length = length
            r.duration = dur
            if not r.width and w:
                r.width, r.height = w, h


def _fill_from_exif(r: ProbeResult, exif) -> None:
    exif_ifd = {}
    try:
        sub = exif.get_ifd(0x8769)
        if isinstance(sub, dict):
            exif_ifd = sub
    except Exception:
        pass

    def g(tag: int):
        try:
            v = exif_ifd.get(tag)
            if v is not None:
                return v
            return exif.get(tag)
        except Exception:
            return None

    make = g(271)
    model = g(272)
    if make:
        r.make = str(make).replace("\x00", "").strip()
    if model:
        r.model = str(model).replace("\x00", "").strip()
    r.device = _clean_device(r.make, r.model)

    for tag in (36867, 36868, 306):
        v = g(tag)
        if v:
            t = _normalize_dt(str(v))
            if t:
                r.taken_at, r.taken_src = t, "exif"
                break

    off = g(36881) or g(36882)
    if off:
        z = _parse_offset(str(off))
        if z is not None:
            r.tz_offset = z

    # 苹果的内容编号：MakerNote 里第 17 项
    apple = _apple_content_id(exif)
    if apple:
        r.apple_id = apple


def _apple_content_id(exif) -> str:
    """苹果的内容编号藏在 MakerNote 第 17 号字段里。

    Pillow 只会把 MakerNote 当成一坨未解析的字节，所以得自己按 TIFF 结构读。
    """
    raw = None
    try:
        sub = exif.get_ifd(0x8769)
        if isinstance(sub, dict):
            raw = sub.get(0x927C)
    except Exception:
        pass
    if raw is None:
        try:
            raw = exif.get(0x927C)
        except Exception:
            raw = None
    if isinstance(raw, bytes) and raw:
        cid = parse_apple_makernote(raw)
        if cid:
            return cid

    # 有些 Pillow 版本会顺手把 MakerNote 解析成字典
    try:
        sub = exif.get_ifd(0x927C)
        if isinstance(sub, dict):
            v = sub.get(17) or sub.get(0x11)
            if isinstance(v, str) and _UUID_RE.match(v.strip()):
                return v.strip()
    except Exception:
        pass
    return ""


def parse_apple_makernote(blob: bytes) -> str:
    """解析苹果 MakerNote，取第 17 号字段（内容编号）。

    兼容两种常见布局：
    1. 真机苹果格式：'Apple iOS\\0\\x00\\x01MM'（14 字节头）紧跟大端 IFD，偏移从 MakerNote 起点算起
    2. 标准 TIFF 头格式：厂商头后跟 'MM\\x00*' 或 'II\\x2a\\x00'，偏移从 TIFF 头算起
    """
    if not blob:
        return ""

    if blob.startswith(b"Apple iOS\x00\x00\x01MM") and blob[14:16] != b"\x00*":
        base = 0
        p = 14
        bo = ">"
    else:
        idx = blob.find(b"MM\x00*")
        bo = ">"
        if idx < 0:
            idx = blob.find(b"II\x2a\x00")
            bo = "<"
        if idx < 0:
            return ""
        try:
            ifd_off = struct.unpack(bo + "I", blob[idx + 4:idx + 8])[0]
        except Exception:
            return ""
        base = idx
        p = base + ifd_off

    try:
        if p + 2 > len(blob):
            return ""
        count = struct.unpack(bo + "H", blob[p:p + 2])[0]
        if count <= 0 or count > 500:
            return ""

        for i in range(count):
            e = p + 2 + i * 12
            if e + 12 > len(blob):
                break
            tag, _typ, cnt = struct.unpack(bo + "HHI", blob[e:e + 8])
            if tag not in (17, 0x11):
                continue
            if cnt <= 0 or cnt > 512:
                continue
            if cnt <= 4:
                data = blob[e + 8:e + 8 + cnt]
            else:
                off = struct.unpack(bo + "I", blob[e + 8:e + 12])[0]
                start = base + off
                if start + cnt > len(blob):
                    continue
                data = blob[start:start + cnt]
            text = data.rstrip(b"\x00").decode("ascii", "ignore").strip()
            if _UUID_RE.match(text):
                return text
    except Exception:
        return ""
    return ""


_HEIC_ID_RE = re.compile(rb"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")


def scan_apple_id_bytes(data: bytes) -> str:
    """兜底：在文件字节里找形如 UUID 的字符串。"""
    for m in _HEIC_ID_RE.finditer(data[:2 * 1024 * 1024]):
        return m.group(0).decode("ascii")
    return ""


def _clean_device(make: str, model: str) -> str:
    m = (model or "").replace("\x00", "").strip()
    if not m:
        return (make or "").replace("\x00", "").strip()
    mk = (make or "").replace("\x00", "").strip()
    if mk and m.lower().startswith(mk.lower()):
        return m
    return f"{mk} {m}".strip() if mk else m


# ---------------------------------------------------------------- 视频

def _iter_atoms(data: bytes, start: int, end: int):
    pos = start
    n = len(data)
    while pos + 8 <= end and pos + 8 <= n:
        size = int.from_bytes(data[pos:pos + 4], "big")
        typ = data[pos + 4:pos + 8]
        header = 8
        if size == 1:
            if pos + 16 > n:
                break
            size = int.from_bytes(data[pos + 8:pos + 16], "big")
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            break
        yield typ, pos + header, pos + size
        pos += size


def _mp4_creation_time(data: bytes) -> str:
    """mvhd 里的创建时间（位于 moov 容器内部）。规范要求是 UTC，但很多设备写本地时间。"""
    mvhd_atoms = []
    for typ, body, end in _iter_atoms(data, 0, len(data)):
        if typ == b"moov":
            for sub_typ, sub_body, sub_end in _iter_atoms(data, body, end):
                if sub_typ == b"mvhd":
                    mvhd_atoms.append((sub_typ, sub_body, sub_end))
        elif typ == b"mvhd":
            mvhd_atoms.append((typ, body, end))
    for typ, body, end in mvhd_atoms:
        if typ != b"mvhd":
            continue
        ver = data[body]
        p = body + 4
        try:
            if ver == 1:
                secs = int.from_bytes(data[p:p + 8], "big")
            else:
                secs = int.from_bytes(data[p:p + 4], "big")
        except Exception:
            return ""
        if secs <= 0:
            return ""
        # QuickTime 纪元：1904-01-01
        import datetime
        try:
            dt = datetime.datetime(1904, 1, 1) + datetime.timedelta(seconds=secs)
        except OverflowError:
            return ""
        if dt.year < 1990 or dt.year > 2100:
            return ""
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    return ""


def probe_video(path: Path, r: ProbeResult) -> None:
    try:
        size = path.stat().st_size
        data = _read_head(path, 8 * 1024 * 1024)
        tail = _read_tail(path, 4 * 1024 * 1024) if size > 8 * 1024 * 1024 else b""
    except OSError:
        data = b""
        tail = b""

    created = _mp4_creation_time(data) or (tail and _mp4_creation_time(tail)) or ""
    if created:
        r.taken_at, r.taken_src = created, "quicktime"

    apple = _apple_content_id_bytes(data) or (tail and _apple_content_id_bytes(tail)) or ""
    if apple:
        r.apple_id = apple

    if b"com.apple.quicktime.still-image-time" in data or (tail and b"com.apple.quicktime.still-image-time" in tail):
        r.has_still_image_time = True

    # 时长和分辨率：优先 OpenCV，读不到再退 ffprobe
    dur, w, h = _video_meta_opencv(path)
    if dur <= 0:
        dur, w, h = _video_meta_ffprobe(path)
    if dur > 0:
        r.duration = dur
    if w and h:
        r.width, r.height = w, h
    if dur <= 0 and not r.width:
        r.status = "unsupported"
        r.note = r.note or "读不出时长和分辨率"


def _apple_content_id_bytes(data: bytes) -> str:
    key = b"com.apple.quicktime.content.identifier"
    idx = data.find(key)
    if idx < 0:
        return ""
    chunk = data[idx:idx + 400]
    m = _HEIC_ID_RE.search(chunk)
    return m.group(0).decode("ascii") if m else ""


def _video_meta_opencv(path: Path) -> tuple[float, int, int]:
    cap = None
    try:
        import cv2
        cap = cv2.VideoCapture(str(path))
        if not cap.isOpened():
            return 0.0, 0, 0
        fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
        frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        dur = (frames / fps) if fps > 0 and frames > 0 else 0.0
        return float(dur), w, h
    except Exception:
        return 0.0, 0, 0
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass


from ..paths import app_root as _app_root
_FFPROBE = _app_root() / "tools" / "ffprobe.exe"


def _video_meta_ffprobe(path: Path) -> tuple[float, int, int]:
    if not _FFPROBE.exists():
        return 0.0, 0, 0
    try:
        import json
        import subprocess
        flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW，不弹黑框
        out = subprocess.run(
            [str(_FFPROBE), "-v", "quiet", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
            creationflags=flags,
        )
        data = json.loads(out.stdout or "{}")
        dur = float((data.get("format") or {}).get("duration") or 0)
        w = h = 0
        for s in data.get("streams") or []:
            if s.get("codec_type") == "video":
                w, h = int(s.get("width") or 0), int(s.get("height") or 0)
                if not dur:
                    dur = float(s.get("duration") or 0)
                break
        return dur, w, h
    except Exception:
        return 0.0, 0, 0


def _embedded_video_size(path: Path, offset: int, length: int) -> tuple[float, int, int]:
    """内嵌视频：先把它抠到临时文件再用统一方法读。"""
    try:
        import tempfile
        with open(path, "rb") as f:
            f.seek(offset)
            blob = f.read(length)
        if len(blob) < 1024:
            return 0.0, 0, 0
        tmp = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tf:
                tmp = tf.name
                tf.write(blob)
            return _video_meta_opencv(Path(tmp))
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
    except Exception:
        return 0.0, 0, 0


# ---------------------------------------------------------------- 入口

def probe_file(path: str | Path) -> ProbeResult:
    p = Path(path)
    r = ProbeResult(kind=kind_of(p))
    if r.kind == "other":
        r.status = "unsupported"
        return r
    try:
        if r.kind == "photo":
            probe_photo(p, r)
            if not r.apple_id:
                r.apple_id = ""  # 苹果编号只在 EXIF 里，字节扫描交给上层按需做
        else:
            probe_video(p, r)
        if r.status == "ok" and not r.taken_at:
            guessed = guess_taken_from_name(p.name)
            if guessed:
                r.taken_at, r.taken_src = guessed, "filename"
            else:
                from datetime import datetime
                r.taken_at = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                r.taken_src = "mtime"
    except PermissionError as e:
        r.status = "unreadable"
        r.note = f"没有权限：{e}"
    except FileNotFoundError:
        r.status = "unreadable"
        r.note = "文件不在了"
    except Exception as e:
        r.status = "corrupt"
        r.note = f"{type(e).__name__}: {e}"[:200]
    return r


# ---------------------------------------------------------------- 批量入口

def probe_many(paths: list, et=None) -> dict[str, "ProbeResult"]:
    """批量读元数据。有 ExifTool 就用它，没有就走自己的解析。

    ExifTool 认格式更全，但它不给内嵌视频的时长，也不给视频的通道信息，
    那部分自己补。两边合起来才算完整。
    """
    plist = [Path(p) for p in paths]

    if et is None or not getattr(et, "available", False):
        return {str(p): probe_file(p) for p in plist}

    from .exiftool import to_probe_fields

    got = et.probe([str(p) for p in plist])
    out: dict[str, ProbeResult] = {}

    for p in plist:
        key = str(p)
        tag = got.get(key) or got.get(os.path.normpath(key)) or {}
        if not tag or tag.get("Error"):
            out[key] = probe_file(p)
            continue

        r = ProbeResult(kind=kind_of(p))
        fields = to_probe_fields(tag)
        for k, v in fields.items():
            if hasattr(r, k):
                setattr(r, k, v)

        # ExifTool 仅请求指定标签时，损坏图片可能只返回 SourceFile/FileName（无 Error 但宽高为 0），
        # 必须回退给 probe_file 做解码核验（正常图补全宽高，损坏图正确标 corrupt）
        if r.kind == "photo" and (r.width <= 0 or r.height <= 0):
            out[key] = probe_file(p)
            continue

        # ExifTool 已成功返回有效标签时，不再因 apple_id 为空而用 Pillow 二次重开原图（减少 NAS I/O）

        # 单文件动图：视频长度它给，起始位置和时长要自己算；华为 LIVE_ 尾标不在 ExifTool 字段里，轻查尾 128B 补齐
        if r.kind == "photo" and (fields.get("is_motion_photo") or _has_huawei_live_trailer(p, r)):
            _fill_embedded(p, r)

        # 视频时长它偶尔读不出，退回 OpenCV
        if r.kind == "video" and r.duration <= 0:
            dur, w, h = _video_meta_opencv(p)
            if dur > 0:
                r.duration = dur
                if not r.width:
                    r.width, r.height = w, h

        warn = tag.get("Warning")
        if warn:
            r.note = str(warn)[:120]

        out[key] = r

    return out


def _has_huawei_live_trailer(path: Path, r: ProbeResult) -> bool:
    """华为/荣耀单文件实况尾标 LIVE_<len> 不在 ExifTool 标准字段中，仅对对应品牌 JPG 轻查末尾 128 字节。"""
    if r.kind != "photo" or path.suffix.lower() not in (".jpg", ".jpeg"):
        return False
    brand = f"{r.make} {r.model} {r.device}".lower()
    if not any(k in brand for k in ("huawei", "honor", "华为", "荣耀")):
        return False
    try:
        if path.stat().st_size < 512 * 1024:
            return False
        return bool(_HUAWEI_LIVE_RE.search(_read_tail(path, 128)))
    except OSError:
        return False


def refresh_missed_motion_photos(db, on_progress=None, should_stop=None) -> int:
    """免全盘重扫：针对旧版漏检的两类单文件实况做精准补检。

    1. motion_offset=0 但 motion_length>0（如 OPPO/安卓 Ultra HDR GainMap + MotionPhoto 旧正则漏算）；
    2. 华为/荣耀 >=512KB JPG 且 motion_offset=0（轻查尾 128B 是否有 LIVE_<len> 尾标）。
    """
    progress = on_progress or (lambda d, t, n: None)
    stopped = should_stop or (lambda: False)
    rows = db.q(
        "SELECT id, path, size, ext, make, model, device, width, height, motion_length "
        "FROM files "
        "WHERE kind='photo' AND status='ok' AND COALESCE(placed,0)=0 "
        "AND COALESCE(motion_offset,0)=0 "
        "AND ("
        "  COALESCE(motion_length,0) > 0 "
        "  OR ("
        "    LOWER(ext) IN ('.jpg','.jpeg') AND size >= 524288 AND ("
        "      LOWER(COALESCE(make,'')) LIKE '%huawei%' "
        "      OR LOWER(COALESCE(make,'')) LIKE '%honor%' "
        "      OR LOWER(COALESCE(device,'')) LIKE '%huawei%' "
        "      OR LOWER(COALESCE(device,'')) LIKE '%honor%'"
        "    )"
        "  )"
        ")"
    )
    if not rows:
        return 0
    found = 0
    total = len(rows)
    updates: list[tuple[int, int, float, int]] = []
    for idx, row in enumerate(rows, 1):
        if stopped():
            break
        p = Path(row["path"])
        if not p.is_file():
            continue
        r = ProbeResult(
            kind="photo",
            make=row["make"] or "",
            model=row["model"] or "",
            device=row["device"] or "",
            width=int(row["width"] or 0),
            height=int(row["height"] or 0),
        )
        need_probe = int(row["motion_length"] or 0) > 0 or _has_huawei_live_trailer(p, r)
        if not need_probe:
            continue
        _fill_embedded(p, r)
        if r.motion_offset > 0:
            updates.append((r.motion_offset, r.motion_length, r.duration, row["id"]))
            found += 1
        if idx % 20 == 0 or idx == total:
            progress(idx, total, f"补检单文件实况 {idx}/{total}")
    if updates:
        db.xmany(
            "UPDATE files SET motion_offset=?, motion_length=?, duration=? WHERE id=?",
            updates,
        )
    return found


def _looks_apple(r: ProbeResult) -> bool:
    blob = f"{r.make} {r.model} {r.device}".lower()
    return "apple" in blob or "iphone" in blob or "ipad" in blob


def _apple_content_id_from_file(path: Path) -> str:
    """只为一件事读文件：把 MakerNote 里的编号挖出来。"""
    try:
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except Exception:
            pass
        from PIL import Image
        with Image.open(path) as img:
            exif = img.getexif()
            if not exif:
                return ""
            return _apple_content_id(exif)
    except Exception:
        return ""


def _fill_embedded(path: Path, r: ProbeResult) -> None:
    """定位内嵌视频，并读出它的时长。"""
    try:
        size = path.stat().st_size
    except OSError:
        return

    if size <= 64 * 1024 * 1024:
        try:
            blob = path.read_bytes()
        except OSError:
            return
        off, length = find_motion_photo(blob, size)
    else:
        tail = _read_tail(path, TAIL_SCAN)
        off, length = find_motion_photo(tail, size)

    if off <= 0:
        return

    dur, w, h = _embedded_video_size(path, off, length)
    if dur > 0:
        r.motion_offset = off
        r.motion_length = length
        r.duration = dur
        if not r.width and w:
            r.width, r.height = w, h


def guess_taken_from_name(name: str) -> str:
    """从文件名里抠日期。IMG_20210412_183012、Screenshot_2022-02-11-09-45-01 等。"""
    m = re.search(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})[-_ T]?(\d{2})[-_:]?(\d{2})[-_:]?(\d{2})", name)
    if m:
        y, mo, d, hh, mm, ss = m.groups()
        if 1 <= int(mo) <= 12 and 1 <= int(d) <= 31 and int(hh) < 24 and int(mm) < 60:
            return f"{y}-{mo}-{d} {hh}:{mm}:{ss}"
    m = re.search(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})", name)
    if m:
        y, mo, d = m.groups()
        if 1 <= int(mo) <= 12 and 1 <= int(d) <= 31:
            return f"{y}-{mo}-{d} 00:00:00"
    return ""
