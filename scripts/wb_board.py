#!/usr/bin/env python3
"""白板檔案讀寫共用工具：原子寫入 + 拓撲重建（規則與 server.rebuild_topology 一致）。"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE = Path(Path(__file__).resolve().parent.parent)
DATA = BASE / "data"
STATE_FILE = DATA / "board_state.json"
TOPO_FILE = DATA / "board_topology.json"

SECTION_MIN_W = 520
SECTION_MIN_H = 360
TZ = timezone(timedelta(hours=8))


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json_atomic(path: Path, data: Any) -> None:
    """暫存檔 + os.replace() 原子寫入，避免伺服端讀到半檔。"""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def rebuild_topology(state: Dict[str, Any], selected_ids: List[str]) -> Dict[str, Any]:
    """重建語意拓撲檔；元素欄位規則與 server.rebuild_topology 保持一致。"""
    from elements import STICKY_COLORS, container_text_map

    elements = [el for el in state.get("elements", []) if not el.get("isDeleted")]
    texts = container_text_map(elements)
    sections: List[Dict[str, Any]] = []
    nodes: List[Dict[str, Any]] = []
    connections: List[Dict[str, Any]] = []

    for el in elements:
        el_type = el.get("type")
        el_id = el.get("id")
        if el_type in ("rectangle", "diamond", "ellipse"):
            label = texts.get(el_id, "")
            width = float(el.get("width") or 0)
            height = float(el.get("height") or 0)
            if el_type == "rectangle" and width >= SECTION_MIN_W and height >= SECTION_MIN_H:
                sections.append(
                    {
                        "id": el_id,
                        "title": label or "未命名分區",
                        "bounds": [
                            round(float(el.get("x") or 0)),
                            round(float(el.get("y") or 0)),
                            round(width),
                            round(height),
                        ],
                    }
                )
            else:
                kind = "sticky_note" if el.get("backgroundColor") in STICKY_COLORS else el_type
                nodes.append(
                    {
                        "id": el_id,
                        "type": kind,
                        "text": label,
                        "x": round(float(el.get("x") or 0)),
                        "y": round(float(el.get("y") or 0)),
                        "w": round(width),
                        "h": round(height),
                    }
                )
        elif el_type == "text" and not el.get("containerId"):
            nodes.append(
                {
                    "id": el_id,
                    "type": "text",
                    "text": el.get("text", ""),
                    "x": round(float(el.get("x") or 0)),
                    "y": round(float(el.get("y") or 0)),
                }
            )
        elif el_type in ("arrow", "line"):
            connections.append(
                {
                    "id": el_id,
                    "from": (el.get("startBinding") or {}).get("elementId"),
                    "to": (el.get("endBinding") or {}).get("elementId"),
                    "label": texts.get(el_id, ""),
                }
            )

    return {
        "updated_at": now_iso(),
        "revision": state.get("revision"),
        "selected_ids": selected_ids,
        "sections": sections,
        "nodes": nodes,
        "connections": connections,
    }
