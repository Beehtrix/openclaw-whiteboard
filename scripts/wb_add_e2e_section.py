#!/usr/bin/env python3
"""建立「端到端驗收」分區框 + 3 張便利貼（測試節點A/B/C）。

規範（whiteboard-collab SKILL.md）：
1. 先讀 board_topology.json 與 board_state.json，既有元素全部保留。
2. 新元素一律用 elements.py 產生器建構。
3. 寫回 board_state.json 時 revision +1，暫存檔 + os.replace() 原子寫入。
4. 同步重建 board_topology.json（規則與 server.rebuild_topology 一致）。
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path(Path(__file__).resolve().parent.parent)
sys.path.insert(0, str(BASE))

import boardio  # noqa: E402
from elements import (  # noqa: E402
    STICKY_COLORS,
    container_text_map,
    grid_positions,
    make_id,
    make_section,
    make_sticky,
    normalize_elements,
)

DATA = BASE / "data"
STATE_FILE = DATA / "board_state.json"
TOPO_FILE = DATA / "board_topology.json"

SECTION_MIN_W = 520
SECTION_MIN_H = 360
TZ = timezone(timedelta(hours=8))


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json_atomic(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def rebuild_topology(state, selected_ids):
    elements = [el for el in state.get("elements", []) if not el.get("isDeleted")]
    texts = container_text_map(elements)
    sections, nodes, connections = [], [], []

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


def main() -> int:
    state = read_json(STATE_FILE, {})
    topo = read_json(TOPO_FILE, {})
    elements = normalize_elements(state.get("elements") or [])
    existing = {el.get("id") for el in elements}

    # 版面：置於既有 welcome_box 右側（x + width + 120 = 580），避免重疊
    sec_x, sec_y, sec_w, sec_h = 580, 120, 600, 420
    sec_id = make_id("section", "e2e-acceptance")
    ttl_id = make_id("section_title", "e2e-acceptance")

    new_elements = list(make_section(sec_id, ttl_id, sec_x, sec_y, sec_w, sec_h, "端到端驗收"))

    # 分區內 2 欄網格排入 3 張便利貼
    cell_w, cell_h = 240, 130
    positions = grid_positions(sec_x + 40, sec_y + 80, 2, 2, cell_w, cell_h, 24, 24)
    specs = [
        ("A", "測試節點A", "#fff3bf"),
        ("B", "測試節點B", "#b2f2bb"),
        ("C", "測試節點C", "#d0bfff"),
    ]
    for (tag, content, color), (px, py) in zip(specs, positions):
        sid = make_id("sticky", "e2e-acceptance", tag)
        tid = make_id("sticky_text", "e2e-acceptance", tag)
        if sid in existing:
            continue
        new_elements.extend(make_sticky(sid, tid, px, py, cell_w, cell_h, content, color=color))

    # 寫入一律走 boardio：跨行程 flock + 同步更新 elements_hash。
    # 直接改檔不會取得鎖、也不會更新 elements_hash → 被判定為「未經流程的改檔」
    # → 對外 revision +1 → 對所有用戶端製造假衝突。
    def _merge(existing_elements, _current):
        return list(existing_elements) + list(new_elements)

    try:
        state = boardio.write_state(
            base_revision=int(boardio.read_state(STATE_FILE)["revision"]),
            merge=_merge,
            path=STATE_FILE,
        )
    except boardio.RevisionConflict as exc:
        print("REVISION_CONFLICT current=%s（請重新執行）" % exc.current_revision)
        return 1

    topology = rebuild_topology(state, topo.get("selected_ids") or [])
    write_json_atomic(TOPO_FILE, topology)

    print("REVISION", state["revision"])
    print("NEW_IDS", ",".join(el["id"] for el in new_elements))
    print("TOTAL_ELEMENTS", len(state["elements"]))
    print("SECTION", sec_id, topo and topology["sections"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
