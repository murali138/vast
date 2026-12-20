"""Pure-stdlib Google OAuth 2.0 (PKCE) and Google Drive API v3 client."""
import base64
import datetime
import hashlib
import http.client
import json
import os
import secrets
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, BinaryIO, Dict, Iterator, List, Optional, Tuple

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GOOGLE_DRIVE_API = "https://www.googleapis.com/drive/v3"
GOOGLE_UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "openid",
    "email",
    "profile",
]

POOL_FOLDER_NAME = "DrivePool_Chunks"

# Export mappings for native Google Workspace documents
GOOGLE_EXPORT_MAP: Dict[str, Tuple[str, str]] = {
    "application/vnd.google-apps.document": (
        "application/pdf",
        ".pdf",
    ),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
    ),
    "application/vnd.google-apps.presentation": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".pptx",
    ),
    "application/vnd.google-apps.drawing": (
        "image/png",
        ".png",
    ),
}


class GoogleAPIError(RuntimeError):
    """Structured error from Google OAuth or Drive REST API."""

    def __init__(self, message: str, status_code: int = 0, reason: str = ""):
        super().__init__(message)
        self.status_code = status_code
        self.reason = reason


def generate_pkce_pair() -> Tuple[str, str]:
    """Generate RFC 7636 PKCE (code_verifier, code_challenge S256)."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_auth_url(
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    auth_uri: str = GOOGLE_AUTH_URL,
) -> str:
    """Build Google OAuth 2.0 consent URL forcing account selection & offline refresh token."""
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(GOOGLE_SCOPES),
        "access_type": "offline",
        "prompt": "consent select_account",
        "include_granted_scopes": "true",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return f"{auth_uri}?{urllib.parse.urlencode(params)}"


def parse_client_secret_json(raw_json: str) -> Dict[str, str]:
    """Parse Google Cloud Console client_secret.json (web or installed format)."""
    data = json.loads(raw_json)
    if not isinstance(data, dict):
        raise ValueError("Invalid client_secret.json: expected a JSON object.")
    section = data.get("web") or data.get("installed")
    if not isinstance(section, dict):
        if "client_id" in data:
            section = data
        else:
            raise ValueError("JSON must contain a 'web' or 'installed' OAuth client configuration.")
    client_id = str(section.get("client_id", "")).strip()
    client_secret = str(section.get("client_secret", "")).strip()
    if not client_id:
        raise ValueError("Missing client_id in OAuth credentials JSON.")
    return {
        "oauth_client_id": client_id,
        "oauth_client_secret": client_secret,
        "oauth_auth_uri": str(section.get("auth_uri", GOOGLE_AUTH_URL)).strip() or GOOGLE_AUTH_URL,
        "oauth_token_uri": str(section.get("token_uri", GOOGLE_TOKEN_URL)).strip() or GOOGLE_TOKEN_URL,
    }


def _parse_http_error(exc: urllib.error.HTTPError) -> GoogleAPIError:
    status = exc.code
    raw = b""
    try:
        raw = exc.read() or b""
    except Exception:
        pass
    msg = f"Google API returned HTTP {status}"
    reason = ""
    if raw:
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(payload, dict):
                if "error_description" in payload:
                    msg = f"{payload.get('error', 'oauth_error')}: {payload['error_description']}"
                    reason = str(payload.get("error", ""))
                elif isinstance(payload.get("error"), dict):
                    err = payload["error"]
                    msg = err.get("message") or msg
                    errors = err.get("errors") or []
                    if errors and isinstance(errors[0], dict):
                        reason = str(errors[0].get("reason", ""))
                elif isinstance(payload.get("error"), str):
                    msg = payload["error"]
                    reason = msg
        except Exception:
            snippet = raw.decode("utf-8", errors="replace").strip()[:200]
            if snippet:
                msg = f"Google API error ({status}): {snippet}"
    return GoogleAPIError(msg, status_code=status, reason=reason)


def _request_json(
    url: str,
    method: str = "GET",
    headers: Optional[Dict[str, str]] = None,
    data: Optional[bytes] = None,
    timeout: int = 30,
) -> Dict[str, Any]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            if not body:
                return {}
            return json.loads(body.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise _parse_http_error(exc) from exc
    except urllib.error.URLError as exc:
        raise GoogleAPIError(f"Network error contacting Google: {exc.reason}") from exc


def compute_expiry_iso(expires_in: int) -> str:
    dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
        seconds=max(0, int(expires_in) - 60)
    )
    return dt.isoformat()


def is_token_expired(expiry_iso: str) -> bool:
    if not expiry_iso:
        return True
    try:
        exp = datetime.datetime.fromisoformat(expiry_iso)
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=datetime.timezone.utc)
        return datetime.datetime.now(datetime.timezone.utc) >= exp
    except Exception:
        return True


def exchange_code_for_tokens(
    code: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    code_verifier: str,
    token_uri: str = GOOGLE_TOKEN_URL,
) -> Dict[str, Any]:
    form = {
        "code": code,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
        "code_verifier": code_verifier,
    }
    if client_secret:
        form["client_secret"] = client_secret
    data = urllib.parse.urlencode(form).encode("utf-8")
    return _request_json(
        token_uri,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=data,
    )


def refresh_access_token(
    refresh_token: str,
    client_id: str,
    client_secret: str,
    token_uri: str = GOOGLE_TOKEN_URL,
) -> Dict[str, Any]:
    form = {
        "refresh_token": refresh_token,
        "client_id": client_id,
        "grant_type": "refresh_token",
    }
    if client_secret:
        form["client_secret"] = client_secret
    data = urllib.parse.urlencode(form).encode("utf-8")
    return _request_json(
        token_uri,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=data,
    )


def revoke_token(token: str) -> None:
    if not token:
        return
    data = urllib.parse.urlencode({"token": token}).encode("utf-8")
    try:
        _request_json(
            GOOGLE_REVOKE_URL,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=data,
            timeout=15,
        )
    except Exception:
        # Best-effort revoke
        pass


def get_about(access_token: str) -> Dict[str, Any]:
    params = urllib.parse.urlencode({"fields": "user(displayName,emailAddress,photoLink),storageQuota"})
    return _request_json(
        f"{GOOGLE_DRIVE_API}/about?{params}",
        headers={"Authorization": f"Bearer {access_token}"},
    )


def list_all_files(
    access_token: str,
    include_trashed: bool = False,
    max_pages: int = 20,
) -> List[Dict[str, Any]]:
    files: List[Dict[str, Any]] = []
    page_token: Optional[str] = None
    query = "trashed = false" if not include_trashed else ""
    fields = (
        "nextPageToken,files("
        "id,name,mimeType,size,parents,starred,trashed,"
        "webViewLink,iconLink,modifiedTime,createdTime,md5Checksum,appProperties"
        ")"
    )
    for _ in range(max_pages):
        params: Dict[str, str] = {
            "pageSize": "200",
            "fields": fields,
            "supportsAllDrives": "false",
            "spaces": "drive",
        }
        if query:
            params["q"] = query
        if page_token:
            params["pageToken"] = page_token
        resp = _request_json(
            f"{GOOGLE_DRIVE_API}/files?{urllib.parse.urlencode(params)}",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=45,
        )
        batch = resp.get("files") or []
        files.extend(batch)
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return files


def ensure_pool_folder(access_token: str, existing_folder_id: str = "") -> str:
    """Ensure the DrivePool_Chunks folder exists on the given Google Drive."""
    if existing_folder_id:
        try:
            meta = _request_json(
                f"{GOOGLE_DRIVE_API}/files/{urllib.parse.quote(existing_folder_id)}?fields=id,trashed,mimeType",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if meta.get("id") and not meta.get("trashed"):
                return str(meta["id"])
        except GoogleAPIError as exc:
            if exc.status_code not in (404, 403):
                raise

    # Search for existing folder
    q = (
        f"name = '{POOL_FOLDER_NAME}' and "
        "mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    )
    params = urllib.parse.urlencode({"q": q, "fields": "files(id,name)", "pageSize": "5"})
    found = _request_json(
        f"{GOOGLE_DRIVE_API}/files?{params}",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    items = found.get("files") or []
    if items:
        return str(items[0]["id"])

    # Create folder
    metadata = {
        "name": POOL_FOLDER_NAME,
        "mimeType": "application/vnd.google-apps.folder",
        "appProperties": {"drivepool_internal": "1"},
    }
    created = _request_json(
        f"{GOOGLE_DRIVE_API}/files?fields=id",
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=utf-8",
        },
        data=json.dumps(metadata).encode("utf-8"),
    )
    return str(created["id"])


def upload_resumable_stream(
    access_token: str,
    name: str,
    mime_type: str,
    stream: BinaryIO,
    total_size: int,
    parent_id: Optional[str] = None,
    app_properties: Optional[Dict[str, str]] = None,
    chunk_size: int = 8 * 1024 * 1024,
) -> Dict[str, Any]:
    """Upload a file stream to Google Drive using resumable upload protocol."""
    metadata: Dict[str, Any] = {"name": name}
    if parent_id:
        metadata["parents"] = [parent_id]
    if app_properties:
        metadata["appProperties"] = app_properties

    meta_bytes = json.dumps(metadata).encode("utf-8")
    init_url = f"{GOOGLE_UPLOAD_API}/files?uploadType=resumable&fields=id,name,mimeType,size,parents,webViewLink,modifiedTime,createdTime,md5Checksum,appProperties"
    init_req = urllib.request.Request(
        init_url,
        data=meta_bytes,
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=utf-8",
            "X-Upload-Content-Type": mime_type or "application/octet-stream",
            "X-Upload-Content-Length": str(total_size),
        },
    )
    try:
        with urllib.request.urlopen(init_req, timeout=30) as resp:
            upload_url = resp.headers.get("Location")
    except urllib.error.HTTPError as exc:
        raise _parse_http_error(exc) from exc
    except urllib.error.URLError as exc:
        raise GoogleAPIError(f"Failed to start resumable upload: {exc.reason}") from exc

    if not upload_url:
        raise GoogleAPIError("Google Drive did not return a resumable upload Location header.")

    # Empty file edge case
    if total_size == 0:
        put_req = urllib.request.Request(
            upload_url,
            data=b"",
            method="PUT",
            headers={
                "Content-Length": "0",
                "Content-Type": mime_type or "application/octet-stream",
            },
        )
        try:
            with urllib.request.urlopen(put_req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise _parse_http_error(exc) from exc

    parsed = urllib.parse.urlparse(upload_url)
    offset = 0
    while offset < total_size:
        to_read = min(chunk_size, total_size - offset)
        block = stream.read(to_read)
        if not block:
            break
        end = offset + len(block) - 1
        conn = http.client.HTTPSConnection(parsed.netloc, timeout=180)
        try:
            path = parsed.path
            if parsed.query:
                path = f"{path}?{parsed.query}"
            headers = {
                "Content-Length": str(len(block)),
                "Content-Type": mime_type or "application/octet-stream",
                "Content-Range": f"bytes {offset}-{end}/{total_size}",
            }
            conn.request("PUT", path, body=block, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            if resp.status in (200, 201):
                return json.loads(body.decode("utf-8")) if body else {}
            if resp.status == 308:
                offset += len(block)
                continue
            snippet = body.decode("utf-8", errors="replace")[:300]
            raise GoogleAPIError(f"Upload chunk failed ({resp.status}): {snippet}", status_code=resp.status)
        finally:
            conn.close()

    raise GoogleAPIError("Upload ended unexpectedly before Google Drive finalized the file.")


def open_download_stream(
    access_token: str,
    drive_file_id: str,
    mime_type: str = "",
    filename: str = "",
) -> Tuple[Any, str, str]:
    """Open streaming HTTP response for a Drive file download (or Workspace export).

    Returns (http_response, resolved_content_type, resolved_filename).
    Caller is responsible for closing http_response.
    """
    fid = urllib.parse.quote(drive_file_id)
    if mime_type in GOOGLE_EXPORT_MAP:
        export_mime, ext = GOOGLE_EXPORT_MAP[mime_type]
        url = f"{GOOGLE_DRIVE_API}/files/{fid}/export?mimeType={urllib.parse.quote(export_mime)}"
        out_name = filename if filename.lower().endswith(ext) else f"{filename}{ext}"
        out_mime = export_mime
    else:
        url = f"{GOOGLE_DRIVE_API}/files/{fid}?alt=media"
        out_name = filename or "download"
        out_mime = mime_type or "application/octet-stream"

    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {access_token}"})
    try:
        resp = urllib.request.urlopen(req, timeout=120)
        return resp, out_mime, out_name
    except urllib.error.HTTPError as exc:
        raise _parse_http_error(exc) from exc
    except urllib.error.URLError as exc:
        raise GoogleAPIError(f"Download network error: {exc.reason}") from exc


def iter_response_chunks(resp: Any, block_size: int = 256 * 1024) -> Iterator[bytes]:
    try:
        while True:
            chunk = resp.read(block_size)
            if not chunk:
                break
            yield chunk
    finally:
        resp.close()


def rename_file(access_token: str, drive_file_id: str, new_name: str) -> Dict[str, Any]:
    fid = urllib.parse.quote(drive_file_id)
    return _request_json(
        f"{GOOGLE_DRIVE_API}/files/{fid}?fields=id,name,modifiedTime",
        method="PATCH",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=utf-8",
        },
        data=json.dumps({"name": new_name}).encode("utf-8"),
    )


def set_starred(access_token: str, drive_file_id: str, starred: bool) -> Dict[str, Any]:
    fid = urllib.parse.quote(drive_file_id)
    return _request_json(
        f"{GOOGLE_DRIVE_API}/files/{fid}?fields=id,starred",
        method="PATCH",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=utf-8",
        },
        data=json.dumps({"starred": bool(starred)}).encode("utf-8"),
    )


def delete_file(access_token: str, drive_file_id: str, permanent: bool = False) -> None:
    fid = urllib.parse.quote(drive_file_id)
    if permanent:
        _request_json(
            f"{GOOGLE_DRIVE_API}/files/{fid}",
            method="DELETE",
            headers={"Authorization": f"Bearer {access_token}"},
        )
    else:
        _request_json(
            f"{GOOGLE_DRIVE_API}/files/{fid}?fields=id,trashed",
            method="PATCH",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=utf-8",
            },
            data=json.dumps({"trashed": True}).encode("utf-8"),
        )
