#!/usr/bin/env python3
"""Shared whiteboard file helpers: atomic writes + topology rebuild.

The element field layout matches ``server.rebuild_topology`` (without the
free-text section title claim pass).
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

BASE = Path(Path(__file__).resolve().parent.parent)
DATA = BASE / "data"
STATE_FILE = DATA / "board_state.json"
TOPO_FILE = DATA / "board_topology.json"

TZ = timezone(timedelta(hours=8))


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json_atomic(path: Path, data: Any) -> None:
    """Atomic write via a temp file + os.replace().

    The server never reads a half-written file.
    """
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def rebuild_topology(state: Dict[str, Any], selected_ids: List[str]) -> Dict[str, Any]:
    """Rebuild the semantic topology file.

    Delegates to ``server.rebuild_topology`` so section titles stay in sync.
    """
    import server
    return server.rebuild_topology(state, selected_ids)
