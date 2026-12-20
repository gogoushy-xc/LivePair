"""用户配置：来源文件夹（含硬盘类型）、整理目标、目录结构、命名模板。

来源文件夹的硬盘类型影响扫描调度：机械盘串行读，固态盘并发读。
网络映射盘一律按机械处理，并发只会更慢。
"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import threading
from pathlib import Path
from typing import Any

from .paths import config_path, norm
from .version import DEFAULT_VISION_ENGINE

LABEL_LIVE = "live"
LABEL_SELF = "selfshot"
LABEL_SCREENSHOT = "screenshot"
LABEL_MEME = "meme"
LABEL_WEB = "web"
LABEL_UNCONFIRMED = "unconfirmed"

LABEL_ORDER = [LABEL_LIVE, LABEL_SELF, LABEL_SCREENSHOT, LABEL_MEME, LABEL_WEB, LABEL_UNCONFIRMED]
BUILTIN_PHOTO_KEYS = (LABEL_SELF, LABEL_SCREENSHOT, LABEL_MEME, LABEL_WEB)

# 视频独立四类。内部键不变，显示名和目录名走下面两张表。
LABEL_VIDEO_SHOT = "video_shot"
LABEL_VIDEO_SCREEN = "video_screen"
LABEL_VIDEO_SHORT = "video_short"
LABEL_VIDEO_OTHER = "video_other"
VIDEO_LABEL_ORDER = [LABEL_VIDEO_SHOT, LABEL_VIDEO_SCREEN,
                     LABEL_VIDEO_SHORT, LABEL_VIDEO_OTHER]
VIDEO_LABEL_NAMES = {
    LABEL_VIDEO_SHOT: "拍摄视频",
    LABEL_VIDEO_SCREEN: "录屏",
    LABEL_VIDEO_SHORT: "短视频",
    LABEL_VIDEO_OTHER: "其他视频",
}

DEFAULT_LABEL_DIRS = {
    LABEL_LIVE: "实况",
    LABEL_SELF: "拍摄文件",
    LABEL_SCREENSHOT: "截图",
    LABEL_MEME: "表情包",
    LABEL_WEB: "网图",
}

# 目录结构：year 按年分，flat 平铺
DEFAULT_STRUCTURE = {
    LABEL_LIVE: "year",
    LABEL_SELF: "year",
    LABEL_SCREENSHOT: "flat",
    LABEL_MEME: "flat",
    LABEL_WEB: "flat",
}

STRUCTURE_NAMES = {"year": "按年分", "flat": "全部放一起"}

DEFAULT_PHOTO_CATEGORIES: list[dict[str, Any]] = [
    {
        "key": LABEL_SELF,
        "name": "拍摄文件",
        "prompt": "现实世界实拍照片（人物、风景、美食、宠物、日常随手拍、对着物理屏幕拍照）",
        "color": "#22c55e",
        "structure": "year",
        "builtin": True,
        "enabled": True,
    },
    {
        "key": LABEL_SCREENSHOT,
        "name": "截图",
        "prompt": "手机或电脑系统直接截屏（状态栏、任务栏、App/网页界面、聊天气泡、代码终端）",
        "color": "#3b82f6",
        "structure": "flat",
        "builtin": True,
        "enabled": True,
    },
    {
        "key": LABEL_MEME,
        "name": "表情包",
        "prompt": "表情包、梗图、搞笑配字反应图、聊天贴纸",
        "color": "#f59e0b",
        "structure": "flat",
        "builtin": True,
        "enabled": True,
    },
    {
        "key": LABEL_WEB,
        "name": "网图",
        "prompt": "海报广告、商品棚拍图、插画设计稿、壁纸、网络保存素材图",
        "color": "#a855f7",
        "structure": "flat",
        "builtin": True,
        "enabled": True,
    },
]

_DEFAULT_PHOTO_CAT_MAP: dict[str, dict[str, Any]] = {
    c["key"]: c for c in DEFAULT_PHOTO_CATEGORIES
}

_CUSTOM_CATEGORY_COLORS = (
    "#06b6d4", "#ec4899", "#8b5cf6", "#14b8a6",
    "#f97316", "#6366f1", "#84cc16", "#ef4444",
)

_ILLEGAL_DIR_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

DEFAULTS: dict[str, Any] = {
    "sources": [],
    "target": "",
    "label_dirs": dict(DEFAULT_LABEL_DIRS),
    "structure": dict(DEFAULT_STRUCTURE),
    "photo_categories": copy.deepcopy(DEFAULT_PHOTO_CATEGORIES),
    "template_live": "LP_{拍摄时间}_{拍摄设备}",
    "template_other": "{分类}_{拍摄时间}_{拍摄设备}_{创建时间}",
    "staging_dir": "",
    # recycle 移进回收站 | stage 移进暂存 | delete 永久删除
    "dup_action": "recycle",
    "parallel_ssd": 4,
    "vision_provider": "ollama",
    "vision_base_url": "",
    "vision_api_key": "",
    "vision_engine": DEFAULT_VISION_ENGINE,
    "vision_model": "",
    "vision_enabled": True,       # 视觉模型总开关
    "ollama_url": "http://127.0.0.1:11434",
    "skip_system_dirs": True,
    "window": {"w": 1360, "h": 880},
    "last_page": 0,
}

SYSTEM_DIR_NAMES = {
    "$recycle.bin", "system volume information", "recycler",
    "windows", "program files", "program files (x86)", "programdata",
    "node_modules", "__pycache__", ".git", ".svn",
    "$windows.~bt", "$windows.~ws", "recovery", "perflogs",
    "appdata", "temp", "tmp",
}


class Config:
    def __init__(self, path: Path | None = None):
        self._path = path or config_path()
        self._lock = threading.RLock()
        self._data = copy.deepcopy(DEFAULTS)
        self.load()

    @property
    def path(self) -> Path:
        return self._path

    def reset(self) -> None:
        """恢复为全新默认配置并落盘（不碰任何照片/视频原文件）。"""
        with self._lock:
            self._data = copy.deepcopy(DEFAULTS)
        self.save()

    # ---------- 读写 ----------
    def load(self) -> None:
        with self._lock:
            raw: dict[str, Any] = {}
            try:
                if self._path.exists():
                    loaded = json.loads(self._path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        raw = loaded
            except Exception:
                # 配置坏了不能让软件打不开，备份坏文件用默认值
                try:
                    os.replace(self._path, self._path.with_suffix(".bad.json"))
                except OSError:
                    pass
                raw = {}

            merged = copy.deepcopy(DEFAULTS)
            for k in DEFAULTS:
                if k in raw:
                    merged[k] = raw[k]
            if "web_cols_photos" in raw and isinstance(raw["web_cols_photos"], list):
                merged["web_cols_photos"] = [str(x) for x in raw["web_cols_photos"]]
            merged["sources"] = self._normalize_sources(raw.get("sources"))
            old_self = (raw.get("label_dirs") or {}).get(LABEL_SELF)
            merged["label_dirs"] = {**DEFAULT_LABEL_DIRS, **(raw.get("label_dirs") or {})}
            if merged["label_dirs"].get(LABEL_SELF) == "自己拍的":
                merged["label_dirs"][LABEL_SELF] = "拍摄文件"
            merged["structure"] = {**DEFAULT_STRUCTURE, **(raw.get("structure") or {})}
            prov = str(merged.get("vision_provider") or "ollama").strip().lower()
            merged["vision_provider"] = "openai_compat" if prov == "openai_compat" else "ollama"
            merged["vision_base_url"] = str(merged.get("vision_base_url") or "").strip()
            merged["vision_api_key"] = str(merged.get("vision_api_key") or "").strip()
            cats = self._normalize_photo_categories(
                raw.get("photo_categories"),
                merged["label_dirs"],
                merged["structure"],
            )
            merged["photo_categories"] = cats
            for c in cats:
                merged["label_dirs"][c["key"]] = c["name"]
                merged["structure"][c["key"]] = c["structure"]
            self._data = merged
            if old_self == "自己拍的":
                try:
                    self.save()
                except OSError:
                    pass

    @staticmethod
    def _normalize_photo_categories(
        raw_cats: Any,
        label_dirs: dict[str, str],
        structure: dict[str, str],
    ) -> list[dict[str, Any]]:
        """规范化照片分类列表：兼容旧配置迁移、保证内置 4 类存在且至少启用 1 类。"""
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        if isinstance(raw_cats, list) and raw_cats:
            for idx, item in enumerate(raw_cats):
                if not isinstance(item, dict):
                    continue
                key = str(item.get("key") or "").strip()
                if not key or key in seen or key in (LABEL_LIVE, LABEL_UNCONFIRMED):
                    continue
                is_builtin = key in BUILTIN_PHOTO_KEYS
                default_item = _DEFAULT_PHOTO_CAT_MAP.get(key)
                raw_name = str(item.get("name") or "").strip()
                if is_builtin and raw_name == "自己拍的" and key == LABEL_SELF:
                    raw_name = "拍摄文件"
                if not raw_name:
                    raw_name = (
                        label_dirs.get(key)
                        or (default_item["name"] if default_item else key)
                    )
                prompt = str(
                    item.get("prompt")
                    if item.get("prompt") is not None
                    else (default_item["prompt"] if default_item else "")
                ).strip()
                color = str(item.get("color") or "").strip() or (
                    default_item["color"]
                    if default_item
                    else _CUSTOM_CATEGORY_COLORS[idx % len(_CUSTOM_CATEGORY_COLORS)]
                )
                raw_st = item.get("structure") or structure.get(key) or (
                    default_item["structure"] if default_item else "year"
                )
                st = "year" if raw_st == "year" else "flat"
                enabled = bool(item.get("enabled", True))
                out.append({
                    "key": key,
                    "name": raw_name,
                    "prompt": prompt,
                    "color": color,
                    "structure": st,
                    "builtin": is_builtin,
                    "enabled": enabled,
                })
                seen.add(key)
        for bk in BUILTIN_PHOTO_KEYS:
            if bk not in seen:
                d = _DEFAULT_PHOTO_CAT_MAP[bk]
                name = str(label_dirs.get(bk) or d["name"]).strip() or d["name"]
                if bk == LABEL_SELF and name == "自己拍的":
                    name = "拍摄文件"
                st = "year" if (structure.get(bk) or d["structure"]) == "year" else "flat"
                out.append({
                    "key": bk,
                    "name": name,
                    "prompt": d["prompt"],
                    "color": d["color"],
                    "structure": st,
                    "builtin": True,
                    "enabled": True,
                })
                seen.add(bk)
        if not any(c.get("enabled", True) for c in out):
            for c in out:
                if c["key"] == LABEL_SELF:
                    c["enabled"] = True
                    break
            else:
                out[0]["enabled"] = True
        return out

    @staticmethod
    def _normalize_sources(raw: Any) -> list[dict]:
        """兼容旧格式：字符串数组一律按机械盘处理。"""
        out: list[dict] = []
        if not isinstance(raw, list):
            return out
        for item in raw:
            if isinstance(item, str) and item.strip():
                out.append({"path": norm(item), "disk": "hdd"})
            elif isinstance(item, dict) and item.get("path"):
                out.append({
                    "path": norm(item["path"]),
                    "disk": "ssd" if item.get("disk") == "ssd" else "hdd",
                })
        return out

    def save(self) -> None:
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self._path)

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self._data.get(key, DEFAULTS.get(key, default))

    def set(self, key: str, value: Any, save: bool = True) -> None:
        with self._lock:
            self._data[key] = value
        if save:
            self.save()

    # ---------- 来源 ----------
    @property
    def sources(self) -> list[dict]:
        with self._lock:
            return [dict(s) for s in self._data.get("sources") or []]

    def add_source(self, path: str, disk: str = "hdd") -> bool:
        p = norm(path)
        p_key = os.path.normcase(p)
        with self._lock:
            lst = list(self._data.get("sources") or [])
            if any(os.path.normcase(x["path"]) == p_key for x in lst):
                return False
            lst.append({"path": p, "disk": "ssd" if disk == "ssd" else "hdd"})
            self._data["sources"] = lst
        self.save()
        return True

    def remove_source(self, path: str) -> None:
        p_key = os.path.normcase(norm(path))
        with self._lock:
            self._data["sources"] = [
                s for s in (self._data.get("sources") or [])
                if os.path.normcase(s["path"]) != p_key
            ]
        self.save()

    def set_source_disk(self, path: str, disk: str) -> None:
        p_key = os.path.normcase(norm(path))
        with self._lock:
            for s in self._data.get("sources") or []:
                if os.path.normcase(s["path"]) == p_key:
                    s["disk"] = "ssd" if disk == "ssd" else "hdd"
        self.save()

    # ---------- 目标与暂存 ----------
    @property
    def target(self) -> str:
        with self._lock:
            return self._data.get("target") or ""

    def set_target(self, path: str) -> None:
        self.set("target", norm(path) if path else "")

    @property
    def staging_dir(self) -> str:
        with self._lock:
            s = self._data.get("staging_dir") or ""
            if s:
                return norm(s)
            t = self._data.get("target") or ""
            return norm(os.path.join(t, "暂存")) if t else ""

    def set_staging_dir(self, path: str) -> None:
        self.set("staging_dir", norm(path) if path else "")

    # ---------- 标签与目录结构 ----------
    @property
    def label_dirs(self) -> dict[str, str]:
        with self._lock:
            return dict(self._data.get("label_dirs") or DEFAULT_LABEL_DIRS)

    def set_label_dir(self, label: str, dirname: str) -> None:
        from . import naming
        raw = (dirname or "").strip().replace("/", "_").replace("\\", "_")
        raw = raw.replace("..", "_")
        clean = naming.safe_filename(raw, "") if raw else ""
        with self._lock:
            dirs = dict(self._data.get("label_dirs") or DEFAULT_LABEL_DIRS)
            final_name = clean or DEFAULT_LABEL_DIRS.get(label, label)
            dirs[label] = final_name
            self._data["label_dirs"] = dirs
            for c in self._data.get("photo_categories") or []:
                if c.get("key") == label:
                    c["name"] = final_name
                    break
        self.save()

    @property
    def structure(self) -> dict[str, str]:
        with self._lock:
            return dict(self._data.get("structure") or DEFAULT_STRUCTURE)

    def set_structure(self, label: str, mode: str) -> None:
        final_mode = "year" if mode == "year" else "flat"
        with self._lock:
            st = dict(self._data.get("structure") or DEFAULT_STRUCTURE)
            st[label] = final_mode
            self._data["structure"] = st
            for c in self._data.get("photo_categories") or []:
                if c.get("key") == label:
                    c["structure"] = final_mode
                    break
        self.save()

    # ---------- 照片分类（v4 自定义分类） ----------
    @staticmethod
    def _validate_category_name(name: str) -> str:
        clean = (name or "").strip()
        if not clean:
            raise ValueError("分类名称不能为空")
        if len(clean) > 32:
            raise ValueError("分类名称不能超过 32 个字符")
        if clean in (".", "..") or ".." in clean or _ILLEGAL_DIR_CHARS_RE.search(clean):
            raise ValueError("分类名称不能包含非法路径字符（<>:\"/\\|?* 或 ..）")
        if clean.endswith(".") or clean.endswith(" "):
            raise ValueError("分类名称不能以句点结尾")
        return clean

    @property
    def photo_categories(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._data.get("photo_categories") or DEFAULT_PHOTO_CATEGORIES)

    def enabled_photo_categories(self) -> list[dict[str, Any]]:
        return [c for c in self.photo_categories if c.get("enabled", True)]

    def photo_category_keys(self, include_disabled: bool = True) -> list[str]:
        return [
            c["key"] for c in self.photo_categories
            if include_disabled or c.get("enabled", True)
        ]

    def photo_label_names(self) -> dict[str, str]:
        with self._lock:
            dirs = self._data.get("label_dirs") or DEFAULT_LABEL_DIRS
            out = {LABEL_LIVE: dirs.get(LABEL_LIVE, "实况")}
            for c in self._data.get("photo_categories") or DEFAULT_PHOTO_CATEGORIES:
                out[c["key"]] = c["name"]
            out[LABEL_UNCONFIRMED] = "待确认"
            return out

    def has_custom_photo_categories(self) -> bool:
        cats = self.photo_categories
        if len(cats) != len(BUILTIN_PHOTO_KEYS):
            return True
        for c in cats:
            k = c.get("key")
            if k not in _DEFAULT_PHOTO_CAT_MAP:
                return True
            if not c.get("enabled", True):
                return True
            if (c.get("prompt") or "").strip() != _DEFAULT_PHOTO_CAT_MAP[k]["prompt"]:
                return True
        return False

    def add_photo_category(
        self,
        name: str,
        prompt: str = "",
        structure: str = "year",
        color: str = "",
    ) -> dict[str, Any]:
        clean_name = self._validate_category_name(name)
        st = "year" if structure == "year" else "flat"
        with self._lock:
            cats = copy.deepcopy(self._data.get("photo_categories") or DEFAULT_PHOTO_CATEGORIES)
            existing_names = {c["name"].casefold() for c in cats}
            existing_names.add(str((self._data.get("label_dirs") or {}).get(LABEL_LIVE, "实况")).casefold())
            existing_names.add("待确认")
            if clean_name.casefold() in existing_names:
                raise ValueError(f"分类名称「{clean_name}」已存在")
            existing_keys = {c["key"] for c in cats}
            key = f"custom_{secrets.token_hex(3)}"
            while key in existing_keys:
                key = f"custom_{secrets.token_hex(3)}"
            picked_color = (color or "").strip() or _CUSTOM_CATEGORY_COLORS[len(cats) % len(_CUSTOM_CATEGORY_COLORS)]
            item: dict[str, Any] = {
                "key": key,
                "name": clean_name,
                "prompt": (prompt or "").strip(),
                "color": picked_color,
                "structure": st,
                "builtin": False,
                "enabled": True,
            }
            cats.append(item)
            self._data["photo_categories"] = cats
            dirs = dict(self._data.get("label_dirs") or DEFAULT_LABEL_DIRS)
            dirs[key] = clean_name
            self._data["label_dirs"] = dirs
            sts = dict(self._data.get("structure") or DEFAULT_STRUCTURE)
            sts[key] = st
            self._data["structure"] = sts
        self.save()
        return copy.deepcopy(item)

    def update_photo_category(
        self,
        key: str,
        *,
        name: str | None = None,
        prompt: str | None = None,
        structure: str | None = None,
        color: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        k = (key or "").strip()
        with self._lock:
            cats = copy.deepcopy(self._data.get("photo_categories") or DEFAULT_PHOTO_CATEGORIES)
            target = next((c for c in cats if c["key"] == k), None)
            if target is None:
                raise ValueError(f"分类不存在：{k}")
            if name is not None:
                clean_name = self._validate_category_name(name)
                other_names = {c["name"].casefold() for c in cats if c["key"] != k}
                other_names.add(str((self._data.get("label_dirs") or {}).get(LABEL_LIVE, "实况")).casefold())
                other_names.add("待确认")
                if clean_name.casefold() in other_names:
                    raise ValueError(f"分类名称「{clean_name}」已存在")
                target["name"] = clean_name
            if prompt is not None:
                target["prompt"] = str(prompt).strip()
            if structure is not None:
                target["structure"] = "year" if structure == "year" else "flat"
            if color is not None:
                c_val = str(color).strip()
                if c_val:
                    target["color"] = c_val
            if enabled is not None:
                want = bool(enabled)
                if not want:
                    other_enabled = sum(1 for c in cats if c["key"] != k and c.get("enabled", True))
                    if other_enabled < 1:
                        raise ValueError("至少保留 1 个启用的照片分类")
                target["enabled"] = want
            self._data["photo_categories"] = cats
            dirs = dict(self._data.get("label_dirs") or DEFAULT_LABEL_DIRS)
            dirs[k] = target["name"]
            self._data["label_dirs"] = dirs
            sts = dict(self._data.get("structure") or DEFAULT_STRUCTURE)
            sts[k] = target["structure"]
            self._data["structure"] = sts
        self.save()
        return copy.deepcopy(target)

    def delete_photo_category(self, key: str) -> dict[str, Any]:
        k = (key or "").strip()
        if k in BUILTIN_PHOTO_KEYS:
            raise ValueError("内置分类不支持删除，可以改名或停用")
        with self._lock:
            cats = copy.deepcopy(self._data.get("photo_categories") or DEFAULT_PHOTO_CATEGORIES)
            target = next((c for c in cats if c["key"] == k), None)
            if target is None:
                raise ValueError(f"分类不存在：{k}")
            remaining = [c for c in cats if c["key"] != k]
            if not any(c.get("enabled", True) for c in remaining):
                raise ValueError("至少保留 1 个启用的照片分类")
            self._data["photo_categories"] = remaining
            dirs = dict(self._data.get("label_dirs") or DEFAULT_LABEL_DIRS)
            dirs.pop(k, None)
            self._data["label_dirs"] = dirs
            sts = dict(self._data.get("structure") or DEFAULT_STRUCTURE)
            sts.pop(k, None)
            self._data["structure"] = sts
        self.save()
        return copy.deepcopy(target)

    # ---------- 模板 ----------
    @property
    def template_live(self) -> str:
        return self.get("template_live") or DEFAULTS["template_live"]

    @property
    def template_other(self) -> str:
        return self.get("template_other") or DEFAULTS["template_other"]

    # ---------- 扫描 ----------
    @property
    def parallel_ssd(self) -> int:
        try:
            return max(1, min(16, int(self.get("parallel_ssd", 4))))
        except (TypeError, ValueError):
            return 4

    @staticmethod
    def is_system_dir(name: str) -> bool:
        return name.strip().lower() in SYSTEM_DIR_NAMES
