"""Ollama 视觉模型过滤、qwen3-vl 思考跳过与熔断失败透传回归测试。"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ai import ollama, vlm
from app.analysis import classify
from app.config import Config, LABEL_SELF, LABEL_UNCONFIRMED
from app.db import Database
from app.pipeline import Pipeline, StageResult
from app.web_tasks import TaskManager


class TestAiModelGuards(unittest.TestCase):
    def setUp(self) -> None:
        with ollama._CAP_LOCK:
            ollama._VISION_CAP_CACHE.clear()
            ollama._PREFILL_NO_THINK_MODELS.clear()

    def test_filter_vision_models_excludes_text_only_models(self) -> None:
        def fake_post(url, payload, timeout):
            name = payload.get("name")
            if name == "qwen3.5:9b":
                return {"capabilities": ["tools", "thinking", "completion"]}
            if name == "qwen3.5:9b-vis":
                return {"capabilities": ["completion", "vision", "tools", "thinking"]}
            if name == "legacy:latest":
                return {"details": {"family": "llava"}}  # 老版本无 capabilities，放行
            return {"capabilities": ["completion", "vision"]}

        with mock.patch("app.ai.ollama._post", side_effect=fake_post):
            got = ollama.filter_vision_models(
                ["qwen3.5:4b", "qwen3.5:9b", "qwen3.5:9b-vis", "legacy:latest"],
                "http://127.0.0.1:11434",
            )
            self.assertEqual(got, ["qwen3.5:4b", "qwen3.5:9b-vis", "legacy:latest"])
            self.assertIs(ollama.model_supports_vision("qwen3.5:9b"), False)
            self.assertIs(ollama.model_supports_vision("qwen3.5:9b-vis"), True)

    def test_vlm_engine_rejects_text_only_model_at_init(self) -> None:
        with mock.patch("app.ai.ollama.ping", return_value=(True, "ok")), \
             mock.patch("app.ai.ollama.has_model", return_value=True), \
             mock.patch("app.ai.ollama.model_supports_vision", return_value=False):
            eng = vlm.VlmEngine("qwen3.5:9b")
            self.assertFalse(eng.ready)
            self.assertIn("不支持图片", eng.error)

    def test_http_500_mmproj_error_is_fatal_and_does_not_retry(self) -> None:
        calls = 0

        def fake_post(url, payload, timeout):
            nonlocal calls
            calls += 1
            body = io.BytesIO(
                b'{"error":"image input is not supported - hint: you may need to provide the mmproj"}'
            )
            raise urllib.error.HTTPError(url, 500, "Internal Server Error", {}, body)

        with mock.patch("app.ai.ollama._post", side_effect=fake_post):
            with self.assertRaises(ollama.OllamaError) as ctx:
                ollama.ask_json("qwen3.5:9b", "hi", ["abc"], retry=2)
            self.assertTrue(getattr(ctx.exception, "fatal", False))
            self.assertIn("不支持图片", str(ctx.exception))
            self.assertEqual(calls, 1, "fatal 错误不得白白重试")

    def test_qwen3_vl_ignored_think_false_auto_switches_to_empty_think_prefill(self) -> None:
        sent_payloads: list[dict] = []

        def fake_post(url, payload, timeout):
            sent_payloads.append(payload)
            msgs = payload["messages"]
            has_prefill = len(msgs) >= 2 and msgs[1].get("role") == "assistant" and "</think>" in msgs[1].get("content", "")
            if not has_prefill:
                return {"message": {"content": "", "thinking": "<think>\nAnalyzing..."}}
            return {"message": {"content": '{"ui": false, "caption": false, "kind": "随手拍照片", "confident": true, "why": "生活照"}'}}

        with mock.patch("app.ai.ollama._post", side_effect=fake_post):
            # 第 1 次：先发普通请求，遇到空 content + 有 thinking 自动切空 <think> 前缀重发成功
            out1 = ollama.ask("qwen3-vl:8b", "classify", ["abc"], think=False)
            self.assertIn("随手拍照片", out1)
            self.assertEqual(len(sent_payloads), 2)
            self.assertEqual(len(sent_payloads[0]["messages"]), 1)
            self.assertEqual(sent_payloads[1]["messages"][1]["role"], "assistant")

            # 第 2 次：已记住该模型，直接带前缀一次成功
            out2 = ollama.ask("qwen3-vl:8b", "classify", ["abc"], think=False)
            self.assertIn("随手拍照片", out2)
            self.assertEqual(len(sent_payloads), 3)
            self.assertEqual(sent_payloads[2]["messages"][1]["role"], "assistant")

    def test_classify_fatal_and_circuit_break_propagate_to_task_manager_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = Database(root / "lib.db")
            cfg = Config(root / "cfg.json")
            try:
                for i in range(4):
                    p = root / f"p{i}.jpg"
                    Image.new("RGB", (200, 200), (120, 130, 140)).save(p, "JPEG")
                    fid = db.x(
                        "INSERT INTO files(path,dir,name,ext,size,mtime,kind,width,height,status,placed,engine_version) "
                        "VALUES(?,?,?,?,1000,1.0,'photo',200,200,'ok',0,'v1')",
                        (str(p), str(root), p.name, ".jpg"),
                    )
                    db.x(
                        "INSERT INTO labels(file_id,label,confidence,source,evidence,engine,updated_at) "
                        "VALUES(?, ?, 0.0, 'engine', '旧依据', 'gemma4:e4b', '2026-12-03 03:00:00')",
                        (fid, LABEL_UNCONFIRMED),
                    )

                # 场景 1：fatal 错误在第 1 张立即中止且不写脏旧标签
                fatal_eng = mock.Mock()
                fatal_eng.ready = True
                fatal_eng.name = "qwen3.5:9b"
                fatal_eng.provider = "Ollama"
                fatal_eng.prepare_image = None
                fatal_eng.last_failed = True
                fatal_eng.last_fatal = True
                fatal_eng.suggest.return_value = (LABEL_UNCONFIRMED, 0.0, "模型不支持图片输入")

                st_fatal = classify.classify_all(db, engine=fatal_eng, only_unconfirmed=True)
                self.assertIn("不支持图片", st_fatal.aborted_reason)
                self.assertEqual(fatal_eng.suggest.call_count, 1)
                # 旧依据完好无损，没有被 engine='error' 写脏
                ev_rows = [r["engine"] for r in db.q("SELECT engine FROM labels")]
                self.assertTrue(all(e == "gemma4:e4b" for e in ev_rows))

                # 场景 2：非 fatal 连续 3 次失败熔断 -> TaskManager 必须标为 error 失败而非「识别完成」
                flaky_eng = mock.Mock()
                flaky_eng.ready = True
                flaky_eng.name = "qwen3-vl:8b"
                flaky_eng.provider = "Ollama"
                flaky_eng.prepare_image = None
                flaky_eng.last_failed = True
                flaky_eng.last_fatal = False
                flaky_eng.suggest.return_value = (LABEL_UNCONFIRMED, 0.0, "推理超时")

                tm = TaskManager()
                with mock.patch("app.pipeline.vision.load", return_value=flaky_eng):
                    def run_fn(progress, stop, wait_pause, on_batch, on_batch_ids):
                        pipe = Pipeline(cfg, db, progress, stop)
                        pipe._wait_if_paused = wait_pause
                        return pipe.classify(
                            use_vision=True, only_missing=False, only_unconfirmed=True,
                            on_batch=on_batch, on_batch_ids=on_batch_ids,
                            model_name="qwen3-vl:8b",
                        )

                    ok, err = tm.start_ai("photo", 4, run_fn)
                    self.assertTrue(ok, err)
                    deadline = time.time() + 10.0
                    while tm.ai_running() and time.time() < deadline:
                        time.sleep(0.05)
                    snap = tm.snapshot()["ai"]
                    self.assertFalse(snap["running"])
                    self.assertEqual(snap["note"], "识别失败")
                    self.assertIn("熔断", snap["error"])
                    self.assertIn("推理超时", snap["error"])
                    self.assertNotEqual(snap["pct"], 100)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
