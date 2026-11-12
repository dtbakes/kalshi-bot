"""Small facts worth remembering between runs, kept in output/state.json: for example how
many sportsbook-odds credits were left the last time the odds feed answered."""

from __future__ import annotations

import json
import os
from pathlib import Path


def load(out_dir: Path) -> dict:
    try:
        data = json.loads((out_dir / "state.json").read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def update(out_dir: Path, **values) -> dict:
    """Merge `values` into the saved state and return the result."""
    state = {**load(out_dir), **values}
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / "state.json.tmp"
    tmp.write_text(json.dumps(state, indent=1))
    os.replace(tmp, out_dir / "state.json")
    return state
