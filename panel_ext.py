"""Extra shop tables (profiles, coupons, notices, support) on the panel DB.

The Guild Glory Shop UI was built against Supabase.  This module keeps the
same small feature set inside the panel's SQLite database so the shipped UI
can run without any Supabase project or service key.
"""
from __future__ import annotations

import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import keygate


def _iso(value: Any) -> str:
    try:
        return datetime.fromtimestamp(float(value or 0), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return datetime.now(tz=timezone.utc).isoformat()

COUPON_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
TICKET_STATUSES = {"Open", "In progress", "Resolved", "Closed"}


def _connect() -> sqlite3.Connection:
    return keygate._connect()


def init_db() -> None:
    with keygate._LOCK:
        conn = _connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS shop_profiles (
                    user_id          INTEGER PRIMARY KEY,
                    username         TEXT,
                    display_name     TEXT,
                    avatar_url       TEXT,
                    telegram_username TEXT,
                    preferences      TEXT,
                    updated_at       REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shop_announcements (
                    id             TEXT PRIMARY KEY,
                    kind           TEXT NOT NULL,
                    title          TEXT NOT NULL,
                    body           TEXT NOT NULL,
                    active         INTEGER NOT NULL DEFAULT 1,
                    target_user_id INTEGER,
                    creator_id     INTEGER,
                    created_at     REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shop_announcement_reads (
                    announcement_id TEXT NOT NULL,
                    user_id         INTEGER NOT NULL,
                    created_at      REAL NOT NULL,
                    PRIMARY KEY(announcement_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS shop_codes (
                    id         TEXT PRIMARY KEY,
                    code       TEXT NOT NULL UNIQUE,
                    credits    INTEGER NOT NULL,
                    max_uses   INTEGER NOT NULL DEFAULT 1,
                    uses       INTEGER NOT NULL DEFAULT 0,
                    active     INTEGER NOT NULL DEFAULT 1,
                    expires_at REAL NOT NULL,
                    creator_id INTEGER NOT NULL,
                    gift       INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shop_code_redemptions (
                    id         TEXT PRIMARY KEY,
                    code_id    TEXT NOT NULL,
                    user_id    INTEGER NOT NULL,
                    credits    INTEGER NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shop_tickets (
                    id               TEXT PRIMARY KEY,
                    user_id          INTEGER NOT NULL,
                    category         TEXT NOT NULL,
                    payment_order_id TEXT,
                    subject          TEXT NOT NULL,
                    description      TEXT NOT NULL,
                    status           TEXT NOT NULL DEFAULT 'Open',
                    created_at       REAL NOT NULL,
                    updated_at       REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shop_ticket_messages (
                    id         TEXT PRIMARY KEY,
                    ticket_id  TEXT NOT NULL,
                    user_id    INTEGER NOT NULL,
                    body       TEXT NOT NULL,
                    is_admin   INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS shop_tickets_user ON shop_tickets(user_id, updated_at);
                CREATE INDEX IF NOT EXISTS shop_ticket_messages_ticket ON shop_ticket_messages(ticket_id, created_at);
                CREATE INDEX IF NOT EXISTS shop_codes_creator ON shop_codes(creator_id, created_at);
                CREATE INDEX IF NOT EXISTS shop_redemptions_user ON shop_code_redemptions(user_id, created_at);
                CREATE TABLE IF NOT EXISTS shop_telegram_tokens (
                    token       TEXT PRIMARY KEY,
                    user_id     INTEGER NOT NULL,
                    created_at  REAL NOT NULL,
                    expires_at  REAL NOT NULL,
                    used_at     REAL
                );
                CREATE TABLE IF NOT EXISTS shop_telegram_claims (
                    user_id           INTEGER PRIMARY KEY,
                    telegram_user_id  INTEGER NOT NULL UNIQUE,
                    telegram_username TEXT,
                    credits_awarded   INTEGER NOT NULL DEFAULT 1,
                    claimed_at        REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS shop_telegram_tokens_user ON shop_telegram_tokens(user_id, created_at);
                """
            )
            conn.commit()
        finally:
            conn.close()


def _clean(value: Any, limit: int = 200) -> str:
    text = str(value or "")
    text = "".join(ch for ch in text if ch == "\n" or ch == "\t" or ord(ch) >= 32)
    return text.strip()[:limit]


# ---------------------------------------------------------------------------
# Profiles
# ---------------------------------------------------------------------------
def get_profile(user: dict[str, Any]) -> dict[str, Any]:
    uid = int(user["id"])
    with keygate._LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM shop_profiles WHERE user_id=?", (uid,)).fetchone()
        finally:
            conn.close()
    if row:
        item = dict(row)
        return {
            "id": str(uid),
            "username": item.get("username") or user.get("username") or "",
            "display_name": item.get("display_name") or user.get("username") or "",
            "avatar_url": item.get("avatar_url") or "",
            "telegram_username": item.get("telegram_username") or "",
            "preferences": item.get("preferences") or "{}",
            "email": user.get("email") or "",
        }
    return {
        "id": str(uid),
        "username": user.get("username") or "",
        "display_name": user.get("username") or "",
        "avatar_url": "",
        "telegram_username": "",
        "preferences": "{}",
        "email": user.get("email") or "",
    }


def update_profile(user: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    uid = int(user["id"])
    current = get_profile(user)
    username = _clean(data.get("username"), 30) or current["username"]
    values = (
        username,
        _clean(data.get("display_name"), 80),
        _clean(data.get("avatar_url"), 2048),
        _clean(data.get("telegram_username"), 33),
        current.get("preferences") or "{}",
        time.time(),
        uid,
    )
    with keygate._LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO shop_profiles(user_id, username, display_name, avatar_url, telegram_username, preferences, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, display_name=excluded.display_name, "
                "avatar_url=excluded.avatar_url, telegram_username=excluded.telegram_username, updated_at=excluded.updated_at",
                (uid, values[0], values[1], values[2], values[3], values[4], values[5]),
            )
            conn.commit()
        finally:
            conn.close()
    return get_profile(user)


# ---------------------------------------------------------------------------
# Announcements
# ---------------------------------------------------------------------------
def _announcement(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["active"] = bool(item.get("active"))
    item["created_at"] = _iso(item.get("created_at"))
    item["target_user_id"] = item.get("target_user_id")
    return item


def list_announcements(user_id: int) -> dict[str, Any]:
    with keygate._LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM shop_announcements WHERE active=1 AND (target_user_id IS NULL OR target_user_id=?) "
                "ORDER BY created_at DESC LIMIT 50",
                (int(user_id),),
            ).fetchall()
            reads = conn.execute(
                "SELECT announcement_id FROM shop_announcement_reads WHERE user_id=? ORDER BY created_at DESC LIMIT 500",
                (int(user_id),),
            ).fetchall()
        finally:
            conn.close()
    return {
        "announcements": [_announcement(row) for row in rows],
        "reads": [row["announcement_id"] for row in reads],
    }


def mark_announcements_read(user_id: int, ids: list[str]) -> None:
    now = time.time()
    with keygate._LOCK:
        conn = _connect()
        try:
            for item in ids[:200]:
                conn.execute(
                    "INSERT OR IGNORE INTO shop_announcement_reads(announcement_id, user_id, created_at) VALUES (?, ?, ?)",
                    (_clean(item, 64), int(user_id), now),
                )
            conn.commit()
        finally:
            conn.close()


def publish_announcement(user_id: int, data: dict[str, Any]) -> dict[str, Any]:
    kind = "notification" if str(data.get("kind")) == "notification" else "notice"
    title = _clean(data.get("title"), 120)
    body = _clean(data.get("body"), 2000)
    if not title or not body:
        return {"ok": False, "error": "Title aur message zaroori hai."}
    target = data.get("target_user_id")
    try:
        target_id = int(target) if target not in (None, "", "all") else None
    except (TypeError, ValueError):
        target_id = None
    announcement_id = uuid.uuid4().hex
    with keygate._LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO shop_announcements(id, kind, title, body, active, target_user_id, creator_id, created_at) "
                "VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
                (announcement_id, kind, title, body, target_id, int(user_id), time.time()),
            )
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "id": announcement_id}


def set_announcement_active(item_id: str, active: bool) -> bool:
    with keygate._LOCK:
        conn = _connect()
        try:
            cursor = conn.execute(
                "UPDATE shop_announcements SET active=? WHERE id=?",
                (1 if active else 0, _clean(item_id, 64)),
            )
            conn.commit()
            return bool(cursor.rowcount)
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Coupons / redeem codes
# ---------------------------------------------------------------------------
def _code(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["active"] = bool(item.get("active"))
    item["created_at"] = _iso(item.get("created_at"))
    item["expires_at"] = _iso(item.get("expires_at"))
    return item


def _new_code() -> str:
    seg = lambda: "".join(secrets.choice(COUPON_ALPHABET) for _ in range(4))  # noqa: E731
    return f"{seg()}-{seg()}-{seg()}"


def list_codes(user_id: int) -> list[dict[str, Any]]:
    with keygate._LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM shop_codes WHERE creator_id=? ORDER BY created_at DESC LIMIT 100",
                (int(user_id),),
            ).fetchall()
        finally:
            conn.close()
    return [_code(row) for row in rows]


def list_redemptions(user_id: int) -> list[dict[str, Any]]:
    with keygate._LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM shop_code_redemptions WHERE user_id=? ORDER BY created_at DESC LIMIT 100",
                (int(user_id),),
            ).fetchall()
        finally:
            conn.close()
    items = []
    for row in rows:
        item = dict(row)
        item["created_at"] = _iso(item.get("created_at"))
        items.append(item)
    return items


def issue_code(user_id: int, data: dict[str, Any]) -> dict[str, Any]:
    """Create a coupon. User coupons deduct credits; admin codes may be free."""
    credits = int(data.get("credits") or 0)
    max_uses = int(data.get("max_uses") or 1)
    gift = bool(data.get("gift"))
    if credits < 1 or credits > 100000:
        return {"ok": False, "error": "Credits 1 se 100000 ke beech hone chahiye."}
    if max_uses < 1 or max_uses > 10000:
        return {"ok": False, "error": "Uses 1 se 10000 ke beech hone chahiye."}
    try:
        expires_at = float(data.get("expires_at") or (time.time() + 30 * 86400))
    except (TypeError, ValueError):
        return {"ok": False, "error": "Expiry date invalid hai."}
    if not gift:
        spent = keygate.wallet_spend(user_id, credits, "Created gift coupon")
        if not spent.get("ok"):
            return {"ok": False, "error": "Credits kam hain coupon banane ke liye."}
    code = _new_code()
    code_id = uuid.uuid4().hex
    with keygate._LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO shop_codes(id, code, credits, max_uses, uses, active, expires_at, creator_id, gift, created_at) "
                "VALUES (?, ?, ?, ?, 0, 1, ?, ?, ?, ?)",
                (code_id, code, credits, max_uses, expires_at, int(user_id), 1 if gift else 0, time.time()),
            )
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "code": code, "id": code_id}


def redeem_code(user_id: int, raw_code: str) -> dict[str, Any]:
    code = _clean(raw_code, 40).upper()
    if not code:
        return {"ok": False, "error": "Coupon code daalo."}
    now = time.time()
    with keygate._LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM shop_codes WHERE code=?", (code,)).fetchone()
            if not row:
                conn.rollback()
                return {"ok": False, "error": "Ye coupon code exist nahi karta."}
            if not int(row["active"]):
                conn.rollback()
                return {"ok": False, "error": "Ye coupon disabled hai."}
            if int(row["uses"]) >= int(row["max_uses"]):
                conn.rollback()
                return {"ok": False, "error": "Ye coupon poori tarah redeem ho chuka hai."}
            if float(row["expires_at"]) <= now:
                conn.rollback()
                return {"ok": False, "error": "Ye coupon expire ho chuka hai."}
            already = conn.execute(
                "SELECT 1 FROM shop_code_redemptions WHERE code_id=? AND user_id=?",
                (row["id"], int(user_id)),
            ).fetchone()
            if already:
                conn.rollback()
                return {"ok": False, "error": "Aap ye coupon already redeem kar chuke ho."}
            conn.execute("UPDATE shop_codes SET uses=uses+1 WHERE id=?", (row["id"],))
            conn.execute(
                "INSERT INTO shop_code_redemptions(id, code_id, user_id, credits, created_at) VALUES (?, ?, ?, ?, ?)",
                (uuid.uuid4().hex, row["id"], int(user_id), int(row["credits"]), now),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    balance = keygate.wallet_add(user_id, int(row["credits"]), f"Redeemed {code}")
    return {"ok": True, "credits": balance, "added": int(row["credits"])}


def set_code_active(user_id: int, code_id: str, active: bool) -> bool:
    with keygate._LOCK:
        conn = _connect()
        try:
            cursor = conn.execute(
                "UPDATE shop_codes SET active=? WHERE id=? AND creator_id=?",
                (1 if active else 0, _clean(code_id, 64), int(user_id)),
            )
            conn.commit()
            return bool(cursor.rowcount)
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Support tickets
# ---------------------------------------------------------------------------
def _ticket(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["created_at"] = _iso(item.get("created_at"))
    item["updated_at"] = _iso(item.get("updated_at") or item.get("created_at"))
    return item


def list_tickets(user_id: int, admin: bool = False) -> list[dict[str, Any]]:
    with keygate._LOCK:
        conn = _connect()
        try:
            if admin:
                rows = conn.execute(
                    "SELECT * FROM shop_tickets ORDER BY updated_at DESC LIMIT 100"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM shop_tickets WHERE user_id=? ORDER BY updated_at DESC LIMIT 100",
                    (int(user_id),),
                ).fetchall()
            last_messages: dict[str, dict[str, Any]] = {}
            for row in rows:
                msg = conn.execute(
                    "SELECT body, is_admin, created_at FROM shop_ticket_messages "
                    "WHERE ticket_id=? ORDER BY created_at DESC LIMIT 1",
                    (str(row["id"]),),
                ).fetchone()
                if msg:
                    last_messages[str(row["id"])] = {
                        "body": str(msg["body"] or "")[:400],
                        "is_admin": bool(msg["is_admin"]),
                        "created_at": _iso(msg["created_at"]),
                    }
        finally:
            conn.close()
    tickets = []
    for row in rows:
        item = _ticket(row)
        item["last_message"] = last_messages.get(str(row["id"]))
        tickets.append(item)
    return tickets


def ticket_messages(ticket: dict[str, Any]) -> list[dict[str, Any]]:
    with keygate._LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM shop_ticket_messages WHERE ticket_id=? ORDER BY created_at DESC LIMIT 200",
                (str(ticket["id"]),),
            ).fetchall()
        finally:
            conn.close()
    result = []
    for row in rows:
        item = dict(row)
        item["is_admin"] = bool(item.get("is_admin"))
        item["created_at"] = _iso(item.get("created_at"))
        result.append(item)
    return result


def ticket_by_id(ticket_id: str) -> dict[str, Any] | None:
    with keygate._LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM shop_tickets WHERE id=?", (_clean(ticket_id, 64),)).fetchone()
        finally:
            conn.close()
    return _ticket(row) if row else None


def create_ticket(user_id: int, data: dict[str, Any]) -> dict[str, Any]:
    category = str(data.get("category") or "other")
    if category not in {"payment", "glory", "other"}:
        category = "other"
    subject = _clean(data.get("subject"), 160)
    description = _clean(data.get("description"), 4000)
    if not subject or not description:
        return {"ok": False, "error": "Subject aur description zaroori hai."}
    ticket_id = str(uuid.uuid4())
    now = time.time()
    with keygate._LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO shop_tickets(id, user_id, category, payment_order_id, subject, description, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'Open', ?, ?)",
                (ticket_id, int(user_id), category, _clean(data.get("payment_order_id"), 120), subject, description, now, now),
            )
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "id": ticket_id}


def add_ticket_message(ticket: dict[str, Any], user_id: int, body: str, is_admin: bool) -> dict[str, Any]:
    text = _clean(body, 4000)
    if not text:
        return {"ok": False, "error": "Reply khali nahi ho sakta."}
    message_id = str(uuid.uuid4())
    now = time.time()
    with keygate._LOCK:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO shop_ticket_messages(id, ticket_id, user_id, body, is_admin, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (message_id, str(ticket["id"]), int(user_id), text, 1 if is_admin else 0, now),
            )
            conn.execute("UPDATE shop_tickets SET updated_at=? WHERE id=?", (now, str(ticket["id"])))
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "id": message_id}


def set_ticket_status(ticket_id: str, status: str) -> bool:
    if status not in TICKET_STATUSES:
        return False
    with keygate._LOCK:
        conn = _connect()
        try:
            cursor = conn.execute(
                "UPDATE shop_tickets SET status=?, updated_at=? WHERE id=?",
                (status, time.time(), _clean(ticket_id, 64)),
            )
            conn.commit()
            return bool(cursor.rowcount)
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Telegram welcome credit
# ---------------------------------------------------------------------------
def telegram_status(user_id: int) -> dict[str, Any]:
    now = time.time()
    with keygate._LOCK:
        conn = _connect()
        try:
            claim = conn.execute(
                "SELECT telegram_username, credits_awarded, claimed_at FROM shop_telegram_claims WHERE user_id=?",
                (int(user_id),),
            ).fetchone()
            token = conn.execute(
                "SELECT token, expires_at, created_at FROM shop_telegram_tokens WHERE user_id=? AND used_at IS NULL AND expires_at > ? "
                "ORDER BY created_at DESC LIMIT 1",
                (int(user_id), now),
            ).fetchone()
            key_claim = None
            if claim is None:
                try:
                    key_claim = conn.execute(
                        "SELECT tg_username, issued_at FROM keys WHERE user_id=? AND claim_token IS NOT NULL AND claim_token<>'' "
                        "ORDER BY issued_at DESC LIMIT 1",
                        (int(user_id),),
                    ).fetchone()
                    if key_claim is None:
                        key_claim = conn.execute(
                            "SELECT tg_id, used_at FROM claims WHERE user_id=? AND used_at IS NOT NULL "
                            "ORDER BY used_at DESC LIMIT 1",
                            (int(user_id),),
                        ).fetchone()
                except Exception:
                    key_claim = None
        finally:
            conn.close()
    if claim:
        return {
            "claimed": True,
            "claimedAt": _iso(claim["claimed_at"]),
            "telegramUsername": claim["telegram_username"],
            "creditsAwarded": int(claim["credits_awarded"]),
            "activeToken": None,
        }
    if key_claim is not None:
        return {
            "claimed": True,
            "claimedAt": _iso(key_claim[1]),
            "telegramUsername": str(key_claim[0] or ""),
            "creditsAwarded": 1,
            "activeToken": None,
        }
    return {
        "claimed": False,
        "claimedAt": None,
        "telegramUsername": None,
        "creditsAwarded": 0,
        "activeToken": {"token": token["token"], "expiresAt": _iso(token["expires_at"]), "createdAt": _iso(token["created_at"])} if token else None,
    }


def telegram_create_token(user_id: int) -> dict[str, Any]:
    now = time.time()
    with keygate._LOCK:
        conn = _connect()
        try:
            claim = conn.execute("SELECT 1 FROM shop_telegram_claims WHERE user_id=?", (int(user_id),)).fetchone()
            if claim:
                return {"ok": False, "error": "You have already claimed your 1 free welcome credit."}
            token = "FFG_" + secrets.token_hex(6).upper()
            expires = now + 1800
            conn.execute(
                "INSERT INTO shop_telegram_tokens(token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token, int(user_id), now, expires),
            )
            conn.commit()
        finally:
            conn.close()
    return {"ok": True, "token": token, "expiresAt": _iso(expires), "createdAt": _iso(now)}


def telegram_token_created(token: str) -> float | None:
    token = _clean(token, 40).upper()
    if not token:
        return None
    with keygate._LOCK:
        conn = _connect()
        try:
            row = conn.execute("SELECT created_at FROM shop_telegram_tokens WHERE token=?", (token,)).fetchone()
            return float(row["created_at"]) if row else None
        finally:
            conn.close()


def telegram_claim(token: str, telegram_user_id: int, telegram_username: str = "") -> dict[str, Any]:
    token = _clean(token, 40).upper()
    if not token or not telegram_user_id:
        return {"ok": False, "code": "invalid_token", "message": "Invalid verification code."}
    now = time.time()
    with keygate._LOCK:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM shop_telegram_tokens WHERE token=?", (token,)).fetchone()
            if not row or row["used_at"] is not None or float(row["expires_at"]) <= now:
                conn.rollback()
                return {"ok": False, "code": "invalid_token", "message": "Invalid or expired verification code."}
            user_id = int(row["user_id"])
            if conn.execute("SELECT 1 FROM shop_telegram_claims WHERE user_id=?", (user_id,)).fetchone():
                conn.rollback()
                return {"ok": False, "code": "already_claimed", "message": "This account already claimed the free credit."}
            if conn.execute("SELECT 1 FROM shop_telegram_claims WHERE telegram_user_id=?", (int(telegram_user_id),)).fetchone():
                conn.rollback()
                return {"ok": False, "code": "telegram_already_claimed", "message": "This Telegram ID has already claimed the free credit."}
            conn.execute("UPDATE shop_telegram_tokens SET used_at=? WHERE token=?", (now, token))
            conn.execute(
                "INSERT INTO shop_telegram_claims(user_id, telegram_user_id, telegram_username, credits_awarded, claimed_at) "
                "VALUES (?, ?, ?, 1, ?)",
                (user_id, int(telegram_user_id), _clean(telegram_username, 64), now),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
    balance = keygate.wallet_add(user_id, 1, "Telegram welcome bonus")
    return {"ok": True, "code": "ok", "message": "Verified", "credits": balance}


# ---------------------------------------------------------------------------
# Admin dashboard
# ---------------------------------------------------------------------------
def _all_users(limit: int = 100) -> list[dict[str, Any]]:
    with keygate._LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT u.id, u.username, u.email, u.created_at, COALESCE(w.credits, 0) AS credits "
                "FROM users u LEFT JOIN wallets w ON w.user_id=u.id ORDER BY u.created_at DESC LIMIT ?",
                (max(1, min(int(limit), 500)),),
            ).fetchall()
        finally:
            conn.close()
    return [dict(row) for row in rows]


def admin_members(search: str = "") -> list[dict[str, Any]]:
    pattern = f"%{_clean(search, 80).lower()}%"
    with keygate._LOCK:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT u.id, u.username, u.email, u.created_at, COALESCE(w.credits, 0) AS credits, "
                "COALESCE(p.display_name, '') AS display_name "
                "FROM users u LEFT JOIN wallets w ON w.user_id=u.id "
                "LEFT JOIN shop_profiles p ON p.user_id=u.id "
                "WHERE u.username_lc LIKE ? OR u.email_lc LIKE ? ORDER BY u.created_at DESC LIMIT 100",
                (pattern, pattern),
            ).fetchall()
        finally:
            conn.close()
    return [dict(row) for row in rows]


def admin_dashboard() -> dict[str, Any]:
    stats = keygate.admin_stats()
    users = _all_users(100)
    with keygate._LOCK:
        conn = _connect()
        try:
            codes = conn.execute("SELECT * FROM shop_codes ORDER BY created_at DESC LIMIT 100").fetchall()
            messages = conn.execute("SELECT * FROM shop_announcements ORDER BY created_at DESC LIMIT 100").fetchall()
            entries = conn.execute(
                "SELECT * FROM credit_entries ORDER BY created_at DESC LIMIT 200"
            ).fetchall()
        finally:
            conn.close()
    members = [
        {
            "user_id": str(row["id"]),
            "username": row["username"] or "",
            "email": row["email"] or "",
            "display_name": row["username"] or "",
            "balance": int(row["credits"] or 0),
        }
        for row in users
    ]
    entry_rows = []
    for row in entries:
        item = dict(row)
        item["created_at"] = _iso(item.get("created_at"))
        item["user_id"] = str(item.get("user_id") or "")
        item["id"] = str(item.get("id") or "")
        entry_rows.append(item)
    return {
        "memberCount": int(stats.get("users") or len(members)),
        "members": members,
        "codes": [_code(row) for row in codes],
        "messages": [_announcement(row) for row in messages],
        "entries": entry_rows,
    }


def admin_toggle(kind: str, item_id: str, active: bool, user_id: int) -> bool:
    if kind == "code":
        return set_code_active(int(user_id), item_id, active)
    return set_announcement_active(item_id, active)
