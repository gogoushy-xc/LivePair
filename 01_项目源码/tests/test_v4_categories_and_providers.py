"""Livepair v4 第一批后端升级回归测试：自定义照片分类、动态 VLM Schema、多厂商视觉接口与异常文件列表。"""

from __future__ import annotations

import http.client
import json
import re
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import vision  # noqa: E402
from app.ai import ollama, openai_compat, vlm  # noqa: E402
from app.config import (  # noqa: E402
    BUILTIN_PHOTO_KEYS,
    Config,
    LABEL_MEME,
    LABEL_SCREENSHOT,
    LABEL_SELF,
    LABEL_UNCONFIRMED,
    LABEL_WEB,
)
from app.db import Database, now_str  # noqa: E402
from app.planner import Planner  # noqa: E402
from app.version import ENGINE_VERSION  # noqa: E402
from app.web_server import LocalWebServer  # noqa: E402


class _MockOpenAIState:
    def __init__(self, expected_key: str = "sk-test-secret-9876543210"):
        self.expected_key = expected_key
        self.reject_response_format = False
        self.chat_payloads: list[dict] = []
        self.models = ["gpt-4o-mini", "qwen2.5-vl-7b"]
        self.reply_json: dict = {
            "category": "selfshot",
            "ui": False,
            "confident": True,
            "why": "室外风景",
        }


def _start_mock_openai_server(state: _MockOpenAIState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send_json(self, obj: dict, code: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            if not state.expected_key:
                return True
            auth = self.headers.get("Authorization") or ""
            if auth != f"Bearer {state.expected_key}":
                self._send_json(
                    {"error": {"message": f"Invalid key {auth}"}},
                    401,
                )
                return False
            return True

        def do_GET(self) -> None:
            if not self._check_auth():
                return
            if self.path == "/v1/models":
                self._send_json({"data": [{"id": m} for m in state.models]})
                return
            self._send_json({"error": "not found"}, 404)

        def do_POST(self) -> None:
            if not self._check_auth():
                return
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            state.chat_payloads.append(body)
            if self.path == "/v1/chat/completions":
                if state.reject_response_format and "response_format" in body:
                    self._send_json(
                        {"error": {"message": "response_format json_object is not supported"}},
                        400,
                    )
                    return
                self._send_json({
                    "choices": [{
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(state.reply_json, ensure_ascii=False),
                        }
                    }]
                })
                return
            self._send_json({"error": "not found"}, 404)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1"


class TestV4CategoriesAndProviders(unittest.TestCase):
    def tearDown(self) -> None:
        # 复位全局 vision 配置，避免影响其他单测
        vision.configure(
            model="",
            url=ollama.DEFAULT_URL,
            provider="ollama",
            base_url="",
            api_key="",
            categories=[],
            use_dynamic_categories=False,
        )

    # ---------- 1. 缓存兼容红线 ----------
    def test_cache_compatibility_redlines(self) -> None:
        self.assertEqual(ENGINE_VERSION, "2026.11.1")
        self.assertEqual(
            BUILTIN_PHOTO_KEYS,
            (LABEL_SELF, LABEL_SCREENSHOT, LABEL_MEME, LABEL_WEB),
        )
        self.assertEqual(BUILTIN_PHOTO_KEYS, ("selfshot", "screenshot", "meme", "web"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.json"
            # 模拟 v3 老配置（无 photo_categories，仅 label_dirs / structure）
            cfg_path.write_text(
                json.dumps({
                    "label_dirs": {"selfshot": "我的实拍", "screenshot": "系统截图"},
                    "structure": {"selfshot": "flat", "screenshot": "year"},
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            cfg = Config(cfg_path)
            keys = cfg.photo_category_keys(include_disabled=True)
            self.assertEqual(tuple(keys), BUILTIN_PHOTO_KEYS)
            cat_map = {c["key"]: c for c in cfg.photo_categories}
            self.assertEqual(cat_map[LABEL_SELF]["name"], "我的实拍")
            self.assertEqual(cat_map[LABEL_SELF]["structure"], "flat")
            self.assertEqual(cat_map[LABEL_SCREENSHOT]["name"], "系统截图")
            self.assertEqual(cat_map[LABEL_SCREENSHOT]["structure"], "year")
            self.assertEqual(cfg.label_dirs[LABEL_SELF], "我的实拍")
            self.assertEqual(cfg.structure[LABEL_SCREENSHOT], "year")
            # 仅改名不触发自定义动态模式
            self.assertFalse(cfg.has_custom_photo_categories())

    # ---------- 2. 自定义分类 CRUD 与 Planner 路径 ----------
    def test_custom_category_crud_and_planner_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            dst = root / "dst"
            src.mkdir()
            dst.mkdir()
            cfg = Config(root / "config.json")
            cfg.set_target(str(dst))
            db = Database(root / "library.db")
            try:
                # 非法名/空名/重名拦截
                with self.assertRaises(ValueError):
                    cfg.add_photo_category("")
                with self.assertRaises(ValueError):
                    cfg.add_photo_category("宠物/猫咪")
                with self.assertRaises(ValueError):
                    cfg.add_photo_category("截图")

                # 新增自定义分类
                cat = cfg.add_photo_category(
                    "证件票据",
                    prompt="发票、合同、身份证、登机牌",
                    structure="year",
                    color="#06b6d4",
                )
                self.assertRegex(cat["key"], r"^custom_[0-9a-f]{6}$")
                self.assertFalse(cat["builtin"])
                self.assertTrue(cat["enabled"])
                self.assertEqual(cfg.label_dirs[cat["key"]], "证件票据")
                self.assertEqual(cfg.structure[cat["key"]], "year")
                self.assertTrue(cfg.has_custom_photo_categories())

                # 更新自定义分类
                updated = cfg.update_photo_category(
                    cat["key"],
                    name="票据合同",
                    structure="flat",
                    prompt="电子发票与纸质票据",
                )
                self.assertEqual(updated["name"], "票据合同")
                self.assertEqual(updated["structure"], "flat")
                self.assertEqual(cfg.label_dirs[cat["key"]], "票据合同")
                self.assertEqual(cfg.structure[cat["key"]], "flat")

                # 禁止删除内置 4 类
                for bk in BUILTIN_PHOTO_KEYS:
                    with self.assertRaises(ValueError) as ctx:
                        cfg.delete_photo_category(bk)
                    self.assertIn("内置分类不支持删除", str(ctx.exception))

                # 禁止全部停用
                for k in cfg.photo_category_keys()[:-1]:
                    cfg.update_photo_category(k, enabled=False)
                last_k = cfg.photo_category_keys()[-1]
                with self.assertRaises(ValueError):
                    cfg.update_photo_category(last_k, enabled=False)
                # 恢复启用
                for k in cfg.photo_category_keys():
                    cfg.update_photo_category(k, enabled=True)

                # Planner 为自定义分类生成正确归位路径
                p = src / "invoice.jpg"
                Image.new("RGB", (100, 100), (240, 240, 240)).save(p, "JPEG")
                fid = db.x(
                    "INSERT INTO files(path,dir,name,ext,size,mtime,kind,width,height,"
                    "taken_at,taken_src,status,placed,engine_version) "
                    "VALUES(?,?,?,?,500,1.0,'photo',100,100,'2025-05-01 12:00:00','exif','ok',0,?)",
                    (str(p), str(src), p.name, ".jpg", ENGINE_VERSION),
                )
                db.x(
                    "INSERT INTO labels(file_id,label,confidence,source,evidence,engine,updated_at) "
                    "VALUES(?,?,0.9,'user','手动指定','user',?)",
                    (fid, cat["key"], now_str()),
                )

                planner = Planner(db, cfg)
                plan = planner.plan_labels()
                self.assertEqual(len(plan.items), 1)
                self.assertEqual(plan.items[0].label, cat["key"])
                self.assertEqual(Path(plan.items[0].dst).parent, dst / "票据合同")

                # 切为按年分目录
                cfg.update_photo_category(cat["key"], structure="year")
                plan_year = Planner(db, cfg).plan_labels()
                self.assertEqual(Path(plan_year.items[0].dst).parent, dst / "票据合同" / "2025")

                # 删除自定义分类
                removed = cfg.delete_photo_category(cat["key"])
                self.assertEqual(removed["key"], cat["key"])
                self.assertNotIn(cat["key"], cfg.photo_category_keys())
            finally:
                db.close()

    # ---------- 3. 动态 Schema 与屏摄纠偏 ----------
    def test_dynamic_schema_and_screen_photo_correction(self) -> None:
        cats = [
            {"key": LABEL_SELF, "name": "拍摄文件", "prompt": "实拍照片", "enabled": True},
            {"key": LABEL_SCREENSHOT, "name": "截图", "prompt": "系统截屏", "enabled": True},
            {"key": LABEL_MEME, "name": "表情包", "prompt": "梗图", "enabled": False},
            {"key": "custom_a1b2c3", "name": "宠物猫咪", "prompt": "猫狗等宠物照片", "enabled": True},
        ]
        prompt, schema = vlm.build_dynamic_prompt_and_schema(cats)
        self.assertIn("custom_a1b2c3", prompt)
        self.assertIn("宠物猫咪", prompt)
        self.assertIn("猫狗等宠物照片", prompt)
        self.assertNotIn("表情包", prompt)
        enum_vals = schema["properties"]["category"]["enum"]
        self.assertIn("custom_a1b2c3", enum_vals)
        self.assertIn(LABEL_UNCONFIRMED, enum_vals)
        self.assertNotIn(LABEL_MEME, enum_vals)

        # 自定义分类命中
        lab, conf, ev = vlm.decide_dynamic(
            {"category": "custom_a1b2c3", "ui": False, "confident": True, "why": "橘猫特写"},
            cats,
            decisive=True,
        )
        self.assertEqual(lab, "custom_a1b2c3")
        self.assertGreaterEqual(conf, 0.85)
        self.assertIn("宠物猫咪", ev)

        # 屏摄纠偏：即使模型标 ui=True / category=screenshot，只要理由明确拍屏幕，纠偏回 selfshot
        lab2, conf2, ev2 = vlm.decide_dynamic(
            {"category": LABEL_SCREENSHOT, "ui": True, "confident": True, "why": "手机实拍电脑屏幕"},
            cats,
            decisive=True,
        )
        self.assertEqual(lab2, LABEL_SELF)
        self.assertEqual(conf2, 0.85)
        self.assertIn("屏摄纠偏", ev2)

        # 兼容 VlmEngine.__new__(VlmEngine) 绕过 __init__
        eng = vlm.VlmEngine.__new__(vlm.VlmEngine)
        eng.name = "mock-model"
        eng.model = "mock-model"
        eng.base_url = "http://127.0.0.1:11434"
        eng.ready = True
        eng.error = ""
        eng.last_failed = False
        eng.last_fatal = False
        self.assertEqual(eng.kind, "ollama")
        self.assertIn("mock-model", repr(eng))
        with mock.patch(
            "app.ai.ollama.ask_json",
            return_value={"ui": False, "caption": False, "kind": "随手拍照片", "confident": True, "why": "实拍"},
        ):
            lab3, _c3, _e3 = eng.suggest("dummy.jpg", prepared_b64=("QUJD", ""))
            self.assertEqual(lab3, LABEL_SELF)

        # configure_from_cfg 兼容极简 stub（无 photo_categories）
        class MinimalStub(dict):
            def get(self, k, d=None):
                return dict.get(self, k, d)

        vision.configure_from_cfg(MinimalStub(vision_provider="ollama", vision_engine="qwen3.5:4b"))
        self.assertEqual(vision.best_engine().name, "qwen3.5:4b")

    # ---------- 4. 本地 Mock OpenAI 兼容服务（含 401/400 降级/密钥脱敏） ----------
    def test_openai_compat_mock_server_auth_fallback_and_masking(self) -> None:
        secret = "sk-livepair-super-secret-9988"
        self.assertEqual(openai_compat.mask_api_key(""), "")
        self.assertEqual(openai_compat.mask_api_key("12345678"), "********")
        self.assertEqual(openai_compat.mask_api_key("short"), "*****")
        self.assertEqual(openai_compat.mask_api_key(secret), "sk-l...9988")

        state = _MockOpenAIState(expected_key=secret)
        srv, base_url = _start_mock_openai_server(state)
        try:
            # 1) 正常 ping 与 models
            ok, msg = openai_compat.ping(base_url, api_key=secret, model="gpt-4o-mini")
            self.assertTrue(ok, msg)
            self.assertEqual(openai_compat.models(base_url, api_key=secret), ["gpt-4o-mini", "qwen2.5-vl-7b"])

            # 2) 错误 Key -> 401 fatal 且不泄露明文密钥
            bad_key = "sk-wrong-key-1234567890"
            ok_bad, msg_bad = openai_compat.ping(base_url, api_key=bad_key)
            self.assertFalse(ok_bad)
            self.assertNotIn(bad_key, msg_bad)
            with self.assertRaises(openai_compat.OpenAICompatError) as ctx:
                openai_compat.ask_json("gpt-4o-mini", "hi", ["QUJD"], base_url=base_url, api_key=bad_key, retry=2)
            self.assertTrue(getattr(ctx.exception, "fatal", False))
            self.assertNotIn(bad_key, str(ctx.exception))
            self.assertEqual(len(state.chat_payloads), 0, "401 鉴权失败前不应进入业务处理")

            # 3) HTTP 400 自动去掉 response_format 重试一次成功
            state.reject_response_format = True
            res = openai_compat.ask_json(
                "gpt-4o-mini", "classify", ["QUJD"], base_url=base_url, api_key=secret, retry=0,
            )
            self.assertEqual(res["category"], "selfshot")
            self.assertEqual(len(state.chat_payloads), 2)
            self.assertIn("response_format", state.chat_payloads[0])
            self.assertNotIn("response_format", state.chat_payloads[1])
            # 确认发送了标准 image_url base64
            user_content = state.chat_payloads[1]["messages"][0]["content"]
            img_part = [p for p in user_content if p.get("type") == "image_url"][0]
            self.assertEqual(img_part["image_url"]["url"], "data:image/jpeg;base64,QUJD")

            # 4) VlmEngine 走 openai_compat + __repr__ 不含密钥
            eng = vlm.VlmEngine(
                "gpt-4o-mini",
                base_url,
                provider="openai_compat",
                api_key=secret,
                categories=[
                    {"key": LABEL_SELF, "name": "拍摄文件", "prompt": "实拍", "enabled": True},
                    {"key": "custom_112233", "name": "宠物", "prompt": "猫狗", "enabled": True},
                ],
                use_dynamic_categories=True,
            )
            self.assertTrue(eng.ready, eng.error)
            self.assertEqual(eng.kind, "openai_compat")
            self.assertNotIn(secret, repr(eng))
            state.reply_json = {"category": "custom_112233", "ui": False, "confident": True, "why": "小猫"}
            lab, conf, ev = eng.suggest("dummy.jpg", prepared_b64=("QUJD", ""))
            self.assertEqual(lab, "custom_112233")
            self.assertGreaterEqual(conf, 0.85)
            self.assertIn("宠物", ev)
        finally:
            srv.shutdown()
            srv.server_close()

    # ---------- 5. Web API 集成：设置脱敏、>8 类提示、分类 CRUD 回退、/api/vision/test、/api/errors ----------
    def test_web_api_categories_providers_and_errors(self) -> None:
        secret = "sk-api-secret-xyz1234567"
        oai_state = _MockOpenAIState(expected_key=secret)
        oai_srv, oai_url = _start_mock_openai_server(oai_state)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src"
            src.mkdir()
            cfg = Config(root / "config.json")
            cfg.add_source(str(src), "ssd")
            db = Database(root / "library.db")
            srv = LocalWebServer(cfg, db)
            srv.start()
            token = srv.state.token
            port = srv.port

            def req(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                headers = {"X-LP-Token": token}
                data = None
                if body is not None:
                    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                    headers["Content-Type"] = "application/json"
                conn.request(method, path, body=data, headers=headers)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8")
                conn.close()
                return resp.status, json.loads(raw)

            try:
                # 1) 保存 OpenAI 兼容设置，GET /api/settings 绝不返回明文 Key
                code, res = req("POST", "/api/settings", {
                    "vision_provider": "openai_compat",
                    "vision_base_url": oai_url,
                    "vision_api_key": secret,
                    "vision_engine": "gpt-4o-mini",
                })
                self.assertEqual(code, 200)
                self.assertTrue(res["ok"])
                code, settings = req("GET", "/api/settings")
                self.assertEqual(code, 200)
                self.assertEqual(settings["vision_provider"], "openai_compat")
                self.assertEqual(settings["vision_base_url"], oai_url)
                self.assertTrue(settings["vision_api_key_set"])
                self.assertEqual(settings["vision_api_key_masked"], "sk-a...4567")
                self.assertNotIn("vision_api_key", settings)
                self.assertNotIn(secret, json.dumps(settings, ensure_ascii=False))
                self.assertEqual(settings["ollama"]["provider"], "openai_compat")

                # 传 null 保留原密钥
                code, _ = req("POST", "/api/settings", {"vision_api_key": None})
                self.assertEqual(code, 200)
                _, settings2 = req("GET", "/api/settings")
                self.assertTrue(settings2["vision_api_key_set"])

                # /api/vision/test 直测连通性（不传 key 时自动复用已存密钥）
                code, t_res = req("POST", "/api/vision/test", {
                    "provider": "openai_compat",
                    "base_url": oai_url,
                    "model": "gpt-4o-mini",
                })
                self.assertEqual(code, 200)
                self.assertTrue(t_res["ok"])
                self.assertEqual(t_res["provider"], "openai_compat")
                self.assertIsInstance(t_res["latency_ms"], int)
                self.assertIn("gpt-4o-mini", t_res["models"])

                # 传 "" 清空密钥
                code, _ = req("POST", "/api/settings", {"vision_api_key": ""})
                self.assertEqual(code, 200)
                _, settings3 = req("GET", "/api/settings")
                self.assertFalse(settings3["vision_api_key_set"])
                self.assertEqual(settings3["vision_api_key_masked"], "")

                # 2) 自定义分类增改查 + >8 类提醒 + relabel + 删除回退
                added_keys: list[str] = []
                for idx in range(5):
                    code, c_res = req("POST", "/api/categories/add", {
                        "name": f"自定义类{idx}",
                        "prompt": f"测试分类{idx}",
                        "structure": "flat",
                    })
                    self.assertEqual(code, 200, c_res)
                    added_keys.append(c_res["category"]["key"])
                # 内置 4 + 新增 5 = 9 > 8
                code, cats_res = req("GET", "/api/categories")
                self.assertEqual(code, 200)
                self.assertEqual(cats_res["enabled_count"], 9)
                self.assertTrue(cats_res["warn_over_8"])
                _, st_over = req("GET", "/api/settings")
                self.assertTrue(st_over["warn_over_8_categories"])

                # 停用 1 个回到 8 个，提示消失
                code, upd_res = req("POST", "/api/categories/update", {
                    "key": added_keys[-1],
                    "enabled": False,
                })
                self.assertEqual(code, 200)
                self.assertEqual(upd_res["enabled_count"], 8)
                self.assertFalse(upd_res["warn_over_8"])

                # 插入照片并手动改为自定义分类，验证 /api/photos 与 /api/overview
                custom_key = added_keys[0]
                p = src / "cat.jpg"
                Image.new("RGB", (64, 64), (100, 150, 200)).save(p, "JPEG")
                fid = db.x(
                    "INSERT INTO files(path,dir,name,ext,size,mtime,kind,width,height,status,placed,engine_version) "
                    "VALUES(?,?,?,?,200,1.0,'photo',64,64,'ok',0,?)",
                    (str(p), str(src), p.name, ".jpg", ENGINE_VERSION),
                )
                code, rel_res = req("POST", "/api/photos/relabel", {
                    "file_ids": [fid],
                    "label": custom_key,
                })
                self.assertEqual(code, 200, rel_res)

                code, photos_res = req("GET", f"/api/photos?cat={custom_key}")
                self.assertEqual(code, 200)
                self.assertEqual(photos_res["counts"][custom_key], 1)
                self.assertEqual(len(photos_res["items"]), 1)
                self.assertEqual(photos_res["items"][0]["label_name"], "自定义类0")
                self.assertIn("categories", photos_res)

                code, ov_res = req("GET", "/api/overview")
                self.assertEqual(code, 200)
                self.assertTrue(ov_res["sources"][0]["online"])
                self.assertIn("photo_categories", ov_res)

                # 删除自定义分类 -> 回退 DB 中对应照片为 unconfirmed
                code, del_res = req("POST", "/api/categories/delete", {"key": custom_key})
                self.assertEqual(code, 200, del_res)
                self.assertEqual(del_res["reverted"], 1)
                row = db.q1("SELECT label, source, confidence, evidence FROM labels WHERE file_id=?", (fid,))
                self.assertEqual(row["label"], LABEL_UNCONFIRMED)
                self.assertEqual(row["source"], "engine")
                self.assertEqual(row["confidence"], 0.0)
                self.assertIn("已回退待确认", row["evidence"])

                # 3) /api/errors 列表接口
                for idx, st_val in enumerate(("corrupt", "unreadable", "missing")):
                    db.x(
                        "INSERT INTO files(path,dir,name,ext,size,mtime,kind,status,note,source_root,engine_version) "
                        "VALUES(?,?,?,?,100,1.0,'photo',?,?,?,?)",
                        (str(src / f"bad_{idx}.jpg"), str(src), f"bad_{idx}.jpg", ".jpg",
                         st_val, f"原因-{st_val}", str(src), ENGINE_VERSION),
                    )
                code, err_res = req("GET", "/api/errors?limit=2")
                self.assertEqual(code, 200)
                self.assertEqual(err_res["total"], 3)
                self.assertEqual(len(err_res["items"]), 2)
                statuses = {it["status"] for it in err_res["items"]}
                self.assertTrue(statuses.issubset({"corrupt", "unreadable", "missing"}))
            finally:
                srv.stop()
                db.close()
                oai_srv.shutdown()
                oai_srv.server_close()


if __name__ == "__main__":
    unittest.main()
