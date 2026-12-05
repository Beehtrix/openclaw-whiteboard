"""以 spec 檔套用白板變更（AI 端的唯一寫入通道）。

設計目的：讓 AI 完全不必手寫 Excalidraw 裸 JSON（欄位易缺、seed 會跑掉、
文字會脫框），只要描述「要做什麼」即可。

用法：
    venv/bin/python scripts/apply_board.py --spec path/to/spec.json [--dry-run]
    venv/bin/python scripts/apply_board.py --query          # 唯讀：畫布摘要
    venv/bin/python scripts/apply_board.py --query-text     # 唯讀：純文字摘要

spec 格式：
{
  "revision_base": 12,            // 選填；若與目前 revision 不符則中止（樂觀鎖）
  "operations": [
    {"op": "section", "id": "sec1", "title": "分區名",
     "x": 400, "y": 80, "width": 600, "height": 400},
    {"op": "sticky",  "id": "st1", "text": "便利貼內容",
     "x": 430, "y": 150, "width": 180, "height": 120, "color": "#fff3bf"},
    {"op": "box",     "id": "b1", "text": "方塊文字",
     "x": 100, "y": 100, "width": 220, "height": 100,
     "background_color": "#a5d8ff", "stroke_color": "#1971c2", "font_size": 16},
    {"op": "arrow",   "id": "ar1", "from": "st1", "to": "st2",
     "x": 610, "y": 210, "width": 120, "height": 0},
    {"op": "todo",    "id": "td1", "title": "今日待辦",
     "x": 100, "y": 400, "width": 280,
     "items": ["買牛奶", {"text": "寫報告", "done": true}]},
    {"op": "code",    "id": "cd1", "code": "print('hi')\n",
     "x": 500, "y": 400},
    {"op": "update",  "id": "st1", "text": "改後文字", "x": 430, "y": 260},
    {"op": "highlight", "id": "st1_text"},
    {"op": "comment", "id": "cmt1", "title": "標題", "body": "內容",
     "element_id": "st1"},
    {"op": "delete",  "id": "old_sticky_1"}
  ]
}

以 element id 為準做 upsert：同 id 已存在就替換，不會產生重複元素。
既有元素一律保留，絕不清空整張白板。

op 語意
------
建立類（section/sticky/box/arrow/todo/code）：以 id upsert。
update：就地更新**既有**元素，不重建。支援 text / x / y / width / height /
  background_color / stroke_color / opacity / font_size；
  "group": true 時同群組元素跟著位移。對容器（sticky/box）改 text 會自動
  找到綁定文字並重算換行與版面（fit_bound_text）。
highlight：替既有**文字元素**加一條螢光筆高亮（與前端「高亮選取文字」同一
  規格：透明邊框 + #ffd43b + opacity 45），並排到目標文字之前以確保疊序正確。
comment：建立討論 thread（寫入 discussions.json，不動畫布元素、不 bump revision）。
delete：刪除指定 id。

寫入路徑與伺服器完全相同（boardio.write_state）：
- 取得跨行程 flock，於鎖內完成「讀取 → 比對 revision_base → 寫入」，
  因此 AI 端與白板服務端不會互相覆蓋（修掉 TOCTOU）。
- revision 的量測基準與伺服器一致（皆為 boardio 的對外 revision）。
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

import blocks  # noqa: E402
import boardio  # noqa: E402
import discussions  # noqa: E402
from elements import (  # noqa: E402
    arrow,
    bind_arrow,
    container_text_map,
    fit_bound_text,
    make_box_with_text,
    make_id,
    make_section,
    make_sticky,
    measure_text,
    stable_seed,
)


import server  # noqa: E402

HIGHLIGHT_COLOR = "#ffd43b"
HIGHLIGHT_OPACITY = 45


def _num(op: Dict[str, Any], key: str, default: float = 0.0) -> float:
    try:
        return float(op.get(key, default))
    except (TypeError, ValueError):
        return default


def _now_ms() -> float:
    return time.time() * 1000.0


def _bump(el: Dict[str, Any]) -> Dict[str, Any]:
    """遞增版本並更新時間戳（讓元素級合併判定新者勝）。"""
    version = int(el.get("version") or 1) + 1
    el["version"] = version
    el["updated"] = _now_ms()
    el["versionNonce"] = stable_seed(el.get("id") or "", "v%d" % version)
    return el


def _live_index(elements: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {
        el["id"]: el
        for el in elements
        if el.get("id") and not el.get("isDeleted")
    }


def _find_bound_text(
    container: Dict[str, Any], elements: Iterable[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """找出容器綁定的文字元素。"""
    cid = container.get("id")
    for el in elements:
        if el.get("type") == "text" and el.get("containerId") == cid:
            return el
    bound_ids = {
        b.get("id")
        for b in (container.get("boundElements") or [])
        if b.get("type") == "text"
    }
    for el in elements:
        if el.get("id") in bound_ids:
            return el
    return None


def _apply_update(
    op: Dict[str, Any],
    base: Dict[str, Any],
    elements: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """就地更新既有元素；回傳受影響的元素清單（目標 + 綁定文字 + 群組）。"""
    new = copy.deepcopy(base)
    touched: List[Dict[str, Any]] = []
    old_x = float(base.get("x") or 0)
    old_y = float(base.get("y") or 0)

    if "x" in op:
        new["x"] = _num(op, "x", old_x)
    if "y" in op:
        new["y"] = _num(op, "y", old_y)
    if "width" in op:
        new["width"] = _num(op, "width", float(base.get("width") or 0))
    if "height" in op:
        new["height"] = _num(op, "height", float(base.get("height") or 0))
    if "background_color" in op:
        new["backgroundColor"] = op["background_color"]
    if "stroke_color" in op:
        new["strokeColor"] = op["stroke_color"]
    if "opacity" in op:
        new["opacity"] = int(_num(op, "opacity", float(base.get("opacity") or 100)))
    if "font_size" in op:
        new["fontSize"] = int(_num(op, "font_size", float(base.get("fontSize") or 16)))

    if "text" in op:
        content = str(op.get("text") or "")
        if new.get("type") == "text":
            label = new
        else:
            src = _find_bound_text(new, elements)
            label = copy.deepcopy(src) if src else None
        if label is None:
            raise SystemExit("update 指定了 text，但元素沒有可更新的文字: " + str(base.get("id")))
        label["originalText"] = content
        font_size = int(label.get("fontSize") or 16)
        if "font_size" in op:
            font_size = int(_num(op, "font_size", font_size))
            label["fontSize"] = font_size
            new["fontSize"] = font_size
        if label is new:
            # 獨立文字元素：依既有寬度換行並重算高度
            max_w = float(new.get("width") or 0) or 100.0
            _, text_h, wrapped = measure_text(content, font_size, max_w)
            new["text"] = wrapped
            new["height"] = text_h
        else:
            # 容器：重算綁定文字的換行與位置，必要時撐開容器
            fit_bound_text(new, label)
            touched.append(label)

    if op.get("group"):
        dx = float(new.get("x") or 0) - old_x
        dy = float(new.get("y") or 0) - old_y
        gids = set(base.get("groupIds") or [])
        if gids and (dx or dy):
            for el in elements:
                if el.get("id") == base.get("id"):
                    continue
                if gids & set(el.get("groupIds") or []):
                    member = copy.deepcopy(el)
                    member["x"] = float(el.get("x") or 0) + dx
                    member["y"] = float(el.get("y") or 0) + dy
                    touched.append(_bump(member))

    _bump(new)
    touched.insert(0, new)
    return touched


def _make_highlight(
    op: Dict[str, Any], target: Dict[str, Any]
) -> Dict[str, Any]:
    """建立螢光筆高亮矩形（規格與前端「高亮選取文字」一致）。"""
    hl_id = op.get("highlight_id") or make_id("hl", target["id"])
    return {
        "id": hl_id,
        "type": "rectangle",
        "x": float(target.get("x") or 0) - 3,
        "y": float(target.get("y") or 0) - 2,
        "width": float(target.get("width") or 0) + 6,
        "height": float(target.get("height") or 0) + 4,
        "angle": 0,
        "strokeColor": "transparent",
        "backgroundColor": HIGHLIGHT_COLOR,
        "fillStyle": "solid",
        "strokeWidth": 1,
        "strokeStyle": "solid",
        "roughness": 0,
        "opacity": HIGHLIGHT_OPACITY,
        "groupIds": [],
        "frameId": None,
        "roundness": None,
        "seed": stable_seed(hl_id),
        "version": 1,
        "versionNonce": stable_seed(hl_id, "nonce"),
        "isDeleted": False,
        "updated": _now_ms(),
        "link": None,
        "locked": False,
        "boundElements": [],
        "scale": [1, 1],
        "customData": {"kind": "highlight", "target": target["id"]},
    }


def _reorder_highlights(elements: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把高亮矩形排到其目標文字之前。

    Excalidraw 以陣列順序決定繪製疊序；高亮必須在文字「後面」，
    否則半透明黃色會蓋在文字上。
    """
    highlights = [
        el
        for el in elements
        if (el.get("customData") or {}).get("kind") == "highlight"
    ]
    if not highlights:
        return elements
    out = list(elements)
    for hl in highlights:
        hl_id = hl.get("id")
        try:
            hi = next(i for i, el in enumerate(out) if el.get("id") == hl_id)
        except StopIteration:
            continue
        out.pop(hi)
        target_id = (hl.get("customData") or {}).get("target")
        ti = None
        for i, el in enumerate(out):
            if el.get("id") == target_id:
                ti = i
                break
        if ti is None:
            out.insert(hi, hl)
        else:
            out.insert(ti, hl)
    return out


def build_elements(
    ops: List[Dict[str, Any]],
    existing: Dict[str, Dict[str, Any]],
    current_elements: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    created: Dict[str, Dict[str, Any]] = {}

    for op in ops:
        kind = (op.get("op") or "").lower()
        el_id = op.get("id")
        if not el_id:
            raise SystemExit("每個 operation 都必須有 id")

        if kind == "section":
            elements = make_section(
                el_id, el_id + "_title",
                _num(op, "x"), _num(op, "y"),
                _num(op, "width", 600), _num(op, "height", 400),
                op.get("title", "未命名分區"),
            )
        elif kind == "sticky":
            elements = make_sticky(
                el_id, el_id + "_text",
                _num(op, "x"), _num(op, "y"),
                _num(op, "width", 180), _num(op, "height", 120),
                op.get("text", ""), op.get("color", "#fff3bf"),
                int(_num(op, "font_size", 16)),
            )
        elif kind == "box":
            elements = make_box_with_text(
                el_id, el_id + "_text",
                _num(op, "x"), _num(op, "y"),
                _num(op, "width", 220), _num(op, "height", 100),
                op.get("text", ""),
                op.get("background_color", "transparent"),
                op.get("stroke_color", "#1e1e1e"),
                int(_num(op, "font_size", 16)),
            )
        elif kind == "arrow":
            start = created.get(op.get("from"))
            end = created.get(op.get("to"))
            el = arrow(
                el_id, _num(op, "x"), _num(op, "y"),
                _num(op, "width"), _num(op, "height"),
                start.get("id") if start else op.get("from"),
                end.get("id") if end else op.get("to"),
            )
            if start and end:
                bind_arrow(el, start, end)
            elements = [el]
        elif kind == "todo":
            # 待辦清單：勾選框造型取自 Excalidraw Libraries 的 html-input-elements
            elements = blocks.make_todo_list(
                el_id,
                op.get("items") or [],
                _num(op, "x"), _num(op, "y"),
                _num(op, "width", 280),
                op.get("title") or None,
            )
        elif kind == "code":
            # 程式碼區塊：外框造型取自 Excalidraw Libraries 的 code-essentials
            elements = blocks.make_code_block(
                el_id,
                op.get("code", ""),
                _num(op, "x"), _num(op, "y"),
                _num(op, "width"),
                bool(op.get("show_line_numbers", True)),
            )
        elif kind == "update":
            base = existing.get(el_id)
            if base is None:
                raise SystemExit(
                    "update 找不到既有元素: %s（先用 --query 確認 id）" % el_id
                )
            elements = _apply_update(op, base, current_elements)
        elif kind == "highlight":
            target = existing.get(el_id)
            if target is None:
                raise SystemExit(
                    "highlight 找不到既有元素: %s（先用 --query 確認 id）" % el_id
                )
            if target.get("type") != "text":
                raise SystemExit("highlight 目標必須是文字元素: " + str(el_id))
            elements = [_make_highlight(op, target)]
        elif kind in ("delete", "comment"):
            # delete 在 _merge 階段處理；comment 不產生畫布元素
            elements = []
        else:
            raise SystemExit("不支援的 op: " + str(kind))

        for el in elements:
            created[el["id"]] = el

    return list(created.values())


def build_summary(elements: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """畫布元素摘要（給 AI 讀，省 token）。

    容器（sticky/box）的文字由其綁定的文字子元素代表，
    因此子元素不單獨列出，只在容器上顯示文字，避免重複。
    """
    live = [el for el in elements if not el.get("isDeleted")]
    ctext = container_text_map(live)
    out: List[Dict[str, Any]] = []
    for el in live:
        if el.get("type") == "text" and el.get("containerId"):
            continue
        item: Dict[str, Any] = {
            "id": el.get("id"),
            "type": el.get("type"),
            "x": round(float(el.get("x") or 0), 1),
            "y": round(float(el.get("y") or 0), 1),
            "w": round(float(el.get("width") or 0), 1),
            "h": round(float(el.get("height") or 0), 1),
        }
        text = ctext.get(el.get("id")) or el.get("originalText") or el.get("text") or ""
        if text:
            text = text.replace(chr(10), " / ")
            item["text"] = text if len(text) <= 60 else text[:60] + "…"
        kind = (el.get("customData") or {}).get("kind")
        if kind:
            item["kind"] = kind
        if el.get("groupIds"):
            item["groups"] = list(el.get("groupIds") or [])
        out.append(item)
    return out


def _summary_text(summary: List[Dict[str, Any]]) -> str:
    lines = []
    for it in summary:
        parts = [
            "%s [%s]" % (it.get("id"), it.get("type")),
            "@(%s,%s)" % (it.get("x"), it.get("y")),
            "%sx%s" % (it.get("w"), it.get("h")),
        ]
        if it.get("text"):
            parts.append('"%s"' % it.get("text"))
        if it.get("kind"):
            parts.append("kind=%s" % it.get("kind"))
        lines.append(" ".join(parts))
    return chr(10).join(lines)


def query_board(as_text: bool = False) -> Dict[str, Any]:
    """唯讀：回傳畫布摘要（不寫入、不 bump revision）。"""
    state = boardio.read_state(server.BOARD_STATE_FILE)
    summary = build_summary(state["elements"])
    if as_text:
        return {
            "revision": int(state["revision"]),
            "count": len(summary),
            "text": _summary_text(summary),
        }
    return {
        "revision": int(state["revision"]),
        "count": len(summary),
        "elements": summary,
    }


def apply_spec(spec: Dict[str, Any], dry_run: bool = False) -> Dict[str, Any]:
    ops = spec.get("operations") or []
    state_path = server.BOARD_STATE_FILE
    current = boardio.read_state(state_path)
    current_revision = int(current["revision"])
    current_elements = list(current["elements"])
    existing = _live_index(current_elements)

    base = spec.get("revision_base")
    if base is not None and int(base) != current_revision:
        raise SystemExit(
            "revision 不符：目前 %s，spec 寫 %s。請重新讀取 board_topology.json 後再產生 spec。"
            % (current_revision, base)
        )

    new_elements = build_elements(ops, existing, current_elements)

    delete_ids = {op["id"] for op in ops if (op.get("op") or "").lower() == "delete"}
    replaced_ids = {el["id"] for el in new_elements}

    def _merge(
        existing_list: List[Dict[str, Any]], _current: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        kept = [
            el
            for el in existing_list
            if el.get("id") not in delete_ids and el.get("id") not in replaced_ids
        ]
        return _reorder_highlights(kept + new_elements)

    if dry_run:
        preview = boardio.normalize_elements(_merge(list(current["elements"]), current))
        return {
            "revision_before": current_revision,
            "revision_after": current_revision + 1,
            "elements_before": len(current["elements"]),
            "elements_after": len(preview),
            "added_ids": sorted(replaced_ids),
            "deleted_ids": sorted(delete_ids),
            "dry_run": True,
        }

    # 跨行程鎖內完成「讀取 → 比對 → 寫入」（與伺服器同一段程式碼）
    new_state = boardio.write_state(
        base_revision=base,
        merge=_merge,
        path=state_path,
    )

    server.rebuild_topology(new_state, [])
    server.take_snapshot()

    # 討論 thread 在寫入成功後才建立（避免 revision 中止時留下副作用）
    created_threads: List[str] = []
    for op in ops:
        if (op.get("op") or "").lower() != "comment":
            continue
        thread = discussions.create_thread(
            title=str(op.get("title") or ""),
            body=str(op.get("body") or ""),
            author=str(op.get("author") or "AI"),
            element_id=op.get("element_id"),
            x=_num(op, "x"),
            y=_num(op, "y"),
        )
        created_threads.append(str(thread.get("id")))

    return {
        "revision_before": current_revision,
        "revision_after": int(new_state["revision"]),
        "elements_before": len(current["elements"]),
        "elements_after": len(new_state["elements"]),
        "added_ids": sorted(replaced_ids),
        "deleted_ids": sorted(delete_ids),
        "comments_created": created_threads,
        "dry_run": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="套用白板變更 spec")
    parser.add_argument("--spec", help="spec JSON 檔路徑")
    parser.add_argument("--dry-run", action="store_true", help="只預覽不寫入")
    parser.add_argument("--query", action="store_true", help="唯讀：輸出畫布元素摘要")
    parser.add_argument("--query-text", action="store_true", help="唯讀：輸出純文字摘要")
    args = parser.parse_args()

    if args.query or args.query_text:
        result = query_board(as_text=args.query_text and not args.query)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if not args.spec:
        raise SystemExit("需要 --spec，或使用 --query 進行唯讀查詢")

    spec_path = Path(args.spec)
    if not spec_path.exists():
        raise SystemExit("找不到 spec 檔: " + str(spec_path))
    spec = json.loads(spec_path.read_text(encoding="utf-8"))

    result = apply_spec(spec, dry_run=args.dry_run)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
