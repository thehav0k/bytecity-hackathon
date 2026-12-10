"""Sync shared pure-Python Night Watch engine from ../app into ./src/app."""
from __future__ import annotations

from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "app"
DST = Path(__file__).resolve().parent / "src" / "app"


def sync() -> None:
    """Copy pure-Python engine modules into cloudflare/src/app cleanly."""
    if DST.exists():
        shutil.rmtree(DST)
    DST.mkdir(parents=True, exist_ok=True)
    for p in SRC.rglob("*.py"):
        rel = p.relative_to(SRC)
        if rel.parts == ("main.py",):
            continue
        target = DST / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, target)


if __name__ == "__main__":
    sync()
    print(f"Synced {SRC} -> {DST}")
