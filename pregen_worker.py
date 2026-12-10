"""Keeps a pool of pre-generated guest IDs ready (fast launches)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
os.environ.setdefault("PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION", "python")
sys.path.insert(0, str(ROOT / "engine_craft"))
sys.path.insert(0, str(ROOT))

import craft_api  # noqa: E402

if __name__ == "__main__":
    target = int(os.environ.get("PREGEN_TARGET", "10") or 10)
    region = os.environ.get("PREGEN_REGION", "IND") or "IND"
    name = os.environ.get("BOT_NAME_PREFIX", "XNFxMIDX") or "XNFxMIDX"
    print(f"[pregen] service start target={target} region={region}", flush=True)
    craft_api.prefill_forever(target=target, region=region, name=name)
