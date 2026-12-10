"""Resolve a generated Free Fire bot to its in-game UID and banner image.

The engine stores each guest account's Garena ``access_token`` in
``engine/accs.txt``.  The configured run API accepts that token and returns
the account's in-game id; the banner API renders a banner image for that id.

Both services are optional: any failure simply means the squad card keeps its
normal placeholder instead of a banner.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.parse import quote

import httpx

RUN_URL = "https://apis-temp.lovable.app/api/public/run"
BANNER_URL = "https://uidtobanner.lovable.app/api/public/generate-banner"

_UID_KEYS = ("account_id", "uid", "game_uid", "id")
_CACHE: dict[str, dict[str, str]] = {}
_UID_RE = re.compile(r"\b(\d{5,})\b")


def _uid_from(value: Any) -> str:
    text = str(value or "").strip()
    return text if text.isdigit() and len(text) >= 5 else ""


def _extract_uid(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in _UID_KEYS:
            uid = _uid_from(payload.get(key))
            if uid:
                return uid
        for key in ("data", "result", "account"):
            uid = _extract_uid(payload.get(key))
            if uid:
                return uid
        return ""
    if isinstance(payload, list):
        for item in payload:
            uid = _extract_uid(item)
            if uid:
                return uid
        return ""
    return _uid_from(payload)


def _parse(text: str) -> tuple[str, bool]:
    """Return (uid, invalid_token)."""
    body = (text or "").strip()
    if not body:
        return "", False
    if "invalid" in body.lower() and "token" in body.lower():
        return "", True
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        data = None
    if data is not None:
        return _extract_uid(data), False
    match = _UID_RE.search(body)
    return (match.group(1) if match else ""), False


def resolve_banner(access_token: str, timeout: float = 5.0) -> dict[str, str]:
    """Map an access token to ``{"uid": ..., "banner": ...}`` (empty on failure)."""
    token = str(access_token or "").strip()
    if not token:
        return {}
    cached = _CACHE.get(token)
    if cached:
        return dict(cached)

    uid = ""
    invalid = False
    for attempt in range(1):
        try:
            with httpx.Client(timeout=timeout, follow_redirects=True, trust_env=False) as client:
                response = client.get(RUN_URL, params={"eat_token": token})
            uid, invalid = _parse(response.text)
            if uid or invalid:
                break
        except Exception:  # noqa: BLE001 - network/API failure must never break a squad
            uid = ""
        if attempt < 1:
            time.sleep(0.6)

    if invalid or not uid:
        return {}
    result = {
        "uid": uid,
        "banner": f"{BANNER_URL}?uid={quote(uid)}",
    }
    _CACHE[token] = dict(result)
    return result


def _account_tokens() -> dict[str, str]:
    """Read Garena access tokens that the engine saved for each guest uid."""
    try:
        from shared_accounts import load_accounts

        return {
            str(account.get("uid")): str(account.get("access_token") or "")
            for account in load_accounts("accs.txt")
        }
    except Exception:  # noqa: BLE001
        return {}


def attach_banners(accounts: list[dict]) -> None:
    """Resolve each bot's UID -> banner image and report it to the web panel."""
    if not accounts:
        return
    try:
        from concurrent.futures import ThreadPoolExecutor
    except Exception:  # noqa: BLE001
        return

    try:
        tokens = _account_tokens()
        for account in accounts:
            if not account.get("access_token"):
                account["access_token"] = tokens.get(str(account.get("uid")), "")

        def one(account: dict) -> dict:
            try:
                return resolve_banner(str(account.get("access_token") or ""))
            except Exception:  # noqa: BLE001
                return {}

        with ThreadPoolExecutor(max_workers=min(4, max(1, len(accounts)))) as pool:
            results = list(pool.map(one, accounts))

        for account, info in zip(accounts, results):
            if not info:
                continue
            account["game_uid"] = info["uid"]
            account["banner"] = info["banner"]
            print(
                "  [banner] "
                + json.dumps(
                    {
                        "name": account.get("name") or "",
                        "uid": str(account.get("uid") or ""),
                        "game_uid": info["uid"],
                        "banner": info["banner"],
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
    except Exception:  # noqa: BLE001 - banners are cosmetic; never fail a squad
        pass
