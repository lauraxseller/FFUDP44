"""Expose the local XNF LIVE panel through a temporary Cloudflare Quick Tunnel.

Usage (foreground, press Ctrl+C to stop):

    .venv\\Scripts\\python.exe public_tunnel.py

The script:
  * checks that the local panel is running (and starts it if it is not),
  * finds cloudflared (bundled copy, PATH, or auto-download),
  * starts a Cloudflare Quick Tunnel for http://127.0.0.1:8000,
  * prints the public https://*.trycloudflare.com URL when Cloudflare assigns it,
  * keeps streaming cloudflared status lines, and
  * stops the tunnel cleanly on Ctrl+C.

Nothing in the project is modified: no config files are rewritten, no domain is
needed, and the tunnel URL only lives as long as this process.
"""
from __future__ import annotations

import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "web_logs"
LOG_FILE = LOG_DIR / "tunnel.log"
DEFAULT_PORT = 8000
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
BANNER = "=" * 68


def log(message: str = "") -> None:
    print(message, flush=True)


def env_get(name: str, default: str = "") -> str:
    path = ROOT / "web.env"
    try:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return default


def local_port() -> int:
    value = os.environ.get("WEB_PORT") or env_get("WEB_PORT") or str(DEFAULT_PORT)
    try:
        return int(value)
    except ValueError:
        return DEFAULT_PORT


def local_health(port: int, timeout: float = 2.0) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as response:
            import json

            return json.loads(response.read().decode("utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return None


def ensure_local_server(port: int) -> bool:
    health = local_health(port)
    if health:
        log(f"[ok] local panel is running on http://127.0.0.1:{port}")
        return True

    log(f"[..] local panel is not responding on port {port}; starting run_web_local.py")
    python = (
        ROOT / ".venv" / "Scripts" / "python.exe"
        if os.name == "nt"
        else ROOT / ".venv" / "bin" / "python"
    )
    if not python.exists():
        python = Path(sys.executable)
    spawn = {
        "cwd": str(ROOT),
    }
    if os.name == "nt":
        spawn["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.Popen(
            [str(python), str(ROOT / "run_web_local.py")],
            **spawn,
        )
    except Exception as exc:  # noqa: BLE001
        log(f"[x] could not start the local panel: {exc}")
        return False

    for _ in range(30):
        time.sleep(1)
        if local_health(port):
            log(f"[ok] local panel started on http://127.0.0.1:{port}")
            return True
    log(f"[x] panel did not answer on port {port}; check run_web_local.log")
    return False


def _cloudflared_name() -> str:
    return "cloudflared.exe" if os.name == "nt" else "cloudflared"


def find_cloudflared() -> Path | None:
    name = _cloudflared_name()
    candidates = [
        Path(os.environ["CLOUDFLARED"]) if os.environ.get("CLOUDFLARED") else None,
        ROOT / "bin" / name,
        ROOT.parent / "xnflive_bot" / "bin" / name,
        Path(shutil.which("cloudflared") or ""),
    ]
    for candidate in candidates:
        if candidate and candidate.is_file():
            return candidate
    return None


def download_cloudflared() -> Path | None:
    """Fetch the official cloudflared build into protect-web/bin if missing."""
    target = ROOT / "bin" / _cloudflared_name()
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        asset = "cloudflared-windows-amd64.exe"
    elif sys.platform == "darwin":
        asset = "cloudflared-darwin-amd64.tgz"
    else:
        asset = "cloudflared-linux-amd64"
    url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/{asset}"
    log(f"[..] downloading cloudflared from {url}")
    try:
        with urllib.request.urlopen(url, timeout=120) as response, open(target, "wb") as handle:
            shutil.copyfileobj(response, handle)
        log(f"[ok] cloudflared saved to {target}")
        return target
    except Exception as exc:  # noqa: BLE001
        log(f"[x] download failed: {type(exc).__name__}: {exc}")
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def reader(stream, lines: "queue.Queue[str | None]") -> None:
    try:
        for line in iter(stream.readline, ""):
            lines.put(line.rstrip("\r\n"))
    finally:
        lines.put(None)


def wait_for_url(exe: Path, port: int) -> tuple[str, subprocess.Popen, "queue.Queue[str | None]"]:
    cmd = [
        str(exe),
        "tunnel",
        "--url",
        f"http://127.0.0.1:{port}",
        "--no-autoupdate",
        "--loglevel",
        "info",
    ]
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
    proc = subprocess.Popen(
        cmd,
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=flags,
    )
    lines: "queue.Queue[str | None]" = queue.Queue()
    threading.Thread(target=reader, args=(proc.stdout, lines), daemon=True).start()

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        LOG_FILE.write_text("", encoding="utf-8")
    except OSError:
        pass

    public_url = ""
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            line = lines.get(timeout=0.5)
        except queue.Empty:
            if proc.poll() is not None:
                break
            continue
        if line is None:
            break
        log(f"[cf] {line}")
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass
        match = URL_RE.search(line)
        if match:
            public_url = match.group(0)
            break
        if "failed to" in line.lower() or "error" in line.lower():
            log(f"[!] cloudflared: {line}")

    return public_url, proc, lines


def main() -> int:
    os.system("")  # enable ANSI colours on Windows terminals
    log(BANNER)
    log("  XNF LIVE  ·  temporary public tunnel")
    log(BANNER)

    port = local_port()
    if not ensure_local_server(port):
        return 1

    exe = find_cloudflared()
    if exe is None:
        log("[..] cloudflared not found, installing for Windows")
        exe = download_cloudflared()
        if exe is None:
            log("[x] cloudflared is required. Download it from https://github.com/cloudflare/cloudflared/releases")
            return 1
    log(f"[ok] cloudflared: {exe}")

    public_url = ""
    proc: subprocess.Popen | None = None
    lines: "queue.Queue[str | None]" = queue.Queue()
    try:
        public_url, proc, lines = wait_for_url(exe, port)
        if not public_url:
            log("[x] Cloudflare did not return a tunnel URL.")
            log("    Check the cloudflared lines above. A common fix is a different network or")
            log("    running again (Cloudflare Quick Tunnels sometimes rate-limit).")
            return 1

        log(BANNER)
        log(f"  PUBLIC URL : {public_url}")
        log(f"  LOCAL      : http://127.0.0.1:{port}")
        log(f"  health     : {public_url}/health")
        log(BANNER)
        log("  Share the PUBLIC URL. Press Ctrl+C to stop the tunnel.")
        log("")

        # Keep streaming status lines until Ctrl+C or cloudflared exits.
        while True:
            try:
                line = lines.get(timeout=1.0)
            except queue.Empty:
                if proc.poll() is not None:
                    break
                continue
            if line is None:
                break
            log(f"[cf] {line}")
            try:
                with open(LOG_FILE, "a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            except OSError:
                pass
    except KeyboardInterrupt:
        log("\n[..] Ctrl+C received — closing the tunnel")
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=6)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        if public_url:
            log("[ok] tunnel closed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
