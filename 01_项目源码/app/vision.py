"""视觉分类的门面：模型走 Ollama，规则走内置算法。

这一层只做三件事：报状态、给出可用引擎、把待确认的重算一遍。
真正的判定逻辑在 `app/ai/vlm.py`，这里不掺业务。

旧的 ONNX/CLIP 推理已经删掉，原因有两个：
- 两级架构（CLIP 判稳的直接过）会把第一级的错误锁死，后面的模型救不回来；
- CLIP 读不了字，而截图和表情包的区别恰恰在字上。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import logutil
from .ai import ollama, openai_compat, vlm

HEUR = "heur-v1"
DEFAULT_MODEL = ollama.DEFAULT_MODEL


@dataclass
class EngineInfo:
    name: str
    kind: str = "ollama"          # ollama | heur
    label: str = ""
    note: str = ""

    @property
    def display(self) -> str:
        return self.label or self.name


class HeurEngine:
    """没连上模型时的兜底。只看得懂像素特征，判不准就返回待确认。"""

    name = HEUR
    provider = "内置算法"
    ready = True
    error = ""

    def __init__(self):
        self.info = EngineInfo(name=HEUR, kind="heur",
                               label="内置算法（不用模型）",
                               note="只看像素特征，判不准就留给人工")

    def suggest(self, path: str) -> tuple[str, float, str]:
        from .analysis.classify import refine_with_pixels
        label, conf, why = refine_with_pixels("unconfirmed", path)
        return label, conf, f"内置算法：{why}"


_CONFIG: dict[str, object] = {
    "model": "",
    "url": "",
    "provider": "ollama",
    "base_url": "",
    "api_key": "",
    "categories": None,
    "use_dynamic_categories": False,
}


def set_models_root(path: str | Path) -> None:   # 兼容旧调用，现在不需要了
    return None


def configure(
    model: str = "",
    url: str = "",
    *,
    provider: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    categories: list[dict] | None = None,
    use_dynamic_categories: bool | None = None,
) -> None:
    if model:
        _CONFIG["model"] = model
    if url:
        _CONFIG["url"] = url
    if provider is not None:
        _CONFIG["provider"] = "openai_compat" if provider == "openai_compat" else "ollama"
    if base_url is not None:
        _CONFIG["base_url"] = str(base_url).strip()
    if api_key is not None:
        _CONFIG["api_key"] = str(api_key).strip()
    if categories is not None:
        _CONFIG["categories"] = list(categories)
    if use_dynamic_categories is not None:
        _CONFIG["use_dynamic_categories"] = bool(use_dynamic_categories)


def configure_from_cfg(cfg) -> None:
    """从 Config（或极简测试 stub）同步视觉模型配置。"""
    if cfg is None:
        return
    provider = str(cfg.get("vision_provider", "ollama") or "ollama").strip().lower()
    url = str(cfg.get("ollama_url", "") or "").strip()
    base_url = str(cfg.get("vision_base_url", "") or "").strip()
    api_key = str(cfg.get("vision_api_key", "") or "").strip()
    model = str(cfg.get("vision_engine", "") or "").strip()
    cats = getattr(cfg, "photo_categories", None)
    has_custom_fn = getattr(cfg, "has_custom_photo_categories", None)
    use_dynamic = bool(has_custom_fn()) if callable(has_custom_fn) else False
    configure(
        model=model,
        url=url,
        provider=provider,
        base_url=base_url,
        api_key=api_key,
        categories=cats if isinstance(cats, list) else None,
        use_dynamic_categories=use_dynamic,
    )


def _provider() -> str:
    return "openai_compat" if _CONFIG.get("provider") == "openai_compat" else "ollama"


def _url() -> str:
    return str(_CONFIG.get("url") or "") or ollama.DEFAULT_URL


def _base_url() -> str:
    return str(_CONFIG.get("base_url") or "")


def _api_key() -> str:
    return str(_CONFIG.get("api_key") or "")


def discover(root: Path | str | None = None) -> list[EngineInfo]:
    """可选引擎：内置算法 + 当前提供方（Ollama 或 OpenAI 兼容接口）上的模型。"""
    out = [EngineInfo(name=HEUR, kind="heur", label="内置算法（不用模型）")]
    if _provider() == "openai_compat":
        for name in openai_compat.models(_base_url(), _api_key()):
            out.append(EngineInfo(name=name, kind="openai_compat", label=name,
                                  note="OpenAI 兼容视觉模型"))
        cur = str(_CONFIG.get("model") or "").strip()
        if cur and cur != HEUR and not any(i.name == cur for i in out):
            out.append(EngineInfo(name=cur, kind="openai_compat", label=cur,
                                  note="当前已选模型"))
        return out
    base = _url()
    for name in ollama.filter_vision_models(ollama.models(base), base):
        out.append(EngineInfo(name=name, kind="ollama", label=name,
                              note="本地 Ollama 视觉模型"))
    if not any(i.name == DEFAULT_MODEL for i in out):
        out.append(EngineInfo(name=DEFAULT_MODEL, kind="ollama",
                              label=f"{DEFAULT_MODEL}（未下载）",
                              note="先跑 ollama pull " + DEFAULT_MODEL))
    return out


def get_info(name: str, root: Path | str | None = None) -> EngineInfo:
    for info in discover(root):
        if info.name == name:
            return info
    return discover(root)[0]


def best_engine(root: Path | str | None = None) -> EngineInfo | None:
    """默认模型：配置里指定的优先，否则默认 Ollama 模型。"""
    prov = _provider()
    model = str(_CONFIG.get("model") or "") or ("" if prov == "openai_compat" else DEFAULT_MODEL)
    return EngineInfo(name=model, kind=prov, label=model)


def load(name: str = "", prefer_cuda: bool = True,
         root: Path | str | None = None):
    """拿一个能用的引擎。连不上模型服务就返回内置算法，不抛异常。"""
    prov = _provider()
    model = name or str(_CONFIG.get("model") or "") or ("" if prov == "openai_compat" else DEFAULT_MODEL)
    if model == HEUR:
        return HeurEngine()
    target_url = _base_url() if prov == "openai_compat" else _url()
    cats = _CONFIG.get("categories")
    eng = vlm.VlmEngine(
        model,
        target_url,
        provider=prov,
        api_key=_api_key() if prov == "openai_compat" else "",
        categories=cats if isinstance(cats, list) else None,
        use_dynamic_categories=bool(_CONFIG.get("use_dynamic_categories", False)),
    )
    if eng.ready:
        return eng
    logutil.log().warning("视觉模型 %s 没起来：%s", model, eng.error)
    fallback = HeurEngine()
    fallback.error = eng.error
    return fallback


def cuda_available() -> bool:
    """回答当前配置的视觉模型服务能不能用。"""
    ok, _ = cuda_status()
    return ok


def cuda_status() -> tuple[bool, str]:
    """保留旧函数名，返回当前视觉提供方的连接状态。"""
    if _provider() == "openai_compat":
        return openai_compat.ping(_base_url(), _api_key(), str(_CONFIG.get("model") or ""))
    return ollama.ping(_url())


def status_text(cfg=None) -> str:
    """状态栏那一行。不加载模型，打开窗口不会卡。"""
    enabled = True if cfg is None else bool(cfg.get("vision_enabled", True))
    if not enabled:
        return "视觉模型：已关闭，只按规则分类"
    if cfg is not None:
        prov = str(cfg.get("vision_provider", "ollama") or "ollama").strip().lower()
        if prov == "openai_compat":
            model = cfg.get("vision_engine") or "未选模型"
            ok, why = openai_compat.ping(
                str(cfg.get("vision_base_url") or ""),
                str(cfg.get("vision_api_key") or ""),
                str(model),
            )
            return f"视觉模型：{model}　{why}"
        model = cfg.get("vision_engine") or DEFAULT_MODEL
        ok, why = ollama.ping(str(cfg.get("ollama_url") or "") or _url())
        return f"视觉模型：{model}　{why}"
    prov = _provider()
    model = str(_CONFIG.get("model") or "") or ("" if prov == "openai_compat" else DEFAULT_MODEL)
    ok, why = cuda_status()
    return f"视觉模型：{model or '未选模型'}　{why}"


_UPSERT = (
    "INSERT INTO labels(file_id,label,confidence,source,evidence,engine,updated_at) "
    "VALUES(?,?,?,?,?,?,?) ON CONFLICT(file_id) DO UPDATE SET "
    "label=excluded.label, confidence=excluded.confidence, "
    "evidence=excluded.evidence, engine=excluded.engine, "
    "updated_at=excluded.updated_at WHERE labels.source!='user'"
)


def correct_rules(db, engine_name: str = "rule",
                  on_progress=None, should_stop=None) -> dict:
    """只跑硬规则与模型依据自洽纠偏，不调用模型。用来快速纠正旧错标签。

    典型场景：
    1. 640×1136 的 PNG 截图被旧模型标成表情包；
    2. 视觉模型输出「界面有」但理由写明「手机实拍电脑屏幕」的屏摄照片被误判成截图。
    """
    from .analysis.classify import rule_label
    from .config import LABEL_SCREENSHOT, LABEL_SELF
    from .db import now_str

    progress = on_progress or (lambda d, t, n: None)
    stopped = should_stop or (lambda: False)
    allow_jpg_screen = engine_name in ("", "none", "rule", HEUR)
    rows = db.q(
        "SELECT f.*, l.label AS old_label, l.evidence AS old_evidence, l.engine AS old_engine "
        "FROM files f LEFT JOIN labels l ON l.file_id=f.id "
        "WHERE COALESCE(f.placed,0)=0 AND f.status='ok' AND f.kind='photo' "
        "AND (l.source IS NULL OR l.source!='user') ORDER BY f.id"
    )
    fixed = 0
    pending: list[tuple] = []
    for row in rows:
        if stopped():
            break
        rule = rule_label(row, allow_jpg_screen=allow_jpg_screen)
        if rule is not None and row["old_label"] != rule[0]:
            fixed += 1
            pending.append((row["id"], rule[0], rule[1], "engine", rule[2],
                            engine_name, now_str()))
        elif (
            row["old_label"] == LABEL_SCREENSHOT
            and vlm.is_screen_photo_evidence(row["old_evidence"] or "")
        ):
            fixed += 1
            pending.append((
                row["id"], LABEL_SELF, 0.85, "engine",
                vlm.reclassify_screen_photo_evidence(row["old_evidence"] or ""),
                row["old_engine"] or engine_name, now_str(),
            ))
        else:
            continue
        if len(pending) >= 200:
            db.xmany(_UPSERT, pending)
            pending.clear()
            progress(0, 0, f"规则校正 {fixed} 张")
    if pending:
        db.xmany(_UPSERT, pending)
    progress(0, 0, f"规则校正完成：{fixed} 张")
    return {"total": len(rows), "changed": fixed}


def reclassify_pending(db, engine, min_confidence: float = 0.75,
                       on_progress=None, should_stop=None,
                       limit: int = 0) -> dict:
    """先按硬规则校正所有旧结果，再重算待确认和低置信度的。

    关键：规则层不能只在新分类时跑。旧模型可能把屏幕截图错标成表情包，
    这里先把所有非用户结果过一遍 EXIF / 分辨率，命中就直接改，
    再对剩下的问模型。手动改过的一律跳过。
    """
    from .analysis.classify import decide_row
    from .db import now_str

    progress = on_progress or (lambda d, t, n: None)
    stopped = should_stop or (lambda: False)
    engine_name = getattr(engine, "name", "none")

    # 第一步：规则校正，不调用模型，几秒就能扫完
    rule_fixed = correct_rules(db, engine_name, progress, stopped)["changed"]

    # 第二步：剩下的待确认 / 低置信度交给模型
    rows = db.q(
        "SELECT f.*, l.confidence FROM files f JOIN labels l ON l.file_id=f.id "
        "WHERE l.source!='user' AND f.status='ok' AND f.kind='photo' "
        "AND COALESCE(f.placed,0)=0 "
        "AND (l.label='unconfirmed' OR l.confidence<?) "
        "ORDER BY f.id", (min_confidence,),
    )
    if limit:
        rows = rows[:limit]
    done = changed = consec_err = 0
    pending: list[tuple] = []
    for row in rows:
        if stopped():
            break
        done += 1
        if done % 10 == 0:
            progress(len(rows), len(rows) - done, "重算中")
        if engine is not None:
            engine.last_failed = False
        label, conf, why = decide_row(row, engine, True)
        row_engine = engine_name
        if engine is not None and getattr(engine, "last_failed", False):
            row_engine = "error"
            consec_err += 1
        else:
            consec_err = 0
        if label != "unconfirmed":
            changed += 1
        pending.append((row["id"], label, conf, "engine", why,
                        row_engine, now_str()))
        if len(pending) >= 200:
            db.xmany(_UPSERT, pending)
            pending.clear()
        if consec_err >= 3:
            break
    if pending:
        db.xmany(_UPSERT, pending)
    progress(0, 0, "重算结束")
    return {"total": done + rule_fixed,
            "changed": changed + rule_fixed,
            "rules": rule_fixed}
