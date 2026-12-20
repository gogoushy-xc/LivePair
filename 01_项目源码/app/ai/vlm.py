"""本地视觉模型：把一张图判成四类里的一类。

采用实测最优的 A2 方案（Ollama + qwen3.5:4b 默认推荐）：
- 长边缩放到 1024px，在一次解码内同时提取 64×64 像素统计特征（纯色占比、锐利边缘密度、色桶数），零额外磁盘读取；
- 英文核心判定指令与 PHOTO_SCHEMA 枚举严格对齐，明确区分「直接截屏」与「对着物理屏幕拍照的屏摄」；
- 实际推理启用 decisive=True（偏果断策略）压低待确认堆积；无配字影视动画截图保持保守落入待确认，不强行归类。
"""

from __future__ import annotations

import base64
import io
import re
from collections import Counter

from . import ollama, openai_compat

# 送进模型前先缩到这个尺寸。1024 长边足够看清状态栏、电脑窗口边框、聊天气泡和配字。
MAX_SIDE = 1024
JPEG_QUALITY = 85

# 英文结构化判定指令 + 对齐 PHOTO_SCHEMA 中文枚举（80 张基准实测 A2 方案）
PROMPT = """Classify this image strictly as JSON (no extra text):
{"ui": true/false, "caption": true/false, "kind": "随手拍照片|表情包梗图|海报广告|商品图|插画设计稿|影视动画截图|其他", "confident": true/false, "why": "short Chinese reason <=10 chars"}

Rules:
- ui=true ONLY for direct digital screenshots of a phone or computer screen (OS status bar, taskbar, app/web UI, chat bubbles, dialogs, terminal/code, cropped software window). If it is a camera photo taken OF a physical screen (visible bezel, glare, room background), set ui=false and kind="随手拍照片".
- caption=true ONLY for meme/reaction bold overlay text (NOT UI text, NOT poster typography, NOT movie subtitles).
- Real-world camera photos (street, food, pets, people, indoor, landscape) -> kind="随手拍照片".
- Reaction/joke templates or stickers -> kind="表情包梗图".
- Posters, flyers, product studio shots, digital art/wallpapers -> kind="海报广告" or "商品图" or "插画设计稿"."""


def _pixel_stats_hint(im) -> str:
    """在已解码的 RGB PIL Image 上顺手算 64×64 像素物理指纹，零额外读盘。"""
    try:
        small = im.resize((64, 64))
        px = list(small.getdata())
        if not px:
            return ""
        colors = Counter((r // 32, g // 32, b // 32) for r, g, b in px)
        top_share = colors.most_common(1)[0][1] / len(px)
        h_edges = sum(
            1 for y in range(64) for x in range(63)
            if abs(px[y * 64 + x][0] - px[y * 64 + x + 1][0])
            + abs(px[y * 64 + x][1] - px[y * 64 + x + 1][1])
            + abs(px[y * 64 + x][2] - px[y * 64 + x + 1][2]) > 90
        ) / (64 * 63)
        return (
            f"\n[Pixel stats: top_solid_color={top_share:.0%}, "
            f"sharp_edge_density={h_edges:.1%}, color_buckets={len(colors)}]"
        )
    except Exception:
        return ""


class VlmEngine:
    """和旧的视觉引擎保持同样的调用方式，外面不用改。"""

    def __init__(
        self,
        model: str,
        base_url: str = ollama.DEFAULT_URL,
        *,
        provider: str = "ollama",
        api_key: str = "",
        categories: list[dict] | None = None,
        use_dynamic_categories: bool = False,
    ):
        self.name = model
        self.model = model
        self.provider_kind = "openai_compat" if provider == "openai_compat" else "ollama"
        default_url = "" if self.provider_kind == "openai_compat" else ollama.DEFAULT_URL
        self.base_url = (base_url or default_url).rstrip("/")
        self._api_key = (api_key or "").strip()
        self.categories = list(categories) if categories else None
        self.use_dynamic_categories = bool(use_dynamic_categories and self.categories)
        self.provider = "OpenAI 兼容接口" if self.provider_kind == "openai_compat" else "Ollama"
        self.error = ""
        self.last_failed = False
        self.last_fatal = False
        self.ready = False

        if self.provider_kind == "openai_compat":
            if not self.base_url:
                self.error = "未配置视觉模型接口地址（Base URL）"
                return
            if not (model or "").strip():
                self.error = "未配置视觉模型名称"
                return
            ok, why = openai_compat.ping(self.base_url, self._api_key, model)
            if not ok:
                self.error = why
                return
            self.ready = True
            return

        ok, why = ollama.ping(self.base_url)
        if not ok:
            self.error = why
            return
        if not ollama.has_model(model, self.base_url):
            self.error = f"模型 {model} 没装，先跑 ollama pull {model}"
            return
        if ollama.model_supports_vision(model, self.base_url) is False:
            self.error = f"模型 {model} 不支持图片输入（缺少视觉组件 mmproj），请改选带视觉能力的模型"
            return
        self.ready = True

    def __repr__(self) -> str:
        return (
            f"VlmEngine(model={getattr(self, 'model', '')!r}, "
            f"provider={getattr(self, 'provider_kind', 'ollama')!r}, "
            f"base_url={getattr(self, 'base_url', '')!r}, "
            f"ready={getattr(self, 'ready', False)!r})"
        )

    # 兼容旧接口的两个属性
    @property
    def info(self):
        return self

    @property
    def kind(self) -> str:
        return getattr(self, "provider_kind", "ollama")

    def _image_and_hints(self, path: str) -> tuple[str, str]:
        """缩到 1024 长边、转 JPEG 再 base64，并同步提取 64×64 像素统计线索。"""
        from PIL import Image, ImageOps
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except Exception:
            pass
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            im = im.convert("RGB")
            hints = _pixel_stats_hint(im)
            w, h = im.size
            if max(w, h) > MAX_SIDE:
                scale = MAX_SIDE / max(w, h)
                im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))),
                               Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=JPEG_QUALITY)
        return base64.b64encode(buf.getvalue()).decode("ascii"), hints

    def _image(self, path: str) -> str:
        """兼容旧调用：仅返回 base64 字符串。"""
        b64, _hints = self._image_and_hints(path)
        return b64

    def prepare_image(self, path: str) -> tuple[str, str]:
        """提前从磁盘/NAS 读图并缩放编码为 (base64, pixel_hints)，供后台单线程预取流水线调用。"""
        return self._image_and_hints(path)

    def suggest(self, path: str, prepared_b64: str | tuple[str, str] | None = None) -> tuple[str, float, str]:
        """返回 (分类, 置信度, 依据)。判不准返回 unconfirmed。"""
        from ..config import LABEL_UNCONFIRMED

        if not self.ready:
            self.last_failed = True
            self.last_fatal = True
            return LABEL_UNCONFIRMED, 0.0, self.error or "视觉模型不可用"
        hints = ""
        if prepared_b64 is not None:
            if isinstance(prepared_b64, tuple):
                img, hints = prepared_b64[0], (prepared_b64[1] or "")
            else:
                img = prepared_b64
        else:
            try:
                img, hints = self._image_and_hints(path)
            except Exception as e:
                # 本地读图失败（如 RAW 或损坏图）不应计入 Ollama 服务熔断
                self.last_failed = False
                self.last_fatal = False
                return LABEL_UNCONFIRMED, 0.0, f"读图失败：{type(e).__name__}"
        use_dynamic = bool(getattr(self, "use_dynamic_categories", False))
        cats = getattr(self, "categories", None)
        provider_kind = getattr(self, "provider_kind", "ollama")
        api_key = getattr(self, "_api_key", "")
        if use_dynamic and cats:
            base_prompt, schema = build_dynamic_prompt_and_schema(cats)
        else:
            base_prompt, schema = PROMPT, PHOTO_SCHEMA
        try:
            prompt = base_prompt + hints if hints else base_prompt
            if provider_kind == "openai_compat":
                res = openai_compat.ask_json(
                    self.model,
                    prompt,
                    [img],
                    base_url=self.base_url,
                    api_key=api_key,
                    max_tokens=256,
                    retry=1,
                    schema=schema,
                )
            else:
                res = ollama.ask_json(
                    self.model,
                    prompt,
                    [img],
                    self.base_url,
                    num_predict=256,
                    retry=1,
                    schema=schema,
                )
            self.last_failed = False
            self.last_fatal = False
        except ollama.OllamaError as e:
            self.last_failed = True
            self.last_fatal = bool(getattr(e, "fatal", False))
            return LABEL_UNCONFIRMED, 0.0, str(e)

        if use_dynamic and cats:
            return decide_dynamic(res, cats, decisive=True)
        return decide(res, decisive=True)


PHOTO_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "ui": {"type": "boolean"},
        "caption": {"type": "boolean"},
        "kind": {
            "type": "string",
            "enum": ["表情包梗图", "随手拍照片", "海报广告", "商品图", "插画设计稿", "影视动画截图", "其他"],
        },
        "confident": {"type": "boolean"},
        "why": {"type": "string"},
    },
    "required": ["ui", "caption", "kind", "confident", "why"],
}


def _flag(v) -> bool:
    """模型有时给 true/false，有时给 1/0 或 "是"/"否"。"""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    return str(v).strip().lower() in ("true", "1", "yes", "是", "有")


_SCREEN_PHOTO_RE = re.compile(
    r"实拍|屏摄|拍电脑|拍屏幕|拍手机|物理屏幕|拍摄屏幕|拍摄电脑"
    r"|photo\s+of\s+(?:a\s+)?(?:physical\s+)?screen|camera\s+photo\s+of",
    re.IGNORECASE,
)


def is_screen_photo_why(why: str) -> bool:
    """模型理由明确指出是对着物理屏幕拍照（屏摄），而非系统直接截屏。"""
    if not why:
        return False
    return bool(_SCREEN_PHOTO_RE.search(why))


def is_screen_photo_evidence(evidence: str) -> bool:
    """识别旧库里「界面有」但理由写明屏摄实拍的自相矛盾模型依据。"""
    if not evidence or not evidence.startswith("界面有"):
        return False
    base = evidence.split("（模型")[0]
    parts = [p.strip() for p in base.split(" · ")]
    why = parts[3] if len(parts) > 3 else ""
    return is_screen_photo_why(why)


def reclassify_screen_photo_evidence(evidence: str) -> str:
    if "屏摄纠偏" in evidence:
        return evidence
    if "（模型判定）" in evidence:
        return evidence.replace("（模型判定）", "（模型判定·屏摄纠偏）")
    return f"{evidence}（模型判定·屏摄纠偏）"


def decide(res: dict, decisive: bool = False) -> tuple[str, float, str]:
    """三个答案组合成类别。

    这个映射是整条链路的判定核心，所以写在这里而不是散在提示词里，
    调的时候能一眼看到规则。decisive=True 时按「偏果断」策略减少待确认堆积。
    """
    from ..config import (LABEL_MEME, LABEL_SCREENSHOT, LABEL_SELF,
                          LABEL_UNCONFIRMED, LABEL_WEB)

    ui = _flag(res.get("ui"))
    caption = _flag(res.get("caption"))
    kind = str(res.get("kind") or "").strip()
    confident = _flag(res.get("confident"))
    why = str(res.get("why") or "").strip()

    parts = [f"界面{'有' if ui else '无'}", f"配字{'有' if caption else '无'}"]
    if kind:
        parts.append(kind)
    if why:
        parts.append(why[:20])
    evidence = " · ".join(parts)

    if ui:
        if is_screen_photo_why(why):
            return LABEL_SELF, 0.85, f"{evidence}（模型判定·屏摄纠偏）"
        return LABEL_SCREENSHOT, 0.9, f"{evidence}（模型判定）"
    if kind == "表情包梗图":
        if confident:
            return LABEL_MEME, 0.88, f"{evidence}（模型判定）"
        if decisive:
            return LABEL_MEME, 0.72, f"{evidence}（模型偏果断判定）"
    if caption and kind not in ("海报广告", "商品图", "影视动画截图", "随手拍照片", "插画设计稿"):
        return LABEL_MEME, 0.85, f"{evidence}（模型判定）"
    if "随手拍" in kind:
        if confident:
            return LABEL_SELF, 0.85, f"{evidence}（模型判定）"
        if decisive:
            return LABEL_SELF, 0.70, f"{evidence}（模型偏果断判定）"
    if kind in ("海报广告", "商品图", "插画设计稿"):
        if confident:
            return LABEL_WEB, 0.85, f"{evidence}（模型判定）"
        if decisive:
            return LABEL_WEB, 0.70, f"{evidence}（模型偏果断判定）"
    # 影视动画截图：不是界面也不是表情包，保持保守进待确认，不强行归类
    return LABEL_UNCONFIRMED, 0.0, f"{evidence}（模型没把握，留给人工）"


def build_dynamic_prompt_and_schema(categories: list[dict]) -> tuple[str, dict]:
    """根据用户启用的照片分类列表动态构造提示词与 JSON Schema。"""
    enabled = [c for c in (categories or []) if c.get("enabled", True)]
    if not enabled:
        enabled = list(categories or [])
    keys = [str(c["key"]) for c in enabled if c.get("key")]
    enum_vals = keys + ["unconfirmed"]

    lines = []
    for c in enabled:
        key = str(c.get("key") or "")
        name = str(c.get("name") or key)
        desc = str(c.get("prompt") or "").strip()
        if desc:
            lines.append(f'- "{key}" ({name}): {desc}')
        else:
            lines.append(f'- "{key}" ({name})')
    cat_block = "\n".join(lines)

    prompt = (
        "Classify this image strictly as JSON (no extra text):\n"
        '{"category": "' + "|".join(enum_vals) + '", "ui": true/false, "confident": true/false, '
        '"why": "short Chinese reason <=12 chars"}\n\n'
        "Available categories:\n"
        f"{cat_block}\n"
        '- "unconfirmed": uncertain or none of the above clearly fits.\n\n'
        "Rules:\n"
        "- Choose the single best matching category key from the list above.\n"
        "- ui=true ONLY for direct digital screenshots of a phone/computer screen "
        "(status bar, taskbar, app/web UI, chat bubbles, terminal/code). "
        "If it is a camera photo taken OF a physical screen (visible bezel, glare, room background), "
        "set ui=false and do NOT classify it as a digital screenshot.\n"
        "- If uncertain, set category=\"unconfirmed\" and confident=false."
    )

    schema: dict = {
        "type": "object",
        "properties": {
            "category": {"type": "string", "enum": enum_vals},
            "ui": {"type": "boolean"},
            "confident": {"type": "boolean"},
            "why": {"type": "string"},
        },
        "required": ["category", "ui", "confident", "why"],
    }
    return prompt, schema


def decide_dynamic(res: dict, categories: list[dict], decisive: bool = True) -> tuple[str, float, str]:
    """解析动态分类结果，并保留屏摄纠偏逻辑。"""
    from ..config import LABEL_SCREENSHOT, LABEL_SELF, LABEL_UNCONFIRMED

    enabled = [c for c in (categories or []) if c.get("enabled", True)]
    enabled_map = {str(c["key"]): c for c in enabled if c.get("key")}
    name_to_key = {str(c.get("name") or "").strip(): str(c["key"]) for c in enabled if c.get("key")}

    raw_cat = str(res.get("category") or "").strip()
    if raw_cat not in enabled_map and raw_cat in name_to_key:
        raw_cat = name_to_key[raw_cat]

    ui = _flag(res.get("ui"))
    confident = _flag(res.get("confident"))
    why = str(res.get("why") or "").strip()

    cat_name = enabled_map[raw_cat]["name"] if raw_cat in enabled_map else raw_cat
    parts = [f"界面{'有' if ui else '无'}"]
    if cat_name and raw_cat != LABEL_UNCONFIRMED:
        parts.append(cat_name)
    if why:
        parts.append(why[:20])
    evidence = " · ".join(parts)

    # 屏摄纠偏：模型若将对着物理屏幕拍照误判为截图或标了界面有，强制纠偏
    if (ui or raw_cat == LABEL_SCREENSHOT) and is_screen_photo_why(why):
        if LABEL_SELF in enabled_map:
            return LABEL_SELF, 0.85, f"{evidence}（模型判定·屏摄纠偏）"
        return LABEL_UNCONFIRMED, 0.0, f"{evidence}（模型判定·屏摄纠偏）"

    if raw_cat in enabled_map:
        if confident:
            return raw_cat, 0.88, f"{evidence}（模型判定）"
        if decisive:
            return raw_cat, 0.72, f"{evidence}（模型偏果断判定）"

    return LABEL_UNCONFIRMED, 0.0, f"{evidence}（模型没把握，留给人工）"


def warmup(model: str, base_url: str = ollama.DEFAULT_URL) -> str:
    """先发一张小图，把模型加载进显存。

    第一次调用要 5-10 秒，不预热的话第一张会被误判成超时。
    """
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), "white").save(buf, "JPEG")
    img = base64.b64encode(buf.getvalue()).decode("ascii")
    try:
        ollama.ask(model, "只输出 {}", [img], base_url, timeout=180)
        return ""
    except ollama.OllamaError as e:
        return str(e)


if __name__ == "__main__":
    import sys
    path = sys.argv[1] if len(sys.argv) > 1 else ""
    eng = VlmEngine(ollama.DEFAULT_MODEL)
    print("ready:", eng.ready, "| error:", eng.error)
    if path and eng.ready:
        print(eng.suggest(path))
