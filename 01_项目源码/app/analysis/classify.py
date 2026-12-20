"""分类：判断每张图属于哪一类。

判定顺序不能变，从「不用算力」到「要算力」：

1. **EXIF 里有相机型号** → 拍摄文件。这一条比任何模型都准。
2. **分辨率命中屏幕尺寸表** → 截图。零成本，用户库里能覆盖六成。
3. **视觉模型** → 问三个独立问题（有界面吗 / 有配字吗 / 像随手拍还是海报），
   组合出类别。拍摄和网图分不清就进待确认，不硬猜。

没连上模型时只做前两层，剩下的全部进待确认，不静默降级成错误的分类。
"""

from __future__ import annotations

import os
import queue
import re
import threading
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable

from ..config import (
    LABEL_MEME, LABEL_SCREENSHOT, LABEL_SELF, LABEL_UNCONFIRMED, LABEL_WEB,
)
from ..db import Database, now_str
from ..media import thumbs
from . import screens

# 常见手机屏幕分辨率，命中的话基本就是截图
SCREEN_SIZES = {
    (720, 1280), (1080, 1920), (1080, 2160), (1080, 2340), (1080, 2400),
    (1170, 2532), (1179, 2556), (1242, 2208), (1242, 2688), (1284, 2778),
    (1290, 2796), (1440, 2560), (1440, 2960), (1440, 3040), (1440, 3120),
    (1440, 3200), (1600, 2560), (1768, 2208), (2048, 2732), (1536, 2048),
    (1668, 2388), (750, 1334), (828, 1792), (1125, 2436), (1284, 2778),
}

# 下载目录名，用来判断网图
DOWNLOAD_HINTS = {
    "downloads", "download", "下载", "迅雷下载", "tencent", "wechat files",
    "微信图片", "qq图片", "images", "pictures\\saved", "浏览器下载",
}

# 明显是素材/表情的目录
MEME_HINTS = {"表情包", "表情", "sticker", "stickers", "meme", "memes", "斗图"}

LABEL_CONF_STRONG = 0.9
LABEL_CONF_WEAK = 0.55


@dataclass
class ClassStats:
    selfshot: int = 0
    screenshot: int = 0
    meme: int = 0
    web: int = 0
    unconfirmed: int = 0
    elapsed: float = 0.0
    notes: list = field(default_factory=list)
    aborted_reason: str = ""
    error_count: int = 0

    def summary(self) -> str:
        base = (f"拍摄文件 {self.selfshot:,} · 截图 {self.screenshot:,} · "
                f"表情包 {self.meme:,} · 网图 {self.web:,} · "
                f"待确认 {self.unconfirmed:,}，用时 {self.elapsed:.0f} 秒")
        if self.aborted_reason:
            return f"{base}；已中断：{self.aborted_reason}"
        return base


def _aspect(w: int, h: int) -> float:
    if not w or not h:
        return 1.0
    a, b = max(w, h), min(w, h)
    return a / b if b else 1.0


def _dir_hint(path: str, hints: set[str]) -> bool:
    low = path.lower()
    return any(h in low for h in hints)


_SCREENSHOT_NAME_RE = re.compile(
    r"^(?:screenshot|screen[\s_-]?shot|snipaste|pixpin|截屏|屏幕截图|微信截图|qq截图|企业微信截图|钉钉截图)",
    re.IGNORECASE,
)
_WX_CAMERA_RE = re.compile(r"^wx_camera_\d+", re.IGNORECASE)


def _row_get(row, key: str, default=None):
    try:
        v = row[key]
        return default if v is None else v
    except (KeyError, IndexError, TypeError):
        return default


def rule_label(row, allow_jpg_screen: bool = True) -> tuple[str, float, str] | None:
    """不花算力的硬规则：
    1. EXIF 相机信息（或明确 wx_camera_ 微信相机前缀）→ 拍摄文件
    2. 明确截图软件/系统命名前缀（无相机 EXIF）→ 截图
    3. 屏幕分辨率 / 滚动长截图：
       - 专属全面屏/平板/滚动长截图尺寸 → 直接判截图
       - 16:9 等与壁纸/压缩图重叠的歧义尺寸（如 1080×1920）→ 需 PNG 格式才直接判截图，
         JPG/WEBP 等交给视觉模型看画面，避免把 1080p 壁纸或微信压缩图误锁死为截图
    4. 小尺寸 GIF 动图（无相机 EXIF）→ 表情包

    返回 None 表示规则定不了，需要视觉模型或人工。
    """
    make = str(_row_get(row, "make", "") or "").strip()
    model = str(_row_get(row, "model", "") or "").strip()
    if make or model:
        dev = f"{make} {model}".strip()
        return LABEL_SELF, 0.99, f"EXIF 里有相机型号：{dev}"
    name = str(_row_get(row, "name", "") or "").strip()
    if name and _WX_CAMERA_RE.match(name):
        return LABEL_SELF, 0.92, f"文件名明确为微信相机直拍：{name}"
    if name and _SCREENSHOT_NAME_RE.match(name):
        return LABEL_SCREENSHOT, 0.96, f"文件名明确为截图：{name}"
    w, h = int(_row_get(row, "width", 0) or 0), int(_row_get(row, "height", 0) or 0)
    ext = str(_row_get(row, "ext", "") or "").lower()
    if not ext and name:
        ext = os.path.splitext(name)[1].lower()
    if screens.is_exclusive_screen(w, h):
        # 手机/平板截图几乎都是 PNG；若开启视觉模型，JPG/WEBP 交给模型看一眼以防把壁纸或微信转发照片硬判成截图
        if allow_jpg_screen or ext in (".png", ""):
            return LABEL_SCREENSHOT, 0.95, screens.describe(w, h)
    if screens.is_ambiguous_screen(w, h):
        # PNG（或未带后缀的纯尺寸探测）按截图处理；JPG/WEBP 等 16:9 图交给视觉模型甄别
        if ext in (".png", ""):
            return LABEL_SCREENSHOT, 0.90, screens.describe(w, h) + "（PNG 截图）"
    if ext == ".gif" and w and h and max(w, h) <= 800:
        return LABEL_MEME, 0.90, f"小尺寸 GIF 动图（{w}×{h}），按表情包处理"
    return None


def decide_row(row, engine=None,
               use_vision: bool = True) -> tuple[str, float, str]:
    """统一的判定链，所有分类入口都必须走这里。

    顺序固定：EXIF → 屏幕分辨率 → 视觉模型 → 待确认。
    设置里的「重算待确认」和渐进分析共用，避免一条路绕过规则。
    """
    vlm_ready = bool(use_vision and engine is not None and getattr(engine, "ready", False))
    rule = rule_label(row, allow_jpg_screen=not vlm_ready)
    if rule is not None:
        return rule
    if vlm_ready:
        label, conf, why = engine.suggest(row["path"])
        if label == LABEL_UNCONFIRMED:
            why = f"{why}（{engine.name}）"
        return label, conf, why
    return (LABEL_UNCONFIRMED, 0.0,
            "没连上视觉模型，只做了能靠规则定的")


def classify_file(row) -> tuple[str, float, str]:
    """返回 (分类, 置信度, 证据说明)。保留给旧测试和单文件调用。"""
    make = (row["make"] or "").strip()
    model = (row["model"] or "").strip()
    w, h = row["width"] or 0, row["height"] or 0
    path = row["path"] or ""
    ext = (row["ext"] or "").lower()

    # 1. 有相机信息，就是拍摄文件，不看画面
    if make or model:
        dev = f"{make} {model}".strip()
        return LABEL_SELF, 0.98, f"有相机信息：{dev}"

    # 2. 目录名先给一个提示
    if _dir_hint(path, MEME_HINTS):
        return LABEL_MEME, LABEL_CONF_STRONG, "所在目录名像是表情素材"

    # 3. 屏幕分辨率
    if (w, h) in SCREEN_SIZES or (h, w) in SCREEN_SIZES:
        return LABEL_SCREENSHOT, LABEL_CONF_STRONG, f"{w}×{h} 是手机屏幕分辨率"

    # 4. 又长又窄，典型的长截图
    if w and h and _aspect(w, h) >= 1.9 and min(w, h) <= 1500:
        return LABEL_SCREENSHOT, 0.8, f"比例 {_aspect(w, h):.1f}:1，像长截图"

    # 5. 小方图，多半是表情
    if w and h and max(w, h) <= 900 and 0.75 <= _aspect(w, h) <= 1.35:
        return LABEL_MEME, 0.7, f"小图 {w}×{h}，接近方形"

    # 6. 从下载目录来的
    if _dir_hint(path, DOWNLOAD_HINTS):
        return LABEL_WEB, 0.65, "来自下载或聊天缓存目录，也没有相机信息"

    # 7. PNG 且无相机信息，截图概率高
    if ext == ".png" and w and h and min(w, h) >= 600:
        return LABEL_SCREENSHOT, 0.6, "PNG 格式，尺寸像屏幕，没有相机信息"

    return LABEL_UNCONFIRMED, 0.3, "没有相机信息，画面特征也对不上任何一类"


# ---------------------------------------------------------------- 画面特征

def pixel_profile(path: str) -> dict:
    """从缩略图取几个统计量。不追求精确，够分堆就行。"""
    img = thumbs.load_image(path, 200)
    if img is None:
        return {}
    try:
        small = img.convert("RGB").resize((64, 64))
    except Exception:
        return {}

    px = list(small.getdata())
    colors = Counter((r // 32, g // 32, b // 32) for r, g, b in px)
    top_share = colors.most_common(1)[0][1] / len(px) if colors else 0

    # 水平方向相邻像素差，粗略反映文字和边框密度
    edges = 0
    for y in range(64):
        row = y * 64
        for x in range(63):
            a = px[row + x]
            b = px[row + x + 1]
            if abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2]) > 90:
                edges += 1

    return {
        "color_kinds": len(colors),
        "top_color_share": round(top_share, 3),
        "edge_density": round(edges / (64 * 63), 3),
    }


def refine_with_pixels(label: str, path: str) -> tuple[str, float, str]:
    """特征不够硬的时候，再看一眼画面。"""
    prof = pixel_profile(path)
    if not prof:
        return label, LABEL_CONF_WEAK, "画面读不出来"

    share = prof["top_color_share"]
    edges = prof["edge_density"]
    kinds = prof["color_kinds"]

    # 大片纯色 + 边缘多 → 界面截图
    if share > 0.55 and edges > 0.12:
        return LABEL_SCREENSHOT, 0.75, f"大片纯色（{share:.0%}）+ 线条密集，像界面"

    # 颜色极少 + 几乎没边缘 → 表情包常见
    if kinds <= 24 and edges < 0.06:
        return LABEL_MEME, 0.65, f"颜色很少（{kinds} 种），画面平坦"

    # 颜色丰富 + 边缘自然 → 可能真是照片，但没有相机信息
    if kinds > 120 and edges > 0.05:
        return LABEL_UNCONFIRMED, 0.4, "画面像照片，但文件里没有相机信息，可能是网图"

    return label, LABEL_CONF_WEAK, "特征不明确"


# ---------------------------------------------------------------- 主流程

_LABEL_UPSERT = (
    "INSERT INTO labels(file_id,label,confidence,source,evidence,engine,updated_at) "
    "VALUES(?,?,?,?,?,?,?) ON CONFLICT(file_id) DO UPDATE SET "
    "label=excluded.label, confidence=excluded.confidence, "
    "evidence=excluded.evidence, engine=excluded.engine, "
    "updated_at=excluded.updated_at WHERE labels.source!='user'"
)


def classify_all(db: Database,
                 on_progress: Callable[[int, int, str], None] | None = None,
                 should_stop: Callable[[], bool] | None = None,
                 deep: bool = True,
                 engine=None,
                 skip_engine: str = "",
                 batch_size: int = 100,
                 on_batch: Callable[[int, int], None] | None = None,
                 on_batch_ids: Callable[[list[int]], None] | None = None,
                 wait_if_paused: Callable[[], None] | None = None,
                 only_unconfirmed: bool = False,
                 only_ids: list[int] | None = None) -> ClassStats:
    """判定链：相机信息 → 屏幕分辨率 → 视觉模型 → 待确认。

    - only_unconfirmed=True：只处理「尚未分析 + 当前为待确认」且不属于活跃实况的照片，
      换更强模型再识别时绝不把已经分好类的照片全部重扫。
    - only_ids=[...]：只处理用户明确勾选的这批照片（手动改过的仍受保护不覆盖）。
    """
    import time
    t0 = time.time()
    stats = ClassStats()
    progress = on_progress or (lambda d, t, n: None)
    stopped = should_stop or (lambda: False)
    wait = wait_if_paused or (lambda: None)
    batch_hit = on_batch or (lambda d, t: None)
    batch_ids_hit = on_batch_ids or (lambda ids: None)
    use_vlm = engine is not None and getattr(engine, "ready", False)
    engine_name = engine.name if engine is not None else "none"

    rows = db.q(
        "SELECT * FROM files WHERE status='ok' AND COALESCE(placed,0)=0 "
        "AND kind='photo'"
    )
    wanted_ids = set(only_ids) if only_ids is not None else None
    in_live: set[int] = set()
    redundant_dups: set[int] = set()
    if only_unconfirmed:
        from ..planner import active_live_photo_ids
        in_live = active_live_photo_ids(db)
    if use_vlm and wanted_ids is None:
        from ..planner import redundant_dup_ids
        redundant_dups = redundant_dup_ids(db)

    # 预先把旧标签读进内存，精准估算本轮真正需要处理的张数，进度条和 ETA 不虚高
    old_map = {
        r["file_id"]: r for r in db.q(
            "SELECT l.* FROM labels l JOIN files f ON f.id=l.file_id "
            "WHERE f.status='ok' AND COALESCE(f.placed,0)=0 AND f.kind='photo'"
        )
    }
    work_rows = []
    for row in rows:
        fid = row["id"]
        if wanted_ids is not None and fid not in wanted_ids:
            continue
        if only_unconfirmed and fid in in_live:
            continue
        if redundant_dups and fid in redundant_dups:
            continue   # 冗余重复副本跳过 AI 推理，只算保留原件
        old = old_map.get(fid)
        if old and old["source"] == "user":
            continue   # 手动改过的不动

        # 用户显式勾选重判（only_ids）或只识别待确认（only_unconfirmed）
        if only_unconfirmed:
            if old and old["label"] not in (None, "", LABEL_UNCONFIRMED):
                continue   # 已经明确分好类的，换模型也不重复扫

        rule = rule_label(row, allow_jpg_screen=not use_vlm)
        if rule is not None:
            # 硬规则优先于任何旧模型标签；如果只跑待确认且原本就是未确认，规则能定则直接落定
            if wanted_ids is None and old and old["label"] == rule[0] and old["evidence"] == rule[2]:
                continue
            work_rows.append((row, rule))
        else:
            if wanted_ids is None and not only_unconfirmed and skip_engine and old and old["engine"] == skip_engine:
                continue
            work_rows.append((row, None))

    total = len(work_rows)
    done = 0
    consec_err = 0
    pending: list[tuple] = []
    batch_ids: list[int] = []

    # 单线程 2 格预取流水线：GPU 推理第 N 张时后台顺手把第 N+1 张从 NAS 读图解码编码，
    # 既保机械盘单线程护盘，又消灭显卡等磁盘的空转
    prefetch_q: queue.Queue | None = None
    prefetch_stop = threading.Event()
    prefetch_thread: threading.Thread | None = None
    can_prefetch = bool(
        use_vlm
        and engine is not None
        and callable(getattr(engine, "prepare_image", None))
        and sum(1 for _r, pr in work_rows if pr is None) > 1
    )
    if can_prefetch:
        prefetch_q = queue.Queue(maxsize=2)
        vlm_rows = [r for r, pr in work_rows if pr is None]

        def _prefetch_worker() -> None:
            try:
                for vr in vlm_rows:
                    if prefetch_stop.is_set() or stopped():
                        break
                    try:
                        b64 = engine.prepare_image(vr["path"])
                        item = (vr["id"], b64, None)
                    except Exception as exc:
                        item = (vr["id"], None, exc)
                    while not prefetch_stop.is_set() and not stopped():
                        try:
                            prefetch_q.put(item, timeout=0.2)
                            break
                        except queue.Full:
                            continue
            finally:
                # 无论正常结束还是被取消，都塞一个 sentinel 防主线程 get() 永久阻塞
                try:
                    prefetch_q.put_nowait((None, None, None))
                except queue.Full:
                    pass

        prefetch_thread = threading.Thread(target=_prefetch_worker, daemon=True)
        prefetch_thread.start()

    eff_batch = min(batch_size, 10) if (use_vlm and total <= 100) else batch_size
    last_err = ""

    try:
      for row, pre_rule in work_rows:
        wait()
        if stopped():
            break
        done += 1
        if total <= 100 or done == 1 or done % 5 == 0 or done == total:
            progress(total, total - done,
                     "视觉模型识别中" if use_vlm else "按规则分类中")

        row_engine = engine_name
        if pre_rule is not None:
            label, conf, why = pre_rule
        else:
            if prefetch_q is not None:
                got = None
                while not stopped():
                    try:
                        got = prefetch_q.get(timeout=0.3)
                        break
                    except queue.Empty:
                        if prefetch_thread is not None and not prefetch_thread.is_alive():
                            break
                        continue
                if stopped():
                    break
                if got is not None and got[0] == row["id"]:
                    _pf_id, pf_b64, pf_err = got
                    if pf_err is not None:
                        engine.last_failed = False
                        engine.last_fatal = False
                        label, conf, why = LABEL_UNCONFIRMED, 0.0, f"读图失败：{type(pf_err).__name__}"
                    elif pf_b64 is not None:
                        label, conf, why = engine.suggest(row["path"], prepared_b64=pf_b64)
                    else:
                        label, conf, why = decide_row(row, engine, use_vlm)
                else:
                    label, conf, why = decide_row(row, engine, use_vlm)
            else:
                label, conf, why = decide_row(row, engine, use_vlm)

            # 预取与非预取分支共用 Ollama 故障计数、旧标签保护与熔断逻辑
            if use_vlm and getattr(engine, "last_failed", False):
                row_engine = "error"
                consec_err += 1
                stats.error_count += 1
                last_err = str(why or "模型调用失败")
                if getattr(engine, "last_fatal", False):
                    stats.aborted_reason = last_err
                    stats.notes.append(last_err)
                    break
                prev = db.q1("SELECT label FROM labels WHERE file_id=?", (row["id"],))
                if prev and prev["label"] and prev["label"] != LABEL_UNCONFIRMED:
                    if consec_err >= 3:
                        reason = f"连续 3 次调用视觉模型失败，已自动熔断暂停（{last_err}）"
                        stats.aborted_reason = reason
                        stats.notes.append(reason)
                        break
                    continue
            elif use_vlm:
                consec_err = 0

        setattr(stats, _attr(label), getattr(stats, _attr(label)) + 1)

        pending.append((row["id"], label, conf, "engine", why,
                        row_engine, now_str()))
        batch_ids.append(row["id"])
        if len(pending) >= eff_batch:
            db.xmany(_LABEL_UPSERT, pending)
            pending.clear()
            batch_hit(done, total)
            batch_ids_hit(batch_ids)
            batch_ids = []

        if consec_err >= 3:
            reason = f"连续 3 次调用视觉模型失败，已自动熔断暂停（{last_err}）"
            stats.aborted_reason = reason
            stats.notes.append(reason)
            break
    finally:
        prefetch_stop.set()
        if prefetch_q is not None:
            try:
                while True:
                    prefetch_q.get_nowait()
            except queue.Empty:
                pass
        if prefetch_thread is not None:
            prefetch_thread.join(timeout=2.0)

    if pending:
        db.xmany(_LABEL_UPSERT, pending)
    if batch_ids:
        batch_ids_hit(batch_ids)
    batch_hit(done, total)

    stats.elapsed = time.time() - t0
    progress(0, 0, "分类结束")
    return stats


def _attr(label: str) -> str:
    return {
        LABEL_SELF: "selfshot",
        LABEL_SCREENSHOT: "screenshot",
        LABEL_MEME: "meme",
        LABEL_WEB: "web",
    }.get(label, "unconfirmed")


# ---------------------------------------------------------------- 待确认分堆

def cluster_unconfirmed(db: Database, min_group: int = 20) -> list[dict]:
    """把待确认按共同特征聚成组，方便一次确认一批。

    分组依据：来源目录 + 尺寸档位。同一堆通常有同一个来路。
    """
    rows = db.q(
        "SELECT f.*, l.confidence FROM files f JOIN labels l ON l.file_id=f.id "
        "WHERE l.label=? AND l.source!='user' AND f.status='ok'",
        (LABEL_UNCONFIRMED,),
    )
    buckets: dict[tuple, list] = {}
    for r in rows:
        size_bucket = _size_bucket(r["width"] or 0, r["height"] or 0)
        key = (os.path.dirname(r["path"]), size_bucket)
        buckets.setdefault(key, []).append(r)

    groups = []
    for (dirpath, size_bucket), items in buckets.items():
        if len(items) < min_group:
            continue
        groups.append({
            "dir": dirpath,
            "size_bucket": size_bucket,
            "label": LABEL_UNCONFIRMED,
            "count": len(items),
            "file_ids": [x["id"] for x in items],
            "description": _describe(dirpath, size_bucket, len(items)),
            "suggestion": _suggest(size_bucket),
        })
    groups.sort(key=lambda g: -g["count"])
    return groups


def _size_bucket(w: int, h: int) -> str:
    if not w or not h:
        return "尺寸未知"
    long_edge = max(w, h)
    short_edge = min(w, h)
    if short_edge >= 1000:
        band = max(1000, (long_edge // 400) * 400)
        return f"长边 {band} 左右的大图"
    if short_edge >= 500:
        band = max(500, (long_edge // 200) * 200)
        return f"长边 {band} 左右的中图"
    band = max(100, (long_edge // 100) * 100)
    return f"长边 {band} 左右的小图"


def _describe(dirpath: str, size_bucket: str, n: int) -> str:
    return f"{n} 张：没有相机信息、{size_bucket}、来自 {os.path.basename(dirpath) or dirpath}"


def _suggest(size_bucket: str) -> str:
    if "小图" in size_bucket:
        return LABEL_MEME
    if "大图" in size_bucket:
        return LABEL_WEB
    return LABEL_UNCONFIRMED


def label_stats(db: Database) -> dict[str, int]:
    """只统计还没搬走的，已经归档的不算进当前待办。"""
    rows = db.q(
        "SELECT l.label, COUNT(*) AS n FROM labels l "
        "JOIN files f ON f.id=l.file_id "
        "WHERE f.status='ok' AND COALESCE(f.placed,0)=0 AND f.kind='photo' "
        "GROUP BY l.label"
    )
    return {r["label"]: r["n"] for r in rows}
