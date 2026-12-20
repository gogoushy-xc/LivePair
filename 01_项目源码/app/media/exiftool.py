"""ExifTool 常驻客户端。

为什么不每次开一个进程：两万个文件，每次启动 200 毫秒，光启动就一个多小时。
常驻 + 批量之后每个文件 4 毫秒，整批一分半。

它比我自己的解析更认格式，所以做主路径。自己解析留作兜底——
ExifTool 不在、或者崩了的时候，扫描不能停。
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
from pathlib import Path

NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# 一次发多少个文件给它
CHUNK = 300

# 只取需要的字段，字段越少越快
TAGS = [
    "-FileName",
    "-DateTimeOriginal",
    "-OffsetTimeOriginal",
    "-OffsetTime",
    "-CreationDate",
    "-CreateDate",
    "-Make",
    "-Model",
    "-SamsungModel",
    "-ImageWidth",
    "-ImageHeight",
    "-Duration",
    "-ContentIdentifier",
    "-MediaGroupUUID",
    "-StillImageTime",
    "-LivePhotoAuto",
    "-MotionPhoto",
    "-MicroVideo",
    "-MicroVideoOffset",
    "-MicroVideoPresentationTimestampUs",
    "-MotionPhotoPresentationTimestampUs",
    "-DirectoryItemLength",
    "-DirectoryItemSemantic",
    "-EmbeddedVideoType",
    "-VideoLength",
    "-Rotation",
]


class ExifTool:
    def __init__(self, exe: str | Path | None = None):
        self.exe = Path(exe) if exe else self._find()
        self._proc: subprocess.Popen | None = None
        self._lock = threading.RLock()

    @staticmethod
    def _find() -> Path | None:
        from ..paths import app_root
        root = app_root()
        for p in (
            root / "tools" / "exiftool" / "exiftool.exe",
            root / "tools" / "exiftool" / "exiftool(-k).exe",
            root / "tools" / "exiftool.exe",
        ):
            if p.exists():
                return p
        return None

    @property
    def available(self) -> bool:
        return self.exe is not None and self.exe.exists()

    # ---------- 进程 ----------
    def _start(self) -> None:
        env = {**os.environ, "LC_ALL": "C", "PERL_BADLANG": "0"}
        self._proc = subprocess.Popen(
            [str(self.exe), "-stay_open", "True", "-@", "-"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=NO_WINDOW,
            env=env,
        )

    def _ensure(self) -> None:
        if self._proc is None or self._proc.poll() is not None:
            self._start()

    @staticmethod
    def _kill_proc(p: subprocess.Popen | None) -> None:
        if p is None:
            return
        try:
            if p.poll() is None:
                if os.name == "nt":
                    try:
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(p.pid)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            timeout=5, creationflags=NO_WINDOW,
                        )
                    except Exception:
                        p.kill()
                else:
                    p.kill()
                try:
                    p.wait(timeout=3)
                except Exception:
                    pass
        except Exception:
            pass
        for pipe in (p.stdin, p.stdout, p.stderr):
            try:
                if pipe is not None:
                    pipe.close()
            except Exception:
                pass

    def close(self) -> None:
        # 若 _ask 正持锁卡在 readline()，先强杀子进程解除阻塞，避免死锁
        acquired = self._lock.acquire(timeout=1.0)
        try:
            p = self._proc
            self._proc = None
            if p is None:
                return
            if acquired:
                try:
                    if p.poll() is None and p.stdin:
                        p.stdin.write("-stay_open\nFalse\n")
                        p.stdin.flush()
                        p.wait(timeout=3)
                except Exception:
                    pass
            self._kill_proc(p)
        finally:
            if acquired:
                self._lock.release()

    def __enter__(self) -> "ExifTool":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---------- 请求 ----------
    def _ask(self, args: list[str], timeout: float = 60.0) -> str:
        with self._lock:
            self._ensure()
            p = self._proc
            assert p is not None and p.stdin and p.stdout
            p.stdin.write("\n".join(args + ["-execute\n"]))
            p.stdin.flush()

            q: queue.Queue[tuple[str, str | None]] = queue.Queue()

            def _reader() -> None:
                out: list[str] = []
                try:
                    while True:
                        line = p.stdout.readline()  # type: ignore[union-attr]
                        if not line:
                            q.put(("eof", None))
                            return
                        if line.strip() == "{ready}":
                            q.put(("ok", "".join(out)))
                            return
                        out.append(line)
                except Exception as e:
                    q.put(("err", str(e)))

            t = threading.Thread(target=_reader, daemon=True)
            t.start()
            try:
                kind, payload = q.get(timeout=timeout)
            except queue.Empty:
                self._proc = None
                self._kill_proc(p)
                raise TimeoutError(f"exiftool 响应超时（>{timeout:.0f}s）")
            if kind == "ok":
                return payload or ""
            self._proc = None
            self._kill_proc(p)
            raise RuntimeError(payload or "exiftool 断开了")

    def probe(self, paths: list[str | Path]) -> dict[str, dict]:
        """批量读元数据。返回 {路径: {标签: 值}}，读不出的文件不会出现在结果里。"""
        if not self.available or not paths:
            return {}

        result: dict[str, dict] = {}
        # 绝对路径不会以 '-' 开头；-stay_open 模式下禁止传 '--'，否则 ExifTool 会把后面的 '-execute' 当成文件名死等超时
        str_paths = [os.path.abspath(str(p)) for p in paths]

        for i in range(0, len(str_paths), CHUNK):
            part = str_paths[i:i + CHUNK]
            try:
                raw = self._ask(["-j", "-n", "-charset", "filename=utf8", *TAGS, *part])
            except Exception:
                self.close()
                continue
            if not raw.strip():
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                continue
            for item in data:
                src = item.get("SourceFile") or ""
                if src:
                    result[src] = item
                    result[os.path.normpath(src)] = item
        return result

    def probe_one(self, path: str | Path) -> dict:
        got = self.probe([path])
        return got.get(str(path)) or got.get(os.path.normpath(str(path))) or {}

    def version(self) -> str:
        if not self.available:
            return ""
        try:
            return self._ask(["-ver"]).strip().splitlines()[0]
        except Exception:
            return ""


# ---------------------------------------------------------------- 字段映射

def to_probe_fields(tag: dict) -> dict:
    """把 ExifTool 的标签翻译成内部字段。"""
    out: dict = {}

    dto_raw = tag.get("DateTimeOriginal")
    cdate_raw = tag.get("CreationDate")
    cd_raw = tag.get("CreateDate")
    chosen_raw = ""
    dt_norm = _norm_dt(str(dto_raw)) if dto_raw else ""
    if dt_norm:
        out["taken_at"] = dt_norm
        out["taken_src"] = "exif"
        chosen_raw = str(dto_raw)
    elif cdate_raw and _norm_dt(str(cdate_raw)):
        out["taken_at"] = _norm_dt(str(cdate_raw))
        out["taken_src"] = "quicktime"
        chosen_raw = str(cdate_raw)
    elif cd_raw:
        cd_norm = _norm_dt(str(cd_raw))
        if cd_norm:
            out["taken_at"] = cd_norm
            out["taken_src"] = "quicktime"
            chosen_raw = str(cd_raw)

    off = tag.get("OffsetTimeOriginal") or tag.get("OffsetTime")
    if not off and chosen_raw:
        import re as _re
        m_tz = _re.search(r"([+-]\d{2}:?\d{2}|Z)\s*$", chosen_raw.strip())
        if m_tz:
            off = m_tz.group(1)
    if off:
        z = _offset_minutes(str(off))
        if z is not None:
            out["tz_offset"] = z

    make = str(tag.get("Make") or "").replace("\x00", "").strip()
    model = str(tag.get("Model") or tag.get("SamsungModel") or "").replace("\x00", "").strip()
    if make or model:
        out["make"] = make
        out["model"] = model
        out["device"] = _clean_device(make, model)

    w = tag.get("ImageWidth")
    h = tag.get("ImageHeight")
    if isinstance(w, (int, float)) and isinstance(h, (int, float)) and w > 0:
        iw, ih = int(w), int(h)
        rot = tag.get("Rotation")
        if rot in (90, 270, -90, "90", "270") and tag.get("Duration") is not None and iw > ih:
            iw, ih = ih, iw
        out["width"], out["height"] = iw, ih

    dur = tag.get("Duration")
    if isinstance(dur, (int, float)) and dur > 0:
        out["duration"] = float(dur)

    cid = str(tag.get("ContentIdentifier") or tag.get("MediaGroupUUID") or "").strip()
    if cid:
        out["apple_id"] = cid

    if (
        tag.get("StillImageTime") is not None
        or tag.get("LivePhotoAuto") in (1, "1", True)
    ):
        out["has_still_image_time"] = True

    # 单文件动图：兼容 Google/小米/OPPO XMP Directory、老版 MicroVideo、三星/华为 EmbeddedVideo
    length = tag.get("VideoLength")
    offset = tag.get("MicroVideoOffset")
    dir_lens = tag.get("DirectoryItemLength")
    dir_sems = tag.get("DirectoryItemSemantic")
    if isinstance(offset, (int, float)) and offset > 0:
        out["motion_length"] = int(offset)
    elif isinstance(length, (int, float)) and length > 0:
        out["motion_length"] = int(length)
    elif dir_lens is not None and dir_sems is not None:
        sems_l = dir_sems if isinstance(dir_sems, list) else [dir_sems]
        lens_l = dir_lens if isinstance(dir_lens, list) else [dir_lens]
        if "MotionPhoto" in [str(s) for s in sems_l]:
            if len(sems_l) == len(lens_l):
                for sem, ln in zip(sems_l, lens_l):
                    if str(sem) == "MotionPhoto" and isinstance(ln, (int, float)) and ln > 0:
                        out["motion_length"] = int(ln)
                        break
            elif len(lens_l) == 1 and isinstance(lens_l[0], (int, float)) and lens_l[0] > 0:
                out["motion_length"] = int(lens_l[0])

    sem_text = " ".join(str(x) for x in dir_sems) if isinstance(dir_sems, list) else str(dir_sems or "")
    if (
        tag.get("MotionPhoto") in (1, "1", True)
        or tag.get("MicroVideo") in (1, "1", True)
        or "MotionPhoto" in sem_text
        or bool(tag.get("EmbeddedVideoType"))
        or tag.get("MotionPhotoPresentationTimestampUs") is not None
        or tag.get("MicroVideoPresentationTimestampUs") is not None
    ):
        out["is_motion_photo"] = True

    return out


def _norm_dt(raw: str) -> str:
    """ExifTool 的日期是 '2021:04:12 18:30:12' 这种，统一成横杠。无效时间返回空。"""
    import re
    s = raw.strip().replace("T", " ")
    if not s or s.startswith("0000"):
        return ""
    s = re.sub(r"([+-]\d{2}:?\d{2}|Z)$", "", s).strip()
    m = re.match(r"(\d{4})[-:/](\d{2})[-:/](\d{2})[ ]?(\d{2})?:?(\d{2})?:?(\d{2})?", s)
    if not m:
        return ""
    y, mo, d, hh, mi, ss = m.groups()
    if y == "0000" or mo == "00" or d == "00":
        return ""
    return f"{y}-{mo}-{d} {hh or '00'}:{mi or '00'}:{ss or '00'}"


def _offset_minutes(raw: str) -> int | None:
    import re
    m = re.match(r"([+-])(\d{2}):?(\d{2})", raw.strip())
    if not m:
        return None
    sign = 1 if m.group(1) == "+" else -1
    return sign * (int(m.group(2)) * 60 + int(m.group(3)))


def _clean_device(make: str, model: str) -> str:
    m = (model or "").replace("\x00", "").strip()
    if not m:
        return (make or "").replace("\x00", "").strip()
    mk = (make or "").replace("\x00", "").strip()
    if mk and m.lower().startswith(mk.lower()):
        return m
    return f"{mk} {m}".strip() if mk else m
