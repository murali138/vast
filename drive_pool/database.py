"""SQLite database setup and helpers for DrivePool."""
import os
import sqlite3
from typing import Optional

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DATA_DIR = os.path.join(APP_DIR, "data")
DEFAULT_DB_PATH = os.path.join(DEFAULT_DATA_DIR, "drive_pool.db")
DEFAULT_DEMO_DIR = os.path.join(DEFAULT_DATA_DIR, "demo_storage")
DEFAULT_TEMP_DIR = os.path.join(DEFAULT_DATA_DIR, "tmp_uploads")


def get_data_dir() -> str:
    data_dir = os.environ.get("DRIVE_POOL_DATA_DIR", DEFAULT_DATA_DIR)
    os.makedirs(data_dir, exist_ok=True)
    return data_dir


def get_db_path() -> str:
    return os.environ.get("DRIVE_POOL_DB_PATH", os.path.join(get_data_dir(), "drive_pool.db"))


def get_demo_dir() -> str:
    demo_dir = os.path.join(get_data_dir(), "demo_storage")
    os.makedirs(demo_dir, exist_ok=True)
    return demo_dir


def get_temp_dir() -> str:
    temp_dir = os.path.join(get_data_dir(), "tmp_uploads")
    os.makedirs(temp_dir, exist_ok=True)
    return temp_dir


def connect_db(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or get_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL DEFAULT '',
    nickname TEXT NOT NULL DEFAULT '',
    avatar_url TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL DEFAULT '#4F46E5',
    provider TEXT NOT NULL DEFAULT 'google',  -- 'google' | 'demo'
    is_enabled INTEGER NOT NULL DEFAULT 1,    -- 1 = participates in auto-routing
    status TEXT NOT NULL DEFAULT 'connected', -- 'connected' | 'error' | 'expired'
    last_error TEXT NOT NULL DEFAULT '',
    quota_limit INTEGER NOT NULL DEFAULT 0,   -- bytes (0 = unlimited in Google, handled carefully)
    quota_usage INTEGER NOT NULL DEFAULT 0,   -- bytes
    quota_usage_drive INTEGER NOT NULL DEFAULT 0,
    quota_usage_trash INTEGER NOT NULL DEFAULT 0,
    access_token TEXT NOT NULL DEFAULT '',
    refresh_token TEXT NOT NULL DEFAULT '',
    token_expiry TEXT NOT NULL DEFAULT '',
    pool_folder_id TEXT NOT NULL DEFAULT '',  -- DrivePool_Chunks folder ID on Drive
    last_synced_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS oauth_states (
    state TEXT PRIMARY KEY,
    code_verifier TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    nickname TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL DEFAULT '#4F46E5',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS files_cache (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    drive_file_id TEXT NOT NULL,
    name TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    is_folder INTEGER NOT NULL DEFAULT 0,
    is_starred INTEGER NOT NULL DEFAULT 0,
    is_trashed INTEGER NOT NULL DEFAULT 0,
    is_chunk_part INTEGER NOT NULL DEFAULT 0,
    parent_id TEXT NOT NULL DEFAULT '',
    web_view_link TEXT NOT NULL DEFAULT '',
    icon_link TEXT NOT NULL DEFAULT '',
    modified_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    md5_checksum TEXT NOT NULL DEFAULT '',
    local_path TEXT NOT NULL DEFAULT '',      -- only used for demo provider
    synced_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(account_id, drive_file_id),
    FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_files_cache_account ON files_cache(account_id);
CREATE INDEX IF NOT EXISTS idx_files_cache_name ON files_cache(name);

CREATE TABLE IF NOT EXISTS logical_files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    total_size INTEGER NOT NULL DEFAULT 0,
    chunk_count INTEGER NOT NULL DEFAULT 0,
    is_starred INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    modified_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS file_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    logical_file_id INTEGER NOT NULL,
    chunk_index INTEGER NOT NULL,
    account_id INTEGER NOT NULL,
    drive_file_id TEXT NOT NULL,
    chunk_size INTEGER NOT NULL DEFAULT 0,
    chunk_name TEXT NOT NULL DEFAULT '',
    local_path TEXT NOT NULL DEFAULT '',
    UNIQUE(logical_file_id, chunk_index),
    FOREIGN KEY(logical_file_id) REFERENCES logical_files(id) ON DELETE CASCADE,
    FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS activity_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,
    message TEXT NOT NULL,
    account_email TEXT NOT NULL DEFAULT '',
    bytes_delta INTEGER NOT NULL DEFAULT 0,
    level TEXT NOT NULL DEFAULT 'info',       -- 'info' | 'success' | 'warning' | 'error'
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

DEFAULT_SETTINGS = {
    "routing_strategy": "most_free",         # 'most_free' | 'fill_first' | 'balanced'
    "reserve_buffer_mb": "500",              # keep at least 500 MB free per account when auto-routing
    "auto_split_large_files": "1",           # split files that exceed single account free space
    "chunk_size_mb": "256",                  # default chunk size when splitting
    "oauth_client_id": "",
    "oauth_client_secret": "",
    "oauth_auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
    "oauth_token_uri": "https://oauth2.googleapis.com/token",
}


def init_db(db_path: Optional[str] = None) -> str:
    path = db_path or get_db_path()
    conn = connect_db(path)
    try:
        conn.executescript(SCHEMA_SQL)
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, value),
            )
        conn.commit()
    finally:
        conn.close()
    return path
