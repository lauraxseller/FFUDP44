"""XNF LIVE key bot.

Long-polls Telegram and issues exactly one key per personal claim link.

The bot never hands out a key from a bare /start: the user must open the
personal vplink link created by the website, which carries a one-time token.
"""
from __future__ import annotations

import html
import json
import re
import time
from datetime import datetime
from pathlib import Path

import httpx

import keygate

TOKEN = keygate.os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
API = f"https://api.telegram.org/bot{TOKEN}"
SITE = keygate.SITE_URL
BOT_NAME = keygate.BOT_USERNAME
TUNNEL_LOG = Path(__file__).resolve().parent / "web_logs" / "tunnel.log"
_tunnel_cache = {"url": "", "at": 0.0}


def _public_site() -> str:
    """Live public panel URL (never localhost)."""
    now = time.time()
    if now - _tunnel_cache["at"] < 30:
        return _tunnel_cache["url"] or SITE

    url = ""
    env_site = str(keygate.os.environ.get("PUBLIC_SITE_URL") or "").strip().rstrip("/")
    if env_site.startswith("https://") and "127.0.0.1" not in env_site and "localhost" not in env_site:
        url = env_site
    if not url:
        latest = ""
        for path in sorted(TUNNEL_LOG.parent.glob("tunnel*.log")):
            try:
                matches = re.findall(
                    r"https://[a-z0-9-]+\.trycloudflare\.com",
                    path.read_text(encoding="utf-8", errors="ignore"),
                )
            except Exception:  # noqa: BLE001
                matches = []
            if matches:
                latest = matches[-1]
        url = latest
    _tunnel_cache.update(url=url, at=now)
    return url or SITE


def _fmt_seconds(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes = rem // 60
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours}h"
    return f"{max(1, minutes)}m"


def _fmt_date(ts: float) -> str:
    try:
        return datetime.fromtimestamp(ts).strftime("%d %b %Y, %I:%M %p")
    except Exception:  # noqa: BLE001
        return "-"


_EMOJI = {
    "fire": ("\U0001F525", "5424972470023104089"),
    "bolt": ("\u26A1\uFE0F", "5456140674028019486"),
    "gem": ("\U0001F48E", "5427168083074628963"),
    "star": ("\u2B50\uFE0F", "5438496463044752972"),
    "sparkle": ("\u2728", "5325547803936572038"),
    "crown": ("\U0001F451", "5217822164362739968"),
    "game": ("\U0001F3AE", "5361741454685256344"),
    "alert": ("\U0001F6A8", "5395695537687123235"),
    "hourglass": ("\u231B", "5386367538735104399"),
    "party": ("\U0001F389", "5461151367559141950"),
    "pin": ("\U0001F4CC", "5397782960512444700"),
    "stop": ("\u26D4\uFE0F", "5260293700088511294"),
    "info": ("\u2139\uFE0F", "5334544901428229844"),
    "bell": ("\U0001F514", "5458603043203327669"),
    "check": ("\u2714\uFE0F", "5206607081334906820"),
    "link": ("\U0001F517", "5271604874419647061"),
    "lock": ("\U0001F512", "5296369303661067030"),
    "search": ("\U0001F50D", "5231012545799666522"),
}


def _pe(name: str) -> str:
    """Telegram premium (custom) emoji HTML tag."""
    emoji, emoji_id = _EMOJI[name]
    return f'<tg-emoji emoji-id="{emoji_id}">{emoji}</tg-emoji>'


def _site_line(site: str = "") -> str:
    site = site or _public_site()
    if not site:
        return ""
    return f'\n\n<b><i>{_pe("link")} Panel: <a href="{html.escape(site)}">{html.escape(site)}</a></i></b>'


def _call(method: str, **params):
    payload = {k: v for k, v in params.items() if v is not None}
    response = httpx.post(f"{API}/{method}", json=payload, timeout=40.0)
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError(f"{method}: {data.get('description') or data}")
    return data.get("result")


def _send(chat_id: int, text: str, preview: bool = False, url_button: str = "", extra_button: str = "") -> None:
    params = dict(
        chat_id=chat_id,
        text=text,
        parse_mode="HTML",
        disable_web_page_preview=not preview,
    )
    buttons = []
    if url_button:
        buttons.append([{"text": "VISIT WEB", "url": url_button, "style": "primary"}])
    if extra_button:
        buttons.append([{"text": "Guild Glory", "url": extra_button}])
    if buttons:
        params["reply_markup"] = {"inline_keyboard": buttons}
    try:
        _call("sendMessage", **params)
    except Exception as exc:  # noqa: BLE001
        print(f"[bot] send failed: {type(exc).__name__}: {exc}", flush=True)


def _success_message(expires_at: float, site: str = "") -> str:
    return (
        f"<b><i>{_pe('check')} LINK VERIFIED</i></b>\n"
        f"<b><i>{_pe('gem')} YOUR CREDIT ADDED TO YOUR ACCOUNT</i></b>"
    )


GATE_CHANNELS = [
    ("@XNF_UPDATES", "XNF UPDATES"),
    ("@XNFLIVE", "XNF LIVE"),
    ("@XNFLIKES", "XNF AUTOLIKE GROUP"),
    ("@JOINONLYFORTRUSTED", "MIDxOFFICIAL"),
]

ADMIN_IDS = {
    int(x) for x in re.split(r"[,\s]+", str(keygate.os.environ.get("TELEGRAM_ADMIN_IDS") or ""))
    if str(x).strip().lstrip("-").isdigit()
}

_PENDING_FILE = Path(__file__).resolve().parent / "web_logs" / "pending_claims.json"


def _is_admin(tg_id: int) -> bool:
    return int(tg_id or 0) in ADMIN_IDS


def _pending_load() -> None:
    global _pending_claims
    try:
        data = json.loads(_PENDING_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            _pending_claims = {int(k): str(v) for k, v in data.items() if str(k).lstrip("-").isdigit()}
    except Exception:  # noqa: BLE001
        pass


def _pending_save() -> None:
    try:
        _PENDING_FILE.parent.mkdir(parents=True, exist_ok=True)
        _PENDING_FILE.write_text(json.dumps(_pending_claims), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass

_pending_claims: dict[int, str] = {}
_chat_id_cache: dict[str, object] = {}


def _bare_text(site: str = "") -> str:
    return (
        "<b><i>💎 XNF LIVE</i></b>\n"
        "\n"
        '<b><i>🎁 FREE CREDIT ke liye website par "Get Free Key" dabao aur apna personal link kholo.</i></b>\n'
        "<b><i>Link kholne ke baad saare channels join karke VERIFY NOW dabao — credit seedha tumhare account mein jud jayega.</i></b>"
    )


def _missed_text() -> str:
    return (
        f"<b><i>{_pe('stop')} YOU ARE BYPASSING THE LINK AND YOU MISSED FREE CREDIT</i></b>"
    )


def _chat_id_of(ref: str):
    cached = _chat_id_cache.get(ref)
    if cached is not None:
        return cached
    try:
        result = _call("getChat", chat_id=ref)
        cid = (result or {}).get("id")
        if cid is not None:
            _chat_id_cache[ref] = cid
            return cid
    except Exception:
        pass
    _chat_id_cache[ref] = ref
    return ref


def _is_member(ref: str, tg_id: int) -> bool:
    try:
        result = _call("getChatMember", chat_id=_chat_id_of(ref), user_id=int(tg_id))
    except Exception as exc:  # noqa: BLE001
        # Bot may not be admin in the chat; don't block the user for that.
        print(f"[bot] membership check skipped for {ref}: {type(exc).__name__}", flush=True)
        return True
    status = str((result or {}).get("status") or "")
    if not status:
        return True
    return status in ("member", "administrator", "creator")


def _joined_all(tg_id: int) -> bool:
    if _is_admin(int(tg_id)):
        return True
    return all(_is_member(ref, int(tg_id)) for ref, _label in GATE_CHANNELS)


def _gate_markup(styled: bool) -> dict:
    rows = []
    for name, label in GATE_CHANNELS:
        btn = {"text": label, "url": f"https://t.me/{name.lstrip('@')}"}
        if styled:
            btn["style"] = "primary"
        rows.append([btn])
    verify = {"text": "VERIFY NOW", "callback_data": "verify_join"}
    if styled:
        verify["style"] = "danger"
    rows.append([verify])
    return {"inline_keyboard": rows}


def _send_gate(chat_id: int, tg_id: int, token: str) -> None:
    _pending_claims[int(tg_id)] = token
    _pending_save()
    text = (
        f"<b><i>{_pe('party')} JOIN ALL GROUPS AND CHANNELS TO CLAIM FREE CREDITS</i></b>"
    )
    for styled in (True, False):
        try:
            _call(
                "sendMessage",
                chat_id=int(chat_id),
                text=text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=_gate_markup(styled),
            )
            return
        except Exception:
            continue


def _send_bare_gate(chat_id: int) -> None:
    """Gate shown on a bare /start (no personal link yet)."""
    text = (
        f"<b><i>{_pe('party')} JOIN ALL GROUPS AND CHANNELS TO CLAIM FREE CREDITS</i></b>\n"
        "\n"
        "<b><i>Website par <u>🎁 Free Credit</u> button dabao — tumhara personal link khulega. "
        "Link kholne ke baad START karke saare channels/groups join karo aur <u>VERIFY NOW</u> dabao — "
        "verify karte hi 1 minute ke andar tumhe success message milega: "
        "<u>LINK VERIFIED · YOUR CREDIT ADDED TO YOUR ACCOUNT</u>.</i></b>"
    )
    for styled in (True, False):
        try:
            _call(
                "sendMessage",
                chat_id=int(chat_id),
                text=text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=_gate_markup(styled),
            )
            return
        except Exception:
            continue


def _send_redeem_failure(chat_id: int, result: dict, site: str = "") -> None:
    reason = result.get("reason")
    if reason == "daily_limit":
        wait = _fmt_seconds(int(result.get("retry_after") or 0))
        _send(
            int(chat_id),
            f"<b><i>{_pe('stop')} THIS TELEGRAM ACCOUNT HAS ALREADY USED TODAY'S KEY</i></b>\n"
            "\n"
            f"<b><i>{_pe('hourglass')} Ye key abhi active hai — <u>{wait}</u> me expire hogi.</i></b>\n"
            f"<b><i>{_pe('bell')} Expiry ke baad hi nayi key milegi.</i></b>\n"
            f"<b><i>{_pe('info')} Dusra website account banane se bhi aaj key nahi milegi.</i></b>\n"
            f"<b><i>{_pe('check')} COME TOMORROW / AFTER EXPIRY TO GET KEY.</i></b>",
        )
    elif reason == "lifetime_limit":
        _send(
            int(chat_id),
            f"<b><i>{_pe('stop')} MAXIMUM {int(result.get('limit') or 10)} KEYS REACHED</i></b>\n"
            "\n"
            f"<b><i>Is Telegram account ki lifetime key limit poori ho gayi hai.</i></b>\n"
            f"<b><i>{_pe('info')} Naye Telegram account se hi keys mil sakti hain.</i></b>",
        )
    elif reason == "claim_used":
        _send(
            int(chat_id),
            f"<b><i>{_pe('alert')} Ye link already use ho chuka hai.</i></b>\n"
            f"<b><i>{_pe('link')} Website se apna naya personal link lo.</i></b>"
            f"{_site_line(site)}",
            preview=bool(site),
        )
    elif reason == "claim_expired":
        _send(
            int(chat_id),
            f"<b><i>{_pe('hourglass')} Link expire ho gaya.</i></b>\n"
            f"<b><i>{_pe('link')} Website se naya personal link banao.</i></b>"
            f"{_site_line(site)}",
            preview=bool(site),
        )
    else:
        _send(
            int(chat_id),
            f"<b><i>{_pe('search')} Link valid nahi hai.</i></b>\n"
            f"<b><i>Website se <u>Get free key</u> dabao aur naya link kholo.</i></b>"
            f"{_site_line(site)}",
            preview=bool(site),
        )


def _redeem_and_reply(chat_id: int, tg_id: int, username: str, token: str, msg: dict | None = None) -> bool:
    """Redeem a claim token and reply (shared by /start-with-link and VERIFY NOW)."""
    result = keygate.redeem_claim(token, int(tg_id), username)
    _pending_claims.pop(int(tg_id), None)
    _pending_save()
    if result.get("ok"):
        text = _success_message(float(result["expires_at"]), "")
        edited = False
        mid = (msg or {}).get("message_id")
        if mid:
            try:
                _call(
                    "editMessageText",
                    chat_id=int(chat_id),
                    message_id=int(mid),
                    text=text,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                    reply_markup={"inline_keyboard": []},
                )
                edited = True
            except Exception:  # noqa: BLE001
                edited = False
        if not edited:
            _send(int(chat_id), text)
        try:
            keygate.mark_free_credit(int(tg_id), username)
        except Exception:  # noqa: BLE001
            pass
        print(f"[bot] key added to account via {tg_id} ({username or 'unknown'})", flush=True)
        return True
    _send_redeem_failure(int(chat_id), result, _public_site())
    return False


def _handle_callback(cb: dict) -> None:
    data = cb.get("data") or ""
    user = cb.get("from") or {}
    tg_id = int(user.get("id") or 0)
    username = user.get("username") or ""
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    site = _public_site()

    def answer(text: str = "", alert: bool = False) -> None:
        try:
            _call(
                "answerCallbackQuery",
                callback_query_id=cb.get("id"),
                text=text[:200],
                show_alert=alert,
            )
        except Exception:
            pass

    if data != "verify_join" or not tg_id or not chat_id:
        answer()
        return
    try:
        already = keygate.free_credit_claimed(tg_id)
    except Exception:  # noqa: BLE001
        already = False
    if already:
        answer()
        _send(
            int(chat_id),
            f"<b><i>{_pe('alert')} AAP PEHLE HI FREE CREDIT LE CHUKE HO</i></b>",
        )
        print(f"[bot] duplicate free-credit blocked: {tg_id}", flush=True)
        return
    token = _pending_claims.get(tg_id, "")
    if not token:
        answer("Pehle website se Free Credit button dabao — personal link milega!", True)
        _send_bare_gate(int(chat_id))
        return
    if not _joined_all(int(tg_id)):
        answer("Pehle saare channels/groups join karo!", True)
        _send_gate(int(chat_id), int(tg_id), token)
        return
    if _redeem_and_reply(int(chat_id), int(tg_id), username, token, msg):
        answer("1 FREE CREDIT added!", False)

def _handle(update: dict) -> None:
    cb = update.get("callback_query")
    if cb:
        _handle_callback(cb)
        return
    message = update.get("message") or update.get("edited_message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    if not chat_id:
        return
    user = message.get("from") or {}
    tg_id = user.get("id") or chat_id
    username = user.get("username") or (f"{user.get('first_name', '')} {user.get('last_name', '')}").strip()

    text = (message.get("text") or "").strip()
    if not text:
        return

    site = _public_site()
    parts = text.split(maxsplit=1)
    command = parts[0].split("@", 1)[0].lower()
    payload = parts[1].strip() if len(parts) > 1 else ""

    if command == "/start" and payload:
        token = payload.split()[0][:64]
        try:
            already = keygate.free_credit_claimed(int(tg_id))
        except Exception:  # noqa: BLE001
            already = False
        if already:
            _send(int(chat_id), f"<b><i>{_pe('alert')} AAP PEHLE HI FREE CREDIT LE CHUKE HO</i></b>")
            return
        if not _joined_all(int(tg_id)):
            _send_gate(int(chat_id), int(tg_id), token)
            return
        status = keygate.claim_status(token).get("status")
        if status == "waiting":
            _redeem_and_reply(int(chat_id), int(tg_id), username, token, message)
        elif status == "issued":
            _send_redeem_failure(int(chat_id), {"ok": False, "reason": "claim_used"}, site)
        elif status == "expired":
            _send_redeem_failure(int(chat_id), {"ok": False, "reason": "claim_expired"}, site)
        else:
            _send_redeem_failure(int(chat_id), {"ok": False, "reason": "claim_missing"}, site)
        return




    if command in ("/start", "/help"):
        try:
            already = keygate.free_credit_claimed(int(tg_id))
        except Exception:  # noqa: BLE001
            already = False
        if already:
            _send(int(chat_id), f"<b><i>{_pe('alert')} AAP PEHLE HI FREE CREDIT LE CHUKE HO</i></b>")
            return
        _send_bare_gate(int(chat_id))
        return
    return




def main() -> int:
    if not TOKEN:
        print("[bot] TELEGRAM_BOT_TOKEN missing in web.env", flush=True)
        return 2
    try:
        me = _call("getMe")
        print(f"[bot] connected as @{me.get('username')} ({me.get('id')})", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[bot] getMe failed: {exc}", flush=True)
        return 1
    _pending_load()

    try:
        _call("deleteWebhook", drop_pending_updates=False)
        print("[bot] webhook cleared; long polling active", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[bot] deleteWebhook warning: {exc}", flush=True)

    offset = 0
    while True:
        try:
            updates = _call(
                "getUpdates",
                offset=offset,
                timeout=30,
                allowed_updates=["message", "edited_message", "callback_query"],
            )
            for update in updates or []:
                offset = max(offset, int(update.get("update_id", 0)) + 1)
                try:
                    _handle(update)
                except Exception as exc:  # noqa: BLE001
                    print(f"[bot] update error: {type(exc).__name__}: {exc}", flush=True)
        except KeyboardInterrupt:
            print("[bot] stopped", flush=True)
            return 0
        except Exception as exc:  # noqa: BLE001
            print(f"[bot] poll error: {type(exc).__name__}: {exc}; retrying", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    raise SystemExit(main())
