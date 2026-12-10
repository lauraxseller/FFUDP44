"""Key gate for the XNF LIVE squad panel.

A key is issued by the Telegram bot only after the user opens a *personal*
vplink short link.  The short link carries a one-time claim token, so every
visitor gets a different alias/payload and the same link can never be reused.

Rules (configurable in web.env):
  * 1 key per Telegram account per 24 hours
  * 10 keys per Telegram account (lifetime)
  * a key allows exactly one squad launch
  * a key expires after KEY_TTL_HOURS (default 7 days)
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent


def load_env() -> None:
    """Load web.env without overwriting already exported variables."""
    path = ROOT / "web.env"
    if not path.exists():
        return
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


load_env()

DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = Path(os.environ.get("KEYGATE_DB") or (DATA_DIR / "keygate.db"))

BOT_USERNAME = os.environ.get("TELEGRAM_BOT_USERNAME", "XNFKEYBOT").lstrip("@")
SITE_URL = os.environ.get("PUBLIC_SITE_URL", "").strip().rstrip("/")

VPLINK_ENDPOINT = os.environ.get("VPLINK_ENDPOINT", "https://vplink.in/api")
VPLINK_API_KEY = os.environ.get("VPLINK_API_KEY", "").strip()
ALIAS_PREFIX = re.sub(r"[^A-Za-z0-9]", "", os.environ.get("VPLINK_ALIAS_PREFIX", "XNF")) or "XNF"

def _hours(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


KEY_TTL_HOURS = _hours("KEY_TTL_HOURS", 168)          # 7 days
CLAIM_TTL_MINUTES = _hours("KEY_CLAIM_TTL_MINUTES", 30)
DAILY_LIMIT = int(_hours("KEY_DAILY_LIMIT", 1))        # keys per rolling 24h
LIFETIME_LIMIT = int(_hours("KEY_LIFETIME_LIMIT", 10))
SESSION_HOURS = _hours("SQUAD_MAX_HOURS", 1)
SESSION_SECONDS = int(SESSION_HOURS * 3600)

DAY_SECONDS = 24 * 3600
CLAIM_TTL_SECONDS = int(CLAIM_TTL_MINUTES * 60)
KEY_TTL_SECONDS = int(KEY_TTL_HOURS * 3600)

KEY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
KEY_RE = re.compile(r"^[A-Z0-9]{8,32}$")

# Manual guest accounts + credit wallet (Glory page)
GUEST_MAX_PER_USER = int(_hours("GUEST_MAX_PER_USER", 100))
GUEST_MIN_PER_LAUNCH = int(_hours("GUEST_MIN_PER_LAUNCH", 4))
CREDIT_PRICE_INR = _hours("CREDIT_PRICE_INR", 35)
STARTING_CREDITS = int(_hours("STARTING_CREDITS", 0))
LAUNCH_CREDIT_COST = int(_hours("LAUNCH_CREDIT_COST", 1))

USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,20}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
SPECIAL_RE = re.compile(r"[^A-Za-z0-9]")
SESSION_COOKIE = os.environ.get("AUTH_COOKIE", "xnf_session").strip() or "xnf_session"
SESSION_DAYS = 30
PASSWORD_ROUNDS = 240_000

_LOCK = threading.RLock()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=20000")
    return conn


def init_db() -> None:
    with _LOCK:
        conn = _connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS claims (
                    token       TEXT PRIMARY KEY,
                    visitor_id  TEXT NOT NULL,
                    alias       TEXT NOT NULL,
                    short_url   TEXT NOT NULL,
                    direct_url  TEXT NOT NULL,
                    created_at  REAL NOT NULL,
                    used_at     REAL,
                    key         TEXT,
                    tg_id       INTEGER
                );
                CREATE INDEX IF NOT EXISTS claims_visitor ON claims(visitor_id, created_at);
                CREATE TABLE IF NOT EXISTS keys (
                    key         TEXT PRIMARY KEY,
                    tg_id       INTEGER,
                    tg_username TEXT,
                    visitor_id  TEXT,
                    claim_token TEXT,
                    issued_at   REAL NOT NULL,
                    expires_at  REAL NOT NULL,
                    used_at     REAL,
                    job_id      TEXT,
                    note        TEXT
                );
                CREATE INDEX IF NOT EXISTS keys_tg ON keys(tg_id, issued_at);
                CREATE TABLE IF NOT EXISTS users (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    username    TEXT NOT NULL,
                    username_lc TEXT NOT NULL UNIQUE,
                    email       TEXT NOT NULL,
                    email_lc    TEXT NOT NULL UNIQUE,
                    salt        TEXT NOT NULL,
                    pass_hash   TEXT NOT NULL,
                    created_at  REAL NOT NULL,
                    last_login  REAL,
                    signup_ip   TEXT
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id    INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    ip         TEXT
                );
                CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id, expires_at);
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id      TEXT PRIMARY KEY,
                    user_id     INTEGER,
                    kind        TEXT,
                    status      TEXT,
                    phase       TEXT,
                    started     REAL,
                    ended       REAL,
                    stop_reason TEXT,
                    bots        TEXT,
                    params      TEXT
                );
                CREATE INDEX IF NOT EXISTS jobs_user ON jobs(user_id, started);
                CREATE TABLE IF NOT EXISTS meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT
                );
                CREATE TABLE IF NOT EXISTS guest_accounts (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id     INTEGER NOT NULL,
                    uid         TEXT NOT NULL,
                    secret      TEXT NOT NULL,
                    region      TEXT NOT NULL DEFAULT 'IND',
                    account_id  TEXT,
                    nickname    TEXT,
                    level       INTEGER,
                    created_at  REAL NOT NULL,
                    last_used   REAL,
                    use_count   INTEGER NOT NULL DEFAULT 0,
                    status      TEXT NOT NULL DEFAULT 'ready',
                    UNIQUE(user_id, uid)
                );
                CREATE INDEX IF NOT EXISTS guests_user ON guest_accounts(user_id, created_at);
                CREATE TABLE IF NOT EXISTS wallets (
                    user_id     INTEGER PRIMARY KEY,
                    credits     INTEGER NOT NULL DEFAULT 0,
                    updated_at  REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS credit_orders (
                    id                TEXT PRIMARY KEY,
                    user_id           INTEGER NOT NULL,
                    credits           INTEGER NOT NULL,
                    amount_paise      INTEGER NOT NULL,
                    provider_order_id TEXT,
                    status            TEXT NOT NULL,
                    checkout_url      TEXT,
                    upi_intent        TEXT,
                    utr               TEXT,
                    created_at        REAL NOT NULL,
                    expires_at        REAL,
                    paid_at           REAL
                );
                CREATE INDEX IF NOT EXISTS orders_user ON credit_orders(user_id, created_at);
                CREATE TABLE IF NOT EXISTS glory_tokens (
                    user_id     INTEGER NOT NULL,
                    region      TEXT NOT NULL,
                    account_id  TEXT NOT NULL,
                    token       TEXT NOT NULL,
                    updated_at  REAL NOT NULL,
                    PRIMARY KEY(user_id, account_id)
                );
                CREATE TABLE IF NOT EXISTS glory_snapshots (
                    guild_id       TEXT NOT NULL,
                    member_uid     TEXT NOT NULL,
                    week_key       TEXT NOT NULL,
                    initial_glory  INTEGER NOT NULL,
                    last_glory     INTEGER NOT NULL,
                    first_seen     REAL NOT NULL,
                    last_seen      REAL NOT NULL,
                    name           TEXT,
                    level          INTEGER,
                    honour         INTEGER,
                    PRIMARY KEY(guild_id, member_uid, week_key)
                );
                """
            )
            for table, column, decl in (
                ("claims", "user_id", "INTEGER"),
                ("keys", "user_id", "INTEGER"),
                ("guest_accounts", "account_id", "TEXT"),
                ("guest_accounts", "nickname", "TEXT"),
                ("guest_accounts", "level", "INTEGER"),
            ):
                columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                if column not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            conn.execute("CREATE INDEX IF NOT EXISTS claims_user ON claims(user_id, created_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS keys_user ON keys(user_id, issued_at)")
            conn.commit()
        finally:
            conn.close()


init_db()


# ---------------------------------------------------------------------------
# Accounts, sessions, anti-bot challenge
# ---------------------------------------------------------------------------
def _clean(value: Any, limit: int = 120) -> str:
    return str(value or "").strip()[:limit]


def validate_username(username: str) -> str | None:
    username = _clean(username, 40)
    if not USERNAME_RE.match(username):
        return "Username 3-20 characters, sirf letters, numbers aur underscore."
    return None


def validate_email(email: str) -> str | None:
    email = _clean(email, 160)
    if not EMAIL_RE.match(email):
        return "Valid email address daalo."
    return None


def validate_password(password: str) -> str | None:
    password = str(password or "")
    if len(password) < 6:
        return "Password kam se kam 6 characters ka hona chahiye."
    if len(password) > 72:
        return "Password 72 characters se chhota rakho."
    if not any(ch.isdigit() for ch in password):
        return "Password me kam se kam 1 number chahiye."
    if not SPECIAL_RE.search(password):
        return "Password me kam se kam 1 special character chahiye (!@#$...)."
    return None


def _hash_password(password: str, salt_hex: str | None = None) -> tuple[str, str]:
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ROUNDS)
    return salt.hex(), digest.hex()


def _public_user(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "username": row["username"],
        "email": row["email"],
        "created_at": row["created_at"],
        "last_login": row["last_login"],
        "is_admin": bool(int(row["is_admin"] or 0)) if "is_admin" in row.keys() else False,
    }


def create_user(username: str, email: str, password: str, ip: str = "") -> dict[str, Any]:
    error = validate_username(username) or validate_email(email) or validate_password(password)
    if error:
        return {"ok": False, "error": error}
    username = _clean(username, 40)
    email = _clean(email, 160)
    salt, digest = _hash_password(password)
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM users WHERE username_lc=?", (username.lower(),)).fetchone():
                conn.rollback()
                return {"ok": False, "error": "Ye username already registered hai."}
            if conn.execute("SELECT 1 FROM users WHERE email_lc=?", (email.lower(),)).fetchone():
                conn.rollback()
                return {"ok": False, "error": "Ye email already registered hai."}
            cursor = conn.execute(
                "INSERT INTO users(username, username_lc, email, email_lc, salt, pass_hash, created_at, signup_ip) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (username, username.lower(), email, email.lower(), salt, digest, now, _clean(ip, 64)),
            )
            user_id = int(cursor.lastrowid)
            conn.commit()
            row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            return {"ok": True, "user": _public_user(row)}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def authenticate(login: str, password: str) -> dict[str, Any] | None:
    login = _clean(login, 160)
    if not login or not password:
        return None
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM users WHERE username_lc=? OR email_lc=? LIMIT 1",
                (login.lower(), login.lower()),
            ).fetchone()
        finally:
            conn.close()
    if not row:
        # Constant-ish work so missing and wrong-password look similar.
        hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), b"xnf-dummy-salt", PASSWORD_ROUNDS)
        return None
    _, digest = _hash_password(str(password), row["salt"])
    if not hmac.compare_digest(digest, row["pass_hash"]):
        return None
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("UPDATE users SET last_login=? WHERE id=?", (now, row["id"]))
            conn.commit()
        finally:
            conn.close()
    return _public_user(row)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(user_id: int, ip: str = "") -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO sessions(token_hash, user_id, created_at, expires_at, ip) VALUES (?, ?, ?, ?, ?)",
                (_token_hash(token), int(user_id), now, now + SESSION_DAYS * 86400, _clean(ip, 64)),
            )
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now - 86400,))
            conn.commit()
        finally:
            conn.close()
    return token


def session_user(token: str) -> dict[str, Any] | None:
    token = str(token or "").strip()
    if not token:
        return None
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT u.*, s.expires_at AS session_expires FROM sessions s "
                "JOIN users u ON u.id = s.user_id WHERE s.token_hash=? AND s.expires_at > ?",
                (_token_hash(token), now),
            ).fetchone()
        finally:
            conn.close()
    if not row:
        return None
    user = _public_user(row)
    user["session_expires"] = row["session_expires"]
    return user


def delete_session(token: str) -> None:
    token = str(token or "").strip()
    if not token:
        return
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))
            conn.commit()
        finally:
            conn.close()


def _meta_get(conn: sqlite3.Connection, key: str) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return str(row["value"]) if row else ""


def _auth_secret(conn: sqlite3.Connection) -> str:
    secret = _meta_get(conn, "auth_secret")
    if not secret:
        secret = secrets.token_hex(32)
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('auth_secret', ?)", (secret,))
        conn.commit()
    return secret


def make_challenge() -> dict[str, Any]:
    a = secrets.randbelow(8) + 2
    b = secrets.randbelow(8) + 2
    issued = int(time.time())
    nonce = secrets.token_hex(6)
    with _LOCK:
        conn = _connect()
        try:
            secret = _auth_secret(conn)
        finally:
            conn.close()
    payload = f"{a}:{b}:{issued}:{nonce}"
    signature = hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return {"question": f"{a} + {b} = ?", "token": f"{payload}:{signature}", "expires_in": 900}


def check_challenge(token: str, answer: Any) -> str | None:
    """Return None when the human check passes, else a short reason code."""
    parts = str(token or "").split(":")
    if len(parts) != 5:
        return "invalid"
    a, b, issued, nonce, signature = parts
    try:
        issued_at = int(issued)
    except ValueError:
        return "invalid"
    now = time.time()
    if now - issued_at > 900:
        return "expired"
    if now - issued_at < 1:
        return "too_fast"
    with _LOCK:
        conn = _connect()
        try:
            secret = _auth_secret(conn)
        finally:
            conn.close()
    expected = hmac.new(
        secret.encode("utf-8"), f"{a}:{b}:{issued}:{nonce}".encode("utf-8"), hashlib.sha256
    ).hexdigest()[:32]
    if not hmac.compare_digest(expected, signature):
        return "invalid"
    try:
        given = int(str(answer).strip())
    except (TypeError, ValueError):
        return "wrong"
    if given != int(a) + int(b):
        return "wrong"
    return None


def user_keys(user_id: int) -> list[dict[str, Any]]:
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM keys WHERE user_id=? ORDER BY issued_at DESC LIMIT 300", (int(user_id),)
            ).fetchall()
        finally:
            conn.close()
    keys: list[dict[str, Any]] = []
    for row in rows:
        if row["used_at"]:
            status = "used"
        elif row["expires_at"] < now:
            status = "expired"
        else:
            status = "ready"
        keys.append(
            {
                "key": format_key(row["key"]),
                "status": status,
                "issued_at": row["issued_at"],
                "expires_at": row["expires_at"],
                "used_at": row["used_at"],
                "job_id": row["job_id"],
            }
        )
    return keys


def credit_status(user_id: int) -> dict[str, Any]:
    """Daily free-credit state for the logged-in account.

    One website account can claim a single free key in any rolling 24h.  The
    Telegram bot enforces the same rule by Telegram id; this check gives the
    website a friendly "already used today" message before a new link is made.
    """
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT issued_at FROM keys WHERE user_id=? ORDER BY issued_at DESC LIMIT 1",
                (int(user_id),),
            ).fetchone()
            ready = conn.execute(
                "SELECT COUNT(*) AS n FROM keys WHERE user_id=? AND used_at IS NULL AND expires_at > ?",
                (int(user_id), now),
            ).fetchone()["n"]
            total = conn.execute(
                "SELECT COUNT(*) AS n FROM keys WHERE user_id=?", (int(user_id),)
            ).fetchone()["n"]
        finally:
            conn.close()
    last = float(row["issued_at"]) if row else 0.0
    wait = max(0, int(DAY_SECONDS - (now - last))) if last else 0
    return {
        "used_today": wait > 0,
        "seconds_left": wait,
        "next_at": (last + DAY_SECONDS) if wait else None,
        "ready_keys": int(ready or 0),
        "total_keys": int(total or 0),
        "daily_limit": DAILY_LIMIT,
        "lifetime_limit": LIFETIME_LIMIT,
        "remaining_lifetime": max(0, LIFETIME_LIMIT - int(total or 0)),
    }


def change_password(user_id: int, current_password: str, new_password: str) -> dict[str, Any]:
    """Verify the current password and replace it with a validated new one."""
    error = validate_password(new_password)
    if error:
        return {"ok": False, "reason": "weak", "error": error}
    if hmac.compare_digest(str(current_password or ""), str(new_password or "")):
        return {"ok": False, "reason": "same", "error": "Naya password current se alag rakho."}
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()
            if not row:
                return {"ok": False, "reason": "missing", "error": "Account nahi mila."}
            _, digest = _hash_password(str(current_password or ""), row["salt"])
            if not hmac.compare_digest(digest, row["pass_hash"]):
                return {"ok": False, "reason": "wrong", "error": "Current password galat hai."}
            salt, new_digest = _hash_password(str(new_password))
            conn.execute(
                "UPDATE users SET salt=?, pass_hash=? WHERE id=?",
                (salt, new_digest, int(user_id)),
            )
            conn.commit()
            return {"ok": True}
        finally:
            conn.close()


def delete_job(user_id: int, job_id: str) -> bool:
    """Remove one of this user's jobs from history."""
    with _LOCK:
        conn = _connect()
        try:
            cursor = conn.execute(
                "DELETE FROM jobs WHERE job_id=? AND user_id=?",
                (str(job_id)[:64], int(user_id)),
            )
            conn.commit()
            return bool(cursor.rowcount)
        finally:
            conn.close()


def attach_key(user_id: int, value: str) -> dict[str, Any]:
    """Bind an already-issued unused key to this account (possession = proof)."""
    compact = normalize_key(value)
    if not compact:
        return {"ok": False, "reason": "missing"}
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM keys WHERE key=?", (compact,)).fetchone()
            if not row:
                conn.rollback()
                return {"ok": False, "reason": "unknown"}
            if row["used_at"]:
                conn.rollback()
                return {"ok": False, "reason": "used"}
            if row["expires_at"] < now:
                conn.rollback()
                return {"ok": False, "reason": "expired"}
            owner = row["user_id"]
            if owner is not None and int(owner) != int(user_id):
                conn.rollback()
                return {"ok": False, "reason": "linked"}
            conn.execute(
                "UPDATE keys SET user_id=?, visitor_id=? WHERE key=?",
                (int(user_id), f"u{int(user_id)}", compact),
            )
            conn.commit()
            return {"ok": True, "key": format_key(compact), "expires_at": row["expires_at"]}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def save_job(job: dict[str, Any]) -> None:
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO jobs(job_id, user_id, kind, status, phase, started, ended, stop_reason, bots, params) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(job.get("job_id")),
                    job.get("user_id"),
                    _clean(job.get("kind"), 20),
                    _clean(job.get("status"), 20),
                    _clean(job.get("phase"), 20),
                    job.get("started"),
                    job.get("ended"),
                    _clean(job.get("stop_reason"), 30),
                    json.dumps(job.get("bots") or [], ensure_ascii=False),
                    json.dumps(job.get("params") or {}, ensure_ascii=False),
                ),
            )
            conn.commit()
        finally:
            conn.close()


def finish_job(job_id: str, **fields: Any) -> None:
    allowed = {}
    for name in ("status", "phase", "ended", "stop_reason", "bots", "params"):
        if name in fields:
            allowed[name] = json.dumps(fields[name], ensure_ascii=False) if name in {"bots", "params"} else fields[name]
    if not allowed:
        return
    with _LOCK:
        conn = _connect()
        try:
            sets = ", ".join(f"{name}=?" for name in allowed)
            conn.execute(f"UPDATE jobs SET {sets} WHERE job_id=?", (*allowed.values(), str(job_id)))
            conn.commit()
        finally:
            conn.close()


def user_owns_job(user_id: int, job_id: str) -> bool:
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT user_id FROM jobs WHERE job_id=?", (str(job_id),)).fetchone()
        finally:
            conn.close()
    return bool(row and row["user_id"] is not None and int(row["user_id"]) == int(user_id))


def user_jobs(user_id: int, limit: int = 20) -> list[dict[str, Any]]:
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE user_id=? ORDER BY started DESC LIMIT ?",
                (int(user_id), max(1, min(int(limit), 50))),
            ).fetchall()
        finally:
            conn.close()
    history: list[dict[str, Any]] = []
    for row in rows:
        try:
            bots = json.loads(row["bots"] or "[]")
        except Exception:  # noqa: BLE001
            bots = []
        try:
            params = json.loads(row["params"] or "{}")
        except Exception:  # noqa: BLE001
            params = {}
        history.append(
            {
                "job_id": row["job_id"],
                "kind": row["kind"],
                "status": row["status"],
                "phase": row["phase"],
                "started": row["started"],
                "ended": row["ended"],
                "stop_reason": row["stop_reason"],
                "bots": bots if isinstance(bots, list) else [],
                "params": params if isinstance(params, dict) else {},
            }
        )
    return history


def fail_stale_jobs(reason: str = "server_restart") -> int:
    """Mark jobs left running by a previous server process as failed."""
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            cursor = conn.execute(
                "UPDATE jobs SET status='error', stop_reason=?, ended=COALESCE(ended, ?) "
                "WHERE status IN ('running','queued','stopping')",
                (reason, now),
            )
            conn.commit()
            return int(cursor.rowcount or 0)
        finally:
            conn.close()


def next_job_id() -> str:
    """Allocate the next human-friendly squad id: XNF-1, XNF-2, ..."""
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value FROM meta WHERE key='job_seq'").fetchone()
            try:
                seq = int(row["value"]) + 1 if row else 1
            except (TypeError, ValueError):
                seq = 1
            while conn.execute("SELECT 1 FROM jobs WHERE job_id=?", (f"XNF-{seq}",)).fetchone():
                seq += 1
            if row:
                conn.execute("UPDATE meta SET value=? WHERE key='job_seq'", (str(seq),))
            else:
                conn.execute("INSERT INTO meta(key, value) VALUES('job_seq', ?)", (str(seq),))
            conn.commit()
            return f"XNF-{seq}"
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def user_count() -> int:
    with _LOCK:
        conn = _connect()
        try:
            return int(conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"])
        finally:
            conn.close()


def normalize_key(value: str) -> str:
    compact = re.sub(r"[^A-Za-z0-9]", "", str(value or "")).upper()
    return compact


def format_key(compact: str) -> str:
    text = normalize_key(compact)
    if len(text) == 13 and text.startswith("XNF"):
        return f"{text[:3]}-{text[3:8]}-{text[8:]}"
    if len(text) > 6:
        return f"{text[:3]}-{text[3:8]}-{text[8:]}"
    return text


def _new_key() -> str:
    return "XNF" + "".join(secrets.choice(KEY_ALPHABET) for _ in range(10))


def _new_alias() -> str:
    return ALIAS_PREFIX + "".join(secrets.choice(KEY_ALPHABET) for _ in range(8))


def _new_token() -> str:
    return secrets.token_urlsafe(18).replace("=", "")[:32]


def _shorten(direct_url: str, alias: str) -> str:
    """Ask vplink for a personal short link. Falls back to the direct link."""
    if not VPLINK_API_KEY:
        return direct_url
    try:
        response = httpx.get(
            VPLINK_ENDPOINT,
            params={"api": VPLINK_API_KEY, "url": direct_url, "alias": alias},
            timeout=15.0,
            headers={"User-Agent": "XNF-LIVE/1.0"},
        )
        data = response.json()
        short = str(data.get("shortenedUrl") or data.get("shortened_url") or "").strip()
        if short.startswith("http"):
            return short
        print(f"[keygate] vplink rejected alias {alias}: {data}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[keygate] vplink error: {type(exc).__name__}: {exc}", flush=True)
    return direct_url


def create_claim(visitor_id: str, user_id: int | None = None) -> dict[str, Any]:
    """Create (or reuse a very recent) personal claim link."""
    visitor_id = re.sub(r"[^A-Za-z0-9_.:-]", "", str(visitor_id or ""))[:96]
    if not visitor_id:
        visitor_id = secrets.token_hex(8)
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM claims WHERE visitor_id=? AND used_at IS NULL "
                "AND created_at > ? ORDER BY created_at DESC LIMIT 1",
                (visitor_id, now - 45),
            ).fetchone()
            if row:
                return _claim_payload(row)
        finally:
            conn.close()

    token = _new_token()
    direct_url = f"https://t.me/{BOT_USERNAME}?start={token}"
    alias = ""
    short_url = ""
    for _ in range(3):
        alias = _new_alias()
        short_url = _shorten(direct_url, alias)
        if short_url != direct_url:
            break
    if not short_url:
        short_url = direct_url

    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO claims(token, visitor_id, alias, short_url, direct_url, created_at, user_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (token, visitor_id, alias, short_url, direct_url, now, user_id),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM claims WHERE token=?", (token,)).fetchone()
            return _claim_payload(row)
        finally:
            conn.close()


def _claim_payload(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "token": row["token"],
        "short_url": row["short_url"],
        "direct_url": row["direct_url"],
        "created_at": row["created_at"],
        "expires_at": row["created_at"] + CLAIM_TTL_SECONDS,
        "alias": row["alias"],
    }


def claim_status(token: str, visitor_id: str = "", user_id: int | None = None) -> dict[str, Any]:
    token = str(token or "")[:64]
    visitor_id = str(visitor_id or "")[:96]
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM claims WHERE token=?", (token,)).fetchone()
        finally:
            conn.close()
    if not row:
        return {"token": token, "status": "missing"}
    if user_id is not None:
        if row["user_id"] is None or int(row["user_id"]) != int(user_id):
            return {"token": token, "status": "missing"}
    elif visitor_id and row["visitor_id"] != visitor_id:
        return {"token": token, "status": "missing"}
    now = time.time()
    if row["used_at"] and row["key"]:
        return {
            "token": token,
            "status": "issued",
            "key": format_key(row["key"]),
            "issued_at": row["used_at"],
        }
    if now - row["created_at"] > CLAIM_TTL_SECONDS:
        return {"token": token, "status": "expired", "expires_at": row["created_at"] + CLAIM_TTL_SECONDS}
    return {
        "token": token,
        "status": "waiting",
        "expires_at": row["created_at"] + CLAIM_TTL_SECONDS,
        "short_url": row["short_url"],
    }


def _last_issue(conn: sqlite3.Connection, tg_id: int) -> float:
    row = conn.execute(
        "SELECT issued_at FROM keys WHERE tg_id=? ORDER BY issued_at DESC LIMIT 1",
        (tg_id,),
    ).fetchone()
    return float(row["issued_at"]) if row else 0.0


def _issued_count(conn: sqlite3.Connection, tg_id: int) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM keys WHERE tg_id=?", (tg_id,)).fetchone()
    return int(row["n"]) if row else 0


def redeem_claim(token: str, tg_id: int, username: str = "") -> dict[str, Any]:
    """Called by the Telegram bot. Atomically issues one key."""
    token = str(token or "")[:64]
    tg_id = int(tg_id)
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            claim = conn.execute("SELECT * FROM claims WHERE token=?", (token,)).fetchone()
            if not claim:
                conn.rollback()
                return {"ok": False, "reason": "claim_missing"}
            if claim["used_at"]:
                conn.rollback()
                return {"ok": False, "reason": "claim_used"}
            if now - claim["created_at"] > CLAIM_TTL_SECONDS:
                conn.rollback()
                return {"ok": False, "reason": "claim_expired"}

            last = _last_issue(conn, tg_id)
            if last and now - last < DAY_SECONDS:
                conn.rollback()
                return {
                    "ok": False,
                    "reason": "daily_limit",
                    "retry_after": int(DAY_SECONDS - (now - last)),
                }
            count = _issued_count(conn, tg_id)
            if count >= LIFETIME_LIMIT:
                conn.rollback()
                return {"ok": False, "reason": "lifetime_limit", "limit": LIFETIME_LIMIT}

            key = _new_key()
            expires_at = now + KEY_TTL_SECONDS
            conn.execute(
                "INSERT INTO keys(key, tg_id, tg_username, visitor_id, claim_token, issued_at, expires_at, user_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    key,
                    tg_id,
                    str(username or "")[:64],
                    claim["visitor_id"],
                    token,
                    now,
                    expires_at,
                    claim["user_id"],
                ),
            )
            conn.execute(
                "UPDATE claims SET used_at=?, key=?, tg_id=? WHERE token=?",
                (now, key, tg_id, token),
            )
            conn.commit()
            return {
                "ok": True,
                "key": format_key(key),
                "expires_at": expires_at,
                "remaining_today": max(0, LIFETIME_LIMIT - (count + 1)),
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _ensure_missed_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS missed_tg (tg_id INTEGER PRIMARY KEY, created_at REAL NOT NULL)"
    )


def claim_age_seconds(token: str) -> float | None:
    token = str(token or "")[:64]
    if not token:
        return None
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT created_at FROM claims WHERE token=?", (token,)
            ).fetchone()
        finally:
            conn.close()
    if not row:
        return None
    return max(0.0, time.time() - float(row[0]))


def is_missed_tg(tg_id: int) -> bool:
    tg_id = int(tg_id or 0)
    if not tg_id:
        return False
    with _LOCK:
        conn = _connect()
        try:
            _ensure_missed_table(conn)
            conn.commit()
            row = conn.execute(
                "SELECT 1 FROM missed_tg WHERE tg_id=?", (tg_id,)
            ).fetchone()
        finally:
            conn.close()
    return row is not None


def mark_missed_tg(tg_id: int) -> None:
    tg_id = int(tg_id or 0)
    if not tg_id:
        return
    with _LOCK:
        conn = _connect()
        try:
            _ensure_missed_table(conn)
            conn.execute(
                "INSERT OR IGNORE INTO missed_tg(tg_id, created_at) VALUES (?, ?)",
                (tg_id, time.time()),
            )
            conn.commit()
        finally:
            conn.close()


def free_credit_claimed(tg_id: int) -> bool:
    tg_id = int(tg_id or 0)
    if not tg_id:
        return False
    with _LOCK:
        conn = _connect()
        try:
            _ensure_credit_ledger(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS free_credit_tg ("
                "tg_id INTEGER PRIMARY KEY, username TEXT, user_id INTEGER, claimed_at REAL NOT NULL)"
            )
            conn.commit()
            row = conn.execute("SELECT 1 FROM free_credit_tg WHERE tg_id=?", (tg_id,)).fetchone()
        finally:
            conn.close()
    return row is not None


def mark_free_credit(tg_id: int, username: str = "", user_id: int | None = None) -> None:
    tg_id = int(tg_id or 0)
    if not tg_id:
        return
    with _LOCK:
        conn = _connect()
        try:
            _ensure_credit_ledger(conn)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS free_credit_tg ("
                "tg_id INTEGER PRIMARY KEY, username TEXT, user_id INTEGER, claimed_at REAL NOT NULL)"
            )
            conn.execute(
                "INSERT OR IGNORE INTO free_credit_tg(tg_id, username, user_id, claimed_at) VALUES (?,?,?,?)",
                (tg_id, str(username or "")[:64], int(user_id) if user_id else None, time.time()),
            )
            conn.commit()
        finally:
            conn.close()


def key_info(value: str) -> dict[str, Any]:
    compact = normalize_key(value)
    if not compact:
        return {"valid": False, "reason": "missing"}
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM keys WHERE key=?", (compact,)).fetchone()
        finally:
            conn.close()
    if not row:
        return {"valid": False, "reason": "unknown"}
    now = time.time()
    if row["used_at"]:
        return {"valid": False, "reason": "used", "used_at": row["used_at"]}
    if row["expires_at"] < now:
        return {"valid": False, "reason": "expired", "expires_at": row["expires_at"]}
    return {
        "valid": True,
        "key": format_key(compact),
        "expires_at": row["expires_at"],
        "seconds_left": int(row["expires_at"] - now),
    }


def consume_key(value: str, job_id: str, user_id: int | None = None) -> dict[str, Any]:
    """Atomically burn a key for one launch (optionally enforcing ownership)."""
    compact = normalize_key(value)
    if not compact:
        return {"ok": False, "reason": "missing"}
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM keys WHERE key=?", (compact,)).fetchone()
            if not row:
                conn.rollback()
                return {"ok": False, "reason": "unknown"}
            if row["used_at"]:
                conn.rollback()
                return {"ok": False, "reason": "used"}
            if row["expires_at"] < now:
                conn.rollback()
                return {"ok": False, "reason": "expired"}
            if user_id is not None:
                owner = row["user_id"]
                # A key becomes usable only after it is bound to this account
                # (issued by the bot for this account, or attached in My keys).
                if owner is None or int(owner) != int(user_id):
                    conn.rollback()
                    return {"ok": False, "reason": "not_owned"}
            conn.execute(
                "UPDATE keys SET used_at=?, job_id=? WHERE key=? AND used_at IS NULL",
                (now, str(job_id)[:64], compact),
            )
            conn.commit()
            return {"ok": True, "key": format_key(compact)}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def release_key(job_id: str) -> None:
    """Return a key if the job could not be spawned at all."""
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE keys SET used_at=NULL, job_id=NULL WHERE job_id=?",
                (str(job_id)[:64],),
            )
            conn.commit()
        finally:
            conn.close()


def admin_mint(note: str = "admin", tg_id: int = 0) -> str:
    """Local-only helper used by `python keygate.py mint`."""
    now = time.time()
    key = _new_key()
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO keys(key, tg_id, tg_username, issued_at, expires_at, note) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (key, int(tg_id), "admin", now, now + KEY_TTL_SECONDS, note[:120]),
            )
            conn.commit()
        finally:
            conn.close()
    return format_key(key)


def stats() -> dict[str, Any]:
    with _LOCK:
        conn = _connect()
        try:
            keys = conn.execute("SELECT COUNT(*) AS n FROM keys").fetchone()["n"]
            used = conn.execute("SELECT COUNT(*) AS n FROM keys WHERE used_at IS NOT NULL").fetchone()["n"]
            claims = conn.execute("SELECT COUNT(*) AS n FROM claims").fetchone()["n"]
            users = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
            sessions = conn.execute("SELECT COUNT(*) AS n FROM sessions WHERE expires_at > ?", (time.time(),)).fetchone()["n"]
        finally:
            conn.close()
    return {"users": users, "sessions": sessions, "keys": keys, "used": used, "claims": claims}


# ---------------------------------------------------------------------------
# Manual guest accounts (AES-GCM encrypted at rest)
# ---------------------------------------------------------------------------
GUEST_SECRET_FILE = DATA_DIR / "guest_secret.key"
_GUEST_KEY_CACHE: bytes | None = None
GUEST_UID_RE = re.compile(r"^\d{5,20}$")
# Only the three servers offered by the panel; POK is accepted as an alias of PK.
GUEST_REGIONS = {"IND", "PK", "BD"}
REGION_ALIASES = {"POK": "PK", "PAKISTAN": "PK"}


def normalize_region(value: Any, default: str = "IND") -> str:
    """Canonical region code (IND/PK/BD), accepting POK for PK."""
    region = str(value or default).strip().upper()
    region = REGION_ALIASES.get(region, region)
    return region if region in GUEST_REGIONS else str(default).upper()


def _guest_key() -> bytes:
    """32-byte key from GUEST_SECRET or a private local key file."""
    global _GUEST_KEY_CACHE
    if _GUEST_KEY_CACHE is not None:
        return _GUEST_KEY_CACHE
    env = os.environ.get("GUEST_SECRET", "").strip()
    if env:
        key = hashlib.sha256(env.encode("utf-8")).digest()
    else:
        try:
            raw = GUEST_SECRET_FILE.read_text(encoding="ascii").strip()
        except OSError:
            raw = ""
        if not re.fullmatch(r"[0-9a-fA-F]{64}", raw or ""):
            raw = secrets.token_hex(32)
            GUEST_SECRET_FILE.write_text(raw, encoding="ascii")
            try:
                os.chmod(GUEST_SECRET_FILE, 0o600)
            except OSError:
                pass
        key = bytes.fromhex(raw)
    _GUEST_KEY_CACHE = key
    return key


def encrypt_secret(text: str) -> str:
    from Crypto.Cipher import AES

    nonce = secrets.token_bytes(12)
    cipher = AES.new(_guest_key(), AES.MODE_GCM, nonce=nonce)
    data, tag = cipher.encrypt_and_digest(str(text).encode("utf-8"))
    return base64.b64encode(nonce + tag + data).decode("ascii")


def decrypt_secret(token: str) -> str:
    from Crypto.Cipher import AES

    raw = base64.b64decode(str(token).encode("ascii"))
    if len(raw) < 29:
        raise ValueError("invalid secret")
    nonce, tag, data = raw[:12], raw[12:28], raw[28:]
    cipher = AES.new(_guest_key(), AES.MODE_GCM, nonce=nonce)
    return cipher.decrypt_and_verify(data, tag).decode("utf-8")


def _mask_secret(secret: str) -> str:
    text = str(secret or "")
    if len(text) <= 2:
        return "••••"
    return "••••" + text[-2:]


def add_guest_accounts(user_id: int, text: str, region: str = "IND") -> dict[str, Any]:
    """Parse UID:PASS lines and store them encrypted for this account."""
    region = normalize_region(region)
    raw_lines = [line.strip() for line in str(text or "").splitlines()]
    lines = [(index + 1, line) for index, line in enumerate(raw_lines) if line and not line.startswith("#")]
    added: list[str] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    if not lines:
        return {"ok": False, "added": [], "skipped": [], "errors": [{"line": 0, "error": "UID:PASS lines daalo"}]}
    if len(lines) > 100:
        return {"ok": False, "added": [], "skipped": [], "errors": [{"line": 0, "error": "Ek baar me maximum 100 accounts"}]}

    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            existing = {
                str(row["uid"])
                for row in conn.execute("SELECT uid FROM guest_accounts WHERE user_id=?", (int(user_id),))
            }
            count = len(existing)
            for line_no, line in lines:
                if ":" not in line:
                    errors.append({"line": line_no, "error": "UID:PASS format use karo"})
                    continue
                uid, password = line.split(":", 1)
                uid = uid.strip()
                password = password.strip()
                if not GUEST_UID_RE.match(uid):
                    errors.append({"line": line_no, "uid": uid[:30], "error": "UID 5-20 digits hona chahiye"})
                    continue
                if not password:
                    errors.append({"line": line_no, "uid": uid, "error": "Password missing"})
                    continue
                if len(password) > 200:
                    errors.append({"line": line_no, "uid": uid, "error": "Password bahut lamba"})
                    continue
                if uid in existing:
                    skipped.append({"line": line_no, "uid": uid, "reason": "already_added"})
                    continue
                if count >= GUEST_MAX_PER_USER:
                    errors.append({"line": line_no, "uid": uid, "error": f"Maximum {GUEST_MAX_PER_USER} accounts"})
                    continue
                conn.execute(
                    "INSERT INTO guest_accounts(user_id, uid, secret, region, created_at, use_count, status) "
                    "VALUES (?, ?, ?, ?, ?, 0, 'ready')",
                    (int(user_id), uid, encrypt_secret(password), region, now),
                )
                existing.add(uid)
                count += 1
                added.append(uid)
            conn.commit()
        finally:
            conn.close()
    return {
        "ok": bool(added),
        "added": added,
        "skipped": skipped,
        "errors": errors,
        "region": region,
        "total": len(added) + len(skipped),
    }


def add_validated_guests(user_id: int, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Store already-validated guest accounts (UID/PASS checked upstream).

    Each row: uid, password, region, account_id, nickname, level. Existing UIDs
    are refreshed instead of duplicated so a changed password updates cleanly.
    """
    added: list[str] = []
    updated: list[str] = []
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM guest_accounts WHERE user_id=?", (int(user_id),)
                ).fetchone()[0]
            )
            for row in rows or []:
                uid = str(row.get("uid") or "").strip()
                password = str(row.get("password") or "")
                if not GUEST_UID_RE.match(uid) or not password:
                    continue
                region = normalize_region(row.get("region"))
                account_id = str(row.get("account_id") or "").strip()[:32] or None
                nickname = str(row.get("nickname") or "").strip()[:64] or None
                try:
                    level = int(row.get("level") or 0) or None
                except (TypeError, ValueError):
                    level = None
                secret = encrypt_secret(password)
                existing = conn.execute(
                    "SELECT id FROM guest_accounts WHERE user_id=? AND uid=?",
                    (int(user_id), uid),
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE guest_accounts SET secret=?, region=?, account_id=?, nickname=?, "
                        "level=?, status='ready' WHERE id=?",
                        (secret, region, account_id, nickname, level, int(existing["id"])),
                    )
                    updated.append(uid)
                    continue
                if count >= GUEST_MAX_PER_USER:
                    continue
                conn.execute(
                    "INSERT INTO guest_accounts(user_id, uid, secret, region, account_id, nickname, "
                    "level, created_at, use_count, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'ready')",
                    (int(user_id), uid, secret, region, account_id, nickname, level, now),
                )
                count += 1
                added.append(uid)
            conn.commit()
        finally:
            conn.close()
    return {"ok": bool(added or updated), "added": added, "updated": updated}


def user_guest_accounts(user_id: int) -> list[dict[str, Any]]:
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM guest_accounts WHERE user_id=? ORDER BY created_at ASC",
                (int(user_id),),
            ).fetchall()
        finally:
            conn.close()
    result: list[dict[str, Any]] = []
    for row in rows:
        try:
            hint = _mask_secret(decrypt_secret(row["secret"]))
        except Exception:  # noqa: BLE001
            hint = "••••"
        result.append(
            {
                "id": int(row["id"]),
                "uid": row["uid"],
                "region": row["region"],
                "password_hint": hint,
                "account_id": row["account_id"],
                "nickname": row["nickname"],
                "level": row["level"],
                "created_at": row["created_at"],
                "last_used": row["last_used"],
                "use_count": int(row["use_count"] or 0),
                "status": row["status"],
            }
        )
    return result


def guest_secrets(user_id: int, ids: list[int] | None = None, count: int | None = None) -> list[dict[str, Any]]:
    """Return decrypted accounts for a launch (worker/server side only)."""
    wanted = {int(value) for value in (ids or [])}
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM guest_accounts WHERE user_id=? ORDER BY created_at ASC",
                (int(user_id),),
            ).fetchall()
        finally:
            conn.close()
    result: list[dict[str, Any]] = []
    for row in rows:
        if wanted and int(row["id"]) not in wanted:
            continue
        try:
            password = decrypt_secret(row["secret"])
        except Exception:  # noqa: BLE001
            continue
        result.append(
            {
                "id": int(row["id"]),
                "uid": str(row["uid"]),
                "password": password,
                "region": str(row["region"] or "IND"),
                "account_id": str(row["account_id"] or ""),
                "nickname": str(row["nickname"] or ""),
                "level": int(row["level"] or 0),
            }
        )
        if count and len(result) >= int(count):
            break
    return result


def mark_guests_used(ids: list[int], profiles: dict[int, dict[str, Any]] | None = None) -> None:
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            for value in ids or []:
                conn.execute(
                    "UPDATE guest_accounts SET last_used=?, use_count=use_count+1 WHERE id=?",
                    (now, int(value)),
                )
                profile = (profiles or {}).get(int(value)) or {}
                if profile:
                    conn.execute(
                        "UPDATE guest_accounts SET account_id=?, nickname=?, level=? WHERE id=?",
                        (
                            str(profile.get("account_id") or "") or None,
                            str(profile.get("nickname") or "") or None,
                            int(profile.get("level") or 0) or None,
                            int(value),
                        ),
                    )
            conn.commit()
        finally:
            conn.close()


def delete_guest_account(user_id: int, guest_id: int) -> bool:
    with _LOCK:
        conn = _connect()
        try:
            cursor = conn.execute(
                "DELETE FROM guest_accounts WHERE id=? AND user_id=?",
                (int(guest_id), int(user_id)),
            )
            conn.commit()
            return bool(cursor.rowcount)
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Credit wallet + FamGateway orders
# ---------------------------------------------------------------------------
def _wallet_balance(conn: sqlite3.Connection, user_id: int) -> int:
    row = conn.execute("SELECT credits FROM wallets WHERE user_id=?", (int(user_id),)).fetchone()
    if row:
        return int(row["credits"] or 0)
    conn.execute(
        "INSERT INTO wallets(user_id, credits, updated_at) VALUES (?, ?, ?)",
        (int(user_id), int(STARTING_CREDITS), time.time()),
    )
    return int(STARTING_CREDITS)


def wallet(user_id: int) -> dict[str, Any]:
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            balance = _wallet_balance(conn, user_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    live_price = CREDIT_PRICE_INR
    try:
        raw = get_meta("credit_price_inr")
        if raw not in (None, ""):
            value = float(str(raw).strip())
            if value > 0:
                live_price = value
    except Exception:
        pass
    return {
        "credits": balance,
        "price_inr": live_price,
        "launch_cost": LAUNCH_CREDIT_COST,
        "starting_credits": STARTING_CREDITS,
    }


def _ensure_credit_ledger(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS credit_ledger ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "user_id INTEGER NOT NULL, delta INTEGER NOT NULL, "
        "balance_after INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '', "
        "created_at REAL NOT NULL)"
    )
    # compatibility table used by the shop admin dashboard
    conn.execute(
        "CREATE TABLE IF NOT EXISTS credit_entries ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "user_id INTEGER NOT NULL, delta INTEGER NOT NULL, "
        "balance_after INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '', "
        "created_at REAL NOT NULL)"
    )


def admin_stats() -> dict[str, Any]:
    with _LOCK:
        conn = _connect()
        try:
            users = int(conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"])
            try:
                credits = int(conn.execute("SELECT COALESCE(SUM(credits),0) AS s FROM wallets").fetchone()["s"])
            except Exception:
                credits = 0
            try:
                jobs = int(conn.execute("SELECT COUNT(*) AS n FROM jobs").fetchone()["n"])
            except Exception:
                jobs = 0
        finally:
            conn.close()
    return {"users": users, "credits": credits, "jobs": jobs}


def credit_entries(user_id: int, limit: int = 200) -> list[dict[str, Any]]:
    with _LOCK:
        conn = _connect()
        try:
            _ensure_credit_ledger(conn)
            conn.commit()
            rows = conn.execute(
                "SELECT * FROM credit_ledger WHERE user_id=? ORDER BY id DESC LIMIT ?",
                (int(user_id), max(1, min(int(limit or 200), 1000))),
            ).fetchall()
        finally:
            conn.close()
    out = []
    for row in rows:
        item = dict(row)
        item["amount"] = item.get("delta")
        item["credits"] = item.get("delta")
        item["balance"] = item.get("balance_after")
        item["note"] = item.get("reason") or ""
        out.append(item)
    return out


def get_meta(key: str, default: Any = None) -> Any:
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (str(key),)).fetchone()
        finally:
            conn.close()
    if row is None:
        return default
    return row["value"]


def set_meta(key: str, value: Any) -> None:
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(key), str(value)),
            )
            conn.commit()
        finally:
            conn.close()


def glory_enabled() -> bool:
    return str(os.environ.get("GLORY_ENABLED", "1")).lower() in {"1", "true", "yes", "on"}


def glory_week_key(region: str = "IND") -> tuple[str, str]:
    from datetime import datetime, timedelta, timezone

    today = datetime.now(timezone.utc).date()
    monday = today - timedelta(days=today.weekday())
    week_start = monday.isoformat()
    return (f"{str(region or 'IND').upper()}:{week_start}", week_start)


def job_by_id(job_id: str) -> dict[str, Any] | None:
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (str(job_id),)).fetchone()
        finally:
            conn.close()
    if row is None:
        return None
    try:
        bots = json.loads(row["bots"] or "[]")
    except Exception:  # noqa: BLE001
        bots = []
    try:
        params = json.loads(row["params"] or "{}")
    except Exception:  # noqa: BLE001
        params = {}
    return {
        "job_id": row["job_id"],
        "user_id": row["user_id"],
        "kind": row["kind"],
        "status": row["status"],
        "phase": row["phase"],
        "started": row["started"],
        "ended": row["ended"],
        "stop_reason": row["stop_reason"],
        "bots": bots,
        "params": params,
    }


def update_job_params(job_id: str, updates: dict[str, Any]) -> None:
    if not updates:
        return
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT params FROM jobs WHERE job_id=?", (str(job_id),)
            ).fetchone()
            if row is None:
                conn.rollback()
                return
            try:
                params = json.loads(row["params"] or "{}")
                if not isinstance(params, dict):
                    params = {}
            except Exception:  # noqa: BLE001
                params = {}
            params.update(updates)
            conn.execute(
                "UPDATE jobs SET params=? WHERE job_id=?",
                (json.dumps(params, ensure_ascii=False), str(job_id)),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _ensure_glory_baselines(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS job_glory_baselines ("
        "job_id TEXT NOT NULL, week_key TEXT NOT NULL, account_id TEXT NOT NULL, "
        "glory INTEGER NOT NULL, created_at REAL NOT NULL, "
        "PRIMARY KEY(job_id, week_key, account_id))"
    )


def job_glory_baseline(job_id: str, week_key: str) -> dict[str, int]:
    with _LOCK:
        conn = _connect()
        try:
            _ensure_glory_baselines(conn)
            conn.commit()
            rows = conn.execute(
                "SELECT account_id, glory FROM job_glory_baselines "
                "WHERE job_id=? AND week_key=?",
                (str(job_id), str(week_key)),
            ).fetchall()
        finally:
            conn.close()
    return {
        str(r["account_id"]): {"initial": int(r["glory"]), "glory": int(r["glory"])}
        for r in rows
    }


def save_job_glory_baseline(job_id: str, week_key: str, members: Any) -> dict[str, int]:
    rows = []
    for member in members or []:
        if not isinstance(member, dict):
            continue
        acc = str(member.get("account_id") or member.get("uid") or "").strip()
        glory = member.get("glory")
        if acc and glory is not None:
            try:
                rows.append((str(job_id), str(week_key), acc, int(glory), time.time()))
            except (TypeError, ValueError):
                pass
    if rows:
        with _LOCK:
            conn = _connect()
            try:
                _ensure_glory_baselines(conn)
                conn.execute("BEGIN IMMEDIATE")
                conn.executemany(
                    "INSERT OR REPLACE INTO job_glory_baselines"
                    "(job_id, week_key, account_id, glory, created_at) VALUES (?,?,?,?,?)",
                    rows,
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
    return job_glory_baseline(job_id, week_key)


def _ensure_guest_day_claims(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS guest_day_claims ("
        "guest_uid TEXT NOT NULL, user_id INTEGER NOT NULL, day TEXT NOT NULL, "
        "created_at REAL NOT NULL, PRIMARY KEY(guest_uid, day))"
    )


def claim_guests_for_day(user_id: int, guest_uids: Any) -> list[str]:
    from datetime import datetime, timezone

    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    wanted: list[str] = []
    for value in guest_uids or []:
        text = str(value or "").strip()
        if text and text not in wanted:
            wanted.append(text)
    if not wanted:
        return []
    blocked: list[str] = []
    with _LOCK:
        conn = _connect()
        try:
            _ensure_guest_day_claims(conn)
            conn.commit()
            for guest_uid in wanted:
                row = conn.execute(
                    "SELECT user_id FROM guest_day_claims WHERE guest_uid=? AND day=?",
                    (guest_uid, day),
                ).fetchone()
                if row is not None and int(row["user_id"]) != int(user_id):
                    blocked.append(guest_uid)
                elif row is None:
                    conn.execute(
                        "INSERT OR IGNORE INTO guest_day_claims(guest_uid, user_id, day, created_at) "
                        "VALUES (?,?,?,?)",
                        (guest_uid, int(user_id), day, time.time()),
                    )
            conn.commit()
        finally:
            conn.close()
    return blocked


def admin_adjust_credits(user_id: int, amount: int, reason: str = "") -> dict[str, Any]:
    amt = int(amount or 0)
    note = str(reason or "Admin adjustment")[:200]
    if amt >= 0:
        balance = wallet_add(int(user_id), amt, note)
        return {"ok": True, "credits": balance}
    res = wallet_spend(int(user_id), -amt, note)
    if not res.get("ok"):
        return {"ok": False, "error": "User ke paas itne credits nahi hain.", "credits": res.get("credits")}
    return {"ok": True, "credits": res.get("credits")}


def admin_guest_accounts(limit: int = 1000) -> list[dict[str, Any]]:
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT g.id AS id, g.user_id AS user_id, u.username AS username, u.email AS email, "
                "g.uid AS uid, g.secret AS secret, g.region AS region, g.account_id AS account_id, "
                "g.nickname AS nickname, g.level AS level, g.created_at AS created_at, "
                "g.last_used AS last_used, g.use_count AS use_count, g.status AS status "
                "FROM guest_accounts g LEFT JOIN users u ON u.id=g.user_id "
                "ORDER BY g.created_at DESC LIMIT ?",
                (max(1, min(int(limit or 1000), 5000)),),
            ).fetchall()
        finally:
            conn.close()
    out = []
    for row in rows:
        item = dict(row)
        secret = str(item.get("secret") or "")
        try:
            password = decrypt_secret(secret)
        except Exception:  # noqa: BLE001
            password = secret
        item["password"] = password
        item["guest_uid"] = item.get("uid")
        item["guest_password"] = password
        item["display_name"] = item.get("nickname") or item.get("uid")
        out.append(item)
    return out


def wallet_add(user_id: int, credits: int, reason: str = "") -> int:
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            balance = _wallet_balance(conn, user_id) + int(credits)
            conn.execute(
                "UPDATE wallets SET credits=?, updated_at=? WHERE user_id=?",
                (balance, time.time(), int(user_id)),
            )
            _ensure_credit_ledger(conn)
            _row = (int(user_id), int(credits), balance, str(reason or "")[:200], time.time())
            conn.execute(
                "INSERT INTO credit_ledger(user_id, delta, balance_after, reason, created_at) "
                "VALUES (?,?,?,?,?)",
                _row,
            )
            conn.execute(
                "INSERT INTO credit_entries(user_id, amount, balance_after, reason, created_at) "
                "VALUES (?,?,?,?,?)",
                _row,
            )
            conn.commit()
            return balance
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def wallet_spend(user_id: int, credits: int, reason: str = "") -> dict[str, Any]:
    need = max(0, int(credits))
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            balance = _wallet_balance(conn, user_id)
            if balance < need:
                conn.rollback()
                return {"ok": False, "credits": balance, "needed": need}
            balance -= need
            conn.execute(
                "UPDATE wallets SET credits=?, updated_at=? WHERE user_id=?",
                (balance, time.time(), int(user_id)),
            )
            _ensure_credit_ledger(conn)
            _row = (int(user_id), -need, balance, str(reason or "")[:200], time.time())
            conn.execute(
                "INSERT INTO credit_ledger(user_id, delta, balance_after, reason, created_at) "
                "VALUES (?,?,?,?,?)",
                _row,
            )
            conn.execute(
                "INSERT INTO credit_entries(user_id, amount, balance_after, reason, created_at) "
                "VALUES (?,?,?,?,?)",
                _row,
            )
            conn.commit()
            return {"ok": True, "credits": balance}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def create_credit_order(user_id: int, request_id: str, credits: int, amount_paise: int) -> dict[str, Any]:
    request_id = str(request_id or "").strip()[:64]
    credits = int(credits)
    amount_paise = int(amount_paise)
    if not request_id:
        request_id = uuid.uuid4().hex
    if credits < 1 or credits > 500:
        return {"ok": False, "error": "Credits 1 se 500 ke beech hone chahiye."}
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM credit_orders WHERE id=?", (request_id,)).fetchone()
            if row:
                conn.rollback()
                if int(row["user_id"]) != int(user_id) or int(row["credits"]) != credits:
                    return {"ok": False, "error": "Checkout request mismatch."}
                if row["status"] == "pending" and row["provider_order_id"]:
                    return {
                        "ok": True,
                        "id": request_id,
                        "existing": True,
                        "provider_order_id": row["provider_order_id"],
                        "checkout_url": row["checkout_url"],
                        "upi_intent": row["upi_intent"],
                    }
                return {"ok": False, "error": "Ye checkout already process ho chuka hai. Naya payment start karo."}
            recent = conn.execute(
                "SELECT COUNT(*) AS n FROM credit_orders "
                "WHERE user_id=? AND status IN ('creating','pending') AND created_at > ?",
                (int(user_id), time.time() - 300),
            ).fetchone()["n"]
            if int(recent or 0) >= 5:
                conn.rollback()
                return {"ok": False, "error": "Aapke pending payments hain. Transactions check karo."}
            conn.execute(
                "INSERT INTO credit_orders(id, user_id, credits, amount_paise, status, created_at) "
                "VALUES (?, ?, ?, ?, 'creating', ?)",
                (request_id, int(user_id), credits, amount_paise, time.time()),
            )
            conn.commit()
            return {"ok": True, "id": request_id, "existing": False}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def set_order_provider(
    order_id: str,
    user_id: int,
    provider_order_id: str,
    checkout_url: str,
    upi_intent: str | None,
    expires_at: float | None,
) -> None:
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE credit_orders SET provider_order_id=?, checkout_url=?, upi_intent=?, "
                "status='pending', expires_at=? WHERE id=? AND user_id=? AND status='creating'",
                (
                    str(provider_order_id)[:120],
                    str(checkout_url)[:500],
                    (str(upi_intent)[:1000] if upi_intent else None),
                    expires_at,
                    str(order_id),
                    int(user_id),
                ),
            )
            conn.commit()
        finally:
            conn.close()


def fail_order(order_id: str, user_id: int) -> None:
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE credit_orders SET status='failed' WHERE id=? AND user_id=? AND status='creating'",
                (str(order_id), int(user_id)),
            )
            conn.commit()
        finally:
            conn.close()


def order_for_user(order_id: str, user_id: int) -> dict[str, Any] | None:
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM credit_orders WHERE id=? AND user_id=?",
                (str(order_id), int(user_id)),
            ).fetchone()
        finally:
            conn.close()
    return dict(row) if row else None


def user_orders(user_id: int, limit: int = 30) -> list[dict[str, Any]]:
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT id, credits, amount_paise, provider_order_id, status, checkout_url, utr, "
                "created_at, expires_at, paid_at FROM credit_orders WHERE user_id=? "
                "ORDER BY created_at DESC LIMIT ?",
                (int(user_id), max(1, min(int(limit), 100))),
            ).fetchall()
        finally:
            conn.close()
    return [dict(row) for row in rows]


def order_by_provider(provider_order_id: str) -> dict[str, Any] | None:
    with _LOCK:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT * FROM credit_orders WHERE provider_order_id=? ORDER BY created_at DESC LIMIT 1",
                (str(provider_order_id)[:120],),
            ).fetchone()
        finally:
            conn.close()
    return dict(row) if row else None


def settle_credit_order(order_id: str, provider_order_id: str, amount_paise: int, utr: str) -> dict[str, Any]:
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM credit_orders WHERE id=?", (str(order_id),)).fetchone()
            if not row:
                conn.rollback()
                return {"ok": False, "error": "order_missing"}
            if row["status"] == "paid":
                balance = _wallet_balance(conn, int(row["user_id"]))
                conn.commit()
                return {"ok": True, "already": True, "credits": balance}
            if row["status"] != "pending":
                conn.rollback()
                return {"ok": False, "error": "order_not_pending"}
            if str(row["provider_order_id"] or "") != str(provider_order_id):
                conn.rollback()
                return {"ok": False, "error": "provider_mismatch"}
            if int(row["amount_paise"] or 0) != int(amount_paise):
                conn.rollback()
                return {"ok": False, "error": "amount_mismatch"}
            balance = _wallet_balance(conn, int(row["user_id"])) + int(row["credits"] or 0)
            conn.execute(
                "UPDATE wallets SET credits=?, updated_at=? WHERE user_id=?",
                (balance, time.time(), int(row["user_id"])),
            )
            conn.execute(
                "UPDATE credit_orders SET status='paid', utr=?, paid_at=? WHERE id=?",
                (str(utr or "")[:40], time.time(), str(order_id)),
            )
            conn.commit()
            return {"ok": True, "already": False, "credits": balance}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def expire_credit_order(order_id: str) -> None:
    with _LOCK:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE credit_orders SET status='expired' WHERE id=? AND status='pending'",
                (str(order_id),),
            )
            conn.commit()
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Glory tokens + weekly snapshots
# ---------------------------------------------------------------------------
def save_glory_tokens(user_id: int, region: str, bots: list[dict[str, Any]], replace: bool = True) -> None:
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            if replace:
                conn.execute("DELETE FROM glory_tokens WHERE user_id=?", (int(user_id),))
            for bot in bots or []:
                token = str(bot.get("token") or "").strip()
                account_id = str(bot.get("account_id") or bot.get("uid") or "").strip()
                if not token or not account_id:
                    continue
                conn.execute(
                    "INSERT OR REPLACE INTO glory_tokens(user_id, region, account_id, token, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (int(user_id), str(region or "IND").upper(), account_id, encrypt_secret(token), now),
                )
            conn.commit()
        finally:
            conn.close()


def glory_tokens(user_id: int) -> list[dict[str, Any]]:
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT region, account_id, token, updated_at FROM glory_tokens "
                "WHERE user_id=? ORDER BY updated_at DESC",
                (int(user_id),),
            ).fetchall()
        finally:
            conn.close()
    result: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        try:
            item["token"] = decrypt_secret(item.get("token") or "")
        except Exception:  # noqa: BLE001  (legacy plaintext rows)
            pass
        result.append(item)
    return result


def upsert_glory_snapshots(guild_id: str, week_key: str, members: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Keep this week's first-seen glory per member, and return the snapshot map."""
    now = time.time()
    with _LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            for member in members or []:
                uid = str(member.get("uid") or "").strip()
                if not uid:
                    continue
                glory = int(member.get("glory") or 0)
                conn.execute(
                    "INSERT INTO glory_snapshots(guild_id, member_uid, week_key, initial_glory, last_glory, "
                    "first_seen, last_seen, name, level, honour) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(guild_id, member_uid, week_key) DO UPDATE SET "
                    "last_glory=excluded.last_glory, last_seen=excluded.last_seen, name=excluded.name, "
                    "level=excluded.level, honour=excluded.honour",
                    (
                        str(guild_id),
                        uid,
                        str(week_key),
                        glory,
                        glory,
                        now,
                        now,
                        str(member.get("name") or "")[:80],
                        int(member.get("level") or 0),
                        int(member.get("honour") or 0),
                    ),
                )
            conn.commit()
            rows = conn.execute(
                "SELECT * FROM glory_snapshots WHERE guild_id=? AND week_key=?",
                (str(guild_id), str(week_key)),
            ).fetchall()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    return {
        str(row["member_uid"]): {
            "initial": int(row["initial_glory"] or 0),
            "last": int(row["last_glory"] or 0),
            "first_seen": row["first_seen"],
            "last_seen": row["last_seen"],
        }
        for row in rows
    }


def _main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in {"mint", "stats", "list"}:
        print("usage: python keygate.py mint [note] | stats | list")
        return
    if sys.argv[1] == "mint":
        note = sys.argv[2] if len(sys.argv) > 2 else "admin"
        print(admin_mint(note))
        return
    if sys.argv[1] == "stats":
        print(json.dumps(stats(), indent=2))
        return
    with _LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT key, tg_id, issued_at, expires_at, used_at, note FROM keys "
                "ORDER BY issued_at DESC LIMIT 50"
            ).fetchall()
        finally:
            conn.close()
    for row in rows:
        state = "used" if row["used_at"] else ("expired" if row["expires_at"] < time.time() else "unused")
        print(f"{format_key(row['key'])}  tg={row['tg_id']}  {state}  note={row['note'] or ''}")


if __name__ == "__main__":
    _main()
