"""Persistent runtime state for the nested data/ knowledge base."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from wiki_engine import DATA_ROOT

STATE_PATH = DATA_ROOT / "state.json"
DEFAULT_STATE: dict[str, Any] = {"ingest_count": 0}


def load_state() -> dict[str, Any]:
    if not STATE_PATH.is_file():
        return dict(DEFAULT_STATE)
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return dict(DEFAULT_STATE)
    if not isinstance(data, dict):
        return dict(DEFAULT_STATE)
    out = dict(DEFAULT_STATE)
    out.update(data)
    try:
        out["ingest_count"] = int(out.get("ingest_count") or 0)
    except (TypeError, ValueError):
        out["ingest_count"] = 0
    return out


def save_state(state: dict[str, Any]) -> None:
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(
        json.dumps(state, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def record_ingest_success() -> dict[str, Any]:
    """Increment ingest counter. Returns state plus whether maintain should run."""
    state = load_state()
    state["ingest_count"] = int(state.get("ingest_count") or 0) + 1
    save_state(state)
    count = state["ingest_count"]
    return {
        "ingest_count": count,
        "run_maintain": count > 0 and count % 10 == 0,
    }
