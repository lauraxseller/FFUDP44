"""Keep the XNF LIVE panel and the Telegram key bot running on this machine.

    .venv\\Scripts\\python.exe run_web_local.py

Both processes are restarted automatically. The bot exits with code 2 when
TELEGRAM_BOT_TOKEN is missing, so it is retried slowly instead of spamming.
"""
from __future__ import annotations

import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RESTART_DELAY = 5
TOKEN_RETRY_DELAY = 60
LOCK_PORT = 47999  # one supervisor only: a second copy exits immediately
_LOCK_SOCK = None

TARGETS = [
    ("web", [sys.executable, str(ROOT / "run_web.py")]),
    ("bot", [sys.executable, str(ROOT / "tg_bot.py")]),
]


def _log(message: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


def _raise_keyboard_interrupt(signum, frame) -> None:  # noqa: ARG001
    raise KeyboardInterrupt


def run_forever() -> None:
    # systemd stops services with SIGTERM; convert it to the same clean
    # shutdown path as Ctrl+C so child processes are terminated properly.
    for name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _raise_keyboard_interrupt)
            except (OSError, ValueError):
                pass

    processes: dict[str, subprocess.Popen] = {}
    next_start = {name: 0.0 for name, _ in TARGETS}
    try:
        while True:
            now = time.time()
            for name, command in TARGETS:
                process = processes.get(name)
                if process is not None and process.poll() is None:
                    continue
                if process is not None:
                    code = process.returncode
                    processes.pop(name, None)
                    _log(f"{name} exited ({code}); restarting in "
                         f"{TOKEN_RETRY_DELAY if code == 2 else RESTART_DELAY}s")
                    next_start[name] = now + (TOKEN_RETRY_DELAY if code == 2 else RESTART_DELAY)
                    continue
                if now < next_start[name]:
                    continue
                _log(f"starting {name}")
                processes[name] = subprocess.Popen(command, cwd=str(ROOT))
                next_start[name] = now + RESTART_DELAY
            time.sleep(2)
    except KeyboardInterrupt:
        _log("shutting down")
    finally:
        for name, process in processes.items():
            if process.poll() is None:
                process.terminate()
        for name, process in processes.items():
            try:
                process.wait(timeout=6)
            except Exception:  # noqa: BLE001
                try:
                    process.kill()
                except Exception:
                    pass


def _single_instance() -> bool:
    """Bind a localhost lock port; False means a supervisor is already up."""
    global _LOCK_SOCK
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", LOCK_PORT))
        sock.listen(1)
        _LOCK_SOCK = sock
        return True
    except OSError:
        return False


if __name__ == "__main__":
    if not _single_instance():
        print("[supervisor] already running - exiting this duplicate", flush=True)
        raise SystemExit(0)
    run_forever()
