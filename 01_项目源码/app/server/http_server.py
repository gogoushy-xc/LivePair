"""本地有界线程池 HTTP 服务与请求处理器组装。"""

from __future__ import annotations

import concurrent.futures
import json
import secrets
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Callable

from .. import logutil
from ..config import Config
from ..db import Database
from .routes_get import GetRoutesMixin
from .routes_post import PostRoutesMixin
from .state import WebAppState


def _make_handler(app_state: WebAppState):
    class Handler(GetRoutesMixin, PostRoutesMixin, BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        app_state = None  # injected below

        def log_message(self, fmt: str, *args) -> None:
            # 安静运行，不刷控制台
            return None

        def finish(self) -> None:
            # 工作线程由有界线程池长期复用，保留线程本地 SQLite 连接以获得高缓存命中率；
            # 切换库或服务关闭时由 Database.close() 统一回收全部连接。
            super().finish()

        # ---------- 工具 ----------
        def _send_bytes(self, body: bytes, content_type: str,
                        status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def _json(self, data: Any, status: int = 200) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send_bytes(raw, "application/json; charset=utf-8", status,
                             {"Cache-Control": "no-store"})

        def _read_json(self) -> dict[str, Any]:
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return {}
            if n <= 0:
                return {}
            if n > 4 * 1024 * 1024:
                self.close_connection = True
                raise ValueError("PAYLOAD_TOO_LARGE")
            raw = self.rfile.read(n)
            try:
                obj = json.loads(raw.decode("utf-8"))
                return obj if isinstance(obj, dict) else {}
            except Exception:
                return {}

        def _check_host(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            if not host:
                return True
            if host.startswith("["):
                hostname = host.split("]", 1)[0] + "]"
            else:
                hostname = host.split(":", 1)[0]
            return hostname in ("127.0.0.1", "localhost", "[::1]")

        def _check_token(self) -> bool:
            hdr = self.headers.get("X-LP-Token") or ""
            if hdr and secrets.compare_digest(hdr, self.app_state.token):
                return True
            cookie = self.headers.get("Cookie") or ""
            for part in cookie.split(";"):
                k, _, v = part.strip().partition("=")
                if k == "lp_token" and v and secrets.compare_digest(v, self.app_state.token):
                    return True
            return False


    Handler.app_state = app_state
    return Handler



class _PooledHTTPServer(HTTPServer):
    """有界线程池 HTTP 服务：防止狂翻页或畸形媒体造成无限开线程或死连接堆积。"""

    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, server_address, RequestHandlerClass, max_workers: int = 24):
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="lp-http",
        )
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request, client_address) -> None:
        try:
            request.settimeout(30.0)
        except OSError:
            pass
        try:
            self._pool.submit(self._handle_pooled, request, client_address)
        except RuntimeError:
            self.shutdown_request(request)

    def _handle_pooled(self, request, client_address) -> None:
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self.shutdown_request(request)

    def server_close(self) -> None:
        try:
            self._pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        super().server_close()


class LocalWebServer:
    """封装有界线程池 HTTP 服务的生命周期。"""

    def __init__(self, cfg: Config | None = None, db: Database | None = None,
                 folder_picker: Callable[[str], str] | None = None,
                 port: int = 0):
        init_cfg = cfg or Config()
        init_db = db or Database()
        self.state = WebAppState(init_cfg, init_db, folder_picker=folder_picker)
        self.httpd = _PooledHTTPServer(("127.0.0.1", port), _make_handler(self.state), max_workers=24)
        self.port = self.httpd.server_address[1]
        self._thread: threading.Thread | None = None

    @property
    def cfg(self) -> Config:
        return self.state.cfg

    @property
    def db(self) -> Database:
        return self.state.db

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/?token={self.state.token}"

    def start(self) -> str:
        self._thread = threading.Thread(
            target=self.httpd.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="lp-web-http",
            daemon=True,
        )
        self._thread.start()
        return self.url

    def stop(self) -> None:
        self.state.tasks.shutdown(timeout=3.0)
        try:
            if self._thread is not None and self._thread.is_alive():
                self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        try:
            self.db.close()
        except Exception:
            pass
