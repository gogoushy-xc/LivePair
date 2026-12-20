"""GET 路由与静态资源 / 缩略图 / 媒体流处理 Mixin。"""

from __future__ import annotations

import hashlib
import io
import mimetypes
import os
import time
import urllib.parse
from http import HTTPStatus
from pathlib import Path

from .. import logutil
from ..media import thumbs
from .helpers import WEB_DIR, _placeholder_svg


class GetRoutesMixin:
    # ---------- GET ----------
    def do_GET(self) -> None:
        if not self._check_host():
            self._json({"error": "非法 Host 头"}, 403)
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        def qstr(k: str, default: str = "") -> str:
            return (qs.get(k) or [default])[0]

        def qint(k: str, default: int) -> int:
            try:
                return int((qs.get(k) or [default])[0])
            except (ValueError, TypeError):
                return default

        try:
            # 静态入口与资源
            if path in ("/", "/index.html"):
                tok = qstr("token")
                headers = {"Cache-Control": "no-store"}
                if tok == self.app_state.token:
                    headers["Set-Cookie"] = f"lp_token={self.app_state.token}; Path=/; HttpOnly; SameSite=Strict"
                self.app_state.client_seen = True
                self.app_state.last_heartbeat = time.time()
                html = (WEB_DIR / "index.html").read_bytes()
                self._send_bytes(html, "text/html; charset=utf-8", 200, headers)
                return

            if path in ("/style.css", "/app.js") or path.startswith("/js/"):
                rel = path.lstrip("/")
                f = (WEB_DIR / rel).resolve()
                try:
                    f.relative_to(WEB_DIR.resolve())
                except ValueError:
                    self._send_bytes(b"Forbidden", "text/plain", 403)
                    return
                if not f.is_file() or f.suffix.lower() not in (".css", ".js"):
                    self._send_bytes(b"Not found", "text/plain", 404)
                    return
                ctype = "text/css; charset=utf-8" if f.suffix.lower() == ".css" else "application/javascript; charset=utf-8"
                self._send_bytes(f.read_bytes(), ctype, 200, {"Cache-Control": "no-store"})
                return

            if path == "/favicon.ico":
                self._send_bytes(b"", "image/x-icon", 204)
                return

            # 业务 GET API 与媒体流统一鉴权 + 切换维护态保护
            if path.startswith("/api/"):
                if not self._check_token():
                    self._json({"error": "鉴权失败，请从软件窗口访问"}, 403)
                    return
                if not self.app_state.enter_request():
                    self._json({"error": "正在切换工作区缓存，请稍候重试"}, 503)
                    return
            try:
                return self._handle_api_get(path, qstr, qint)
            finally:
                if path.startswith("/api/"):
                    self.app_state.leave_request()
        except Exception as e:
            logutil.log().exception("GET %s 异常", path)
            if getattr(self, "_headers_sent", False):
                self.close_connection = True
            else:
                self._json({"error": str(e)}, 500)

    def _handle_api_get(self, path: str, qstr, qint) -> None:
        if True:
            # 业务 GET API
            if path == "/api/overview":
                self._json(self.app_state.get_overview())
                return
            if path == "/api/tasks":
                self.app_state.last_heartbeat = time.time()
                self._json(self.app_state.tasks.snapshot())
                return
            if path == "/api/dups":
                self._json(self.app_state.get_dups(
                    kind=qstr("kind", "all"),
                    q=qstr("q", ""),
                    sort=qstr("sort", "size"),
                    page=qint("page", 1),
                    page_size=qint("page_size", 40),
                ))
                return
            if path == "/api/live":
                self._json(self.app_state.get_live(
                    tier=qstr("tier", "certain"),
                    q=qstr("q", ""),
                    page=qint("page", 1),
                    page_size=qint("page_size", 50),
                ))
                return
            if path == "/api/photos":
                self._json(self.app_state.get_photos(
                    cat=qstr("cat", "unconfirmed"),
                    q=qstr("q", ""),
                    sort=qstr("sort", "taken"),
                    order=qstr("order", "desc"),
                    batch_only=(qstr("batch_only") == "1"),
                    year=qstr("year", ""),
                    device=qstr("device", ""),
                    ext=qstr("ext", ""),
                    page=qint("page", 1),
                    page_size=qint("page_size", 60),
                ))
                return
            if path == "/api/photos/clusters":
                self._json({"clusters": self.app_state.get_photo_clusters()})
                return
            if path == "/api/videos":
                self._json(self.app_state.get_videos(
                    cat=qstr("cat", "all"),
                    q=qstr("q", ""),
                    sort=qstr("sort", "duration"),
                    order=qstr("order", "desc"),
                    page=qint("page", 1),
                    page_size=qint("page_size", 60),
                ))
                return
            if path == "/api/oneclick/preview":
                self._json(self._oneclick_preview())
                return
            if path == "/api/history":
                self._json(self.app_state.get_history())
                return
            if path == "/api/history/batch":
                bid = qint("id", 0)
                if bid <= 0:
                    self._json({"ok": False, "error": "缺少批次号"}, 400)
                    return
                res = self.app_state.get_batch_detail(bid)
                self._json(res, 200 if res.get("ok") else 404)
                return
            if path == "/api/settings":
                self._json(self.app_state.get_settings())
                return
            if path == "/api/categories":
                self._json(self.app_state.get_categories())
                return
            if path == "/api/errors":
                self._json(self.app_state.get_errors(limit=qint("limit", 200)))
                return
            if path == "/api/ollama/env":
                self._json(self.app_state.ollama_env())
                return
            if path == "/api/ollama/pull/status":
                self._json(self.app_state.ollama_pull.snapshot())
                return
            if path == "/api/cache/history-sources":
                self._json(self.app_state.list_history_caches())
                return
            if path == "/api/thumb":
                self._serve_thumb(qint("id", 0), qstr("mode", "photo"))
                return
            if path == "/api/media":
                self._serve_media(qint("id", 0))
                return
            if path.startswith("/api/media/"):
                seg = path[len("/api/media/"):].strip("/")
                if seg.isdigit():
                    self._serve_media(int(seg))
                    return

            self._json({"error": "接口不存在"}, 404)


    def _serve_thumb(self, file_id: int, mode: str) -> None:
        no_cache = {"Cache-Control": "no-store"}
        if file_id <= 0:
            self._send_bytes(_placeholder_svg("无图"), "image/svg+xml", 200, no_cache)
            return
        r = self.app_state.db.q1(
            "SELECT path, kind, size, mtime, motion_offset, motion_length FROM files WHERE id=?",
            (file_id,),
        )
        if not r or not r["path"]:
            self._send_bytes(_placeholder_svg("文件不在"), "image/svg+xml", 200, no_cache)
            return
        if not self.app_state.drive_reachable(r["path"]):
            self._send_bytes(_placeholder_svg("磁盘离线"), "image/svg+xml", 200, no_cache)
            return
        motion = None
        if mode == "motion" and (r["motion_offset"] or 0) > 0:
            motion = (int(r["motion_offset"]), int(r["motion_length"] or 0))

        # 极速快路径：磁盘在线时，先用 DB 中的 (size, mtime) 直查本地 SSD 缩略图缓存；
        # 命中则 0 次 NAS/SMB stat、不占解码信号量，毫秒级直发。
        cp = None
        f_size = int(r["size"] or 0)
        f_mtime = float(r["mtime"] or 0)
        if f_size >= 0 and f_mtime > 0:
            cand = thumbs.cache_path_known(
                r["path"], f_size, f_mtime,
                size=thumbs.THUMB_SIZE, variant=thumbs.thumb_variant(motion),
            )
            try:
                if cand.is_file() and cand.stat().st_size > 0:
                    cp = cand
            except OSError:
                cp = None

        if cp is None:
            if not os.path.isfile(r["path"]):
                self._send_bytes(_placeholder_svg("文件不在"), "image/svg+xml", 200, no_cache)
                return
            with self.app_state._thumb_sem:
                cp = thumbs.ensure(
                    r["path"], size=thumbs.THUMB_SIZE, motion=motion,
                    file_size=f_size if f_mtime > 0 else None,
                    file_mtime=f_mtime if f_mtime > 0 else None,
                )
        if cp is None or not cp.exists():
            self._send_bytes(_placeholder_svg("读不出"), "image/svg+xml", 200, no_cache)
            return
        epoch = self.app_state._ensure_cache_epoch()
        etag_seed = f"{cp.name}|{file_id}|{epoch}"
        etag = '"' + hashlib.md5(etag_seed.encode("utf-8")).hexdigest()[:16] + '"'
        cache_hdr = "private, no-cache"
        inm = (self.headers.get("If-None-Match") or "").strip()
        if inm and (inm == etag or etag in [x.strip() for x in inm.split(",")]):
            self._send_bytes(
                b"", "image/jpeg", 304,
                {"Cache-Control": cache_hdr, "ETag": etag},
            )
            return
        data = cp.read_bytes()
        self._send_bytes(
            data, "image/jpeg", 200,
            {"Cache-Control": cache_hdr, "ETag": etag},
        )

    def _serve_media(self, file_id: int) -> None:
        r = self.app_state.db.q1("SELECT path, ext, kind, size, mtime FROM files WHERE id=?", (file_id,))
        if not r or not r["path"]:
            self._send_bytes(b"Not found", "text/plain", 404)
            return
        p = Path(r["path"])
        ext = p.suffix.lower()
        # 浏览器不直接解 HEIC/TIFF/RAW，用磁盘缓存的高清预览 JPEG（二次打开 <5ms）
        if r["kind"] == "photo" and ext in (".heic", ".heif", ".tif", ".tiff", ".bmp", ".dng", ".cr2", ".nef", ".arw"):
            f_size = int(r["size"] or 0)
            f_mtime = float(r["mtime"] or 0)
            cp = None
            if f_size >= 0 and f_mtime > 0:
                cand = thumbs.cache_path_known(p, f_size, f_mtime, size=thumbs.PREVIEW_SIZE)
                try:
                    if cand.is_file() and cand.stat().st_size > 0:
                        cp = cand
                except OSError:
                    cp = None
            if cp is None:
                if not self.app_state.drive_reachable(r["path"]):
                    self._send_bytes(b"Drive offline", "text/plain", 503, {"Cache-Control": "no-store"})
                    return
                if not os.path.isfile(r["path"]):
                    self._send_bytes(b"Not found", "text/plain", 404)
                    return
                with self.app_state._thumb_sem:
                    cp = thumbs.ensure(
                        p, size=thumbs.PREVIEW_SIZE,
                        file_size=f_size if f_mtime > 0 else None,
                        file_mtime=f_mtime if f_mtime > 0 else None,
                    )
            if cp is None or not cp.exists():
                self._send_bytes(_placeholder_svg("无法预览"), "image/svg+xml", 200, {"Cache-Control": "no-store"})
                return
            self._send_bytes(
                cp.read_bytes(), "image/jpeg", 200,
                {"Cache-Control": "private, max-age=3600"},
            )
            return
        if not self.app_state.drive_reachable(r["path"]):
            self._send_bytes(b"Drive offline", "text/plain", 503, {"Cache-Control": "no-store"})
            return
        if not os.path.isfile(r["path"]):
            self._send_bytes(b"Not found", "text/plain", 404)
            return

        ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        if ext == ".mov":
            ctype = "video/mp4"
        size = p.stat().st_size
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            if size <= 0:
                self._send_bytes(b"", "text/plain", HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                                 {"Content-Range": "bytes */0"})
                return
            spec = rng[6:].split(",")[0].strip()
            if "-" not in spec:
                self._send_bytes(b"", "text/plain", HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                                 {"Content-Range": f"bytes */{size}"})
                return
            s_str, _, e_str = spec.partition("-")
            try:
                if not s_str and e_str:
                    suffix = int(e_str)
                    if suffix <= 0:
                        raise ValueError("invalid suffix")
                    start = max(0, size - suffix)
                    end = size - 1
                else:
                    start = int(s_str)
                    end = int(e_str) if e_str else min(size - 1, start + 2 * 1024 * 1024 - 1)
            except ValueError:
                self._send_bytes(b"", "text/plain", HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                                 {"Content-Range": f"bytes */{size}"})
                return
            if start < 0 or start >= size or end < start:
                self._send_bytes(b"", "text/plain", HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                                 {"Content-Range": f"bytes */{size}"})
                return
            end = min(end, size - 1)
            length = end - start + 1
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "private, no-cache")
            self.end_headers()
            self._headers_sent = True
            try:
                with open(p, "rb") as f:
                    f.seek(start)
                    remain = length
                    while remain > 0:
                        chunk = f.read(min(256 * 1024, remain))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remain -= len(chunk)
            except OSError:
                self.close_connection = True
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "private, no-cache")
        self.end_headers()
        self._headers_sent = True
        try:
            with open(p, "rb") as f:
                while True:
                    chunk = f.read(256 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except OSError:
            self.close_connection = True
