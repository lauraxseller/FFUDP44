"""One-click start: local panel (127.0.0.1:8000) + Cloudflare public link.

Called by run.bat. The script:
  * starts the local supervisor (run_web_local.py) when port 8000 is down,
  * reuses the running Cloudflare tunnel / watchdog when they are alive,
  * starts the tunnel watchdog when no tunnel to port 8000 exists,
  * waits for the current https://*.trycloudflare.com URL and checks it,
  * prints BOTH links, opens the local panel in the browser,
  * keeps the window alive and reprints the link if the tunnel URL changes.

The public URL lives in web_logs/current_tunnel_url.txt (the watchdog keeps it
fresh). Both links are also written to web_logs/links.txt.
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "web_logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
URL_FILE = LOG_DIR / "current_tunnel_url.txt"
LINKS_FILE = LOG_DIR / "links.txt"
PORT = 8000
LOCAL = f"http://127.0.0.1:{PORT}"
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
LOCK_PORT = 47998
_LOCK_SOCK = None
BANNER = "=" * 64


def log(message: str = "") -> None:
    print(message, flush=True)


def health(timeout: float = 2.0) -> dict | None:
    try:
        with urllib.request.urlopen(f"{LOCAL}/health", timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return None


def public_alive(url: str, timeout: float = 8.0) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/health", timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8", errors="replace"))
            return bool(data.get("ok"))
    except Exception:  # noqa: BLE001
        return False


def read_public_url() -> str:
    try:
        text = URL_FILE.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""
    match = URL_RE.search(text)
    return match.group(0) if match else ""


def _venv_python() -> Path:
    candidate = ROOT / ".venv" / "Scripts" / "python.exe"
    return candidate if candidate.exists() else Path(sys.executable)


def _spawn_detached(args: list[str]) -> None:
    flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0x8)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
        | 0x01000000  # CREATE_BREAKAWAY_FROM_JOB
    )
    try:
        subprocess.Popen(
            args,
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
    except OSError:
        subprocess.Popen(
            args,
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            close_fds=True,
        )


def _processes_with(fragment: str) -> list[dict]:
    try:
        import psutil
    except Exception:  # noqa: BLE001
        return []
    found = []
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            cmdline = [str(part) for part in (proc.info.get("cmdline") or [])]
        except Exception:  # noqa: BLE001
            continue
        joined = (str(proc.info.get("name") or "") + " " + " ".join(cmdline)).lower()
        if fragment in joined:
            found.append({"name": str(proc.info.get("name") or ""), "cmdline": joined})
    return found


def ensure_local() -> bool:
    if health():
        log(f"[ok] local panel already running: {LOCAL}")
        return True
    log("[..] local panel is down - starting supervisor (run_web_local.py)")
    _spawn_detached([str(_venv_python()), str(ROOT / "run_web_local.py")])
    deadline = time.time() + 60
    while time.time() < deadline:
        time.sleep(1)
        if health():
            log(f"[ok] local panel started: {LOCAL}")
            return True
    log("[x] local panel did not answer on port 8000")
    return False


def tunnel_running() -> bool:
    for item in _processes_with("cloudflared"):
        if "127.0.0.1:8000" in item["cmdline"]:
            return True
    return False


def watchdog_running() -> bool:
    return bool(_processes_with("tunnel_watchdog.py"))


def ensure_tunnel() -> None:
    if tunnel_running():
        log("[ok] Cloudflare tunnel to port 8000 is already running")
        return
    if watchdog_running():
        log("[..] tunnel down; watchdog is running and will bring it back")
        return
    if not _cloudflared_available():
        log("[x] cloudflared is missing and could not be downloaded")
        log("    Download: https://github.com/cloudflare/cloudflared/releases")
        return
    log("[..] Cloudflare tunnel is down - starting tunnel watchdog")
    _spawn_detached([str(_venv_python()), str(ROOT / "tunnel_watchdog.py")])


def _cloudflared_available() -> bool:
    import shutil

    if (ROOT / "bin" / ("cloudflared.exe" if os.name == "nt" else "cloudflared")).is_file():
        return True
    if shutil.which("cloudflared"):
        return True
    try:
        import public_tunnel as pt
    except Exception:  # noqa: BLE001
        return False
    log("[..] cloudflared not found - downloading the official build")
    return pt.download_cloudflared() is not None


def show_links(public_url: str) -> None:
    log("")
    log(BANNER)
    log("  XNF LIVE  -  BOTH HOSTS ARE READY")
    log(BANNER)
    log(f"  LOCALHOST : {LOCAL}")
    if public_url:
        log(f"  PUBLIC    : {public_url}")
    else:
        log("  PUBLIC    : (Cloudflare is assigning a URL, retrying...)")
    log(BANNER)
    try:
        LINKS_FILE.write_text(
            f"LOCAL={LOCAL}\nPUBLIC={public_url}\nUPDATED={time.strftime('%Y-%m-%d %H:%M:%S')}\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def wait_public_url(timeout: float = 90.0) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        url = read_public_url()
        if url and public_alive(url):
            return url
        time.sleep(3)
    return ""


def single_instance() -> bool:
    global _LOCK_SOCK
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", LOCK_PORT))
        sock.listen(1)
        _LOCK_SOCK = sock
        return True
    except OSError:
        return False


def main() -> int:
    os.system("")  # ANSI colours on Windows terminals
    once = "--once" in sys.argv[1:]
    log(BANNER)
    log("  XNF LIVE  -  local panel + Cloudflare public link")
    log(BANNER)

    if not single_instance():
        log("[ok] launcher already running - showing current links")
        show_links(read_public_url())
        return 0

    if not ensure_local():
        return 1
    ensure_tunnel()

    public_url = wait_public_url()
    show_links(public_url)
    if public_url:
        log("  Share the PUBLIC link. Keep this window open (Ctrl+C to close).")
    else:
        log("  Tunnel is starting; the link appears here automatically.")
    log("")

    if once:
        return 0

    try:
        webbrowser.open(LOCAL)
    except Exception:  # noqa: BLE001
        pass

    current = public_url
    while True:
        try:
            time.sleep(10)
            if health() is None:
                log("[!] local panel not responding; supervisor is restarting it...")
            fresh = read_public_url()
            if fresh and fresh != current and public_alive(fresh):
                current = fresh
                show_links(current)
                log("  New public link (the old one expired).")
                log("")
        except KeyboardInterrupt:
            log("\n[ok] launcher closed. Panel/tunnel keep running in background.")
            return 0
        except Exception as exc:  # noqa: BLE001
            log(f"[!] monitor error: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    raise SystemExit(main())
