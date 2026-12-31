import os
import sqlite3
import hashlib
import secrets
import datetime
from pathlib import Path
from typing import Optional, Dict, List, Any

from src.config import Config

# Resolve persistent writable database file path (safe for frozen single-binary execution)
DB_DIR = Config.DB_DIR
DB_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DB_DIR / "gateway.db"

def get_db_connection():
    conn = sqlite3.connect(str(DB_PATH), timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        pass
    return conn

def init_db():
    """Initializes tables for API keys and request logs."""
    conn = get_db_connection()
    cursor = conn.cursor()
    
    # API Keys Table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS api_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key_hash TEXT UNIQUE NOT NULL,
            key_prefix TEXT NOT NULL,
            name TEXT NOT NULL,
            active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            last_used_at TEXT,
            requests_today INTEGER DEFAULT 0,
            requests_total INTEGER DEFAULT 0,
            rpm_limit INTEGER DEFAULT 60,
            daily_limit INTEGER DEFAULT 1000,
            expires_at TEXT,
            notes TEXT
        )
    """)
    
    # Safely migrate database to add credits if missing
    try:
        cursor.execute("ALTER TABLE api_keys ADD COLUMN credits REAL DEFAULT 10.0")
    except sqlite3.OperationalError:
        pass  # Column already exists
    
    # Logs Table
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS gateway_logs (
            request_id TEXT PRIMARY KEY,
            api_key_id INTEGER,
            key_name TEXT,
            provider TEXT,
            model TEXT,
            endpoint TEXT,
            status INTEGER,
            latency_ms INTEGER,
            prompt_tokens INTEGER DEFAULT 0,
            completion_tokens INTEGER DEFAULT 0,
            total_tokens INTEGER DEFAULT 0,
            client_ip TEXT,
            created_at TEXT NOT NULL,
            error TEXT
        )
    """)
    
    conn.commit()
    conn.close()

def hash_key(key: str) -> str:
    """Generate a SHA-256 hash of a key."""
    return hashlib.sha256(key.encode()).hexdigest()

def generate_api_key(name: str, rpm_limit: int = 60, daily_limit: int = 1000, expires_at: Optional[str] = None, notes: Optional[str] = None, credits: float = 10.0) -> Dict[str, Any]:
    """Generate a new secure API key, store its hash, and return plaintext along with key details."""
    raw_entropy = secrets.token_urlsafe(32)
    api_key = f"sk-omni_{raw_entropy}"
    key_prefix = api_key[:12]  # sk-omni_xxxx
    
    hashed = hash_key(api_key)
    created_at = datetime.datetime.utcnow().isoformat()
    
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO api_keys (key_hash, key_prefix, name, active, created_at, rpm_limit, daily_limit, expires_at, notes, credits)
        VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?)
    """, (hashed, key_prefix, name, created_at, rpm_limit, daily_limit, expires_at, notes, credits))
    
    key_id = cursor.lastrowid
    conn.commit()
    conn.close()
    
    return {
        "id": key_id,
        "key": api_key,
        "key_prefix": key_prefix,
        "name": name,
        "rpm_limit": rpm_limit,
        "daily_limit": daily_limit,
        "created_at": created_at,
        "expires_at": expires_at,
        "credits": credits
    }

def get_api_key_by_hash(hashed_key: str) -> Optional[Dict[str, Any]]:
    """Fetch an API key by its SHA-256 hash."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM api_keys WHERE key_hash = ?", (hashed_key,))
    row = cursor.fetchone()
    conn.close()
    if row:
        return dict(row)
    return None

def update_key_usage(key_id: int):
    """Increment key usage metrics, deduct credits, and update last used timestamp."""
    now = datetime.datetime.utcnow().isoformat()
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        UPDATE api_keys 
        SET last_used_at = ?, 
            requests_today = requests_today + 1, 
            requests_total = requests_total + 1,
            credits = MAX(0.0, credits - 0.1)
        WHERE id = ?
    """, (now, key_id))
    conn.commit()
    conn.close()


def log_request(
    request_id: str,
    api_key_id: Optional[int],
    key_name: Optional[str],
    provider: str,
    model: str,
    endpoint: str,
    status: int,
    latency_ms: int,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    client_ip: Optional[str] = None,
    error: Optional[str] = None
):
    """Log an API request for audit/analytics."""
    created_at = datetime.datetime.utcnow().isoformat()
    total_tokens = prompt_tokens + completion_tokens
    
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO gateway_logs (
            request_id, api_key_id, key_name, provider, model, endpoint, 
            status, latency_ms, prompt_tokens, completion_tokens, total_tokens, 
            client_ip, created_at, error
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        request_id, api_key_id, key_name, provider, model, endpoint,
        status, latency_ms, prompt_tokens, completion_tokens, total_tokens,
        client_ip, created_at, error
    ))
    conn.commit()
    conn.close()

def list_api_keys() -> List[Dict[str, Any]]:
    """List all keys with their metadata."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT id, key_prefix, name, active, created_at, last_used_at, requests_today, requests_total, rpm_limit, daily_limit, expires_at, notes, credits FROM api_keys ORDER BY created_at DESC")
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def toggle_key_status(key_id: int, active: bool) -> bool:
    """Activate or deactivate a key."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("UPDATE api_keys SET active = ? WHERE id = ?", (1 if active else 0, key_id))
    rows_affected = cursor.rowcount
    conn.commit()
    conn.close()
    return rows_affected > 0

def delete_api_key(key_id: int) -> bool:
    """Delete a key entirely."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
    rows_affected = cursor.rowcount
    conn.commit()
    conn.close()
    return rows_affected > 0

def get_recent_logs(limit: int = 100) -> List[Dict[str, Any]]:
    """Fetch recent gateway request logs."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT request_id, key_name, provider, model, endpoint, status, latency_ms, 
               prompt_tokens, completion_tokens, total_tokens, client_ip, created_at, error 
        FROM gateway_logs 
        ORDER BY created_at DESC 
        LIMIT ?
    """, (limit,))
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]

def get_stats() -> Dict[str, Any]:
    """Calculate aggregate dashboard statistics."""
    conn = get_db_connection()
    cursor = conn.cursor()
    
    cursor.execute("SELECT COUNT(*) FROM api_keys WHERE active = 1")
    active_keys = cursor.fetchone()[0]
    
    cursor.execute("SELECT COUNT(*) FROM gateway_logs")
    total_requests = cursor.fetchone()[0]
    
    cursor.execute("SELECT COUNT(*) FROM gateway_logs WHERE status >= 200 AND status < 300")
    success_requests = cursor.fetchone()[0]
    
    cursor.execute("SELECT AVG(latency_ms) FROM gateway_logs")
    avg_latency = cursor.fetchone()[0] or 0.0
    
    conn.close()
    
    success_rate = (success_requests / total_requests * 100) if total_requests > 0 else 100.0
    
    return {
        "active_keys": active_keys,
        "total_requests": total_requests,
        "success_rate": round(success_rate, 1),
        "avg_latency_ms": int(avg_latency)
    }

def get_api_key_by_id(key_id: int) -> Optional[Dict[str, Any]]:
    """Fetch an API key record by numeric ID (without exposing key_hash)."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, key_prefix, name, active, created_at, last_used_at, requests_today, "
        "requests_total, rpm_limit, daily_limit, expires_at, notes, credits "
        "FROM api_keys WHERE id = ?",
        (key_id,),
    )
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def get_rpm_usage(key_id: int, rpm_limit: int) -> tuple[bool, int, int, int]:
    """Return (allowed, used_in_last_min, remaining, reset_seconds)."""
    conn = get_db_connection()
    cursor = conn.cursor()
    now = datetime.datetime.utcnow()
    one_minute_ago = (now - datetime.timedelta(minutes=1)).isoformat()
    cursor.execute(
        "SELECT COUNT(*), MIN(created_at) FROM gateway_logs WHERE api_key_id = ? AND created_at > ?",
        (key_id, one_minute_ago),
    )
    row = cursor.fetchone()
    conn.close()
    used = int(row[0] or 0)
    oldest = row[1]
    remaining = max(0, rpm_limit - used)
    reset_s = 60
    if oldest:
        try:
            oldest_dt = datetime.datetime.fromisoformat(oldest)
            elapsed = (now - oldest_dt).total_seconds()
            reset_s = max(1, int(60 - elapsed))
        except Exception:
            reset_s = 60
    return (used < rpm_limit), used, remaining, reset_s


def get_daily_usage(key_id: int, daily_limit: int) -> tuple[bool, int, int]:
    """Return (allowed, used_last_24h, remaining) for per-key daily quota."""
    if not daily_limit or daily_limit <= 0:
        return True, 0, 999999
    conn = get_db_connection()
    cursor = conn.cursor()
    day_ago = (datetime.datetime.utcnow() - datetime.timedelta(hours=24)).isoformat()
    cursor.execute(
        "SELECT COUNT(*) FROM gateway_logs WHERE api_key_id = ? AND created_at > ? AND status < 429",
        (key_id, day_ago),
    )
    used = int(cursor.fetchone()[0] or 0)
    conn.close()
    return (used < daily_limit), used, max(0, daily_limit - used)


def check_rpm(key_id: int, rpm_limit: int) -> bool:
    """Verify if the key has exceeded its request per minute limit."""
    allowed, _, _, _ = get_rpm_usage(key_id, rpm_limit)
    return allowed
