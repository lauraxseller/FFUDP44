"""Start the Guild Glory Shop UI runtime (Node).

The shop is a TanStack Start app with Supabase server functions, so it runs
on its own small Node server. ``web_server.py`` proxies every page request to
it and starts it automatically; this file is what that supervisor launches.

Run it by hand only while debugging the UI:

    python run_webapp.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WEBAPP = ROOT / "webapp"
ENTRY = WEBAPP / ".output" / "server" / "index.mjs"


def load_env(path: Path) -> None:
    """Load webapp/.env without overriding variables already in the process."""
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


def main() -> int:
    if not ENTRY.exists():
        print(
            f"[webapp] build missing: {ENTRY}\n"
            "         Run: cd webapp && pnpm install --allow-build=esbuild && "
            "NITRO_PRESET=node_server pnpm build",
            flush=True,
        )
        return 2

    node = shutil.which("node") or shutil.which("nodejs")
    if not node:
        print(
            "[webapp] Node.js 20+ is required for the Guild Glory Shop UI. "
            "Install it and restart the panel.",
            flush=True,
        )
        return 2

    load_env(WEBAPP / ".env")
    os.environ.setdefault("NODE_ENV", "production")
    os.environ.setdefault("HOST", "127.0.0.1")
    os.environ.setdefault("PORT", os.environ.get("WEBAPP_PORT", "3100"))

    os.chdir(WEBAPP)
    # subprocess instead of os.execvpe: on Windows a Node path containing
    # spaces (e.g. "C:\Program Files\nodejs\node.EXE") gets split by execvpe.
    try:
        return subprocess.call([node, str(ENTRY)], env=os.environ)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
