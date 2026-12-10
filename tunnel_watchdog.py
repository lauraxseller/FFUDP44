"""Keep the Cloudflare quick tunnel to the local panel (port 8000) alive.

Cloudflared quick-tunnel processes started from a shell sometimes die when
their launching session ends. This watchdog restarts the tunnel whenever it
is not running and writes the current public URL to
``web_logs/current_tunnel_url.txt`` (the URL changes on every restart).
"""
from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "web_logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
ERR_LOG = LOG_DIR / "tunnel-watch.err.log"
URL_FILE = LOG_DIR / "current_tunnel_url.txt"
CF = ROOT / "bin" / "cloudflared.exe"
URL_RE = re.compile(r"https://[a-z0-9\-]+\.trycloudflare\.com")


def tunnel_running() -> bool:
    try:
        import psutil

        for proc in psutil.process_iter(["name", "cmdline"]):
            try:
                name = str(proc.info.get("name") or "").lower()
                cmdline = [str(p) for p in (proc.info.get("cmdline") or [])]
            except Exception:
                continue
            if "cloudflared" in name and "http://127.0.0.1:8000" in cmdline:
                return True
    except Exception:
        pass
    return False


def latest_url() -> str:
    try:
        text = ERR_LOG.read_bytes().decode("utf-8", errors="ignore")
    except OSError:
        return ""
    hits = URL_RE.findall(text)
    return hits[-1] if hits else ""


def start_tunnel() -> None:
    log = open(ERR_LOG, "ab")
    args = [
        str(CF),
        "tunnel",
        "--protocol",
        "http2",
        "--url",
        "http://127.0.0.1:8000",
        "--no-autoupdate",
    ]
    # Break away from the launching shell's job so harness/session cleanup
    # cannot kill the tunnel (this was killing cloudflared without any log).
    flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0x8)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
        | 0x01000000  # CREATE_BREAKAWAY_FROM_JOB
    )
    try:
        subprocess.Popen(
            args,
            cwd=str(ROOT),
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
    except OSError:
        subprocess.Popen(
            args,
            cwd=str(ROOT),
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            close_fds=True,
        )
    print("[watchdog] tunnel started", flush=True)


def main() -> None:
    print("[watchdog] tunnel watchdog started", flush=True)
    failures = 0
    started_at = 0.0
    while True:
        try:
            if not tunnel_running():
                if failures:
                    # Exponential backoff: Cloudflare rate-limits quick-tunnel
                    # provisioning (HTTP 429) when restarts hammer it.
                    delay = min(300, 30 * (2 ** (failures - 1)))
                    print(
                        f"[watchdog] tunnel down; backing off {delay}s "
                        f"(next attempt {failures + 1})",
                        flush=True,
                    )
                    time.sleep(delay)
                start_tunnel()
                started_at = time.monotonic()
                failures += 1
                # give cloudflared a moment to print its URL
                for _ in range(12):
                    time.sleep(2)
                    url = latest_url()
                    if url and tunnel_running():
                        break
            elif started_at and time.monotonic() - started_at > 180:
                # Tunnel stayed up a while: reset backoff.
                failures = 0
                started_at = 0.0
            url = latest_url()
            if url:
                try:
                    if not URL_FILE.exists() or URL_FILE.read_text(encoding="utf-8").strip() != url:
                        URL_FILE.write_text(url + "\n", encoding="utf-8")
                        print(f"[watchdog] tunnel url: {url}", flush=True)
                except OSError:
                    pass
        except Exception as exc:  # noqa: BLE001
            print(f"[watchdog] error: {type(exc).__name__}: {exc}", flush=True)
        time.sleep(10)


if __name__ == "__main__":
    main()
