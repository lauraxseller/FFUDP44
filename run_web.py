"""Start the web control panel (local by default)."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path

import uvicorn

ROOT = Path(__file__).resolve().parent


def load_env() -> None:
    path = ROOT / "web.env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key:
            os.environ.setdefault(key, value)


def _guest_pool_paths():
    base = ROOT / "engine_xnf"
    return base / "guest_pool.json", base / "guest_pool_used.json", base / "guest_pool.lock"


def _pool_read_rows(path) -> list:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _pool_counts_and_recent(limit: int = 50) -> dict:
    pool_path, used_path, _lock = _guest_pool_paths()
    remaining_rows = [r for r in _pool_read_rows(pool_path) if isinstance(r, dict)]
    used_rows = _pool_read_rows(used_path)
    recent = [
        {"uid": str(r.get("uid") or ""), "region": str(r.get("region") or "")}
        for r in remaining_rows[:limit]
        if str(r.get("uid") or "")
    ]
    return {
        "ok": True,
        "pool_total": len(remaining_rows),
        "remaining": len(remaining_rows),
        "used": len(used_rows),
        "total": len(remaining_rows) + len(used_rows),
        "recent": recent,
    }


def _pool_delete_locked(uids, delete_all: bool):
    pool_path, used_path, _lock = _guest_pool_paths()
    rows = [r for r in _pool_read_rows(pool_path) if isinstance(r, dict)]
    targets = {str(u).strip() for u in (uids or []) if str(u or "").strip()}
    removed, remaining = [], []
    for r in rows:
        if delete_all or str(r.get("uid") or "") in targets:
            removed.append(r)
        else:
            remaining.append(r)
    if removed:
        try:
            shutil.copyfile(pool_path, str(pool_path) + ".bak")
        except Exception:
            pass
        used = _pool_read_rows(used_path)
        now = time.time()
        for r in removed:
            used.append({**r, "pool_used_at": now, "pool_reason": "deleted_by_admin"})
        try:
            used_path.write_text(json.dumps(used[-1000:], ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        try:
            pool_path.write_text(json.dumps(remaining, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    return removed, remaining


async def _acquire_pool_lock_async(timeout_s: float = 20.0):
    _pool_path, _used_path, lock_path = _guest_pool_paths()
    try:
        fh = open(lock_path, "a+")
    except OSError:
        return None
    started = time.time()
    while True:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fh
        except Exception:
            if time.time() - started > timeout_s:
                return fh  # timeout par bina lock ke aage badho (pool_take jaisa)
            await asyncio.sleep(0.25)


def _release_pool_lock(fh) -> None:
    if fh is None:
        return
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh, fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        fh.close()
    except Exception:
        pass


def _harden_web_server() -> None:
    """Make live glory parsing tolerant of odd upstream payload shapes.

    The panel's clan-members fetch can return raw uid integers mixed with the
    usual member dicts; that used to raise `'int' object has no attribute 'get'`
    and blanked out the whole glory card.  We wrap the fetcher so only
    well-formed member dicts reach the parser.
    """
    try:
        import web_server  # noqa: F401
    except Exception:
        return
    original = getattr(web_server, "_fetch_clan_members", None)
    if original is None or getattr(original, "_xnf_safe", False):
        return

    def _clean(value):
        if isinstance(value, list):
            return [x for x in value if isinstance(x, dict)]
        return value

    async def safe_fetch(tokens, guild_id, region):
        payload, error = await original(tokens, guild_id, region)
        if isinstance(payload, dict):
            for key in ("members", "member_list", "memberList", "list", "data", "items"):
                if key in payload:
                    payload[key] = _clean(payload[key])
        elif isinstance(payload, list):
            payload = _clean(payload)
        return payload, error

    safe_fetch._xnf_safe = True  # type: ignore[attr-defined]
    web_server._fetch_clan_members = safe_fetch

    # FamGateway verify response can include its own generic "id"/"orderId"
    # (transaction id) which made the strict order-id match reject real paid
    # orders. Keep only FamGateway-style ids so verification succeeds.
    verifier = getattr(web_server, "_fam_verify_order", None)
    if verifier is not None and not getattr(verifier, "_xnf_safe", False):
        def safe_verify(provider_order_id):
            payload = verifier(provider_order_id)
            if isinstance(payload, dict):
                for key in ("id", "orderId", "orderID", "transaction_id", "txn_id", "payment_id"):
                    value = str(payload.get(key) or "")
                    if value and not value.startswith("fg_"):
                        payload.pop(key, None)
                if payload.get("order_id") and not str(payload.get("order_id")).startswith("fg_"):
                    payload["order_id"] = provider_order_id
            return payload

        safe_verify._xnf_safe = True  # type: ignore[attr-defined]
        web_server._fam_verify_order = safe_verify

    # Force FamGateway webhook_url on order creation (handler skips tunnel
    # hosts, which would mean payments never auto-settle via webhook).
    fam_req = getattr(web_server, "_fam_request", None)
    if fam_req is not None and not getattr(fam_req, "_xnf_hook", False):

        import socket as _socket
        import time as _fam_time
        from urllib.parse import urlparse as _urlparse

        _fam_dns_cache: dict[str, tuple[float, bool]] = {}

        def _fam_host_resolves(host: str) -> bool:
            if not host:
                return False
            now = _fam_time.time()
            hit = _fam_dns_cache.get(host)
            if hit and now - hit[0] < 60:
                return hit[1]
            try:
                _socket.getaddrinfo(host, 443, proto=_socket.IPPROTO_TCP)
                ok = True
            except Exception:
                ok = False
            _fam_dns_cache[host] = (now, ok)
            return ok

        def safe_fam_request(method, path, body=None):
            if "create-order" in str(path):
                origin = (os.environ.get("PUBLIC_SITE_URL") or "").rstrip("/")
                host = _urlparse(origin).hostname if origin else ""
                data = dict(body) if isinstance(body, dict) else {}
                if origin and _fam_host_resolves(host):
                    data["webhook_url"] = origin + "/api/payments/fam-webhook"
                else:
                    # Never send FamGateway a webhook host it cannot resolve
                    # (dead tunnel / placeholder): drop the key instead of
                    # failing the whole order creation.
                    data.pop("webhook_url", None)
                body = data
            return fam_req(method, path, body)

        safe_fam_request._xnf_hook = True  # type: ignore[attr-defined]
        web_server._fam_request = safe_fam_request

    # Deleting a group must also delete its restart chain. groups() hides a
    # restarted job only while its successor exists, so deleting the
    # successor alone resurrects the predecessor in My Active Groups.
    _kg = getattr(web_server, "keygate", None)
    if _kg is not None and not getattr(_kg.delete_job, "_xnf_chain_fix", False):
        import json as _json

        _orig_kg_delete = _kg.delete_job

        def _kg_params(row):
            if not isinstance(row, dict):
                return {}
            params = row.get("params")
            if isinstance(params, str):
                try:
                    params = _json.loads(params)
                except Exception:
                    params = {}
            return params if isinstance(params, dict) else {}

        def _kg_chain(user_id, job_id):
            found = []
            seen = {str(job_id)}
            queue = [str(job_id)]
            while queue:
                cur = queue.pop(0)
                try:
                    row = _kg.job_by_id(cur) or {}
                except Exception:
                    row = {}
                parent = str(_kg_params(row).get("restart_of") or "")
                if parent and parent not in seen:
                    seen.add(parent)
                    found.append(parent)
                    queue.append(parent)
                try:
                    others = _kg.user_jobs(int(user_id), 50)
                except Exception:
                    others = []
                for other in others:
                    oid = str(other.get("job_id") or "")
                    if oid and oid not in seen and str(_kg_params(other).get("restart_of") or "") == cur:
                        seen.add(oid)
                        found.append(oid)
                        queue.append(oid)
            return found

        def _safe_kg_delete(user_id, job_id):
            chain = _kg_chain(user_id, job_id)
            result = _orig_kg_delete(user_id, job_id)
            if result:
                st = getattr(web_server, "state", None)
                jobs = st.get("jobs") if isinstance(st, dict) else getattr(st, "jobs", None)
                for jid in [str(job_id)] + chain:
                    try:
                        if isinstance(jobs, dict):
                            jobs.pop(jid, None)
                    except Exception:
                        pass
                    try:
                        _orig_kg_delete(user_id, jid)
                    except Exception:
                        pass
            return result

        _safe_kg_delete._xnf_chain_fix = True
        _kg.delete_job = _safe_kg_delete

    # Launch progress: the engine logs both a banner line and a "Gen =>" line
    # for the same account, so Job.bots counted each bot twice and the launch
    # modal jumped to 4/4. Keep exactly one entry per account.
    _track = getattr(web_server, "_track_bot", None)
    if _track is not None and not getattr(_track, "_xnf_dedupe", False):
        def _dedupe_track(job, text):
            _track(job, text)
            try:
                rows = list(getattr(job, "bots", []) or [])
                seen_uid, seen_name, keep = set(), set(), []
                for bot in rows:
                    if not isinstance(bot, dict):
                        keep.append(bot)
                        continue
                    uid = str(bot.get("uid") or "").strip()
                    name = str(bot.get("name") or "").strip()
                    if (uid and uid in seen_uid) or (name and name in seen_name):
                        continue
                    if uid:
                        seen_uid.add(uid)
                    if name:
                        seen_name.add(name)
                    keep.append(bot)
                if len(keep) != len(rows):
                    job.bots[:] = keep
            except Exception:
                pass

        _dedupe_track._xnf_dedupe = True  # type: ignore[attr-defined]
        web_server._track_bot = _dedupe_track

    # Stopped / expired groups must not trigger live glory fetches. The
    # dashboard poll (groups + group details) used to call the clan/player
    # APIs for every visible job, so a finished squad kept showing fresh
    # clan totals. Skip the live fetch for non-running or past-deadline
    # jobs and return zeros (the frontend renders "- -" for stopped).
    # The refund endpoint is the one exception: it re-verifies glory live
    # before handing credit back, so that call still goes through.
    _orig_job_glory = getattr(web_server, "_job_glory", None)
    if _orig_job_glory is not None and not getattr(_orig_job_glory, "_xnf_stopped_skip", False):
        import inspect as _inspect
        import time as _xnf_time

        def _xnf_is_live(uid, job_id, params):
            try:
                now = _xnf_time.time()
                active = set(getattr(web_server, "_ACTIVE_STATUS", {"running", "queued", "stopping"}))
                live = None
                try:
                    jobs = web_server.state.get("jobs", {}) if isinstance(web_server.state, dict) else {}
                    live = jobs.get(str(job_id)) if isinstance(jobs, dict) else None
                except Exception:
                    live = None
                if live is not None:
                    st = str(getattr(live, "status", "") or "")
                    if st and st not in active:
                        return False
                    dl = getattr(live, "deadline", None)
                    if dl and now >= float(dl):
                        return False
                    if st in active:
                        return True
                row = None
                try:
                    row = web_server._job_row(int(uid), str(job_id))
                except Exception:
                    row = None
                if isinstance(row, dict):
                    st = str(row.get("status") or "")
                    if st and st not in active:
                        return False
                    dl = row.get("deadline")
                    if not dl:
                        rp = row.get("params") if isinstance(row.get("params"), dict) else {}
                        dl = rp.get("session_deadline")
                    if dl and now >= float(dl):
                        return False
                    if st in active:
                        return True
                    started = row.get("started")
                    sess = getattr(web_server, "SESSION_SECONDS", 2700) or 2700
                    if started and now >= float(started) + float(sess):
                        return False
                dl = params.get("session_deadline") if isinstance(params, dict) else None
                if dl and now >= float(dl):
                    return False
            except Exception:
                pass
            return True

        def _xnf_caller_is_refund():
            try:
                frame = _inspect.currentframe()
                depth = 0
                while frame is not None and depth < 14:
                    if frame.f_code.co_name == "group_refund":
                        return True
                    frame = frame.f_back
                    depth += 1
            except Exception:
                pass
            return False

        async def _safe_job_glory(uid, job_id, params, *, force=False, allow_player_fetch=True):
            if not _xnf_caller_is_refund() and not _xnf_is_live(uid, job_id, params):
                stub = {
                    "ok": False,
                    "code": "stopped",
                    "error": "",
                    "glory": 0,
                    "weekly_gain": 0,
                    "guild_glory": 0,
                    "guild_weekly_gain": 0,
                    "guild_rank": 0,
                    "bots": [],
                    "members": [],
                    "guild_name": str((params or {}).get("guild_name") or "") if isinstance(params, dict) else "",
                    "guild_members": None,
                    "guild_capacity": None,
                    "guild_level": None,
                    "guild_captain": "",
                    "guild_bio": "",
                    "week_ends_at": 0,
                    "week_start": 0,
                    "updated_at": 0,
                }
                # Keep the last-known squad glory (from cache, no live
                # fetch) so the refund guard still blocks farmed groups.
                try:
                    cache = getattr(web_server, "_GROUP_CACHE", None)
                    hit = cache.get(f"job:{int(uid)}:{job_id}") if isinstance(cache, dict) else None
                    if hit and isinstance(hit[1], dict):
                        prev = hit[1]
                        stub["glory"] = prev.get("glory", 0) or 0
                        stub["bots"] = prev.get("bots", []) or []
                        stub["members"] = prev.get("members", []) or []
                        stub["updated_at"] = prev.get("updated_at", 0) or 0
                except Exception:
                    pass
                return stub
            return await _orig_job_glory(
                uid, job_id, params, force=force, allow_player_fetch=allow_player_fetch
            )

        _safe_job_glory._xnf_stopped_skip = True  # type: ignore[attr-defined]
        web_server._job_glory = _safe_job_glory

    # Match totals: payload logs carry only the last 12 lines, so the
    # frontend parser almost always saw zero matches even while the
    # squad was playing match after match. Scan the job's full log
    # (cached by size/mtime) and append summary lines in the engine's
    # own formats so the UI can count started AND finished games:
    #   [MATCH FOUND] <uid> ... Match #N     (per-bot started)
    #   [MATCH #N] Startup delivered         (squad started)
    #   [MATCH FINISH] <uid> · Match #N ...  (per-bot finished)
    #   [MATCH TOTAL] <uid> · N games        (lifetime, from disk)
    #   [MATCH STATUS] STARTED|FINISHED #N   (last event)
    _orig_payload = getattr(web_server, "_group_payload", None)
    if _orig_payload is not None and not getattr(_orig_payload, "_xnf_match_summary", False):
        import json as _json
        import re as _re
        import sqlite3 as _sqlite3_chain

        _ansi_re = _re.compile(r"\x1b\[[0-9;]*m")
        _found_re = _re.compile(r"\[MATCH FOUND\]\s*(\d{5,})[^\n]*?Match #(\d+)")
        _start_re = _re.compile(r"\[MATCH #(\d+)\]\s*(?:Startup delivered|UDP Handshake)")
        _finish_uid_re = _re.compile(r"\[MATCH FINISH\]\s*(\d{5,})[^\n]*?Match #(\d+)")
        _finish_re = _re.compile(r"\[MATCH #(\d+)\]\s*(?:Finished|Complete)\b")
        _match_cache: dict = {}
        _segment_cache: dict = {}
        _baseline_cache: dict = {}

        def _segment_started(seg_job_id):
            """Started-count inside one job's own log (worker counter max)."""
            try:
                log_path = web_server.LOG_DIR / f"{seg_job_id}.log"
                if not log_path.exists():
                    return 0
                st = log_path.stat()
                key = (str(seg_job_id), st.st_size, st.st_mtime_ns)
                if key in _segment_cache:
                    return _segment_cache[key]
                best = 0
                for raw_line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = _ansi_re.sub("", str(raw_line))
                    m = _found_re.search(line) or _start_re.search(line)
                    if m:
                        # _found_re captures (uid, n); _start_re captures (n,)
                        n = int(m.group(2) if m.lastindex and m.lastindex >= 2 and _found_re.search(line) else m.group(1))
                        if n > best:
                            best = n
                if len(_segment_cache) > 256:
                    _segment_cache.clear()
                _segment_cache[key] = best
                return best
            except Exception:
                return 0

        def _chain_baseline(chain_job_id):
            """Matches already played by predecessor jobs (restart_of chain).

            A restarted group must not fall back to 0: its total is the sum of
            every earlier segment in the chain plus the current segment.
            Predecessor logs are static once a restart exists, so the result
            is cached per job.
            """
            chain_job_id = str(chain_job_id)
            if chain_job_id in _baseline_cache:
                return _baseline_cache[chain_job_id]
            total = 0
            seen = {chain_job_id}
            cur = chain_job_id
            ok = False
            con = None
            try:
                con = _sqlite3_chain.connect(str(ROOT / "data" / "keygate.db"), timeout=10)
                while True:
                    row = con.execute(
                        "SELECT params FROM jobs WHERE job_id = ?", (cur,)
                    ).fetchone()
                    if not row:
                        break
                    try:
                        params = _json.loads(row[0] or "{}")
                    except Exception:
                        break
                    prev = str(params.get("restart_of") or "") if isinstance(params, dict) else ""
                    if not prev or prev in seen:
                        ok = True
                        break
                    seen.add(prev)
                    total += _segment_started(prev)
                    cur = prev
                else:
                    ok = True
            except Exception:
                return _baseline_cache.get(chain_job_id, 0)
            finally:
                if con is not None:
                    try:
                        con.close()
                    except Exception:
                        pass
            if ok:
                if len(_baseline_cache) > 512:
                    _baseline_cache.clear()
                _baseline_cache[chain_job_id] = total
            return total

        def _match_summary_lines(job_id, region):
            raw = None
            cache_key = None
            try:
                log_path = web_server.LOG_DIR / f"{job_id}.log"
                if log_path.exists():
                    st = log_path.stat()
                    cache_key = (str(job_id), st.st_size, st.st_mtime_ns)
                    hit = _match_cache.get(cache_key)
                    if hit is not None:
                        return list(hit)
                    raw = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                else:
                    jobs = web_server.state.get("jobs", {}) if isinstance(web_server.state, dict) else {}
                    live = jobs.get(str(job_id)) if isinstance(jobs, dict) else None
                    raw = list(getattr(live, "lines", []) or []) if live is not None else []
                    cache_key = (str(job_id), len(raw), raw[-1] if raw else "")
                    hit = _match_cache.get(cache_key)
                    if hit is not None:
                        return list(hit)
            except Exception:
                return []
            started = finished = 0
            last_kind, last_n = "", 0
            per_started, per_finished = {}, {}
            for raw_line in raw or []:
                line = _ansi_re.sub("", str(raw_line))
                m = _found_re.search(line)
                if m:
                    n = int(m.group(2))
                    per_started[m.group(1)] = max(per_started.get(m.group(1), 0), n)
                    started = max(started, n)
                    last_kind, last_n = "STARTED", n
                    continue
                m = _start_re.search(line)
                if m:
                    n = int(m.group(1))
                    started = max(started, n)
                    last_kind, last_n = "STARTED", n
                    continue
                m = _finish_uid_re.search(line)
                if m:
                    n = int(m.group(2))
                    per_finished[m.group(1)] = max(per_finished.get(m.group(1), 0), n)
                    finished = max(finished, n)
                    last_kind, last_n = "FINISHED", n
                    continue
                m = _finish_re.search(line)
                if m:
                    n = int(m.group(1))
                    finished = max(finished, n)
                    last_kind, last_n = "FINISHED", n
            uid_set = sorted(set(per_started) | set(per_finished))
            extra = []
            totals_dir = ROOT / "engine_craft" / "match_totals"
            for uid in uid_set:
                try:
                    p = totals_dir / f"{uid}.txt"
                    if p.exists():
                        n = int((p.read_text(encoding="utf-8", errors="ignore") or "0").strip() or 0)
                        if n > 0:
                            extra.append(f"[MATCH TOTAL] {uid} · {n} games")
                except Exception:
                    pass
            for uid in uid_set:
                if per_started.get(uid):
                    extra.append(f"[MATCH FOUND] {uid} ({region}) -> squad | Match #{per_started[uid]}")
            # Cumulative across the restart chain: after a restart the new
            # segment starts at 0, but the group's Total matches must keep the
            # earlier segments' count and only grow as more games start.
            cumulative = started
            try:
                cumulative += _chain_baseline(job_id)
            except Exception:
                pass
            if cumulative:
                extra.append(f"[MATCH #{cumulative}] Startup delivered")
            if finished:
                extra.append(f"[MATCH FINISH] squad · Match #{finished} finished")
            if last_kind and last_n:
                extra.append(f"[MATCH STATUS] {last_kind} #{last_n}")
            try:
                if cache_key is not None:
                    if len(_match_cache) > 128:
                        _match_cache.clear()
                    _match_cache[cache_key] = tuple(extra)
            except Exception:
                pass
            return extra

        def _safe_payload(uid, row, glory):
            payload = _orig_payload(uid, row, glory)
            try:
                jid = str((row or {}).get("job_id") or payload.get("job_id") or "")
                if jid:
                    extra = _match_summary_lines(jid, str(payload.get("region") or "IND"))
                    if extra:
                        payload["logs"] = list(payload.get("logs") or []) + extra
            except Exception:
                pass
            return payload

        _safe_payload._xnf_match_summary = True  # type: ignore[attr-defined]
        web_server._group_payload = _safe_payload

    # Fresher glory: shorten the upstream glory cache so dashboard polling
    # shows new glory within seconds instead of waiting out the cache.
    try:
        web_server.GLORY_CACHE_SECONDS = 15
    except Exception:
        pass

    # Credit orders: give every pending order a full 10-minute QR window.
    if not getattr(_harden_web_server, "_xnf_expiry_started", False):
        _harden_web_server._xnf_expiry_started = True  # type: ignore[attr-defined]
        import sqlite3 as _sqlite3
        import threading as _threading
        import time as _time

        def _extend_pending_orders() -> None:
            while True:
                try:
                    _con = _sqlite3.connect(ROOT / "data" / "keygate.db", timeout=10)
                    _con.execute(
                        "UPDATE credit_orders SET expires_at = created_at + 600 "
                        "WHERE status = 'pending' AND expires_at < created_at + 600"
                    )
                    _con.commit()
                    _con.close()
                except Exception:
                    pass
                _time.sleep(20)

        _threading.Thread(target=_extend_pending_orders, daemon=True).start()

    # One admin panel only: block the standalone /admin page. Direct browser
    # visits redirect into the app; the Tickets & Settings iframe (which loads
    # this page internally) is still allowed through.
    app_obj = getattr(web_server, "app", None)
    if app_obj is not None and not getattr(app_obj, "_xnf_admin_guard", False):
        from starlette.middleware.base import BaseHTTPMiddleware
        from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

        # Latest-design Admin Panel + Tickets & Settings page (admin_new.html).
        # Only the page HTML changes; every API behind it stays untouched.
        try:
            _admin_page_html = (ROOT / "admin_new.html").read_text(encoding="utf-8")
        except Exception:
            _admin_page_html = ""

        async def _admin_guard(request, call_next):
            # Guest pool status/delete (enhanced counts + admin delete).
            # Auth pyc session se check hota hai (xnf_session cookie).
            if request.url.path in ("/api/admin/pool/status", "/api/admin/pool/delete"):
                try:
                    import keygate as _kg

                    _tok = request.cookies.get(_kg.SESSION_COOKIE, "")
                    _user = _kg.session_user(_tok) if _tok else None
                except Exception:
                    _user = None
                if _user is None:
                    return JSONResponse({"ok": False, "detail": "Login karo"}, status_code=401)
                if not _user.get("is_admin"):
                    return JSONResponse({"ok": False, "detail": "Sirf admin ke liye hai"}, status_code=403)
                if request.method == "GET" and request.url.path == "/api/admin/pool/status":
                    return JSONResponse(_pool_counts_and_recent())
                if request.method == "POST" and request.url.path == "/api/admin/pool/delete":
                    try:
                        _body = await request.json()
                    except Exception:
                        _body = {}
                    if not isinstance(_body, dict):
                        _body = {}
                    _uids = _body.get("uids") or ([_body.get("uid")] if _body.get("uid") else [])
                    _all = bool(_body.get("all"))
                    _fh = await _acquire_pool_lock_async()
                    try:
                        _removed, _remaining = _pool_delete_locked(_uids, _all)
                        _counts = _pool_counts_and_recent(limit=50)
                    finally:
                        _release_pool_lock(_fh)
                    return JSONResponse(
                        {
                            "ok": True,
                            "deleted": len(_removed),
                            "remaining": _counts["remaining"],
                            "used": _counts["used"],
                            "total": _counts["total"],
                            "pool_total": _counts["remaining"],
                            "recent": _counts["recent"],
                        }
                    )
            # Homepage (webapp/public/homepage/) ke relative assets serve
            # karo — page "/" par FileResponse se aata hai is liye uske
            # styles.css/extra.css/app.js/assets/* root paths par mangte
            # hain. SPA bundles (/assets/index-*.js) in se takrate nahi.
            if request.method == "GET":
                _hp_dir = ROOT / "webapp" / "public" / "homepage"
                _hp_rel = None
                if request.url.path in ("/styles.css", "/extra.css", "/app.js"):
                    _hp_rel = request.url.path[1:]
                elif request.url.path.startswith("/assets/") and request.url.path.lower().rsplit(".", 1)[-1] in ("jpg", "jpeg", "png", "svg", "webp"):
                    _hp_rel = "assets/" + request.url.path[len("/assets/"):]
                if _hp_rel:
                    try:
                        _hp_file = (_hp_dir / _hp_rel).resolve()
                        if _hp_file.is_file() and _hp_dir.resolve() in _hp_file.parents:
                            return FileResponse(str(_hp_file), headers={"Cache-Control": "no-cache"})
                    except Exception:
                        pass
            # Root "/" ka homepage backend khud serve karta hai
            # (webapp/public/homepage/index.html — purana branded UI,
            # HOME_PAGE FileResponse; file na ho to 307 /dashboard).
            # Yahan intercept nahi karte taake wahi asal UI dikhe.
            if request.method == "GET" and request.url.path in ("/admin", "/admin-pool"):
                # Har request par fresh file (Admin Panel UI edits bina
                # restart ke live ho jayein); fallback startup cache.
                try:
                    return HTMLResponse(content=(ROOT / "admin_new.html").read_text(encoding="utf-8"))
                except Exception:
                    if _admin_page_html:
                        return HTMLResponse(content=_admin_page_html)
            return await call_next(request)

        app_obj.add_middleware(BaseHTTPMiddleware, dispatch=_admin_guard)
        app_obj._xnf_admin_guard = True  # type: ignore[attr-defined]


def _pregen_running() -> bool:
    """True if a pregen_worker.py process is already alive (Windows + Linux)."""
    try:
        import psutil

        for proc in psutil.process_iter(["cmdline"]):
            try:
                cmdline = proc.info.get("cmdline") or []
            except Exception:
                continue
            if any("pregen_worker" in str(part) for part in cmdline):
                return True
    except Exception:
        pass
    return False


def _ensure_pregen() -> None:
    """Start the background ID pre-generator once (keeps 10 accounts ready)."""
    try:
        import subprocess
        import sys

        if _pregen_running():
            return
        log_dir = ROOT / "web_logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log = open(log_dir / "pregen.out.log", "ab")
        kwargs = {
            "cwd": str(ROOT),
            "stdout": log,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(
            [sys.executable, "-u", str(ROOT / "pregen_worker.py")],
            **kwargs,
        )
    except Exception:
        pass


if __name__ == "__main__":
    load_env()
    import web_server  # noqa: F401  (import now so the hardening below applies)

    _harden_web_server()
    try:
        import bot_cleanup

        bot_cleanup.start()
    except Exception:
        pass
    _ensure_pregen()
    uvicorn.run(
        web_server.app,
        host=os.environ.get("WEB_HOST", "127.0.0.1"),
        port=int(os.environ.get("WEB_PORT", "8000")),
        log_level="info",
    )
