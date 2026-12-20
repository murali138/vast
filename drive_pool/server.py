"""Multi-threaded HTTP server and REST API for DrivePool."""
import base64
import hmac
import html
import json
import os
import tempfile
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional

from .database import get_db_path, get_temp_dir, init_db
from .repository import DrivePoolRepository, PoolError

STATIC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "static"))
MAX_JSON_BYTES = 2 * 1024 * 1024        # 2 MB for JSON API bodies
MAX_UPLOAD_BYTES = 10 * 1024 ** 3       # 10 GB max single upload stream


def _sanitize_header_filename(name: str) -> str:
    safe = (name or "download").replace('"', "").replace("\r", "").replace("\n", "")
    return safe or "download"


class DrivePoolRequestHandler(SimpleHTTPRequestHandler):
    repo: DrivePoolRepository = None  # injected by create_server

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=STATIC_DIR, **kwargs)

    def log_message(self, format: str, *args: Any) -> None:
        if os.environ.get("DRIVE_POOL_QUIET_LOGS") == "1":
            return
        super().log_message(format, *args)

    def _base_url(self) -> str:
        env_url = (
            os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
            or os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
        )
        if env_url:
            return env_url
        proto = self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        if proto not in ("http", "https"):
            proto = "http"
        host = (
            self.headers.get("X-Forwarded-Host", "").split(",")[0].strip()
            or self.headers.get("Host", "").strip()
        )
        if host:
            return f"{proto}://{host}"
        port = self.server.server_address[1]
        return f"http://127.0.0.1:{port}"

    def _check_access_auth(self, path: str) -> bool:
        """Enforce optional HTTP Basic Auth when DRIVE_POOL_PASSWORD is set."""
        expected = os.environ.get("DRIVE_POOL_PASSWORD", "")
        if not expected:
            return True
        if path in ("/api/health", "/api/oauth/callback"):
            return True
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8", errors="replace")
                if ":" in decoded:
                    _, password = decoded.split(":", 1)
                    if hmac.compare_digest(password.encode("utf-8"), expected.encode("utf-8")):
                        return True
            except Exception:
                pass
        body = b"Authentication required."
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="DrivePool"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)
        return False

    def _read_json(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        if length > MAX_JSON_BYTES:
            raise PoolError("JSON request payload too large.", status_code=413)
        raw = self.rfile.read(length) or b""
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise PoolError("Invalid JSON request body.") from exc
        if not isinstance(data, dict):
            raise PoolError("JSON body must be an object.")
        return data

    def _send_json(self, status: int, data: Any) -> None:
        body = json.dumps(data, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json(status, {"error": message})

    def _send_oauth_result_html(self, success: bool, title: str, message: str) -> None:
        color = "#059669" if success else "#DC2626"
        bg = "#ECFDF5" if success else "#FEF2F2"
        badge = "Connected" if success else "Connection Failed"
        safe_title = html.escape(title)
        safe_msg = html.escape(message)
        redirect_script = (
            "setTimeout(function(){ window.location.href = '/?connected=1'; }, 1200);"
            if success
            else ""
        )
        doc = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>{safe_title} — DrivePool</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; background: #F8FAFC; color: #0F172A; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 1rem; }}
    .card {{ background: #fff; border: 1px solid #E2E8F0; border-radius: 16px; max-width: 440px; width: 100%; padding: 2rem; box-shadow: 0 10px 30px rgba(15,23,42,.08); text-align: center; }}
    .badge {{ display: inline-block; padding: .3rem .8rem; border-radius: 999px; font-size: .8rem; font-weight: 600; color: {color}; background: {bg}; margin-bottom: 1rem; }}
    h1 {{ font-size: 1.35rem; margin: 0 0 .5rem; }}
    p {{ color: #475569; line-height: 1.5; margin: 0 0 1.5rem; font-size: .95rem; }}
    a {{ display: inline-block; background: #4F46E5; color: #fff; text-decoration: none; padding: .7rem 1.4rem; border-radius: 10px; font-weight: 600; font-size: .92rem; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">{badge}</div>
    <h1>{safe_title}</h1>
    <p>{safe_msg}</p>
    <a href="/">Return to DrivePool Dashboard</a>
  </div>
  <script>{redirect_script}</script>
</body>
</html>"""
        raw = doc.encode("utf-8")
        self.send_response(200 if success else 400)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    # ------------------------------------------------------------------
    # HTTP Method Routing
    # ------------------------------------------------------------------
    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if not self._check_access_auth(path):
            return

        if path.startswith("/api/"):
            try:
                self._handle_api_get(path, qs)
            except PoolError as exc:
                self._send_error_json(exc.status_code, str(exc))
            except Exception as exc:
                self._send_error_json(500, f"Internal server error: {exc}")
            return

        # Serve SPA static files (fallback to index.html for client routes)
        rel = path.lstrip("/")
        target = os.path.normpath(os.path.join(STATIC_DIR, rel))
        if not target.startswith(STATIC_DIR) or not os.path.isfile(target):
            self.path = "/index.html"
        super().do_GET()

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        if not self._check_access_auth(path):
            return
        if not path.startswith("/api/"):
            self._send_error_json(404, "Not found.")
            return
        try:
            self._handle_api_post(path, qs)
        except PoolError as exc:
            self._send_error_json(exc.status_code, str(exc))
        except Exception as exc:
            self._send_error_json(500, f"Internal server error: {exc}")

    def do_PATCH(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if not self._check_access_auth(path):
            return
        if not path.startswith("/api/"):
            self._send_error_json(404, "Not found.")
            return
        try:
            self._handle_api_patch(path)
        except PoolError as exc:
            self._send_error_json(exc.status_code, str(exc))
        except Exception as exc:
            self._send_error_json(500, f"Internal server error: {exc}")

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        if not self._check_access_auth(path):
            return
        if not path.startswith("/api/"):
            self._send_error_json(404, "Not found.")
            return
        try:
            self._handle_api_delete(path, qs)
        except PoolError as exc:
            self._send_error_json(exc.status_code, str(exc))
        except Exception as exc:
            self._send_error_json(500, f"Internal server error: {exc}")

    # ------------------------------------------------------------------
    # GET Endpoints
    # ------------------------------------------------------------------
    def _handle_api_get(self, path: str, qs: Dict[str, list]) -> None:
        if path == "/api/health":
            self._send_json(200, {"ok": True, "service": "drive_pool"})
            return

        if path == "/api/summary":
            self._send_json(200, self.repo.get_pool_summary())
            return

        if path == "/api/accounts":
            self._send_json(200, {"accounts": self.repo.list_accounts()})
            return

        if path == "/api/settings":
            settings = self.repo.get_public_settings()
            settings["redirect_uri"] = f"{self._base_url()}/api/oauth/callback"
            self._send_json(200, settings)
            return

        if path == "/api/activity":
            limit = int(qs.get("limit", ["25"])[0] or 25)
            self._send_json(200, {"activity": self.repo.list_activity(limit=limit)})
            return

        if path == "/api/files":
            search = qs.get("q", [""])[0]
            acct_raw = qs.get("account_id", [""])[0].strip()
            account_id = int(acct_raw) if acct_raw.isdigit() else None
            category = qs.get("category", ["all"])[0]
            starred_only = qs.get("starred", ["0"])[0] in ("1", "true")
            sort_by = qs.get("sort_by", ["modified"])[0]
            sort_dir = qs.get("sort_dir", ["desc"])[0]
            self._send_json(
                200,
                self.repo.list_files(
                    search=search,
                    account_id=account_id,
                    category=category,
                    starred_only=starred_only,
                    sort_by=sort_by,
                    sort_dir=sort_dir,
                ),
            )
            return

        if path == "/api/files/download":
            file_key = qs.get("key", [""])[0].strip()
            if not file_key:
                raise PoolError("Missing file key.")
            gen, content_type, filename, content_len = self.repo.open_download(file_key)
            self.send_response(200)
            self.send_header("Content-Type", content_type or "application/octet-stream")
            safe_hdr = _sanitize_header_filename(filename)
            encoded = urllib.parse.quote(filename, safe="")
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="{safe_hdr}"; filename*=UTF-8\'\'{encoded}',
            )
            if content_len is not None:
                self.send_header("Content-Length", str(content_len))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                for chunk in gen:
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        if path == "/api/oauth/callback":
            err = qs.get("error", [""])[0]
            if err:
                desc = qs.get("error_description", [err])[0]
                self._send_oauth_result_html(False, "Google Sign-In Cancelled", desc)
                return
            code = qs.get("code", [""])[0]
            state = qs.get("state", [""])[0]
            try:
                acct = self.repo.complete_oauth_callback(code=code, state=state)
                gb = acct["quota_limit"] / (1024 ** 3) if acct["quota_limit"] else 0
                self._send_oauth_result_html(
                    True,
                    f"Linked {acct['email']}",
                    f"Added {gb:.1f} GB Drive storage to your unified pool. Redirecting back to dashboard...",
                )
            except PoolError as exc:
                self._send_oauth_result_html(False, "Could Not Link Account", str(exc))
            return

        self._send_error_json(404, f"Unknown endpoint: {path}")

    # ------------------------------------------------------------------
    # POST Endpoints
    # ------------------------------------------------------------------
    def _handle_api_post(self, path: str, qs: Dict[str, list]) -> None:
        if path == "/api/upload":
            self._handle_stream_upload(qs)
            return

        body = self._read_json()

        if path == "/api/oauth/start":
            redirect_uri = f"{self._base_url()}/api/oauth/callback"
            auth_url = self.repo.start_oauth_flow(
                redirect_uri=redirect_uri,
                nickname=str(body.get("nickname", "")),
                color=str(body.get("color", "")),
            )
            self._send_json(200, {"auth_url": auth_url, "redirect_uri": redirect_uri})
            return

        if path == "/api/settings/import-json":
            raw_json = str(body.get("json", ""))
            if not raw_json.strip():
                raise PoolError("Paste your Google client_secret.json contents.")
            settings = self.repo.import_oauth_json(raw_json)
            settings["redirect_uri"] = f"{self._base_url()}/api/oauth/callback"
            self._send_json(200, settings)
            return

        if path == "/api/demo/seed":
            self._send_json(200, self.repo.seed_demo_pool())
            return

        if path == "/api/demo/accounts":
            acct = self.repo.add_demo_account(
                email=str(body.get("email", "")),
                nickname=str(body.get("nickname", "")),
                quota_gb=float(body.get("quota_gb", 15.0)),
                used_gb=float(body.get("used_gb", 0.0)),
                color=str(body.get("color", "")),
            )
            self._send_json(201, {"account": acct, "summary": self.repo.get_pool_summary()})
            return

        if path == "/api/demo/clear":
            self._send_json(200, self.repo.clear_demo_accounts())
            return

        if path == "/api/sync":
            acct_id = body.get("account_id")
            if acct_id is not None:
                acct = self.repo.sync_account(int(acct_id))
                self._send_json(200, {"account": acct, "summary": self.repo.get_pool_summary()})
            else:
                self._send_json(200, self.repo.sync_all_accounts())
            return

        if path == "/api/upload/plan":
            size_bytes = int(body.get("size_bytes", 0) or 0)
            target_raw = body.get("target_account_id")
            target_id = int(target_raw) if target_raw not in (None, "", "auto") else None
            allow_split = body.get("allow_split")
            force_split = bool(body.get("force_split", False))
            strategy = body.get("strategy") or None
            plan = self.repo.plan_upload_route(
                file_size=size_bytes,
                strategy=strategy,
                target_account_id=target_id,
                allow_split=allow_split,
                force_split=force_split,
            )
            # Strip unneeded internal fields for clean preview
            preview = {
                "mode": plan["mode"],
                "strategy": plan["strategy"],
                "account": (
                    {
                        "id": plan["account"]["id"],
                        "email": plan["account"]["email"],
                        "nickname": plan["account"]["nickname"],
                        "color": plan["account"]["color"],
                        "quota_free": plan["account"]["quota_free"],
                    }
                    if plan["account"]
                    else None
                ),
                "chunks": [
                    {
                        "chunk_index": c["chunk_index"],
                        "account_id": c["account"]["id"],
                        "email": c["account"]["email"],
                        "nickname": c["account"]["nickname"],
                        "color": c["account"]["color"],
                        "chunk_size": c["chunk_size"],
                    }
                    for c in plan["chunks"]
                ],
            }
            self._send_json(200, preview)
            return

        if path == "/api/files/move":
            file_key = str(body.get("file_key", "")).strip()
            target_id = body.get("target_account_id")
            if not file_key or target_id is None:
                raise PoolError("Provide file_key and target_account_id.")
            result = self.repo.move_file_to_account(file_key, int(target_id))
            self._send_json(200, result)
            return

        self._send_error_json(404, f"Unknown endpoint: {path}")

    def _handle_stream_upload(self, qs: Dict[str, list]) -> None:
        filename = qs.get("name", [""])[0].strip()
        if not filename:
            raise PoolError("Missing file name.")
        mime_type = qs.get("mime", [""])[0].strip()
        strategy = qs.get("strategy", [""])[0].strip() or None
        target_raw = qs.get("target_account_id", [""])[0].strip()
        target_id = int(target_raw) if target_raw.isdigit() else None
        allow_split_raw = qs.get("allow_split", [""])[0].strip()
        allow_split = None if allow_split_raw == "" else (allow_split_raw in ("1", "true"))
        force_split = qs.get("force_split", ["0"])[0].strip() in ("1", "true")

        content_length = int(self.headers.get("Content-Length", "0") or 0)
        if content_length < 0 or content_length > MAX_UPLOAD_BYTES:
            raise PoolError("Upload exceeds maximum allowed size (10 GB).", status_code=413)

        tmp_fd, tmp_path = tempfile.mkstemp(dir=get_temp_dir(), prefix="up_")
        os.close(tmp_fd)
        try:
            remaining = content_length
            with open(tmp_path, "wb") as out_f:
                while remaining > 0:
                    chunk = self.rfile.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    out_f.write(chunk)
                    remaining -= len(chunk)

            res = self.repo.upload_file_from_path(
                temp_path=tmp_path,
                filename=filename,
                mime_type=mime_type,
                strategy=strategy,
                target_account_id=target_id,
                allow_split=allow_split,
                force_split=force_split,
            )
            self._send_json(201, res)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    # ------------------------------------------------------------------
    # PATCH Endpoints
    # ------------------------------------------------------------------
    def _handle_api_patch(self, path: str) -> None:
        body = self._read_json()

        if path == "/api/settings":
            settings = self.repo.update_settings(body)
            settings["redirect_uri"] = f"{self._base_url()}/api/oauth/callback"
            self._send_json(200, settings)
            return

        if path.startswith("/api/accounts/"):
            acct_id_str = path.split("/api/accounts/", 1)[1].strip("/")
            if not acct_id_str.isdigit():
                raise PoolError("Invalid account ID.")
            updated = self.repo.update_account(int(acct_id_str), body)
            self._send_json(200, {"account": updated})
            return

        if path == "/api/files/rename":
            file_key = str(body.get("file_key", "")).strip()
            new_name = str(body.get("name", "")).strip()
            if not file_key or not new_name:
                raise PoolError("Provide file_key and new name.")
            self._send_json(200, self.repo.rename_item(file_key, new_name))
            return

        if path == "/api/files/star":
            file_key = str(body.get("file_key", "")).strip()
            starred = bool(body.get("is_starred", False))
            if not file_key:
                raise PoolError("Provide file_key.")
            self._send_json(200, self.repo.toggle_star(file_key, starred))
            return

        self._send_error_json(404, f"Unknown endpoint: {path}")

    # ------------------------------------------------------------------
    # DELETE Endpoints
    # ------------------------------------------------------------------
    def _handle_api_delete(self, path: str, qs: Dict[str, list]) -> None:
        if path.startswith("/api/accounts/"):
            acct_id_str = path.split("/api/accounts/", 1)[1].strip("/")
            if not acct_id_str.isdigit():
                raise PoolError("Invalid account ID.")
            revoke = qs.get("revoke", ["1"])[0] in ("1", "true")
            self._send_json(200, self.repo.remove_account(int(acct_id_str), revoke_google=revoke))
            return

        if path == "/api/files":
            file_key = qs.get("key", [""])[0].strip()
            permanent = qs.get("permanent", ["0"])[0] in ("1", "true")
            if not file_key:
                raise PoolError("Missing file key.")
            self._send_json(200, self.repo.delete_item(file_key, permanent=permanent))
            return

        self._send_error_json(404, f"Unknown endpoint: {path}")


def create_server(
    host: str = "127.0.0.1",
    port: int = 8095,
    db_path: Optional[str] = None,
) -> ThreadingHTTPServer:
    resolved_db = init_db(db_path or get_db_path())
    repo = DrivePoolRepository(resolved_db)

    class _BoundHandler(DrivePoolRequestHandler):
        pass

    _BoundHandler.repo = repo
    return ThreadingHTTPServer((host, port), _BoundHandler)
