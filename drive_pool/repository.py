"""Core pooling repository for DrivePool (Google Drive API + Demo Sandbox)."""
import contextlib
import datetime
import hashlib
import io
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import uuid
from typing import Any, BinaryIO, Dict, Iterator, List, Optional, Tuple

from . import google_drive as gd
from .database import connect_db, get_demo_dir, get_temp_dir, init_db

GB = 1024 ** 3
MB = 1024 ** 2
DEMO_ACCOUNT_QUOTA = 15 * GB

ACCOUNT_PALETTE = [
    "#4F46E5",  # Indigo
    "#0D9488",  # Teal
    "#EA580C",  # Orange
    "#DB2777",  # Pink
    "#2563EB",  # Blue
    "#16A34A",  # Green
    "#7C3AED",  # Violet
    "#D97706",  # Amber
]

FOLDER_MIME = "application/vnd.google-apps.folder"


class PoolError(RuntimeError):
    """User-facing error raised by DrivePool operations."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _safe_filename(name: str) -> str:
    cleaned = os.path.basename(name or "file").strip()
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", cleaned)
    return cleaned or "file"


def _classify_mime(mime_type: str, is_folder: bool = False) -> str:
    if is_folder or mime_type == FOLDER_MIME:
        return "folders"
    m = (mime_type or "").lower()
    if m.startswith("image/"):
        return "images"
    if m.startswith("video/"):
        return "videos"
    if m.startswith("audio/"):
        return "audio"
    if (
        "zip" in m
        or "tar" in m
        or "gzip" in m
        or "rar" in m
        or "7z" in m
        or "compressed" in m
        or "archive" in m
    ):
        return "archives"
    if (
        m.startswith("text/")
        or "pdf" in m
        or "document" in m
        or "spreadsheet" in m
        or "presentation" in m
        or "msword" in m
        or "excel" in m
        or "powerpoint" in m
        or "json" in m
        or "xml" in m
    ):
        return "documents"
    return "other"


class _LimitedReader:
    """File-like wrapper reading at most `limit` bytes from an underlying binary stream."""

    def __init__(self, stream: BinaryIO, limit: int):
        self._stream = stream
        self._remaining = max(0, int(limit))

    def read(self, size: int = -1) -> bytes:
        if self._remaining <= 0:
            return b""
        if size is None or size < 0:
            to_read = self._remaining
        else:
            to_read = min(size, self._remaining)
        data = self._stream.read(to_read)
        self._remaining -= len(data)
        return data


class DrivePoolRepository:
    """Orchestrates linked accounts, quota pooling, unified browsing, and smart routing."""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = init_db(db_path)
        self._load_env_credentials_if_empty()

    @contextlib.contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = connect_db(self.db_path)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _load_env_credentials_if_empty(self) -> None:
        env_id = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
        env_secret = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
        if not env_id:
            return
        with self._conn() as conn:
            cur = conn.execute("SELECT value FROM settings WHERE key = 'oauth_client_id'").fetchone()
            if not cur or not cur["value"]:
                conn.execute(
                    "UPDATE settings SET value = ?, updated_at = datetime('now') WHERE key = 'oauth_client_id'",
                    (env_id,),
                )
            if env_secret:
                cur_s = conn.execute("SELECT value FROM settings WHERE key = 'oauth_client_secret'").fetchone()
                if not cur_s or not cur_s["value"]:
                    conn.execute(
                        "UPDATE settings SET value = ?, updated_at = datetime('now') WHERE key = 'oauth_client_secret'",
                        (env_secret,),
                    )
            conn.commit()

    # ------------------------------------------------------------------
    # Activity Logging
    # ------------------------------------------------------------------
    def log_activity(
        self,
        action: str,
        message: str,
        account_email: str = "",
        bytes_delta: int = 0,
        level: str = "info",
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO activity_log (action, message, account_email, bytes_delta, level)
                   VALUES (?, ?, ?, ?, ?)""",
                (action, message, account_email, int(bytes_delta), level),
            )
            # Keep last 200 log entries
            conn.execute(
                """DELETE FROM activity_log WHERE id NOT IN (
                       SELECT id FROM activity_log ORDER BY id DESC LIMIT 200
                   )"""
            )
            conn.commit()

    def list_activity(self, limit: int = 25) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM activity_log ORDER BY id DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
            return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Settings & OAuth Credentials
    # ------------------------------------------------------------------
    def _get_raw_settings(self) -> Dict[str, str]:
        with self._conn() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            return {r["key"]: r["value"] for r in rows}

    def get_public_settings(self) -> Dict[str, Any]:
        raw = self._get_raw_settings()
        client_id = raw.get("oauth_client_id", "")
        client_secret = raw.get("oauth_client_secret", "")
        return {
            "routing_strategy": raw.get("routing_strategy", "most_free"),
            "reserve_buffer_mb": int(raw.get("reserve_buffer_mb", "500") or 500),
            "auto_split_large_files": raw.get("auto_split_large_files", "1") == "1",
            "chunk_size_mb": int(raw.get("chunk_size_mb", "256") or 256),
            "oauth_configured": bool(client_id),
            "oauth_client_id": client_id,
            "has_oauth_secret": bool(client_secret),
            "oauth_auth_uri": raw.get("oauth_auth_uri", gd.GOOGLE_AUTH_URL),
            "oauth_token_uri": raw.get("oauth_token_uri", gd.GOOGLE_TOKEN_URL),
        }

    def update_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        allowed_strats = {"most_free", "fill_first", "balanced"}
        updates: List[Tuple[str, str]] = []

        if "routing_strategy" in payload:
            strat = str(payload["routing_strategy"]).strip()
            if strat not in allowed_strats:
                raise PoolError("Invalid routing strategy. Choose most_free, fill_first, or balanced.")
            updates.append(("routing_strategy", strat))

        if "reserve_buffer_mb" in payload:
            try:
                buf = int(payload["reserve_buffer_mb"])
            except Exception as exc:
                raise PoolError("reserve_buffer_mb must be an integer.") from exc
            buf = max(0, min(buf, 10240))
            updates.append(("reserve_buffer_mb", str(buf)))

        if "auto_split_large_files" in payload:
            val = "1" if bool(payload["auto_split_large_files"]) else "0"
            updates.append(("auto_split_large_files", val))

        if "chunk_size_mb" in payload:
            try:
                csize = int(payload["chunk_size_mb"])
            except Exception as exc:
                raise PoolError("chunk_size_mb must be an integer.") from exc
            csize = max(1, min(csize, 2048))
            updates.append(("chunk_size_mb", str(csize)))

        if "oauth_client_id" in payload:
            updates.append(("oauth_client_id", str(payload["oauth_client_id"]).strip()))

        if "oauth_client_secret" in payload:
            sec = str(payload["oauth_client_secret"]).strip()
            if sec != "__KEEP__":
                updates.append(("oauth_client_secret", sec))

        if "oauth_auth_uri" in payload and str(payload["oauth_auth_uri"]).strip():
            updates.append(("oauth_auth_uri", str(payload["oauth_auth_uri"]).strip()))

        if "oauth_token_uri" in payload and str(payload["oauth_token_uri"]).strip():
            updates.append(("oauth_token_uri", str(payload["oauth_token_uri"]).strip()))

        if updates:
            with self._conn() as conn:
                for k, v in updates:
                    conn.execute(
                        """INSERT INTO settings (key, value, updated_at) VALUES (?, ?, datetime('now'))
                           ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')""",
                        (k, v),
                    )
                conn.commit()
            self.log_activity("settings", "Updated DrivePool configuration settings.", level="info")

        return self.get_public_settings()

    def import_oauth_json(self, raw_json: str) -> Dict[str, Any]:
        try:
            parsed = gd.parse_client_secret_json(raw_json)
        except Exception as exc:
            raise PoolError(f"Could not parse client_secret.json: {exc}") from exc
        with self._conn() as conn:
            for k, v in parsed.items():
                conn.execute(
                    """INSERT INTO settings (key, value, updated_at) VALUES (?, ?, datetime('now'))
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=datetime('now')""",
                    (k, v),
                )
            conn.commit()
        self.log_activity("oauth_config", "Imported Google OAuth client credentials JSON.", level="success")
        return self.get_public_settings()

    # ------------------------------------------------------------------
    # Account Serialization (never leaks secrets)
    # ------------------------------------------------------------------
    def _serialize_account(self, row: sqlite3.Row) -> Dict[str, Any]:
        limit = int(row["quota_limit"] or 0)
        usage = int(row["quota_usage"] or 0)
        free = max(0, limit - usage) if limit > 0 else 0
        pct = round((usage / limit) * 100, 1) if limit > 0 else 0.0
        return {
            "id": row["id"],
            "email": row["email"],
            "display_name": row["display_name"],
            "nickname": row["nickname"] or row["display_name"] or row["email"].split("@")[0],
            "avatar_url": row["avatar_url"],
            "color": row["color"],
            "provider": row["provider"],
            "is_enabled": bool(row["is_enabled"]),
            "status": row["status"],
            "last_error": row["last_error"],
            "quota_limit": limit,
            "quota_usage": usage,
            "quota_usage_drive": int(row["quota_usage_drive"] or 0),
            "quota_usage_trash": int(row["quota_usage_trash"] or 0),
            "quota_free": free,
            "usage_pct": pct,
            "last_synced_at": row["last_synced_at"],
            "created_at": row["created_at"],
        }

    def list_accounts(self) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM accounts ORDER BY id ASC").fetchall()
            counts = {
                r["account_id"]: r["cnt"]
                for r in conn.execute(
                    "SELECT account_id, COUNT(*) AS cnt FROM files_cache WHERE is_trashed=0 AND is_chunk_part=0 AND mime_type!=? GROUP BY account_id",
                    (FOLDER_MIME,),
                ).fetchall()
            }
            out = []
            for r in rows:
                item = self._serialize_account(r)
                item["file_count"] = counts.get(r["id"], 0)
                out.append(item)
            return out

    def _get_account_row(self, account_id: int) -> sqlite3.Row:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (int(account_id),)).fetchone()
            if not row:
                raise PoolError("Account not found.", status_code=404)
            return row

    def _next_color(self) -> str:
        with self._conn() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
            return ACCOUNT_PALETTE[cnt % len(ACCOUNT_PALETTE)]

    def update_account(self, account_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        row = self._get_account_row(account_id)
        nickname = row["nickname"]
        color = row["color"]
        is_enabled = row["is_enabled"]

        if "nickname" in payload:
            nickname = str(payload["nickname"]).strip()[:60]
        if "color" in payload:
            c = str(payload["color"]).strip()
            if re.match(r"^#[0-9a-fA-F]{6}$", c):
                color = c
        if "is_enabled" in payload:
            is_enabled = 1 if bool(payload["is_enabled"]) else 0

        with self._conn() as conn:
            conn.execute(
                "UPDATE accounts SET nickname=?, color=?, is_enabled=? WHERE id=?",
                (nickname, color, is_enabled, int(account_id)),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM accounts WHERE id=?", (int(account_id),)).fetchone()
        return self._serialize_account(updated)

    def remove_account(self, account_id: int, revoke_google: bool = True) -> Dict[str, Any]:
        row = self._get_account_row(account_id)
        email = row["email"]
        provider = row["provider"]

        # Warn if logical split files have chunks stored on this account
        with self._conn() as conn:
            split_refs = conn.execute(
                """SELECT DISTINCT lf.id, lf.name
                   FROM file_chunks fc
                   JOIN logical_files lf ON lf.id = fc.logical_file_id
                   WHERE fc.account_id = ?""",
                (int(account_id),),
            ).fetchall()

        if provider == "google" and revoke_google and row["refresh_token"]:
            gd.revoke_token(row["refresh_token"])

        if provider == "demo":
            acct_demo_dir = os.path.join(get_demo_dir(), f"acct_{account_id}")
            if os.path.isdir(acct_demo_dir):
                shutil.rmtree(acct_demo_dir, ignore_errors=True)

        with self._conn() as conn:
            # Remove orphaned logical files referencing this account
            for sr in split_refs:
                conn.execute("DELETE FROM logical_files WHERE id = ?", (sr["id"],))
            conn.execute("DELETE FROM accounts WHERE id = ?", (int(account_id),))
            conn.commit()

        self.log_activity(
            "account_remove",
            f"Disconnected {email}" + (f" ({len(split_refs)} split file record(s) removed)." if split_refs else "."),
            account_email=email,
            level="warning",
        )
        return {"removed": True, "email": email, "removed_split_files": [r["name"] for r in split_refs]}

    # ------------------------------------------------------------------
    # Real Google OAuth 2.0 Flow
    # ------------------------------------------------------------------
    def start_oauth_flow(self, redirect_uri: str, nickname: str = "", color: str = "") -> str:
        raw = self._get_raw_settings()
        client_id = raw.get("oauth_client_id", "").strip()
        if not client_id:
            raise PoolError(
                "Google OAuth Client ID is not configured yet. Open Settings → Google OAuth Setup to paste your Client ID & Secret (or import client_secret.json)."
            )
        state = secrets.token_urlsafe(24)
        verifier, challenge = gd.generate_pkce_pair()
        chosen_color = color if re.match(r"^#[0-9a-fA-F]{6}$", color or "") else self._next_color()

        with self._conn() as conn:
            # Clean stale OAuth states older than 1 hour
            conn.execute("DELETE FROM oauth_states WHERE created_at < datetime('now', '-1 hour')")
            conn.execute(
                """INSERT INTO oauth_states (state, code_verifier, redirect_uri, nickname, color)
                   VALUES (?, ?, ?, ?, ?)""",
                (state, verifier, redirect_uri, nickname.strip()[:60], chosen_color),
            )
            conn.commit()

        return gd.build_auth_url(
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            code_challenge=challenge,
            auth_uri=raw.get("oauth_auth_uri", gd.GOOGLE_AUTH_URL),
        )

    def complete_oauth_callback(self, code: str, state: str) -> Dict[str, Any]:
        if not code or not state:
            raise PoolError("Missing authorization code or state parameter.")
        with self._conn() as conn:
            st = conn.execute("SELECT * FROM oauth_states WHERE state = ?", (state,)).fetchone()
            if not st:
                raise PoolError("Invalid or expired OAuth state. Please try connecting again.")
            conn.execute("DELETE FROM oauth_states WHERE state = ?", (state,))
            conn.commit()

        raw = self._get_raw_settings()
        client_id = raw.get("oauth_client_id", "").strip()
        client_secret = raw.get("oauth_client_secret", "").strip()
        token_uri = raw.get("oauth_token_uri", gd.GOOGLE_TOKEN_URL)

        try:
            tokens = gd.exchange_code_for_tokens(
                code=code,
                client_id=client_id,
                client_secret=client_secret,
                redirect_uri=st["redirect_uri"],
                code_verifier=st["code_verifier"],
                token_uri=token_uri,
            )
        except gd.GoogleAPIError as exc:
            raise PoolError(f"Google token exchange failed: {exc}", status_code=502) from exc

        access_token = tokens.get("access_token", "")
        refresh_token = tokens.get("refresh_token", "")
        expires_in = int(tokens.get("expires_in", 3600))
        expiry_iso = gd.compute_expiry_iso(expires_in)

        try:
            about = gd.get_about(access_token)
        except gd.GoogleAPIError as exc:
            raise PoolError(f"Connected to Google, but failed to read Drive quota: {exc}", status_code=502) from exc

        user = about.get("user") or {}
        quota = about.get("storageQuota") or {}
        email = str(user.get("emailAddress", "")).strip().lower()
        if not email:
            raise PoolError("Could not determine Gmail address from Google Drive response.")

        display_name = str(user.get("displayName", "")).strip()
        avatar_url = str(user.get("photoLink", "")).strip()
        q_limit = int(quota.get("limit", 0) or 0)
        q_usage = int(quota.get("usage", 0) or 0)
        q_drive = int(quota.get("usageInDrive", 0) or 0)
        q_trash = int(quota.get("usageInDriveTrash", 0) or 0)
        now = _utc_now_iso()

        with self._conn() as conn:
            existing = conn.execute("SELECT * FROM accounts WHERE email = ?", (email,)).fetchone()
            if existing:
                new_refresh = refresh_token or existing["refresh_token"]
                new_nick = st["nickname"] or existing["nickname"] or display_name or email.split("@")[0]
                conn.execute(
                    """UPDATE accounts SET
                       display_name=?, nickname=?, avatar_url=?, provider='google',
                       status='connected', last_error='',
                       quota_limit=?, quota_usage=?, quota_usage_drive=?, quota_usage_trash=?,
                       access_token=?, refresh_token=?, token_expiry=?, last_synced_at=?
                       WHERE id=?""",
                    (
                        display_name, new_nick, avatar_url,
                        q_limit, q_usage, q_drive, q_trash,
                        access_token, new_refresh, expiry_iso, now,
                        existing["id"],
                    ),
                )
                account_id = existing["id"]
                action_msg = f"Reconnected Google Drive account {email}."
            else:
                new_nick = st["nickname"] or display_name or email.split("@")[0]
                cur = conn.execute(
                    """INSERT INTO accounts (
                       email, display_name, nickname, avatar_url, color, provider,
                       is_enabled, status, quota_limit, quota_usage, quota_usage_drive, quota_usage_trash,
                       access_token, refresh_token, token_expiry, last_synced_at
                       ) VALUES (?, ?, ?, ?, ?, 'google', 1, 'connected', ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        email, display_name, new_nick, avatar_url, st["color"],
                        q_limit, q_usage, q_drive, q_trash,
                        access_token, refresh_token, expiry_iso, now,
                    ),
                )
                account_id = cur.lastrowid
                action_msg = f"Linked new Google Drive account {email} ({round(q_limit / GB, 1)} GB quota)."
            conn.commit()

        self.log_activity("account_connect", action_msg, account_email=email, level="success")
        # Immediately sync file list for the newly linked account
        try:
            self.sync_account(account_id)
        except PoolError:
            pass
        return self._serialize_account(self._get_account_row(account_id))

    def _ensure_valid_access_token(self, account_id: int) -> str:
        row = self._get_account_row(account_id)
        if row["provider"] != "google":
            return ""
        if row["access_token"] and not gd.is_token_expired(row["token_expiry"]):
            return row["access_token"]
        if not row["refresh_token"]:
            self._mark_account_error(account_id, "Access token expired and no refresh token saved. Reconnect account.", "expired")
            raise PoolError(f"Token expired for {row['email']}. Please reconnect this account.", status_code=401)

        raw = self._get_raw_settings()
        try:
            refreshed = gd.refresh_access_token(
                refresh_token=row["refresh_token"],
                client_id=raw.get("oauth_client_id", ""),
                client_secret=raw.get("oauth_client_secret", ""),
                token_uri=raw.get("oauth_token_uri", gd.GOOGLE_TOKEN_URL),
            )
        except gd.GoogleAPIError as exc:
            self._mark_account_error(account_id, f"Token refresh failed: {exc}", "expired")
            raise PoolError(f"Could not refresh access for {row['email']}: {exc}", status_code=401) from exc

        new_token = refreshed.get("access_token", "")
        new_expiry = gd.compute_expiry_iso(int(refreshed.get("expires_in", 3600)))
        with self._conn() as conn:
            conn.execute(
                "UPDATE accounts SET access_token=?, token_expiry=?, status='connected', last_error='' WHERE id=?",
                (new_token, new_expiry, int(account_id)),
            )
            conn.commit()
        return new_token

    def _mark_account_error(self, account_id: int, message: str, status: str = "error") -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE accounts SET status=?, last_error=? WHERE id=?",
                (status, message[:300], int(account_id)),
            )
            conn.commit()

    # ------------------------------------------------------------------
    # Demo Sandbox Mode (instant 2 × 15 GB = 30 GB testing)
    # ------------------------------------------------------------------
    def _recalc_demo_quota(self, account_id: int) -> None:
        with self._conn() as conn:
            row = conn.execute(
                """SELECT COALESCE(SUM(size_bytes), 0) AS total
                   FROM files_cache WHERE account_id=? AND is_trashed=0 AND is_folder=0""",
                (int(account_id),),
            ).fetchone()
            used = int(row["total"] or 0)
            # Demo baseline includes simulated Gmail/Photos overhead stored on account
            conn.execute(
                """UPDATE accounts
                   SET quota_usage=?, quota_usage_drive=?, last_synced_at=?
                   WHERE id=? AND provider='demo'""",
                (used, used, _utc_now_iso(), int(account_id)),
            )
            conn.commit()

    def add_demo_account(
        self,
        email: str = "",
        nickname: str = "",
        quota_gb: float = 15.0,
        used_gb: float = 0.0,
        color: str = "",
    ) -> Dict[str, Any]:
        with self._conn() as conn:
            demo_count = conn.execute("SELECT COUNT(*) FROM accounts WHERE provider='demo'").fetchone()[0]
        idx = demo_count + 1
        final_email = (email or f"demo.drive{idx}@gmail.com").strip().lower()
        final_nick = (nickname or f"Demo Gmail {idx}").strip()[:60]
        final_color = color if re.match(r"^#[0-9a-fA-F]{6}$", color or "") else self._next_color()
        q_limit = max(1 * GB, int(float(quota_gb) * GB))
        q_usage = max(0, min(q_limit, int(float(used_gb) * GB)))

        with self._conn() as conn:
            existing = conn.execute("SELECT id FROM accounts WHERE email=?", (final_email,)).fetchone()
            if existing:
                raise PoolError(f"Account {final_email} is already connected.")
            cur = conn.execute(
                """INSERT INTO accounts (
                   email, display_name, nickname, color, provider, is_enabled, status,
                   quota_limit, quota_usage, quota_usage_drive, quota_usage_trash, last_synced_at
                   ) VALUES (?, ?, ?, ?, 'demo', 1, 'connected', ?, ?, ?, 0, ?)""",
                (final_email, final_nick, final_nick, final_color, q_limit, q_usage, q_usage, _utc_now_iso()),
            )
            account_id = cur.lastrowid
            conn.commit()

        os.makedirs(os.path.join(get_demo_dir(), f"acct_{account_id}"), exist_ok=True)
        self.log_activity(
            "demo_account",
            f"Added demo account {final_email} ({quota_gb:.0f} GB quota).",
            account_email=final_email,
            level="success",
        )
        return self._serialize_account(self._get_account_row(account_id))

    def seed_demo_pool(self) -> Dict[str, Any]:
        """Create 2 virtual Gmail Drive accounts (15 GB + 15 GB = 30 GB) with realistic sample files."""
        with self._conn() as conn:
            existing_demo = conn.execute("SELECT COUNT(*) FROM accounts WHERE provider='demo'").fetchone()[0]
            if existing_demo > 0:
                return {"seeded": False, "message": "Demo accounts are already active.", "accounts": self.list_accounts()}

        a1 = self.add_demo_account(
            email="personal.drive@gmail.com",
            nickname="Personal Gmail",
            quota_gb=15.0,
            color="#4F46E5",
        )
        a2 = self.add_demo_account(
            email="backup.drive@gmail.com",
            nickname="Backup Gmail",
            quota_gb=15.0,
            color="#0D9488",
        )

        # Seed lightweight metadata entries representing typical files (virtual sizes so disk stays tiny)
        samples = [
            (a1["id"], "Project_Proposal_2026.pdf", "application/pdf", int(420 * MB), True),
            (a1["id"], "Family_Vacation_Photos.zip", "application/zip", int(4.6 * GB), False),
            (a1["id"], "Client_Invoices_Q4.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", int(185 * MB), False),
            (a1["id"], "Product_Launch_Draft.mp4", "video/mp4", int(3.8 * GB), False),
            (a1["id"], "Design_System_Assets.png", "image/png", int(310 * MB), False),
            (a2["id"], "Laptop_Backup_Archive.tar.gz", "application/gzip", int(2.4 * GB), False),
            (a2["id"], "Podcast_Episode_12.mp3", "audio/mpeg", int(240 * MB), True),
            (a2["id"], "Architecture_Blueprint.pdf", "application/pdf", int(580 * MB), False),
        ]
        now = _utc_now_iso()
        with self._conn() as conn:
            for acct_id, name, mime, size_b, starred in samples:
                fid = f"demo_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """INSERT INTO files_cache (
                       account_id, drive_file_id, name, mime_type, size_bytes,
                       is_folder, is_starred, is_trashed, is_chunk_part,
                       modified_at, created_at
                       ) VALUES (?, ?, ?, ?, ?, 0, ?, 0, 0, ?, ?)""",
                    (acct_id, fid, name, mime, size_b, 1 if starred else 0, now, now),
                )
            conn.commit()
        self._recalc_demo_quota(a1["id"])
        self._recalc_demo_quota(a2["id"])
        self.log_activity(
            "demo_seed",
            "Created Demo Sandbox: 2 × 15 GB Gmail Drives interlinked (30 GB total pooled space).",
            level="success",
        )
        return {"seeded": True, "accounts": self.list_accounts()}

    def clear_demo_accounts(self) -> Dict[str, Any]:
        with self._conn() as conn:
            rows = conn.execute("SELECT id FROM accounts WHERE provider='demo'").fetchall()
        for r in rows:
            self.remove_account(r["id"], revoke_google=False)
        self.log_activity("demo_clear", f"Cleared {len(rows)} demo sandbox account(s).", level="info")
        return {"cleared": len(rows)}

    # ------------------------------------------------------------------
    # Syncing Quotas & Unified File Cache
    # ------------------------------------------------------------------
    def sync_account(self, account_id: int) -> Dict[str, Any]:
        row = self._get_account_row(account_id)
        if row["provider"] == "demo":
            self._recalc_demo_quota(account_id)
            return self._serialize_account(self._get_account_row(account_id))

        token = self._ensure_valid_access_token(account_id)
        try:
            about = gd.get_about(token)
            drive_files = gd.list_all_files(token, include_trashed=False)
        except gd.GoogleAPIError as exc:
            self._mark_account_error(account_id, str(exc), "error")
            raise PoolError(f"Failed syncing {row['email']}: {exc}", status_code=502) from exc

        quota = about.get("storageQuota") or {}
        user = about.get("user") or {}
        q_limit = int(quota.get("limit", 0) or 0)
        q_usage = int(quota.get("usage", 0) or 0)
        q_drive = int(quota.get("usageInDrive", 0) or 0)
        q_trash = int(quota.get("usageInDriveTrash", 0) or 0)
        now = _utc_now_iso()

        with self._conn() as conn:
            conn.execute(
                """UPDATE accounts SET
                   display_name=COALESCE(NULLIF(?, ''), display_name),
                   avatar_url=COALESCE(NULLIF(?, ''), avatar_url),
                   quota_limit=?, quota_usage=?, quota_usage_drive=?, quota_usage_trash=?,
                   status='connected', last_error='', last_synced_at=?
                   WHERE id=?""",
                (
                    str(user.get("displayName", "")).strip(),
                    str(user.get("photoLink", "")).strip(),
                    q_limit, q_usage, q_drive, q_trash, now, int(account_id),
                ),
            )
            # Track known chunk drive IDs for this account
            known_chunk_ids = {
                r["drive_file_id"]
                for r in conn.execute(
                    "SELECT drive_file_id FROM file_chunks WHERE account_id=?", (int(account_id),)
                ).fetchall()
            }
            conn.execute("DELETE FROM files_cache WHERE account_id=?", (int(account_id),))
            for f in drive_files:
                fid = str(f.get("id", ""))
                if not fid:
                    continue
                mime = str(f.get("mimeType", "application/octet-stream"))
                props = f.get("appProperties") or {}
                is_internal = (
                    fid in known_chunk_ids
                    or props.get("drivepool_chunk") == "1"
                    or props.get("drivepool_internal") == "1"
                    or (mime == FOLDER_MIME and f.get("name") == gd.POOL_FOLDER_NAME)
                )
                parents = f.get("parents") or []
                parent_id = str(parents[0]) if parents else ""
                size_bytes = int(f.get("size", 0) or 0)
                conn.execute(
                    """INSERT OR REPLACE INTO files_cache (
                       account_id, drive_file_id, name, mime_type, size_bytes,
                       is_folder, is_starred, is_trashed, is_chunk_part,
                       parent_id, web_view_link, icon_link, modified_at, created_at, md5_checksum, synced_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))""",
                    (
                        int(account_id),
                        fid,
                        str(f.get("name", "Untitled")),
                        mime,
                        size_bytes,
                        1 if mime == FOLDER_MIME else 0,
                        1 if f.get("starred") else 0,
                        1 if f.get("trashed") else 0,
                        1 if is_internal else 0,
                        parent_id,
                        str(f.get("webViewLink", "")),
                        str(f.get("iconLink", "")),
                        str(f.get("modifiedTime", "")),
                        str(f.get("createdTime", "")),
                        str(f.get("md5Checksum", "")),
                    ),
                )
            conn.commit()

        self.log_activity(
            "sync",
            f"Synced {row['email']} ({len(drive_files)} Drive items).",
            account_email=row["email"],
            level="info",
        )
        return self._serialize_account(self._get_account_row(account_id))

    def sync_all_accounts(self) -> Dict[str, Any]:
        accounts = self.list_accounts()
        synced: List[Dict[str, Any]] = []
        errors: List[Dict[str, str]] = []
        for acct in accounts:
            try:
                synced.append(self.sync_account(acct["id"]))
            except PoolError as exc:
                errors.append({"email": acct["email"], "error": str(exc)})
        return {"synced": synced, "errors": errors, "summary": self.get_pool_summary()}

    # ------------------------------------------------------------------
    # Pooled Storage Summary & Rebalance Suggestions
    # ------------------------------------------------------------------
    def get_pool_summary(self) -> Dict[str, Any]:
        accounts = self.list_accounts()
        total_limit = sum(a["quota_limit"] for a in accounts)
        total_usage = sum(a["quota_usage"] for a in accounts)
        total_free = sum(a["quota_free"] for a in accounts)
        usage_pct = round((total_usage / total_limit) * 100, 1) if total_limit > 0 else 0.0
        has_demo = any(a["provider"] == "demo" for a in accounts)
        has_google = any(a["provider"] == "google" for a in accounts)

        # Category breakdown across all visible files
        categories: Dict[str, Dict[str, int]] = {
            "documents": {"count": 0, "bytes": 0},
            "images": {"count": 0, "bytes": 0},
            "videos": {"count": 0, "bytes": 0},
            "audio": {"count": 0, "bytes": 0},
            "archives": {"count": 0, "bytes": 0},
            "split": {"count": 0, "bytes": 0},
            "other": {"count": 0, "bytes": 0},
        }
        with self._conn() as conn:
            file_rows = conn.execute(
                "SELECT mime_type, size_bytes, is_folder FROM files_cache WHERE is_trashed=0 AND is_chunk_part=0"
            ).fetchall()
            for r in file_rows:
                if r["is_folder"]:
                    continue
                cat = _classify_mime(r["mime_type"])
                categories[cat]["count"] += 1
                categories[cat]["bytes"] += int(r["size_bytes"] or 0)

            split_rows = conn.execute("SELECT total_size FROM logical_files").fetchall()
            for sr in split_rows:
                categories["split"]["count"] += 1
                categories["split"]["bytes"] += int(sr["total_size"] or 0)

        total_files = sum(v["count"] for v in categories.values())
        largest_single_free = max((a["quota_free"] for a in accounts if a["is_enabled"] and a["status"] == "connected"), default=0)

        return {
            "account_count": len(accounts),
            "active_account_count": sum(1 for a in accounts if a["is_enabled"] and a["status"] == "connected"),
            "total_limit": total_limit,
            "total_usage": total_usage,
            "total_free": total_free,
            "usage_pct": usage_pct,
            "largest_single_free": largest_single_free,
            "total_files": total_files,
            "split_files_count": categories["split"]["count"],
            "has_demo": has_demo,
            "has_google": has_google,
            "categories": categories,
            "accounts": accounts,
            "rebalance_suggestions": self.get_rebalance_suggestions(accounts),
        }

    def get_rebalance_suggestions(self, accounts: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        accts = accounts if accounts is not None else self.list_accounts()
        eligible = [a for a in accts if a["is_enabled"] and a["status"] == "connected" and a["quota_limit"] > 0]
        if len(eligible) < 2:
            return []

        heaviest = max(eligible, key=lambda a: a["usage_pct"])
        lightest = min(eligible, key=lambda a: a["usage_pct"])
        if heaviest["id"] == lightest["id"]:
            return []
        gap = heaviest["usage_pct"] - lightest["usage_pct"]
        if gap < 20.0:
            return []

        suggestions: List[Dict[str, Any]] = []
        with self._conn() as conn:
            candidates = conn.execute(
                """SELECT id, drive_file_id, name, size_bytes, mime_type
                   FROM files_cache
                   WHERE account_id=? AND is_trashed=0 AND is_folder=0 AND is_chunk_part=0 AND size_bytes > 0
                   ORDER BY size_bytes DESC LIMIT 5""",
                (heaviest["id"],),
            ).fetchall()
        for c in candidates:
            if c["size_bytes"] <= lightest["quota_free"]:
                suggestions.append(
                    {
                        "file_key": f"single:{c['id']}",
                        "cache_id": c["id"],
                        "name": c["name"],
                        "size_bytes": int(c["size_bytes"]),
                        "from_account_id": heaviest["id"],
                        "from_nickname": heaviest["nickname"],
                        "to_account_id": lightest["id"],
                        "to_nickname": lightest["nickname"],
                        "reason": f"{heaviest['nickname']} is {heaviest['usage_pct']}% full while {lightest['nickname']} is {lightest['usage_pct']}% full.",
                    }
                )
            if len(suggestions) >= 3:
                break
        return suggestions

    # ------------------------------------------------------------------
    # Smart Auto-Routing Engine
    # ------------------------------------------------------------------
    def _eligible_accounts(self) -> List[Dict[str, Any]]:
        return [
            a
            for a in self.list_accounts()
            if a["is_enabled"] and a["status"] == "connected"
        ]

    def plan_upload_route(
        self,
        file_size: int,
        strategy: Optional[str] = None,
        target_account_id: Optional[int] = None,
        allow_split: Optional[bool] = None,
        force_split: bool = False,
        chunk_size_mb: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Compute where an incoming file will be routed (single account or multi-account split)."""
        settings = self.get_public_settings()
        strat = strategy or settings["routing_strategy"]
        reserve_bytes = settings["reserve_buffer_mb"] * MB
        can_split = settings["auto_split_large_files"] if allow_split is None else bool(allow_split)
        eligible = self._eligible_accounts()

        if not eligible:
            raise PoolError("No active connected Drive accounts available for upload. Connect a Gmail account or launch Demo Mode.")

        # Explicit target account
        if target_account_id is not None and not force_split:
            target = next((a for a in eligible if a["id"] == int(target_account_id)), None)
            if not target:
                raise PoolError("Selected target account is not active or connected.")
            if target["quota_limit"] > 0 and file_size > target["quota_free"]:
                raise PoolError(
                    f"Not enough space on {target['nickname']} ({target['email']}). "
                    f"Free space is {round(target['quota_free'] / MB, 1)} MB."
                )
            return {
                "mode": "single",
                "strategy": "manual",
                "account": target,
                "chunks": [],
            }

        # Filter accounts that can hold the whole file
        if not force_split:
            fits_with_reserve = [
                a for a in eligible if a["quota_limit"] == 0 or (a["quota_free"] - reserve_bytes) >= file_size
            ]
            fits_strict = [a for a in eligible if a["quota_limit"] == 0 or a["quota_free"] >= file_size]
            pool = fits_with_reserve or fits_strict
            if pool:
                if strat == "fill_first":
                    chosen = pool[0]
                elif strat == "balanced":
                    chosen = min(pool, key=lambda a: (a["usage_pct"], -a["quota_free"]))
                else:  # most_free
                    chosen = max(pool, key=lambda a: a["quota_free"] if a["quota_limit"] > 0 else (10 ** 18))
                return {
                    "mode": "single",
                    "strategy": strat,
                    "account": chosen,
                    "chunks": [],
                }

        # Multi-account splitting plan
        if not can_split and not force_split:
            raise PoolError(
                "No single account has enough free space for this file. Enable 'Auto-Split Large Files' to spread it across multiple Gmail accounts."
            )

        total_free = sum(a["quota_free"] if a["quota_limit"] > 0 else file_size for a in eligible)
        if total_free < file_size:
            raise PoolError(
                f"Combined free space across all active accounts ({round(total_free / MB, 1)} MB) is smaller than this file ({round(file_size / MB, 1)} MB)."
            )

        if len(eligible) < 2 and force_split:
            # Allow splitting into parts even on 1 account if user forced it, though multi-account is the goal
            pass

        default_chunk_bytes = max(1 * MB, (chunk_size_mb or settings["chunk_size_mb"]) * MB)
        if force_split and file_size > 0 and len(eligible) >= 2:
            # Distribute evenly across available accounts when force_split is requested
            target_part = max(1, (file_size + len(eligible) - 1) // len(eligible))
            max_chunk_bytes = min(default_chunk_bytes, target_part)
        else:
            max_chunk_bytes = default_chunk_bytes

        # Track remaining free space per account during allocation
        avail = {
            a["id"]: (a["quota_free"] if a["quota_limit"] > 0 else file_size)
            for a in eligible
        }
        remaining = file_size
        chunks_plan: List[Dict[str, Any]] = []
        idx = 0
        # Sort accounts by most free space first
        order = sorted(eligible, key=lambda a: avail[a["id"]], reverse=True)
        round_robin = 0
        while remaining > 0:
            picked = None
            for offset in range(len(order)):
                cand = order[(round_robin + offset) % len(order)]
                if avail[cand["id"]] > 0:
                    picked = cand
                    round_robin = (round_robin + offset + 1) % len(order)
                    break
            if not picked:
                raise PoolError("Insufficient pooled storage while computing split plan.")
            chunk_len = min(remaining, avail[picked["id"]], max_chunk_bytes)
            chunks_plan.append(
                {
                    "chunk_index": idx,
                    "account": picked,
                    "chunk_size": int(chunk_len),
                }
            )
            avail[picked["id"]] -= int(chunk_len)
            remaining -= int(chunk_len)
            idx += 1

        return {
            "mode": "split",
            "strategy": strat,
            "account": None,
            "chunks": chunks_plan,
        }

    # ------------------------------------------------------------------
    # Upload (Single-account or Multi-account Split)
    # ------------------------------------------------------------------
    def _upload_bytes_to_account(
        self,
        account_row: sqlite3.Row,
        name: str,
        mime_type: str,
        stream: BinaryIO,
        size_bytes: int,
        parent_id: Optional[str] = None,
        is_chunk: bool = False,
        logical_name: str = "",
    ) -> Dict[str, Any]:
        acct_id = account_row["id"]
        if account_row["provider"] == "demo":
            acct_dir = os.path.join(get_demo_dir(), f"acct_{acct_id}")
            os.makedirs(acct_dir, exist_ok=True)
            fid = f"demo_{uuid.uuid4().hex[:14]}"
            safe = _safe_filename(name)
            dest_path = os.path.join(acct_dir, f"{fid}_{safe}")
            written = 0
            with open(dest_path, "wb") as out_f:
                while written < size_bytes:
                    block = stream.read(min(1024 * 1024, size_bytes - written))
                    if not block:
                        break
                    out_f.write(block)
                    written += len(block)
            now = _utc_now_iso()
            return {
                "id": fid,
                "name": name,
                "mimeType": mime_type or "application/octet-stream",
                "size": str(written),
                "webViewLink": "",
                "modifiedTime": now,
                "createdTime": now,
                "local_path": dest_path,
            }

        # Real Google Drive upload
        token = self._ensure_valid_access_token(acct_id)
        folder_id = parent_id
        app_props: Dict[str, str] = {}
        if is_chunk:
            folder_id = gd.ensure_pool_folder(token, account_row["pool_folder_id"])
            if folder_id != account_row["pool_folder_id"]:
                with self._conn() as conn:
                    conn.execute("UPDATE accounts SET pool_folder_id=? WHERE id=?", (folder_id, acct_id))
                    conn.commit()
            app_props = {"drivepool_chunk": "1", "drivepool_parent": logical_name[:120]}

        return gd.upload_resumable_stream(
            access_token=token,
            name=name,
            mime_type=mime_type or "application/octet-stream",
            stream=stream,
            total_size=size_bytes,
            parent_id=folder_id,
            app_properties=app_props or None,
        )

    def upload_file_from_path(
        self,
        temp_path: str,
        filename: str,
        mime_type: str = "",
        strategy: Optional[str] = None,
        target_account_id: Optional[int] = None,
        allow_split: Optional[bool] = None,
        force_split: bool = False,
    ) -> Dict[str, Any]:
        safe_name = _safe_filename(filename)
        final_mime = mime_type or mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
        file_size = os.path.getsize(temp_path)

        # Compute sha256 quickly while streaming? Only for files <= 250 MB to stay snappy
        sha256_hex = ""
        if file_size <= 250 * MB:
            h = hashlib.sha256()
            with open(temp_path, "rb") as f:
                for block in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(block)
            sha256_hex = h.hexdigest()

        plan = self.plan_upload_route(
            file_size=file_size,
            strategy=strategy,
            target_account_id=target_account_id,
            allow_split=allow_split,
            force_split=force_split,
        )

        if plan["mode"] == "single":
            target = plan["account"]
            acct_row = self._get_account_row(target["id"])
            with open(temp_path, "rb") as f:
                uploaded = self._upload_bytes_to_account(
                    account_row=acct_row,
                    name=safe_name,
                    mime_type=final_mime,
                    stream=f,
                    size_bytes=file_size,
                )
            now = _utc_now_iso()
            drive_id = str(uploaded["id"])
            local_path = str(uploaded.get("local_path", ""))
            with self._conn() as conn:
                conn.execute(
                    """INSERT OR REPLACE INTO files_cache (
                       account_id, drive_file_id, name, mime_type, size_bytes,
                       is_folder, is_starred, is_trashed, is_chunk_part,
                       web_view_link, modified_at, created_at, md5_checksum, local_path, synced_at
                       ) VALUES (?, ?, ?, ?, ?, 0, 0, 0, 0, ?, ?, ?, ?, ?, datetime('now'))""",
                    (
                        target["id"],
                        drive_id,
                        safe_name,
                        final_mime,
                        file_size,
                        str(uploaded.get("webViewLink", "")),
                        str(uploaded.get("modifiedTime", now)),
                        str(uploaded.get("createdTime", now)),
                        str(uploaded.get("md5Checksum", "")),
                        local_path,
                    ),
                )
                if acct_row["provider"] == "google":
                    conn.execute(
                        "UPDATE accounts SET quota_usage = quota_usage + ?, quota_usage_drive = quota_usage_drive + ? WHERE id=?",
                        (file_size, file_size, target["id"]),
                    )
                conn.commit()
            if acct_row["provider"] == "demo":
                self._recalc_demo_quota(target["id"])

            self.log_activity(
                "upload",
                f"Uploaded '{safe_name}' to {target['nickname']} via {plan['strategy']} routing.",
                account_email=target["email"],
                bytes_delta=file_size,
                level="success",
            )
            return {
                "mode": "single",
                "strategy": plan["strategy"],
                "name": safe_name,
                "size_bytes": file_size,
                "account_email": target["email"],
                "account_nickname": target["nickname"],
                "drive_file_id": drive_id,
            }

        # Multi-account split upload
        chunks_meta: List[Dict[str, Any]] = []
        uploaded_refs: List[Tuple[sqlite3.Row, str, str]] = []
        split_tag = uuid.uuid4().hex[:6]
        total_chunks = len(plan["chunks"])
        try:
            with open(temp_path, "rb") as f:
                for part in plan["chunks"]:
                    c_idx = part["chunk_index"]
                    c_size = part["chunk_size"]
                    c_acct = self._get_account_row(part["account"]["id"])
                    chunk_name = f"{safe_name}.dp_{split_tag}.part{c_idx + 1:03d}of{total_chunks:03d}"
                    reader = _LimitedReader(f, c_size)
                    uploaded = self._upload_bytes_to_account(
                        account_row=c_acct,
                        name=chunk_name,
                        mime_type="application/octet-stream",
                        stream=reader,
                        size_bytes=c_size,
                        is_chunk=True,
                        logical_name=safe_name,
                    )
                    drive_id = str(uploaded["id"])
                    local_path = str(uploaded.get("local_path", ""))
                    uploaded_refs.append((c_acct, drive_id, local_path))
                    chunks_meta.append(
                        {
                            "chunk_index": c_idx,
                            "account_id": c_acct["id"],
                            "account_email": c_acct["email"],
                            "account_nickname": part["account"]["nickname"],
                            "drive_file_id": drive_id,
                            "chunk_size": c_size,
                            "chunk_name": chunk_name,
                            "local_path": local_path,
                        }
                    )
        except Exception as exc:
            # Roll back already-uploaded chunks cleanly
            for c_acct, drive_id, local_path in uploaded_refs:
                try:
                    if c_acct["provider"] == "demo" and local_path and os.path.exists(local_path):
                        os.remove(local_path)
                    elif c_acct["provider"] == "google":
                        token = self._ensure_valid_access_token(c_acct["id"])
                        gd.delete_file(token, drive_id, permanent=True)
                except Exception:
                    pass
            raise PoolError(f"Split upload failed and was rolled back: {exc}", status_code=502) from exc

        now = _utc_now_iso()
        with self._conn() as conn:
            cur = conn.execute(
                """INSERT INTO logical_files (name, mime_type, total_size, chunk_count, is_starred, sha256, created_at, modified_at)
                   VALUES (?, ?, ?, ?, 0, ?, ?, ?)""",
                (safe_name, final_mime, file_size, len(chunks_meta), sha256_hex, now, now),
            )
            logical_id = cur.lastrowid
            for cm in chunks_meta:
                conn.execute(
                    """INSERT INTO file_chunks (logical_file_id, chunk_index, account_id, drive_file_id, chunk_size, chunk_name, local_path)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        logical_id,
                        cm["chunk_index"],
                        cm["account_id"],
                        cm["drive_file_id"],
                        cm["chunk_size"],
                        cm["chunk_name"],
                        cm["local_path"],
                    ),
                )
                # Cache chunk marked internal so demo quota counts accurately & browser hides raw parts
                conn.execute(
                    """INSERT OR REPLACE INTO files_cache (
                       account_id, drive_file_id, name, mime_type, size_bytes,
                       is_folder, is_starred, is_trashed, is_chunk_part, local_path, modified_at, created_at
                       ) VALUES (?, ?, ?, 'application/octet-stream', ?, 0, 0, 0, 1, ?, ?, ?)""",
                    (
                        cm["account_id"],
                        cm["drive_file_id"],
                        cm["chunk_name"],
                        cm["chunk_size"],
                        cm["local_path"],
                        now,
                        now,
                    ),
                )
                acct_row = conn.execute("SELECT provider FROM accounts WHERE id=?", (cm["account_id"],)).fetchone()
                if acct_row and acct_row["provider"] == "google":
                    conn.execute(
                        "UPDATE accounts SET quota_usage = quota_usage + ?, quota_usage_drive = quota_usage_drive + ? WHERE id=?",
                        (cm["chunk_size"], cm["chunk_size"], cm["account_id"]),
                    )
            conn.commit()

        touched_ids = {cm["account_id"] for cm in chunks_meta}
        for tid in touched_ids:
            if self._get_account_row(tid)["provider"] == "demo":
                self._recalc_demo_quota(tid)

        acct_summary = ", ".join(sorted({cm["account_nickname"] for cm in chunks_meta}))
        self.log_activity(
            "upload_split",
            f"Split-uploaded '{safe_name}' into {len(chunks_meta)} chunks across: {acct_summary}.",
            bytes_delta=file_size,
            level="success",
        )
        return {
            "mode": "split",
            "strategy": plan["strategy"],
            "logical_file_id": logical_id,
            "name": safe_name,
            "size_bytes": file_size,
            "chunk_count": len(chunks_meta),
            "chunks": [
                {
                    "chunk_index": cm["chunk_index"],
                    "account_email": cm["account_email"],
                    "account_nickname": cm["account_nickname"],
                    "chunk_size": cm["chunk_size"],
                }
                for cm in chunks_meta
            ],
        }

    # ------------------------------------------------------------------
    # Unified File Listing
    # ------------------------------------------------------------------
    def list_files(
        self,
        search: str = "",
        account_id: Optional[int] = None,
        category: str = "all",
        starred_only: bool = False,
        sort_by: str = "modified",
        sort_dir: str = "desc",
    ) -> Dict[str, Any]:
        items: List[Dict[str, Any]] = []
        with self._conn() as conn:
            acct_map = {
                r["id"]: self._serialize_account(r)
                for r in conn.execute("SELECT * FROM accounts").fetchall()
            }

            # Single Drive files
            rows = conn.execute(
                """SELECT * FROM files_cache
                   WHERE is_trashed=0 AND is_chunk_part=0"""
            ).fetchall()
            for r in rows:
                acct = acct_map.get(r["account_id"])
                if not acct:
                    continue
                is_folder = bool(r["is_folder"])
                cat = _classify_mime(r["mime_type"], is_folder=is_folder)
                items.append(
                    {
                        "file_key": f"single:{r['id']}",
                        "kind": "single",
                        "cache_id": r["id"],
                        "logical_id": None,
                        "drive_file_id": r["drive_file_id"],
                        "name": r["name"],
                        "mime_type": r["mime_type"],
                        "category": cat,
                        "size_bytes": int(r["size_bytes"] or 0),
                        "is_folder": is_folder,
                        "is_starred": bool(r["is_starred"]),
                        "is_virtual": acct["provider"] == "demo" and not r["local_path"],
                        "account_id": acct["id"],
                        "account_email": acct["email"],
                        "account_nickname": acct["nickname"],
                        "account_color": acct["color"],
                        "provider": acct["provider"],
                        "web_view_link": r["web_view_link"],
                        "modified_at": r["modified_at"] or r["synced_at"],
                        "chunks": [],
                    }
                )

            # Unified split files
            logical_rows = conn.execute("SELECT * FROM logical_files").fetchall()
            for lf in logical_rows:
                chunk_rows = conn.execute(
                    "SELECT * FROM file_chunks WHERE logical_file_id=? ORDER BY chunk_index ASC",
                    (lf["id"],),
                ).fetchall()
                chunks_info = []
                acct_ids = []
                for cr in chunk_rows:
                    ca = acct_map.get(cr["account_id"])
                    if ca:
                        acct_ids.append(ca["id"])
                        chunks_info.append(
                            {
                                "chunk_index": cr["chunk_index"],
                                "account_id": ca["id"],
                                "account_email": ca["email"],
                                "account_nickname": ca["nickname"],
                                "account_color": ca["color"],
                                "chunk_size": int(cr["chunk_size"] or 0),
                            }
                        )
                items.append(
                    {
                        "file_key": f"split:{lf['id']}",
                        "kind": "split",
                        "cache_id": None,
                        "logical_id": lf["id"],
                        "drive_file_id": "",
                        "name": lf["name"],
                        "mime_type": lf["mime_type"],
                        "category": _classify_mime(lf["mime_type"]),
                        "size_bytes": int(lf["total_size"] or 0),
                        "is_folder": False,
                        "is_starred": bool(lf["is_starred"]),
                        "is_virtual": False,
                        "account_id": acct_ids[0] if acct_ids else None,
                        "account_ids": sorted(set(acct_ids)),
                        "account_email": f"{len(set(acct_ids))} accounts linked",
                        "account_nickname": f"Split ({len(chunks_info)} parts)",
                        "account_color": "#7C3AED",
                        "provider": "pooled",
                        "web_view_link": "",
                        "modified_at": lf["modified_at"] or lf["created_at"],
                        "chunks": chunks_info,
                    }
                )

        # Filtering
        q = search.strip().lower()
        filtered = []
        for it in items:
            if q and q not in it["name"].lower() and q not in it["account_email"].lower() and q not in it["account_nickname"].lower():
                continue
            if account_id is not None:
                if it["kind"] == "single" and it["account_id"] != int(account_id):
                    continue
                if it["kind"] == "split" and int(account_id) not in it.get("account_ids", []):
                    continue
            if starred_only and not it["is_starred"]:
                continue
            if category == "split":
                if it["kind"] != "split":
                    continue
            elif category and category != "all":
                if it["category"] != category:
                    continue
            filtered.append(it)

        reverse = sort_dir.lower() != "asc"
        if sort_by == "name":
            filtered.sort(key=lambda x: (not x["is_folder"], x["name"].lower()), reverse=reverse)
        elif sort_by == "size":
            filtered.sort(key=lambda x: x["size_bytes"], reverse=reverse)
        elif sort_by == "account":
            filtered.sort(key=lambda x: x["account_nickname"].lower(), reverse=reverse)
        else:
            filtered.sort(key=lambda x: x["modified_at"] or "", reverse=reverse)

        total_bytes = sum(x["size_bytes"] for x in filtered)
        return {
            "files": filtered,
            "count": len(filtered),
            "total_bytes": total_bytes,
        }

    # ------------------------------------------------------------------
    # Download, Rename, Star, Delete, Move/Rebalance
    # ------------------------------------------------------------------
    def open_download(self, file_key: str) -> Tuple[Iterator[bytes], str, str, Optional[int]]:
        """Return (byte_iterator, content_type, filename, optional_content_length)."""
        kind, raw_id = self._parse_file_key(file_key)
        if kind == "single":
            with self._conn() as conn:
                r = conn.execute("SELECT * FROM files_cache WHERE id=?", (raw_id,)).fetchone()
            if not r:
                raise PoolError("File not found.", status_code=404)
            if r["is_folder"]:
                raise PoolError("Folders cannot be downloaded directly.")
            acct = self._get_account_row(r["account_id"])
            if acct["provider"] == "demo":
                lp = r["local_path"]
                if lp and os.path.isfile(lp):
                    size = os.path.getsize(lp)
                    def _gen_local() -> Iterator[bytes]:
                        with open(lp, "rb") as f:
                            for block in iter(lambda: f.read(256 * 1024), b""):
                                yield block
                    return _gen_local(), r["mime_type"], _safe_filename(r["name"]), size
                # Virtual placeholder sample file in demo mode
                placeholder = (
                    f"DrivePool Demo Sandbox Placeholder\n"
                    f"File: {r['name']}\n"
                    f"Account: {acct['email']}\n"
                    f"Simulated Size: {r['size_bytes']} bytes\n"
                    f"Upload a real file to download exact bytes!\n"
                ).encode("utf-8")
                return iter([placeholder]), "text/plain; charset=utf-8", f"{_safe_filename(r['name'])}.demo.txt", len(placeholder)

            token = self._ensure_valid_access_token(acct["id"])
            try:
                resp, out_mime, out_name = gd.open_download_stream(
                    access_token=token,
                    drive_file_id=r["drive_file_id"],
                    mime_type=r["mime_type"],
                    filename=r["name"],
                )
            except gd.GoogleAPIError as exc:
                raise PoolError(f"Download failed from {acct['email']}: {exc}", status_code=502) from exc
            content_len = None if r["mime_type"] in gd.GOOGLE_EXPORT_MAP else int(r["size_bytes"] or 0) or None
            return gd.iter_response_chunks(resp), out_mime, _safe_filename(out_name), content_len

        # Split logical file reassembly stream
        with self._conn() as conn:
            lf = conn.execute("SELECT * FROM logical_files WHERE id=?", (raw_id,)).fetchone()
            if not lf:
                raise PoolError("Split file not found.", status_code=404)
            chunks = conn.execute(
                "SELECT * FROM file_chunks WHERE logical_file_id=? ORDER BY chunk_index ASC",
                (raw_id,),
            ).fetchall()
        if not chunks:
            raise PoolError("Split file has no chunks recorded.", status_code=404)

        def _gen_split() -> Iterator[bytes]:
            for ch in chunks:
                acct = self._get_account_row(ch["account_id"])
                if acct["provider"] == "demo":
                    lp = ch["local_path"]
                    if not lp or not os.path.isfile(lp):
                        raise PoolError(f"Missing demo chunk #{ch['chunk_index'] + 1} on {acct['email']}.")
                    with open(lp, "rb") as f:
                        for block in iter(lambda: f.read(256 * 1024), b""):
                            yield block
                else:
                    token = self._ensure_valid_access_token(acct["id"])
                    resp, _, _ = gd.open_download_stream(token, ch["drive_file_id"])
                    yield from gd.iter_response_chunks(resp)

        return _gen_split(), lf["mime_type"], _safe_filename(lf["name"]), int(lf["total_size"] or 0)

    def rename_item(self, file_key: str, new_name: str) -> Dict[str, Any]:
        safe_name = _safe_filename(new_name)
        kind, raw_id = self._parse_file_key(file_key)
        now = _utc_now_iso()
        if kind == "single":
            with self._conn() as conn:
                r = conn.execute("SELECT * FROM files_cache WHERE id=?", (raw_id,)).fetchone()
            if not r:
                raise PoolError("File not found.", status_code=404)
            acct = self._get_account_row(r["account_id"])
            if acct["provider"] == "google":
                token = self._ensure_valid_access_token(acct["id"])
                try:
                    gd.rename_file(token, r["drive_file_id"], safe_name)
                except gd.GoogleAPIError as exc:
                    raise PoolError(f"Rename failed: {exc}", status_code=502) from exc
            with self._conn() as conn:
                conn.execute("UPDATE files_cache SET name=?, modified_at=? WHERE id=?", (safe_name, now, raw_id))
                conn.commit()
            self.log_activity("rename", f"Renamed '{r['name']}' → '{safe_name}'.", account_email=acct["email"])
            return {"file_key": file_key, "name": safe_name}

        with self._conn() as conn:
            lf = conn.execute("SELECT * FROM logical_files WHERE id=?", (raw_id,)).fetchone()
            if not lf:
                raise PoolError("Split file not found.", status_code=404)
            conn.execute("UPDATE logical_files SET name=?, modified_at=? WHERE id=?", (safe_name, now, raw_id))
            conn.commit()
        self.log_activity("rename", f"Renamed split file '{lf['name']}' → '{safe_name}'.")
        return {"file_key": file_key, "name": safe_name}

    def toggle_star(self, file_key: str, starred: bool) -> Dict[str, Any]:
        kind, raw_id = self._parse_file_key(file_key)
        if kind == "single":
            with self._conn() as conn:
                r = conn.execute("SELECT * FROM files_cache WHERE id=?", (raw_id,)).fetchone()
            if not r:
                raise PoolError("File not found.", status_code=404)
            acct = self._get_account_row(r["account_id"])
            if acct["provider"] == "google":
                token = self._ensure_valid_access_token(acct["id"])
                try:
                    gd.set_starred(token, r["drive_file_id"], starred)
                except gd.GoogleAPIError as exc:
                    raise PoolError(f"Failed updating star: {exc}", status_code=502) from exc
            with self._conn() as conn:
                conn.execute("UPDATE files_cache SET is_starred=? WHERE id=?", (1 if starred else 0, raw_id))
                conn.commit()
            return {"file_key": file_key, "is_starred": bool(starred)}

        with self._conn() as conn:
            conn.execute("UPDATE logical_files SET is_starred=? WHERE id=?", (1 if starred else 0, raw_id))
            conn.commit()
        return {"file_key": file_key, "is_starred": bool(starred)}

    def delete_item(self, file_key: str, permanent: bool = False) -> Dict[str, Any]:
        kind, raw_id = self._parse_file_key(file_key)
        if kind == "single":
            with self._conn() as conn:
                r = conn.execute("SELECT * FROM files_cache WHERE id=?", (raw_id,)).fetchone()
            if not r:
                raise PoolError("File not found.", status_code=404)
            acct = self._get_account_row(r["account_id"])
            size_b = int(r["size_bytes"] or 0)
            if acct["provider"] == "google":
                token = self._ensure_valid_access_token(acct["id"])
                try:
                    gd.delete_file(token, r["drive_file_id"], permanent=permanent)
                except gd.GoogleAPIError as exc:
                    raise PoolError(f"Delete failed on {acct['email']}: {exc}", status_code=502) from exc
            else:
                lp = r["local_path"]
                if lp and os.path.isfile(lp):
                    os.remove(lp)

            with self._conn() as conn:
                conn.execute("DELETE FROM files_cache WHERE id=?", (raw_id,))
                if acct["provider"] == "google" and permanent:
                    conn.execute(
                        "UPDATE accounts SET quota_usage=MAX(0, quota_usage-?), quota_usage_drive=MAX(0, quota_usage_drive-?) WHERE id=?",
                        (size_b, size_b, acct["id"]),
                    )
                conn.commit()
            if acct["provider"] == "demo":
                self._recalc_demo_quota(acct["id"])
            self.log_activity(
                "delete",
                f"Deleted '{r['name']}' from {acct['email']}.",
                account_email=acct["email"],
                bytes_delta=-size_b,
                level="warning",
            )
            return {"deleted": True, "name": r["name"]}

        # Delete split logical file + all its chunks across accounts
        with self._conn() as conn:
            lf = conn.execute("SELECT * FROM logical_files WHERE id=?", (raw_id,)).fetchone()
            if not lf:
                raise PoolError("Split file not found.", status_code=404)
            chunks = conn.execute(
                "SELECT * FROM file_chunks WHERE logical_file_id=?", (raw_id,)
            ).fetchall()

        touched = set()
        for ch in chunks:
            touched.add(ch["account_id"])
            acct = self._get_account_row(ch["account_id"])
            if acct["provider"] == "google":
                try:
                    token = self._ensure_valid_access_token(acct["id"])
                    gd.delete_file(token, ch["drive_file_id"], permanent=True)
                except Exception:
                    pass
            elif ch["local_path"] and os.path.isfile(ch["local_path"]):
                os.remove(ch["local_path"])
            with self._conn() as conn:
                conn.execute("DELETE FROM files_cache WHERE account_id=? AND drive_file_id=?", (ch["account_id"], ch["drive_file_id"]))
                if acct["provider"] == "google":
                    conn.execute(
                        "UPDATE accounts SET quota_usage=MAX(0, quota_usage-?), quota_usage_drive=MAX(0, quota_usage_drive-?) WHERE id=?",
                        (ch["chunk_size"], ch["chunk_size"], acct["id"]),
                    )
                conn.commit()

        with self._conn() as conn:
            conn.execute("DELETE FROM logical_files WHERE id=?", (raw_id,))
            conn.commit()

        for tid in touched:
            if self._get_account_row(tid)["provider"] == "demo":
                self._recalc_demo_quota(tid)

        self.log_activity(
            "delete_split",
            f"Deleted split file '{lf['name']}' and {len(chunks)} chunks.",
            bytes_delta=-int(lf["total_size"] or 0),
            level="warning",
        )
        return {"deleted": True, "name": lf["name"], "chunks_removed": len(chunks)}

    def move_file_to_account(self, file_key: str, target_account_id: int) -> Dict[str, Any]:
        """Move a single Drive file from one linked Gmail account to another."""
        kind, raw_id = self._parse_file_key(file_key)
        if kind != "single":
            raise PoolError("Split files are already distributed across accounts.")
        with self._conn() as conn:
            r = conn.execute("SELECT * FROM files_cache WHERE id=?", (raw_id,)).fetchone()
        if not r:
            raise PoolError("File not found.", status_code=404)
        if r["is_folder"]:
            raise PoolError("Moving entire folders is not supported yet.")
        src_acct = self._get_account_row(r["account_id"])
        dst_acct = self._get_account_row(target_account_id)
        if src_acct["id"] == dst_acct["id"]:
            raise PoolError("File is already stored on that account.")
        if dst_acct["status"] != "connected":
            raise PoolError(f"Destination account {dst_acct['email']} is not connected.")

        size_b = int(r["size_bytes"] or 0)
        dst_free = max(0, dst_acct["quota_limit"] - dst_acct["quota_usage"]) if dst_acct["quota_limit"] > 0 else size_b
        if dst_acct["quota_limit"] > 0 and size_b > dst_free:
            raise PoolError(f"Not enough free space on {dst_acct['email']} to move this file.")

        # Virtual demo sample file (no disk bytes): instant metadata transfer
        if src_acct["provider"] == "demo" and dst_acct["provider"] == "demo" and not r["local_path"]:
            with self._conn() as conn:
                conn.execute(
                    "UPDATE files_cache SET account_id=?, modified_at=? WHERE id=?",
                    (dst_acct["id"], _utc_now_iso(), raw_id),
                )
                conn.commit()
            self._recalc_demo_quota(src_acct["id"])
            self._recalc_demo_quota(dst_acct["id"])
            self.log_activity(
                "move",
                f"Moved '{r['name']}' from {src_acct['nickname']} → {dst_acct['nickname']}.",
                account_email=dst_acct["email"],
                level="success",
            )
            return {"moved": True, "name": r["name"], "to_account_email": dst_acct["email"]}

        # Real byte transfer via temp file
        tmp_fd, tmp_path = tempfile.mkstemp(dir=get_temp_dir(), prefix="move_")
        os.close(tmp_fd)
        try:
            gen, out_mime, out_name, _ = self.open_download(file_key)
            actual_size = 0
            with open(tmp_path, "wb") as out_f:
                for block in gen:
                    out_f.write(block)
                    actual_size += len(block)
            with open(tmp_path, "rb") as in_f:
                uploaded = self._upload_bytes_to_account(
                    account_row=dst_acct,
                    name=out_name,
                    mime_type=out_mime,
                    stream=in_f,
                    size_bytes=actual_size,
                )
            now = _utc_now_iso()
            with self._conn() as conn:
                conn.execute(
                    """INSERT OR REPLACE INTO files_cache (
                       account_id, drive_file_id, name, mime_type, size_bytes,
                       is_folder, is_starred, is_trashed, is_chunk_part,
                       web_view_link, modified_at, created_at, md5_checksum, local_path, synced_at
                       ) VALUES (?, ?, ?, ?, ?, 0, ?, 0, 0, ?, ?, ?, ?, ?, datetime('now'))""",
                    (
                        dst_acct["id"],
                        str(uploaded["id"]),
                        out_name,
                        out_mime,
                        actual_size,
                        r["is_starred"],
                        str(uploaded.get("webViewLink", "")),
                        str(uploaded.get("modifiedTime", now)),
                        str(uploaded.get("createdTime", now)),
                        str(uploaded.get("md5Checksum", "")),
                        str(uploaded.get("local_path", "")),
                    ),
                )
                if dst_acct["provider"] == "google":
                    conn.execute(
                        "UPDATE accounts SET quota_usage=quota_usage+?, quota_usage_drive=quota_usage_drive+? WHERE id=?",
                        (actual_size, actual_size, dst_acct["id"]),
                    )
                conn.commit()
            # Delete original after verified upload
            self.delete_item(file_key, permanent=False)
            if dst_acct["provider"] == "demo":
                self._recalc_demo_quota(dst_acct["id"])
            self.log_activity(
                "move",
                f"Moved '{out_name}' from {src_acct['email']} → {dst_acct['email']}.",
                account_email=dst_acct["email"],
                level="success",
            )
            return {"moved": True, "name": out_name, "to_account_email": dst_acct["email"]}
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    @staticmethod
    def _parse_file_key(file_key: str) -> Tuple[str, int]:
        if ":" not in file_key:
            raise PoolError("Invalid file identifier.")
        kind, id_str = file_key.split(":", 1)
        if kind not in ("single", "split"):
            raise PoolError("Invalid file kind.")
        try:
            return kind, int(id_str)
        except ValueError as exc:
            raise PoolError("Invalid file ID.") from exc
