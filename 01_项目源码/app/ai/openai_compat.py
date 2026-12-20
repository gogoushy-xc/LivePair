"""OpenAI 兼容多模态视觉模型客户端（仅标准库 urllib，零外部依赖）。

支持 LM Studio（/v1）、llama.cpp / llama-server（/v1）以及在线 OpenAI 兼容多模态 API。
绝不在异常消息、日志或返回值中回显明文 API Key。
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from . import ollama

TIMEOUT_PING = 8
TIMEOUT_ASK = 120


class OpenAICompatError(ollama.OllamaError):
    """OpenAI 兼容视觉接口调用失败（继承 OllamaError 以复用熔断与重试链路）。"""


def mask_api_key(api_key: str) -> str:
    """脱敏显示 API Key：<=8 位全星号，否则保留前 4 位与后 4 位。"""
    k = (api_key or "").strip()
    if not k:
        return ""
    if len(k) <= 8:
        return "*" * len(k)
    return f"{k[:4]}...{k[-4:]}"


def _sanitize(text: str, api_key: str = "") -> str:
    out = str(text or "")
    k = (api_key or "").strip()
    if k and k in out:
        out = out.replace(k, "***")
    return out


def _endpoint(base_url: str, suffix: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        err = OpenAICompatError("未配置视觉模型接口地址（Base URL）")
        err.fatal = True  # type: ignore[attr-defined]
        raise err
    if base.endswith("/chat/completions"):
        base = base[: -len("/chat/completions")].rstrip("/")
    parsed = urllib.parse.urlparse(base)
    if parsed.path in ("", "/"):
        base = f"{base}/v1"
    return f"{base}{suffix}"


def _headers(api_key: str = "") -> dict[str, str]:
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    k = (api_key or "").strip()
    if k:
        h["Authorization"] = f"Bearer {k}"
    return h


def _get(url: str, api_key: str, timeout: int) -> dict[str, Any]:
    req = urllib.request.Request(url, headers=_headers(api_key), method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _post(url: str, payload: dict[str, Any], api_key: str, timeout: int) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=_headers(api_key), method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _extract_model_ids(data: Any) -> list[str]:
    if not isinstance(data, dict):
        return []
    raw = data.get("data")
    if not isinstance(raw, list):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if mid and mid not in seen:
            seen.add(mid)
            out.append(mid)
    return sorted(out)


def models(base_url: str, api_key: str = "", timeout: int = TIMEOUT_PING) -> list[str]:
    """获取 OpenAI 兼容服务端返回的模型 ID 列表。"""
    if not (base_url or "").strip():
        return []
    try:
        url = _endpoint(base_url, "/models")
        data = _get(url, api_key, timeout)
        return _extract_model_ids(data)
    except Exception:
        return []


def ping(base_url: str, api_key: str = "", model: str = "", timeout: int = TIMEOUT_PING) -> tuple[bool, str]:
    """探测 OpenAI 兼容接口连通性。返回 (可用, 人话说明)。"""
    if not (base_url or "").strip():
        return False, "未配置视觉模型接口地址（Base URL）"
    try:
        url = _endpoint(base_url, "/models")
        data = _get(url, api_key, timeout)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return False, f"鉴权失败（HTTP {e.code}），请检查 API Key"
        if e.code == 404:
            return False, "接口路径不存在（HTTP 404），请检查 Base URL 是否包含 /v1"
        return False, f"视觉接口返回 HTTP {e.code}"
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", e)
        if isinstance(reason, socket.timeout):
            return False, "视觉接口响应超时"
        return False, f"无法连接视觉接口：{_sanitize(str(reason), api_key)}"
    except (socket.timeout, TimeoutError):
        return False, "视觉接口响应超时"
    except Exception as e:
        return False, f"连接视觉接口失败：{type(e).__name__}"

    names = _extract_model_ids(data)
    if not names:
        return True, "视觉接口已连通（未返回模型列表）"
    m = (model or "").strip()
    if m and m not in names:
        return True, f"视觉接口已连通，可用模型 {len(names)} 个"
    return True, f"视觉接口已连通，可用模型 {len(names)} 个"


def _extract_content(data: dict[str, Any]) -> str:
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    msg = (choices[0] or {}).get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for seg in content:
            if isinstance(seg, dict) and seg.get("type") == "text":
                parts.append(str(seg.get("text") or ""))
            elif isinstance(seg, str):
                parts.append(seg)
        return "".join(parts)
    return ""


def ask(
    model: str,
    prompt: str,
    images: list[str] | None = None,
    base_url: str = "",
    api_key: str = "",
    timeout: int = TIMEOUT_ASK,
    as_json: bool = True,
    max_tokens: int = 400,
    schema: dict | None = None,
) -> str:
    """调用 OpenAI 兼容 `/chat/completions` 发送图文请求并返回文本。

    若带 `response_format={"type": "json_object"}` 返回 HTTP 400，自动去掉该字段重试一次。
    401/403/404 标记 fatal=True 且绝不回显 API Key。
    """
    url = _endpoint(base_url, "/chat/completions")
    content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
    for b64 in images or []:
        content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
        })

    def _build_payload(with_response_format: bool) -> dict[str, Any]:
        p: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if with_response_format and as_json:
            p["response_format"] = {"type": "json_object"}
        return p

    def _call(with_response_format: bool) -> dict[str, Any]:
        try:
            return _post(url, _build_payload(with_response_format), api_key, timeout)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = _sanitize(e.read().decode("utf-8", "ignore")[:200], api_key)
            except Exception:
                pass
            if e.code == 400 and with_response_format and as_json:
                return _call(False)
            if e.code in (401, 403):
                err = OpenAICompatError(f"鉴权失败（HTTP {e.code}），请检查 API Key 是否正确")
                err.fatal = True  # type: ignore[attr-defined]
                raise err from e
            if e.code == 404:
                err = OpenAICompatError(f"接口或模型不存在（HTTP 404），请检查 Base URL 与模型名 {model}")
                err.fatal = True  # type: ignore[attr-defined]
                raise err from e
            err = OpenAICompatError(f"视觉接口返回 {e.code}：{detail}")
            if 400 <= e.code < 500:
                err.fatal = True  # type: ignore[attr-defined]
            raise err from e
        except (socket.timeout, TimeoutError) as e:
            raise OpenAICompatError("视觉接口推理超时，可能是图太大或服务繁忙") from e
        except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:
            reason = _sanitize(str(getattr(e, "reason", e)), api_key)
            raise OpenAICompatError(f"连不上视觉接口或响应损坏：{reason}") from e

    data = _call(as_json)
    text = _extract_content(data)
    if not text.strip():
        raise OpenAICompatError("模型返回了空内容")
    return text


def ask_json(
    model: str,
    prompt: str,
    images: list[str] | None = None,
    base_url: str = "",
    api_key: str = "",
    retry: int = 1,
    max_tokens: int = 400,
    schema: dict | None = None,
) -> dict[str, Any]:
    """发送图文请求并解析 JSON；4xx/鉴权等 fatal 错误不重试。"""
    last: Exception | None = None
    for _ in range(retry + 1):
        try:
            text = ask(
                model,
                prompt,
                images,
                base_url=base_url,
                api_key=api_key,
                as_json=True,
                max_tokens=max_tokens,
                schema=schema,
            )
            return ollama.parse_json(text)
        except ollama.OllamaError as e:
            last = e
            if getattr(e, "fatal", False):
                break
    raise last or OpenAICompatError("解析失败")
