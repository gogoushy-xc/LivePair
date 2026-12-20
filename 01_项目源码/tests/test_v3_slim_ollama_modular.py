"""v3 瘦身打包、跨机 Ollama 全链路引导与前后端模块化回归测试。"""

from __future__ import annotations

import io
import json
import re
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import build_portable  # noqa: E402
from app.config import Config  # noqa: E402
from app.db import Database  # noqa: E402
from app.server import LocalWebServer, OllamaPullManager, detect_environment  # noqa: E402
from app import web_server  # noqa: E402


class TestV3SlimOllamaModular(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cfg = Config(self.base / "config.json")
        self.cfg.set_target(str(self.base / "out"))
        self.db = Database(self.base / "t.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    # ---------- 1. 体积瘦身与零 PyQt6 校验 ----------
    def test_whitelist_excludes_bloat_and_allows_runtime(self) -> None:
        for ok_name in ("PIL", "pillow_heif", "cv2", "numpy", "webview", "bottle.py", "clr_loader", "cffi"):
            self.assertTrue(build_portable.is_allowed_site_entry(ok_name), f"应允许 {ok_name}")
        for bad_name in ("PyQt6", "PyQt6-Qt6", "PyQt6_sip-13.13.1.dist-info", "onnxruntime", "nvidia_cublas_cu12", "PyInstaller", "protobuf", "flatbuffers", "pip", "setuptools"):
            self.assertFalse(build_portable.is_allowed_site_entry(bad_name), f"应排除 {bad_name}")

    def test_prune_legacy_bloat_removes_qt_and_ffmpeg_only(self) -> None:
        out = self.base / "portable"
        (out / "app" / "ui").mkdir(parents=True)
        (out / "app" / "ui" / "pages.py").write_bytes(b"x" * 1024)
        (out / "tools" / "exiftool").mkdir(parents=True)
        (out / "tools" / "exiftool" / "exiftool.exe").write_bytes(b"e" * 512)
        (out / "tools" / "ffmpeg.exe").write_bytes(b"f" * 4096)
        (out / "tools" / "ffprobe.exe").write_bytes(b"f" * 2048)
        site = out / "runtime" / "Lib" / "site-packages"
        (site / "PyQt6").mkdir(parents=True)
        (site / "PyQt6" / "QtCore.pyd").write_bytes(b"q" * 8192)
        (site / "PIL").mkdir(parents=True)
        (site / "PIL" / "Image.py").write_bytes(b"p" * 256)

        reclaimed = build_portable.prune_legacy_bloat(out, include_ffmpeg=False)
        self.assertGreaterEqual(reclaimed, 1024 + 4096 + 2048 + 8192)
        self.assertFalse((out / "app" / "ui").exists())
        self.assertFalse((out / "tools" / "ffmpeg.exe").exists())
        self.assertFalse((site / "PyQt6").exists())
        self.assertTrue((out / "tools" / "exiftool" / "exiftool.exe").is_file(), "ExifTool 必须保留")
        self.assertTrue((site / "PIL" / "Image.py").is_file(), "PIL 运行时必须保留")

    def test_zero_pyqt6_imports_in_app_package(self) -> None:
        app_dir = ROOT / "app"
        self.assertFalse((app_dir / "ui").exists(), "废弃 app/ui 目录应已彻底删除")
        for pyf in app_dir.rglob("*.py"):
            text = pyf.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"(?:import|from)\s+PyQt6", f"{pyf} 仍残留 PyQt6 导入")

    # ---------- 2. 跨机 Ollama 环境检测与流式拉取 ----------
    def test_ollama_detect_environment_steps(self) -> None:
        with mock.patch("app.server.ollama_setup.find_ollama_exe", return_value=None), \
             mock.patch("app.server.ollama_setup.ollama.ping", return_value=(False, "未连上")):
            e1 = detect_environment("http://127.0.0.1:11434", "gemma4:e4b")
            self.assertEqual(e1["step"], "install")
            self.assertFalse(e1["installed"])

        with mock.patch("app.server.ollama_setup.find_ollama_exe", return_value="C:/Ollama/ollama.exe"), \
             mock.patch("app.server.ollama_setup.ollama.ping", return_value=(False, "未启动")):
            e2 = detect_environment("http://127.0.0.1:11434", "gemma4:e4b")
            self.assertEqual(e2["step"], "start")
            self.assertTrue(e2["installed"])

        with mock.patch("app.server.ollama_setup.find_ollama_exe", return_value="C:/Ollama/ollama.exe"), \
             mock.patch("app.server.ollama_setup.ollama.ping", return_value=(True, "已启动")), \
             mock.patch("app.server.ollama_setup.ollama.models", return_value=[]):
            e3 = detect_environment("http://127.0.0.1:11434", "gemma4:e4b")
            self.assertEqual(e3["step"], "pull")

        with mock.patch("app.server.ollama_setup.find_ollama_exe", return_value="C:/Ollama/ollama.exe"), \
             mock.patch("app.server.ollama_setup.ollama.ping", return_value=(True, "已启动")), \
             mock.patch("app.server.ollama_setup.ollama.models", return_value=["gemma4:e4b"]):
            e4 = detect_environment("http://127.0.0.1:11434", "gemma4:e4b")
            self.assertEqual(e4["step"], "ready")
            self.assertTrue(e4["has_current_model"])

    def test_ollama_pull_manager_streams_progress(self) -> None:
        ndjson = (
            '{"status":"pulling manifest"}\n'
            '{"status":"downloading","completed":500,"total":1000}\n'
            '{"status":"success","completed":1000,"total":1000}\n'
        ).encode("utf-8")

        class _FakeResp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): self.close()

        pm = OllamaPullManager()
        with mock.patch("urllib.request.urlopen", return_value=_FakeResp(ndjson)):
            ok, _ = pm.start("gemma4:e4b", "http://127.0.0.1:11434")
            self.assertTrue(ok)
            for _ in range(40):
                snap = pm.snapshot()
                if not snap["running"]:
                    break
                time.sleep(0.05)
        snap = pm.snapshot()
        self.assertTrue(snap["done"])
        self.assertEqual(snap["pct"], 100.0)
        self.assertEqual(snap["error"], "")

    # ---------- 3. 模块化前后端路由与兼容层校验 ----------
    def test_modular_server_routes_js_assets_and_ollama_api(self) -> None:
        self.assertIs(web_server.LocalWebServer, LocalWebServer)
        srv = LocalWebServer(cfg=self.cfg, db=self.db, port=0)
        srv.start()
        try:
            base = f"http://127.0.0.1:{srv.port}"
            hdrs = {"X-LP-Token": srv.state.token}
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            # 1) 模块化 JS 全部可读，路径穿越被拦截
            for path in ("/app.js", "/js/core.js", "/js/ollama_wizard.js", "/js/main.js"):
                with opener.open(base + path, timeout=5) as r:
                    self.assertEqual(r.status, 200)
                    self.assertIn("javascript", r.headers.get("Content-Type", ""))

            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(base + "/js/../index.html", timeout=5)
            self.assertIn(ctx.exception.code, (403, 404))

            # 2) Ollama 引导 API 端到端响应
            with mock.patch("app.server.ollama_setup.ollama.ping", return_value=(False, "未连上")), \
                 mock.patch("app.server.ollama_setup.find_ollama_exe", return_value=None):
                req = urllib.request.Request(base + "/api/ollama/env", headers=hdrs)
                with opener.open(req, timeout=5) as r:
                    env = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(env["step"], "install")
                    self.assertIn("recommended_models", env)
                    self.assertIn("hardware", env)
                    self.assertIn("pull", env)

            req_ps = urllib.request.Request(base + "/api/ollama/pull/status", headers=hdrs)
            with opener.open(req_ps, timeout=5) as r:
                ps = json.loads(r.read().decode("utf-8"))
                self.assertIn("running", ps)
        finally:
            srv.stop()

    def test_all_html_onclick_handlers_defined_in_modular_js(self) -> None:
        web_dir = ROOT / "app" / "web"
        html = (web_dir / "index.html").read_text(encoding="utf-8")
        all_js = "\n".join(f.read_text(encoding="utf-8") for f in sorted((web_dir / "js").glob("*.js")))
        defined = set(re.findall(r"(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(", all_js))
        defined |= set(re.findall(r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=", all_js))
        builtins = {"event", "if"}
        called = set()
        for m in re.finditer(r'on(?:click|input|change)="([^"]+)"', html):
            for fn in re.findall(r"(?<![.\w$])([A-Za-z_$][\w$]*)\s*\(", m.group(1)):
                if fn not in builtins:
                    called.add(fn)
        missing = sorted(called - defined)
        self.assertEqual(missing, [], f"index.html 中存在未定义的前端处理函数: {missing}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
