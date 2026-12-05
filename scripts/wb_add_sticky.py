#!/usr/bin/env python3
"""在白板新增一張便利貼（使用 elements.py 產生器，revision +1，原子寫入）。

用法：wb_add_sticky.py "<便利貼文字>" [x] [y] [色碼]
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(Path(__file__).resolve().parent.parent)))
sys.path.insert(0, str(Path(Path(__file__).resolve().parent.parent) / "scripts"))

import boardio  # noqa: E402
from elements import STICKY_COLORS, make_id, make_sticky, normalize_elements  # noqa: E402
from wb_board import (  # noqa: E402
    STATE_FILE,
    TOPO_FILE,
    now_iso,
    read_json,
    rebuild_topology,
    write_json_atomic,
)

W, H = 240, 130


def occupied(elements):
    return [
        (e["x"], e["y"], e["x"] + e["width"], e["y"] + e["height"])
        for e in elements
        if e.get("type") in ("rectangle", "diamond", "ellipse") and not e.get("isDeleted")
    ]


def place(elements):
    """避開既有元素：優先既有物件下方（+100）或右側（+120）。"""
    rects = occupied(elements)
    candidates = []
    for e in elements:
        if e.get("type") not in ("rectangle", "diamond", "ellipse") or e.get("isDeleted"):
            continue
        candidates.append((e["x"], e["y"] + e["height"] + 100))
        candidates.append((e["x"] + e["width"] + 120, e["y"]))
    candidates.append((120, 620))
    for x, y in candidates:
        if x < 0 or y < 0:
            continue
        if any(not (x + W <= r[0] or x >= r[2] or y + H <= r[1] or y >= r[3]) for r in rects):
            continue
        return float(x), float(y)
    return 120.0, 620.0


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: wb_add_sticky.py <text> [x] [y] [color]")
        return 1
    text = sys.argv[1]
    color = sys.argv[4] if len(sys.argv) > 4 else STICKY_COLORS[0]

    topo = read_json(TOPO_FILE, {})
    current = boardio.read_state(STATE_FILE)
    elements = current["elements"]
    existing_ids = {el.get("id") for el in elements}

    if len(sys.argv) > 3:
        x, y = float(sys.argv[2]), float(sys.argv[3])
    else:
        x, y = place(elements)

    sticky_id = make_id("sticky", text)
    if sticky_id in existing_ids:
        bump = 2
        while make_id("sticky", text, bump) in existing_ids:
            bump += 1
        sticky_id = make_id("sticky", text, bump)
    text_id = make_id("sticky_text", sticky_id)

    new_elements = make_sticky(sticky_id, text_id, x, y, W, H, text, color=color)

    # 寫入一律走 boardio：跨行程 flock + 同步更新 elements_hash。
    # 直接改檔不會取得鎖、也不會更新 elements_hash → 被判定為「未經流程的改檔」
    # → 對外 revision +1 → 對所有用戶端製造假衝突。
    def _merge(existing, _current):
        return list(existing) + list(new_elements)

    try:
        state = boardio.write_state(
            base_revision=int(current["revision"]),
            merge=_merge,
            path=STATE_FILE,
        )
    except boardio.RevisionConflict as exc:
        print("REVISION_CONFLICT current=%s（請重新執行）" % exc.current_revision)
        return 1

    topology = rebuild_topology(state, topo.get("selected_ids") or [])
    write_json_atomic(TOPO_FILE, topology)

    print("REVISION", state["revision"])
    print("STICKY", sticky_id, text_id, "x=%.0f y=%.0f" % (x, y), "color", color)
    print("TOTAL_ELEMENTS", len(state["elements"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
