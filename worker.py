"""Headless runner for web-triggered engine jobs (engine_xnf only).

Usage:
    python worker.py <job-spec.json>

The spec contains {"job_id", "kind", "params", "answers", "user_id"}.
Squad flow: (generate|manual login) -> bio -> guild join request -> play loop.
Resume flow (params.resume): load saved accounts -> login -> play only.
"""
from __future__ import annotations

import asyncio
import builtins
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENGINE = ROOT / "engine_craft"
os.environ.setdefault("PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION", "python")
sys.path.insert(0, str(ENGINE))
sys.path.insert(0, str(ROOT))
os.chdir(ENGINE)

spec = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8-sig"))
answers = [str(value) for value in spec.get("answers", [])]
params = spec.get("params") or {}
job_id = str(spec.get("job_id") or params.get("job_id") or "job")


def _answer(prompt: str = "") -> str:
    print(prompt, end="", flush=True)
    if not answers:
        raise EOFError("no answer queued for interactive prompt")
    value = answers.pop(0)
    print(value, flush=True)
    return value


builtins.input = _answer  # type: ignore[assignment]


def _stage(name: str) -> None:
    print(f"  [squad] stage => {name}", flush=True)


def _write_json_atomic(path_str: str, payload: dict) -> None:
    if not path_str:
        return
    try:
        path = Path(path_str)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temp.replace(path)
    except OSError as exc:
        print(f"  [squad] file write failed ({path_str}): {type(exc).__name__}", flush=True)


def _save_accounts(accounts: list, user_id: int, guild_id: str, region: str) -> None:
    _write_json_atomic(
        str(params.get("accounts_file") or ""),
        {"accounts": accounts, "updated": time.time()},
    )
    try:
        from keygate import encrypt_secret

        bots = []
        for acc in accounts:
            tok = str(acc.get("jwt") or acc.get("token") or "")
            bots.append(
                {
                    "guest_uid": str(acc.get("uid") or ""),
                    "uid": str(acc.get("uid") or ""),
                    "account_id": str(acc.get("account_id") or acc.get("ingame_id") or ""),
                    "ingame_id": str(acc.get("ingame_id") or acc.get("account_id") or ""),
                    "nickname": str(acc.get("name") or acc.get("nickname") or ""),
                    "name": str(acc.get("name") or acc.get("nickname") or ""),
                    "level": int(acc.get("level") or 0),
                    "region": str(acc.get("region") or region),
                    "token": encrypt_secret(tok) if tok else "",
                    "jwt": encrypt_secret(tok) if tok else "",
                }
            )
        _write_json_atomic(
            str(params.get("token_path") or ""),
            {
                "job_id": job_id,
                "user_id": user_id,
                "guild_id": guild_id,
                "region": region,
                "bots": bots,
                "updated": time.time(),
            },
        )
    except Exception as exc:  # noqa: BLE001
        print(f"  [squad] token file skipped: {type(exc).__name__}", flush=True)


def _save_glory_tokens(accounts: list, user_id: int, region: str) -> None:
    if not user_id or not accounts:
        return
    try:
        from keygate import save_glory_tokens

        tokens = [
            {
                "guest_uid": str(acc.get("uid") or ""),
                "account_id": str(acc.get("account_id") or ""),
                "nickname": str(acc.get("name") or acc.get("nickname") or ""),
                "level": int(acc.get("level") or 0),
                "region": str(acc.get("region") or region),
                "token": str(acc.get("jwt") or acc.get("token") or ""),
            }
            for acc in accounts
        ]
        save_glory_tokens(user_id, region, tokens)
    except Exception:
        pass


async def run_squad() -> None:
    import craft_api as xnf_api

    async def _play_with_watchdog(accounts):
        """Play loop chalao; agar 4 minute me ek bhi match start na ho
        (search-timeout loop wali squad) to bots ko chhod kar fresh
        accounts ke liye RuntimeError uthao — retry loop agli attempt me
        naye fresh accounts bana kar bio+join ke saath khelega."""

        def _totals():
            base = ROOT / "engine_craft" / "match_totals"
            vals = {}
            for a in accounts:
                uid = str(a.get("account_id") or a.get("ingame_id") or a.get("uid") or "")
                try:
                    vals[uid] = int((base / f"{uid}.txt").read_text(encoding="utf-8", errors="ignore").strip() or 0)
                except Exception:  # noqa: BLE001
                    vals[uid] = 0
            return vals

        before = _totals()
        play_task = asyncio.create_task(
            xnf_api.play_forever(
                accounts, region=region, clan_id=guild_id, group_id=f"squad_{job_id}"
            )
        )
        started_at = time.time()
        try:
            while True:
                done, _pending = await asyncio.wait({play_task}, timeout=20)
                if play_task in done:
                    await play_task  # exception yahan se propagate hoga
                    return
                if sum(_totals().values()) > sum(before.values()):
                    # Pehla match start ho gaya — watchdog band, aam play loop.
                    await play_task
                    return
                try:
                    _nomatch_window = int(os.environ.get("WORKER_NOMATCH_WINDOW", "240") or 240)
                except ValueError:
                    _nomatch_window = 240
                if time.time() - started_at >= max(5, _nomatch_window):
                    print(
                        "\n  [squad] 4 minute me koi match start nahi hua (search timeout loop) "
                        "— in bots ko chhod kar FRESH accounts bana rahe hain...",
                        flush=True,
                    )
                    play_task.cancel()
                    try:
                        await play_task
                    except asyncio.CancelledError:
                        pass
                    raise RuntimeError("no-match-found fresh-regen")
        except asyncio.CancelledError:
            play_task.cancel()
            raise

    user_id = int(spec.get("user_id") or params.get("user_id") or 0)
    guild_id = str(params.get("guild_id") or "").strip()
    if guild_id and not guild_id.isdigit():
        raise SystemExit("guild id must be numeric")
    want = max(1, min(40, int(params.get("count") or 4)))
    prefix = str(params.get("name") or os.environ.get("BOT_NAME_PREFIX") or "XNFxMIDX")
    region = str(params.get("region") or "IND").upper()
    manual = bool(params.get("manual"))
    resume = bool(params.get("resume"))

    if resume:
        _stage("match")
        rows: list = []
        acc_path = str(params.get("accounts_file") or "")
        try:
            if acc_path:
                data = json.loads(Path(acc_path).read_text(encoding="utf-8", errors="replace"))
                rows = data.get("accounts") if isinstance(data, dict) else data
        except Exception:
            rows = []
        accounts = await xnf_api.login_accounts(rows or [], region, force=True)
        if len(accounts) < want:
            # Saved accounts login nahi hue (expired/banned/blocked) — group
            # band karne ke bajaye missing slots ke liye replacement accounts
            # generate karo taake squad poora 45-minute session khelega.
            missing = want - len(accounts)
            print(
                f"\n  [squad] Resume: {len(accounts)}/{want} saved account(s) login hue; "
                f"{missing} replacement generate kar rahe hain...",
                flush=True,
            )
            try:
                extra = await xnf_api.generate_accounts(missing, region, prefix)
            except Exception as exc:  # noqa: BLE001
                print(f"  [squad] replacement generate fail: {type(exc).__name__}: {exc}", flush=True)
                extra = []
            have = {str(a.get("uid") or "") for a in accounts}
            fresh = [a for a in (extra or []) if str(a.get("uid") or "") not in have]
            if fresh:
                try:
                    await xnf_api.set_bio(fresh)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await xnf_api.join_guild(fresh, guild_id)
                except Exception:  # noqa: BLE001
                    pass
                accounts = list(accounts) + fresh
        if len(accounts) >= 2:
            print(f"\n  [squad] Resumed {len(accounts)} bot(s).", flush=True)
            # Har account ka bio change hoga, wahi accounts guild join
            # karenge, aur wahi saath me squad bana kar khelenge — chahe
            # account file/saved se aaya ho ya naya generate hua ho.
            # Pehle resume par bio dobara nahi lagta tha; ab har segment
            # me poori squad par bio + join pakka hoga. Already-member/
            # pending bots par join idempotent hai (Garena dobara request
            # ko SAME_CLAN_REQUEST/200 se handle karta hai).
            _stage("bio")
            _bio_task = asyncio.create_task(xnf_api.set_bio(accounts))
            if guild_id:
                _stage("guild")
                try:
                    _joined, _failed = await asyncio.wait_for(xnf_api.join_guild(accounts, guild_id), timeout=10)
                    print(
                        f"  [squad] Guild requests sent: {len(_joined)}/{len(accounts)} (resume re-join).",
                        flush=True,
                    )
                except (asyncio.TimeoutError, TimeoutError):
                    print("  [squad] resume join time budget khatam — play shuru kar rahe hain.", flush=True)
                except Exception as exc:  # noqa: BLE001
                    print(f"  [squad] resume join fail: {type(exc).__name__}: {exc}", flush=True)
            try:
                _ok_count, _total_count = await asyncio.wait_for(_bio_task, timeout=10)
                print(f"  [squad] Bio applied {_ok_count}/{_total_count or len(accounts)} (resume).", flush=True)
            except (asyncio.TimeoutError, TimeoutError):
                print("  [squad] resume bio time budget khatam — play shuru kar rahe hain.", flush=True)
            except Exception:  # noqa: BLE001
                pass
            _save_accounts(accounts, user_id, guild_id, region)
            _save_glory_tokens(accounts, user_id, region)
            await _play_with_watchdog(accounts)
            return
        # Saved accounts bilkul login nahi hue: neeche wala fresh-generate
        # flow chala kar naye accounts se continue karo (auto-stop nahi).
        print(
            "\n  [squad] Resume: saved accounts login nahi hue — fresh accounts "
            "generate karke continue kar rahe hain (group band nahi hoga).",
            flush=True,
        )

    _stage("generate")
    if manual:
        from keygate import guest_secrets, mark_guests_used

        guest_ids = [int(v) for v in (params.get("guest_ids") or [])]
        guests = guest_secrets(user_id, ids=guest_ids, count=want) if user_id else []
        if len(guests) < want:
            raise SystemExit(
                f"Manual launch needs {want} guest accounts, but only {len(guests)} usable found."
            )
        accounts = []
        for guest in guests:
            got = await xnf_api.login_accounts([guest], region, force=True)
            for acc in got:
                accounts.append(acc)
                print(f"  uid={acc.get('account_id') or acc.get('uid')}", flush=True)
                print(f"  Gen => {acc.get('name') or '?'}", flush=True)
        if accounts:
            try:
                by_uid = {str(g.get("uid") or ""): g for g in guests}
                profiles = {}
                used_ids = []
                for acc in accounts:
                    guest = by_uid.get(str(acc.get("uid") or ""))
                    if guest:
                        used_ids.append(int(guest["id"]))
                        profiles[int(guest["id"])] = {
                            "account_id": acc.get("account_id"),
                            "nickname": acc.get("nickname"),
                            "level": acc.get("level"),
                        }
                if used_ids:
                    mark_guests_used(used_ids, profiles)
            except Exception:
                pass
        print(f"\n  [squad] Logged in {len(accounts)}/{want} guest account(s).", flush=True)
    elif params.get("_force_fresh"):
        # Pichli squad match dhoondh hi nahi pa rahi thi (search timeout
        # loop) — saved/pool accounts wapas mat uthao, seedha fresh guests
        # banao. Inhi fresh accounts ka bio hoga, wahi guild join karenge,
        # wahi squad bana kar khelenge (neeche wala common flow).
        _fresh_rows = await xnf_api._generate_fresh(want, region, prefix)
        accounts = await xnf_api.login_accounts(_fresh_rows or [], region, force=True)
        if len(accounts) < want:
            try:
                _extra = await xnf_api.generate_accounts(want - len(accounts), region, prefix)
            except Exception:  # noqa: BLE001
                _extra = []
            _have = {str(a.get("uid") or "") for a in accounts}
            accounts = list(accounts) + [a for a in (_extra or []) if str(a.get("uid") or "") not in _have]
        params.pop("_force_fresh", None)
        params.pop("_skip_resume", None)
        print(f"\n  [squad] Fresh accounts ready: {len(accounts)} bot(s).", flush=True)
    else:
        live_accounts: list = []

        def _on_account(acc: dict) -> None:
            # Save each validated account immediately so the panel's group card
            # and accounts file stay in sync while the remaining ids generate.
            live_accounts.append(acc)
            try:
                _save_accounts(live_accounts, user_id, guild_id, region)
            except Exception:  # noqa: BLE001
                pass

        accounts = await xnf_api.generate_accounts(want, region, prefix, on_account=_on_account)
        print(f"\n  [squad] Generated {len(accounts)} bot(s).", flush=True)

    if len(accounts) < 2:
        raise SystemExit(
            f"Squad launch ke liye 2 working accounts chahiye, sirf {len(accounts)}/{want} "
            "login hue. Admin JSON me fresh IDs upload karo ya pregen refill hone do."
        )
    if len(accounts) < want:
        print(
            f"  [squad] {want} accounts chahiye the, {len(accounts)} working mile; "
            "isi se launch kar rahe hain.",
            flush=True,
        )

    # Banners are cosmetic: resolve them in the background so a slow banner
    # API can never delay bio -> guild -> match.
    _banner_task = None
    try:
        from banner_api import attach_banners

        _banner_task = asyncio.create_task(asyncio.to_thread(attach_banners, accounts))
    except Exception:
        _banner_task = None

    _save_accounts(accounts, user_id, guild_id, region)
    _save_glory_tokens(accounts, user_id, region)

    # Bio + guild join run together: each is per-account HTTP, so overlapping
    # them halves the wait before the match starts.
    _stage("bio")
    _bio_task = asyncio.create_task(xnf_api.set_bio(accounts))

    _stage("guild")
    print(f"\n  [squad] Sending {len(accounts)} bot(s) to guild {guild_id}...", flush=True)
    # Launch budget: bio+join mil kar ~10s ke andar hona chahiye — timeout
    # par play phir bhi shuru hoga (join retry/resume par dobara jayega).
    try:
        joined, failed = await asyncio.wait_for(xnf_api.join_guild(accounts, guild_id), timeout=10)
    except (asyncio.TimeoutError, TimeoutError):
        print("  [squad] guild join time budget khatam — play shuru kar rahe hain, join baad me dobara try hogi.", flush=True)
        joined, failed = [], list(accounts)
    if failed:
        # Ek retry: token expire/refresh aur transient Garena rejects yahan
        # recover ho jate hain taake captain ko saare bots ki request jaye.
        print(f"  [squad] {len(failed)} join request(s) fail; ek baar retry kar rahe hain...", flush=True)
        await asyncio.sleep(2)
        try:
            retry_joined, retry_failed = await asyncio.wait_for(xnf_api.join_guild(failed, guild_id), timeout=10)
            joined = list(joined) + list(retry_joined)
            failed = list(retry_failed)
        except (asyncio.TimeoutError, TimeoutError):
            print("  [squad] join retry time budget khatam.", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"  [squad] join retry fail: {type(exc).__name__}: {exc}", flush=True)
    try:
        ok_count, total_count = await asyncio.wait_for(_bio_task, timeout=10)
    except (asyncio.TimeoutError, TimeoutError):
        print("  [squad] bio time budget khatam — play shuru kar rahe hain.", flush=True)
        ok_count, total_count = 0, 0
    except Exception:  # noqa: BLE001
        ok_count, total_count = 0, 0
    print(f"  [squad] Bio applied {ok_count}/{total_count or len(accounts)}.", flush=True)
    print(f"\n  [squad] Guild requests sent: {len(joined)}/{len(accounts)}.", flush=True)
    _save_accounts(joined + failed, user_id, guild_id, region)

    _stage("match")
    print(f"\n  [squad] Starting match loop for this {len(accounts)}-bot squad...", flush=True)
    await _play_with_watchdog(accounts)
    print(f"\n  Web job finished: {len(accounts)}-bot squad launched.", flush=True)


kind = spec.get("kind")
if kind == "squad":
    deadline = float(params.get("session_deadline") or 0)
    remaining = int(deadline - time.time()) if deadline else 0
    if remaining > 60:
        session_seconds = remaining
    else:
        try:
            session_hours = float(os.environ.get("SQUAD_MAX_HOURS", "8") or 8)
        except ValueError:
            session_hours = 8.0
        session_seconds = max(60, int(session_hours * 3600))
    print(
        f"\n  [squad] Session limit: {session_seconds / 3600:g}h ({session_seconds}s) non-stop.",
        flush=True,
    )

    async def run_with_limit() -> None:
        # Bots play the full session (45 minutes) unless the user stops or
        # restarts the group. Any early exit — login failure, worker crash,
        # play loop ending — is retried until the session deadline instead
        # of the group auto-stopping.
        end_at = time.time() + session_seconds
        attempt = 0
        while True:
            remaining = end_at - time.time()
            if remaining <= 15:
                print(
                    "\n  [squad] Session limit reached; stopping the squad cleanly.",
                    flush=True,
                )
                return
            attempt += 1
            try:
                await asyncio.wait_for(run_squad(), timeout=remaining)
            except asyncio.TimeoutError:
                print(
                    "\n  [squad] Session limit reached; stopping the squad cleanly.",
                    flush=True,
                )
                return
            except SystemExit as exc:
                if "guild id must be numeric" in str(exc):
                    raise
                print(
                    f"\n  [squad] run pehle khatam ho gaya ({exc}); "
                    "session deadline tak retry kar rahe hain...",
                    flush=True,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                import traceback

                print(traceback.format_exc(), flush=True)
                if "no-match-found" in str(exc):
                    # Ye bots match dhoondh hi nahi pa rahe thay — agli
                    # attempt saved file se resume NAHI karegi, seedha
                    # fresh accounts banenge (unka bio hoga, wahi join
                    # karenge, wahi squad bana kar khelenge).
                    params["resume"] = False
                    params["_force_fresh"] = True
                    params["_skip_resume"] = True
                    print(
                        "\n  [squad] Pichli squad match nahi dhoondh pa rahi thi — "
                        "agli attempt me FRESH accounts banenge (bio+join ke saath).",
                        flush=True,
                    )
                print(
                    f"\n  [squad] worker error {type(exc).__name__}: {exc}; "
                    "session deadline tak retry kar rahe hain...",
                    flush=True,
                )
            else:
                print(
                    "\n  [squad] play loop deadline se pehle khatam ho gaya; "
                    "session deadline tak retry kar rahe hain...",
                    flush=True,
                )
            # Agla attempt saved accounts se resume kare (fresh generate dobara
            # na ho) agar accounts file ban chuki hai — siwaye no-match wale
            # case ke jahan wahi bots dobara uthana bekaar hai.
            try:
                acc_file = str(params.get("accounts_file") or "")
                if acc_file and Path(acc_file).exists() and not params.get("_skip_resume"):
                    params["resume"] = True
            except Exception:  # noqa: BLE001
                pass
            wait_s = 15 if attempt < 3 else 30
            remaining = end_at - time.time()
            if remaining <= wait_s + 15:
                print(
                    "\n  [squad] Session limit reached; stopping the squad cleanly.",
                    flush=True,
                )
                return
            print(f"  [squad] {wait_s}s baad dobara try (attempt {attempt + 1})...", flush=True)
            await asyncio.sleep(wait_s)

    asyncio.run(run_with_limit())
elif kind == "generate":
    import craft_api as xnf_api

    _count = int(answers[0]) if answers and str(answers[0]).isdigit() else int(params.get("count") or 4)
    _name = answers[1] if len(answers) > 1 else str(params.get("name") or "XNFxMIDX")
    _region = (answers[2] if len(answers) > 2 else str(params.get("region") or "IND")).upper()

    async def _gen() -> None:
        made = await xnf_api.generate_accounts(_count, _region, _name)
        print(f"\n  Web job finished: {len(made)} account(s) generated.", flush=True)

    asyncio.run(_gen())
elif kind == "guild":
    import craft_api as xnf_api

    async def _guild() -> None:
        rows = params.get("accounts") or []
        region = str(params.get("region") or "IND").upper()
        accs = await xnf_api.login_accounts(rows, region, force=True)
        # Jo accounts guild join karenge, pehle unhi ka bio change hoga.
        try:
            _bok, _btot = await xnf_api.set_bio(accs)
            print(f"  [squad] Bio applied {_bok}/{_btot or len(accs)}.", flush=True)
        except Exception:  # noqa: BLE001
            pass
        joined, _failed = await xnf_api.join_guild(accs, str(params.get("guild_id") or ""))
        print(f"\n  Web job finished: guild requests processed ({len(joined)}).", flush=True)

    asyncio.run(_guild())
elif kind == "matches":
    import craft_api as xnf_api

    async def _matches() -> None:
        rows = params.get("accounts") or []
        region = str(params.get("region") or "IND").upper()
        accs = await xnf_api.login_accounts(rows, region, force=True)
        # File se jo accounts uthenge: pehle unhi ka bio change, wahi guild
        # join karenge, phir wahi saath me squad bana kar khelenge.
        _stage("bio")
        _bio_task = asyncio.create_task(xnf_api.set_bio(accs))
        _guild_id = str(params.get("guild_id") or "")
        if _guild_id:
            _stage("guild")
            try:
                _joined, _failed = await asyncio.wait_for(xnf_api.join_guild(accs, _guild_id), timeout=10)
                print(f"  [squad] Guild requests sent: {len(_joined)}/{len(accs)}.", flush=True)
            except (asyncio.TimeoutError, TimeoutError):
                print("  [squad] guild join time budget khatam — play shuru kar rahe hain.", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"  [squad] guild join fail: {type(exc).__name__}: {exc}", flush=True)
        try:
            _ok_count, _total_count = await asyncio.wait_for(_bio_task, timeout=10)
            print(f"  [squad] Bio applied {_ok_count}/{_total_count or len(accs)}.", flush=True)
        except (asyncio.TimeoutError, TimeoutError):
            print("  [squad] bio time budget khatam — play shuru kar rahe hain.", flush=True)
        except Exception:  # noqa: BLE001
            pass
        _stage("match")
        await xnf_api.play_forever(
            accs, region=region, clan_id=_guild_id, group_id=f"squad_{job_id}"
        )
        print("\n  Web job finished: squad run ended.", flush=True)

    asyncio.run(_matches())
else:
    raise SystemExit(f"unknown job kind: {kind!r}")
