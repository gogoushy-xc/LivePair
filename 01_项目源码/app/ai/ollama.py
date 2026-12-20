"""本地 Ollama 客户端：检测服务、发图、解析结构化结果。

为什么用 Ollama 而不是把模型打进绿色目录：
- 它自带 CUDA 运行库，我们不用再带 2 GB 的 cuDNN / cuBLAS；
- 模型下载、显存调度、崩溃重启都归它管；
- 走标准 HTTP，换模型只改一个名字。

代价是多一个外部依赖。所以这里的每个失败都要能说清原因，
不能静默退回「全部待确认」让用户以为软件坏了。
"""

from __future__ import annotations

import base64
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen3.5:4b"

# 单张图的推理时间：8B 量化模型在 4060 Ti 上约 1-2 秒，
# 但首次加载要 5-10 秒，高分辨率图更久，所以给足超时。
TIMEOUT_ASK = 120
TIMEOUT_PING = 4

_CAP_LOCK = threading.Lock()
_VISION_CAP_CACHE: dict[tuple[str, str], tuple[float, bool | None]] = {}
_PREFILL_NO_THINK_MODELS: set[str] = set()


class OllamaError(RuntimeError):
    """带人话原因的失败，界面可以直接显示。"""


def _post(url: str, payload: dict, timeout: int) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get(url: str, timeout: int) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ping(base: str = DEFAULT_URL) -> tuple[bool, str]:
    """服务在不在。返回 (可用, 人话说明)。"""
    base = (base or DEFAULT_URL).rstrip("/")
    try:
        data = _get(f"{base}/api/tags", TIMEOUT_PING)
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, socket.timeout):
            return False, "Ollama 响应超时，可能正在加载模型"
        return False, "没连上 Ollama，先确认它已启动（任务栏托盘里有羊驼图标）"
    except (socket.timeout, TimeoutError):
        return False, "Ollama 响应超时"
    except Exception as e:
        return False, f"连不上 Ollama：{type(e).__name__}"
    names = [m.get("name", "") for m in data.get("models", [])]
    if not names:
        return True, "Ollama 已启动，但一个模型都没装"
    return True, f"Ollama 已启动，可用模型 {len(names)} 个"


def models(base: str = DEFAULT_URL) -> list[str]:
    """装了哪些模型。视觉模型和纯文本模型都在里面，调用方按需过滤。"""
    try:
        data = _get(f"{(base or DEFAULT_URL).rstrip('/')}/api/tags", TIMEOUT_PING)
    except Exception:
        return []
    return sorted(m.get("name", "") for m in data.get("models", []) if m.get("name"))


def model_supports_vision(model: str, base: str = DEFAULT_URL) -> bool | None:
    """查询 Ollama `/api/show` 确认模型是否带 vision 能力。

    返回 True（支持图片）/ False（明确不支持图片）/ None（老版 Ollama 或无法查询，按未知放行）。
    """
    m = (model or "").strip()
    if not m:
        return None
    b = (base or DEFAULT_URL).rstrip("/")
    key = (b, m)
    now = time.time()
    with _CAP_LOCK:
        cached = _VISION_CAP_CACHE.get(key)
        if cached and now - cached[0] < 60.0:
            return cached[1]
    res: bool | None = None
    try:
        data = _post(f"{b}/api/show", {"name": m}, 3)
        caps = data.get("capabilities")
        if isinstance(caps, list) and caps:
            res = "vision" in [str(c).strip().lower() for c in caps]
    except Exception:
        res = None
    with _CAP_LOCK:
        _VISION_CAP_CACHE[key] = (now, res)
    return res


def filter_vision_models(names: list[str], base: str = DEFAULT_URL) -> list[str]:
    """剔除明确不支持图片输入的纯文本模型（如缺少 mmproj 的纯文本模型）。"""
    out: list[str] = []
    for n in names:
        if model_supports_vision(n, base) is False:
            continue
        out.append(n)
    return out


def unload_other_models(keep_model: str, base: str = DEFAULT_URL) -> None:
    """切模型前顺手卸载显存里驻留的其他模型，避免多模型并存撑爆显存。"""
    b = (base or DEFAULT_URL).rstrip("/")
    keep = (keep_model or "").strip()
    keep_set = {keep, f"{keep}:latest"} if keep and ":" not in keep else {keep}
    try:
        ps = _get(f"{b}/api/ps", 2)
    except Exception:
        return
    for item in ps.get("models") or []:
        name = str(item.get("name") or item.get("model") or "").strip()
        if not name or name in keep_set:
            continue
        try:
            _post(f"{b}/api/generate", {"model": name, "keep_alive": 0}, 3)
        except Exception:
            pass


def has_model(model: str, base: str = DEFAULT_URL) -> bool:
    installed = models(base)
    if model in installed:
        return True
    if ":" not in model and f"{model}:latest" in installed:
        return True
    return False


def encode_image(path: str | Path) -> str:
    """图片转 base64。Ollama 的 images 字段收 base64 字符串。"""
    data = Path(path).read_bytes()
    if len(data) > 30 * 1024 * 1024:
        raise OllamaError("图片超过 30 MB，跳过")
    return base64.b64encode(data).decode("ascii")


def ask(model: str, prompt: str, images: list[str] | None = None,
        base: str = DEFAULT_URL, timeout: int = TIMEOUT_ASK,
        as_json: bool = True, num_predict: int = 400,
        think: bool = False, schema: dict | None = None) -> str:
    """发一次对话，返回原始文本。

    as_json=True 时让 Ollama 强制输出 JSON（它的 format 参数走 grammar 约束，
    比在提示词里求它「只输出 JSON」靠谱得多）。
    """
    url = f"{(base or DEFAULT_URL).rstrip('/')}/api/chat"

    def _build_payload(prefill_no_think: bool) -> dict:
        msgs: list[dict] = [{"role": "user", "content": prompt, "images": images or []}]
        if prefill_no_think:
            msgs.append({"role": "assistant", "content": "<think>\n</think>\n"})
        p: dict = {
            "model": model,
            "messages": msgs,
            "stream": False,
            "options": {"temperature": 0, "top_k": 1, "num_predict": num_predict},
        }
        # Qwen3 系列默认先「思考」再回答。思考会吃掉 num_predict 的额度，
        # 额度不够时正文直接是空的。分类这种任务不需要思考，关掉还能快一倍。
        if not think:
            p["think"] = False
        if schema is not None:
            p["format"] = schema
        elif as_json:
            p["format"] = "json"
        return p

    def _call(prefill_no_think: bool) -> dict:
        try:
            return _post(url, _build_payload(prefill_no_think), timeout)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "ignore")[:200]
            except Exception:
                pass
            if e.code == 404:
                err = OllamaError(f"模型 {model} 没装，先跑 ollama pull {model}")
                err.fatal = True  # type: ignore[attr-defined]
                raise err from e
            dlow = detail.lower()
            if "image input is not supported" in dlow or "mmproj" in dlow:
                err = OllamaError(f"模型 {model} 不支持图片输入（缺少视觉组件 mmproj），请改选带视觉能力的模型")
                err.fatal = True  # type: ignore[attr-defined]
                raise err from e
            err = OllamaError(f"Ollama 返回 {e.code}：{detail}")
            if 400 <= e.code < 500:
                err.fatal = True  # type: ignore[attr-defined]
            raise err from e
        except (socket.timeout, TimeoutError) as e:
            raise OllamaError("推理超时，可能是图太大或模型正在加载") from e
        except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:
            raise OllamaError(f"连不上 Ollama 或响应损坏：{getattr(e, 'reason', e)}") from e

    with _CAP_LOCK:
        use_prefill = (not think) and (model in _PREFILL_NO_THINK_MODELS)
    data = _call(use_prefill)
    message = data.get("message") or {}
    msg = message.get("content") or ""
    if not msg.strip():
        thinking = message.get("thinking") or ""
        # 少数模型（如 qwen3-vl:8b 的旧 GGUF 模板）会忽略 think=False，把全部额度烧在 thinking 里导致 content 为空；
        # 检测到后自动记住该模型并用空 <think> 前缀重发一次跳过思考。
        if not think and thinking.strip() and not use_prefill:
            with _CAP_LOCK:
                _PREFILL_NO_THINK_MODELS.add(model)
            data = _call(True)
            message = data.get("message") or {}
            msg = message.get("content") or ""
            if msg.strip():
                return msg
        if thinking.strip():
            raise OllamaError("模型仅输出了思考过程未返回结果（已达长度上限）")
        raise OllamaError("模型返回了空内容")
    return msg


_JSON_BLOCK = re.compile(r"\{.*\}", re.S)


def parse_json(text: str) -> dict:
    """从模型输出里挖出一个 JSON 对象。

    format=json 大多数时候是干净的，但偶发会包一层 ``` 或前后加一句话，
    所以先直接 loads，失败再截第一个 { 到最后一个 }。
    """
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text).strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    dec = json.JSONDecoder()
    idx = text.find("{")
    while idx != -1:
        try:
            obj, _end = dec.raw_decode(text, idx)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        idx = text.find("{", idx + 1)
    raise OllamaError(f"模型输出不是 JSON：{text[:80]}")


def ask_json(model: str, prompt: str, images: list[str] | None = None,
             base: str = DEFAULT_URL, retry: int = 1,
             num_predict: int = 400, schema: dict | None = None) -> dict:
    """要一个 JSON 对象回来，解析失败重试一次；4xx 等不可恢复错误直接返回。"""
    last: Exception | None = None
    for _ in range(retry + 1):
        try:
            text = ask(model, prompt, images, base, num_predict=num_predict, schema=schema)
            return parse_json(text)
        except OllamaError as e:
            last = e
            if getattr(e, "fatal", False):
                break
    raise last or OllamaError("解析失败")
