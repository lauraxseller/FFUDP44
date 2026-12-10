"""Background cleaner for bot processes and zombie auto-resumed squads.

The panel's watchdog can auto-resume a squad right after it is deleted (the
worker exits, the monitor treats it as an unexpected stop and relaunches with
``resume: true``).  This sweeper kills:
  * every legacy ``br_worker.py`` process,
  * every ``worker.py`` whose job is no longer in the DB,
  * every auto-resumed job whose ``restart_of`` job was deleted.
and for the last case it removes the zombie row so the panel stops resuming.
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB = ROOT / "data" / "keygate.db"

if os.name == "nt":  # Windows
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_errno=True)
    PROCESS_TERMINATE = 0x0001

    def _kill(pid: str | int) -> bool:
        try:
            handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
        except Exception:
            return False
        if not handle:
            return False
        try:
            return bool(kernel32.TerminateProcess(handle, 1))
        finally:
            kernel32.CloseHandle(handle)

else:  # Linux / macOS (VPS)
    kernel32 = None

    def _kill(pid: str | int) -> bool:
        try:
            os.kill(int(pid), 9)
            return True
        except Exception:
            return False


def _jobs_snapshot() -> tuple[set[str], set[str], list[tuple[str, str]]]:
    """(running ids, all ids, [(job_id, params_json)] for running jobs)."""
    running: set[str] = set()
    allids: set[str] = set()
    params_rows: list[tuple[str, str]] = []
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
        try:
            for jid, status, params in con.execute("SELECT job_id, status, params FROM jobs"):
                allids.add(str(jid))
                if str(status) == "running":
                    running.add(str(jid))
                    params_rows.append((str(jid), str(params or "{}")))
        finally:
            con.close()
    except Exception:
        pass
    return running, allids, params_rows


def _delete_job(job_id: str) -> None:
    try:
        con = sqlite3.connect(str(DB), timeout=10)
        try:
            con.execute("DELETE FROM jobs WHERE job_id=?", (str(job_id),))
            con.commit()
        finally:
            con.close()
    except Exception:
        pass


def _python_processes() -> list[tuple[str, str]]:
    """(pid, command line) for every python process, Windows and Linux."""
    out: list[tuple[str, str]] = []
    try:
        import psutil

        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                name = str(proc.info.get("name") or "").lower()
                cmd = " ".join(proc.info.get("cmdline") or [])
            except Exception:
                continue
            if not cmd:
                continue
            if "python" not in name:
                continue
            out.append((str(proc.info.get("pid")), cmd))
        return out
    except Exception:
        pass

    # Windows fallback if psutil is unavailable.
    if os.name == "nt":
        try:
            data = os.popen(
                'wmic process where "name=\'python.exe\'" get ProcessId,CommandLine /format:csv'
            ).read()
        except Exception:
            return out
        for line in data.splitlines():
            line = line.strip()
            if not line or "," not in line:
                continue
            cmd, _, pid = line.rpartition(",")
            pid = pid.strip()
            if pid.isdigit():
                out.append((pid, cmd))
    return out


_unknown_since: dict[str, float] = {}


def sweep_once() -> int:
    running, allids, params_rows = _jobs_snapshot()

    # Zombies ONLY means: a resumed job whose parent job was deleted from
    # the DB (the panel watchdog revived a deleted group). Legitimate
    # auto-resumes after a server restart have their parent still in the
    # DB and must keep running until their session deadline — killing
    # every ``_auto_resumes`` job here was terminating healthy workers
    # seconds after spawn ("worker exited with code 1" with empty logs).
    zombies: set[str] = set()
    for jid, params_json in params_rows:
        try:
            import json

            params = json.loads(params_json or "{}")
        except Exception:
            continue
        if params.get("resume") and params.get("restart_of"):
            parent = str(params.get("restart_of"))
            if parent not in allids:
                zombies.add(jid)

    killed = 0
    now = time.time()
    for pid, cmd in _python_processes():
        low = cmd.lower()
        if "br_worker" in low:
            if _kill(pid):
                killed += 1
            continue
        if "app.py" in low and "engine_craft" not in low and "run_web" not in low:
            if _kill(pid):
                killed += 1
            continue
        if "pregen_worker" in low:
            continue
        if "worker.py" not in low:
            continue
        match = re.search(r"(XNF[-_]?\d+)", cmd)
        jid = match.group(1).replace("_", "-") if match else ""
        if jid in zombies:
            if _kill(pid):
                killed += 1
            continue
        if jid and jid not in allids:
            # Job row is gone (deleted) or not committed yet. Give a newly
            # spawned worker a grace window before treating it as orphaned
            # so a spawn/DB race can never kill a legitimate worker.
            first_seen = _unknown_since.setdefault(pid, now)
            if now - first_seen > 30:
                if _kill(pid):
                    killed += 1
                _unknown_since.pop(pid, None)
            continue
        # Running job's worker (or unparsable cmdline): leave it alone.
        _unknown_since.pop(pid, None)

    for jid in zombies:
        _delete_job(jid)
    return killed + len(zombies)


def watchdog() -> None:
    while True:
        try:
            n = sweep_once()
            if n:
                print(f"[cleanup] cleaned {n} orphan/zombie bot item(s)", flush=True)
        except Exception:
            pass
        time.sleep(6)


def start() -> None:
    threading.Thread(target=watchdog, name="orphan-bot-sweeper", daemon=True).start()
