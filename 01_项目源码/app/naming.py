"""命名：把模板变成真实文件名。

模板里可以放这些段：
{分类} {拍摄时间} {拍摄设备} {创建时间} {修改时间} {原文件名}

缺什么就省掉什么，不留双下划线，也不留空括号。
拍摄时间按顺序找：文件里写的 → 文件名里的日期 → 修改时间 → 创建时间 → 今天。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .media.probe import guess_taken_from_name

# Windows 不接受这些
ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
# 设备名里常见的噪音
DEVICE_NOISE = re.compile(r"[\s\-_]+")
# Windows 的保留名
RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

MAX_NAME_LEN = 200


@dataclass
class NameContext:
    label: str = ""
    taken_at: str = ""
    taken_src: str = ""
    device: str = ""
    created: str = ""
    modified: str = ""
    original: str = ""
    ext: str = ""


def _fmt_time(text: str) -> str:
    """'2021-04-12 18:30:12' → '20210412_183012'"""
    if not text:
        return ""
    m = re.match(r"(\d{4})[-:/](\d{2})[-:/](\d{2})[ T](\d{2}):(\d{2}):(\d{2})", text)
    if not m:
        m2 = re.match(r"(\d{4})[-:/](\d{2})[-:/](\d{2})", text)
        if m2:
            return f"{m2.group(1)}{m2.group(2)}{m2.group(3)}"
        return ""
    y, mo, d, hh, mi, ss = m.groups()
    return f"{y}{mo}{d}_{hh}{mi}{ss}"


def _clean_device(text: str) -> str:
    s = DEVICE_NOISE.sub("", (text or "").strip())
    s = ILLEGAL.sub("", s)
    # 厂商名太长占地方，去掉常见的冗余前缀
    for prefix in ("Apple", "samsung", "Xiaomi", "HUAWEI", "OPPO", "vivo", "OnePlus"):
        if s.lower().startswith(prefix.lower()) and len(s) > len(prefix) + 2:
            s = s[len(prefix):]
            break
    return s[:24]


def resolve_time(ctx: NameContext, fallback_now: bool = True) -> tuple[str, str]:
    """按顺序找拍摄时间。返回 (格式化后的时间, 来源)。"""
    if ctx.taken_at:
        got = _fmt_time(ctx.taken_at)
        if got:
            return got, ctx.taken_src or "exif"

    from_name = guess_taken_from_name(ctx.original)
    if from_name:
        got = _fmt_time(from_name)
        if got:
            return got, "filename"

    for src, key in ((ctx.modified, "mtime"), (ctx.created, "ctime")):
        got = _fmt_time(src)
        if got:
            return got, key

    if fallback_now:
        return datetime.now().strftime("%Y%m%d_%H%M%S"), "now"
    return "", ""


def render(template: str, ctx: NameContext, fallback_now: bool = True) -> str:
    """套模板，返回不带扩展名的文件名主干。"""
    taken, _src = resolve_time(ctx, fallback_now)

    values = {
        "分类": ctx.label,
        "拍摄时间": taken,
        "拍摄设备": _clean_device(ctx.device),
        "创建时间": _fmt_time(ctx.created),
        "修改时间": _fmt_time(ctx.modified),
        "原文件名": _safe_stem(ctx.original),
    }

    out = template
    for key, val in values.items():
        out = out.replace("{" + key + "}", val)

    # 有段是空的，就把它两边多出来的下划线收掉
    out = re.sub(r"_{2,}", "_", out)
    out = out.strip(" _-.")

    # 还有没替换掉的占位符（模板写错了），直接去掉
    out = re.sub(r"\{[^}]*\}", "", out)
    out = re.sub(r"_{2,}", "_", out).strip(" _-.")

    if not out:
        out = taken or "未命名"

    return _truncate(out, MAX_NAME_LEN - len(ctx.ext) - 1)


def _safe_stem(name: str) -> str:
    stem = os.path.splitext(name or "")[0]
    stem = ILLEGAL.sub("_", stem)
    return stem[:60].strip(" _-.")


def _truncate(s: str, limit: int) -> str:
    if limit <= 4 or len(s) <= limit:
        return s
    return s[:limit].rstrip(" _-.")


def safe_filename(stem: str, ext: str) -> str:
    """拼上扩展名，处理保留名和长度。"""
    stem = ILLEGAL.sub("_", stem or "").strip(" .")
    if not stem:
        stem = "未命名"

    base = stem.split(".")[0].rstrip(" ").upper()
    if base in RESERVED:
        stem = "_" + stem

    clean_ext = ILLEGAL.sub("", (ext or "").strip()).rstrip(" .")
    if clean_ext and not clean_ext.startswith("."):
        clean_ext = "." + clean_ext
    if len(clean_ext) > 20:
        clean_ext = clean_ext[:20].rstrip(" .")
    room = max(1, MAX_NAME_LEN - len(clean_ext))
    if len(stem) > room:
        stem = stem[:room].rstrip(" .")
    if not stem:
        stem = "未命名"
    if stem.split(".")[0].rstrip(" ").upper() in RESERVED:
        stem = ("_" + stem)[:room].rstrip(" .") or "_未命名"
    return stem + clean_ext


def preview(template: str, samples: list[NameContext], limit: int = 5) -> list[str]:
    """给界面做实时预览用。"""
    out = []
    for ctx in samples[:limit]:
        out.append(safe_filename(render(template, ctx), ctx.ext))
    return out


def build_context(row, label_dir: str = "") -> NameContext:
    """从数据库行造一个命名上下文。"""
    def g(key: str, default: str = "") -> str:
        try:
            v = row[key]
            return v if v is not None else default
        except (KeyError, IndexError):
            return default

    return NameContext(
        label=label_dir,
        taken_at=g("taken_at"),
        taken_src=g("taken_src"),
        device=g("device"),
        created=_ts_to_str(g("ctime")),
        modified=_ts_to_str(g("mtime")),
        original=g("name"),
        ext=g("ext"),
    )


def _ts_to_str(value) -> str:
    try:
        f = float(value)
        if f <= 0:
            return ""
        return datetime.fromtimestamp(f).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return ""


def year_of(row) -> str:
    """按年分目录用。找不到时间就归到「未知年份」。"""
    ctx = build_context(row)
    taken, _ = resolve_time(ctx, fallback_now=False)
    return taken[:4] if len(taken) >= 4 else "未知年份"


def target_dir(row, root: str, label_dir: str, structure: str) -> Path:
    """算出这个文件该去哪个目录。"""
    base = Path(root) / label_dir
    if structure == "year":
        return base / year_of(row)
    return base
