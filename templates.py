"""範本庫（Module 5）與 Markdown → Excalidraw 元素轉換。

為什麼在後端做：
範本元素必須經過 elements.normalize_elements() 的正規化（綁定文字高度、
lineHeight 比例、baseline 相關欄位）才能正確渲染。若在前端組字串再丟進
場景，會重演「方塊沒有文字」的缺陷。

因此流程是：前端 POST /api/board/template → 後端產生元素 → 前端把元素
併入目前場景 → 走一般同步路徑寫回。

範本座標一律從 (origin_x, origin_y) 起算，元素 id 前綴帶 template id，
避免與既有元素撞 id。
"""
from __future__ import annotations

import itertools
import re
import time
import uuid
from typing import Any, Dict, List

from elements import (
    DEFAULT_FONT_SIZE,
    arrow,
    bind_text,
    make_box_with_text,
    make_section,
    make_sticky,
    rectangle,
    text,
)


_UID_SEQ = itertools.count()


def _uid(prefix: str, *parts: Any) -> str:
    """產生唯一且不與既有元素衝突的 id。

    為什麼需要序號與隨機片段：
    - 只用毫秒時間戳會撞 id —— 同一毫秒內產生的多個元素會拿到**同一個 id**，
      後者覆蓋前者（實測：流程圖 5 個節點只留下 1 個，文字全變成「結束」）。
    - 序號保證同一行程內唯一；隨機片段保證跨行程唯一。
    """
    stamp = int(time.time() * 1000)
    seq = next(_UID_SEQ)
    salt = uuid.uuid4().hex[:4]
    tail = "_".join(str(p) for p in parts if p not in (None, ""))
    return f"{prefix}_{stamp}_{seq}_{salt}" + (f"_{tail}" if tail else "")


TEMPLATES: Dict[str, Dict[str, Any]] = {
    "swot": {
        "name": "SWOT 分析",
        "desc": "四象限：優勢／劣勢／機會／威脅",
        "emoji": "🧭",
    },
    "kanban": {
        "name": "看板 Kanban",
        "desc": "待辦／進行中／待驗收／完成",
        "emoji": "📋",
    },
    "mindmap": {
        "name": "心智圖",
        "desc": "中心主題 + 四個分支",
        "emoji": "🧠",
    },
    "journey": {
        "name": "使用者旅程地圖",
        "desc": "五階段橫向流程",
        "emoji": "🚶",
    },
    "flowchart": {
        "name": "流程圖",
        "desc": "開始 → 步驟 → 判斷 → 結束",
        "emoji": "🔀",
    },
    "architecture": {
        "name": "系統架構圖",
        "desc": "前端／後端／資料層三層",
        "emoji": "🏗",
    },
}

TEMPLATE_IDS = list(TEMPLATES.keys())


def _swot(ox: float, oy: float) -> List[Dict[str, Any]]:
    els: List[Dict[str, Any]] = []
    quads = [
        ("優勢 Strengths", 0, 0, "#b2f2bb"),
        ("劣勢 Weaknesses", 1, 0, "#ffc9c9"),
        ("機會 Opportunities", 0, 1, "#a5d8ff"),
        ("威脅 Threats", 1, 1, "#ffec99"),
    ]
    for title, col, row, color in quads:
        x = ox + col * 560
        y = oy + row * 420
        sid = _uid("tpl_swot_sec")
        tid = _uid("tpl_swot_ttl")
        els.extend(make_section(sid, tid, x, y, 520, 380, title))
        for i in range(3):
            bid = _uid("tpl_swot_sticky")
            nid = _uid("tpl_swot_note")
            els.extend(
                make_sticky(
                    bid, nid, x + 30, y + 70 + i * 96, 460, 80,
                    f"點擊寫入第 {i + 1} 點", color=color,
                )
            )
    return els


def _kanban(ox: float, oy: float) -> List[Dict[str, Any]]:
    els: List[Dict[str, Any]] = []
    cols = [
        ("待辦", "#e9ecef"), ("進行中", "#a5d8ff"),
        ("待驗收", "#ffec99"), ("完成", "#b2f2bb"),
    ]
    for i, (title, color) in enumerate(cols):
        x = ox + i * 340
        sid = _uid("tpl_kb_sec")
        tid = _uid("tpl_kb_ttl")
        els.extend(make_section(sid, tid, x, oy, 300, 520, title))
        for j in range(3):
            bid = _uid("tpl_kb_card")
            nid = _uid("tpl_kb_cardt")
            els.extend(
                make_box_with_text(
                    bid, nid, x + 20, oy + 70 + j * 140, 260, 110,
                    f"卡片 {j + 1}", background_color=color,
                )
            )
    return els


def _mindmap(ox: float, oy: float) -> List[Dict[str, Any]]:
    els: List[Dict[str, Any]] = []
    cid = _uid("tpl_mm_center")
    ctid = _uid("tpl_mm_centert")
    els.extend(make_box_with_text(cid, ctid, ox + 360, oy + 220, 240, 100, "中心主題"))
    branches = ["分支 A", "分支 B", "分支 C", "分支 D"]
    for i, label in enumerate(branches):
        bx = ox + (860 if i % 2 == 0 else 0)
        by = oy + 60 + (i // 2) * 260
        bid = _uid("tpl_mm_branch")
        ntid = _uid("tpl_mm_brancht")
        els.extend(make_box_with_text(bid, ntid, bx, by, 200, 80, label, background_color="#d0bfff"))
        aid = _uid("tpl_mm_arrow")
        if i % 2 == 0:
            els.append(arrow(aid, ox + 600, oy + 270, bx - (ox + 600), by + 40 - (oy + 270),
                             start_element_id=cid, end_element_id=bid))
        else:
            els.append(arrow(aid, ox + 360, oy + 270, bx + 200 - (ox + 360), by + 40 - (oy + 270),
                             start_element_id=cid, end_element_id=bid))
    return els


def _journey(ox: float, oy: float) -> List[Dict[str, Any]]:
    els: List[Dict[str, Any]] = []
    stages = [
        ("認知", "#e9ecef"), ("考慮", "#a5d8ff"), ("購買", "#ffec99"),
        ("使用", "#b2f2bb"), ("推薦", "#d0bfff"),
    ]
    for i, (title, color) in enumerate(stages):
        x = ox + i * 320
        bid = _uid("tpl_jr_stage")
        nid = _uid("tpl_jr_staget")
        els.extend(make_box_with_text(bid, nid, x, oy + 60, 260, 70, title, background_color=color))
        for j in range(2):
            cid = _uid("tpl_jr_card")
            ctid = _uid("tpl_jr_cardt")
            els.extend(
                make_box_with_text(
                    cid, ctid, x, oy + 160 + j * 110, 260, 90,
                    f"情緒 / 行為 {j + 1}", background_color="#ffffff",
                )
            )
        if i < len(stages) - 1:
            els.append(arrow(_uid("tpl_jr_arrow"), x + 260, oy + 95, 60, 0,
                             start_element_id=bid, end_element_id=None))
    return els


def _flowchart(ox: float, oy: float) -> List[Dict[str, Any]]:
    els: List[Dict[str, Any]] = []
    nodes = [
        ("開始", "#b2f2bb", "ellipse"),
        ("步驟 1", "#a5d8ff", "rectangle"),
        ("判斷？", "#ffec99", "diamond"),
        ("步驟 2", "#a5d8ff", "rectangle"),
        ("結束", "#ffc9c9", "ellipse"),
    ]
    ids: List[str] = []
    for i, (label, color, shape) in enumerate(nodes):
        bid = _uid("tpl_fc_node")
        nid = _uid("tpl_fc_nodet")
        if shape == "diamond":
            box = rectangle(bid, ox, oy + i * 170, 240, 110, color, "#1e1e1e")
            box["roundness"] = None
            label_el = text(nid, ox + 20, oy + i * 170 + 30, 200, 50, label, font_size=18)
            bind_text(box, label_el)
            els.extend([box, label_el])
        elif shape == "ellipse":
            # 流程起終節用橢圓（Excalidraw 的 ellipse 類型）
            box = rectangle(bid, ox, oy + i * 170, 240, 110, color, "#1e1e1e")
            box["type"] = "ellipse"
            box["roundness"] = None
            label_el = text(nid, ox + 30, oy + i * 170 + 30, 180, 50, label, font_size=18)
            bind_text(box, label_el)
            els.extend([box, label_el])
        else:
            els.extend(make_box_with_text(bid, nid, ox, oy + i * 170, 240, 110, label,
                                          background_color=color))
        ids.append(bid)
    for i in range(len(ids) - 1):
        els.append(arrow(_uid("tpl_fc_arrow"), ox + 120, oy + i * 170 + 110, 0, 60,
                         start_element_id=ids[i], end_element_id=ids[i + 1]))
    return els


def _architecture(ox: float, oy: float) -> List[Dict[str, Any]]:
    els: List[Dict[str, Any]] = []
    layers = [
        ("前端層", ["Web App", "行動端", "桌面殼"]),
        ("後端層", ["API Gateway", "應用服務", "任務排程"]),
        ("資料層", ["PostgreSQL", "快取", "物件儲存"]),
    ]
    for li, (title, comps) in enumerate(layers):
        y = oy + li * 300
        sid = _uid("tpl_arch_sec")
        tid = _uid("tpl_arch_ttl")
        els.extend(make_section(sid, tid, ox, y, 900, 250, title))
        for ci, comp in enumerate(comps):
            bid = _uid("tpl_arch_box")
            nid = _uid("tpl_arch_boxt")
            els.extend(make_box_with_text(bid, nid, ox + 40 + ci * 280, y + 70, 240, 100, comp))
    for li in range(len(layers) - 1):
        els.append(arrow(_uid("tpl_arch_arrow"), ox + 450, oy + li * 300 + 250, 0, 50))
    return els


_BUILDERS = {
    "swot": _swot,
    "kanban": _kanban,
    "mindmap": _mindmap,
    "journey": _journey,
    "flowchart": _flowchart,
    "architecture": _architecture,
}


def build_template(template_id: str, origin_x: float = 0.0, origin_y: float = 0.0) -> List[Dict[str, Any]]:
    """產生指定範本的元素清單。"""
    builder = _BUILDERS.get(template_id)
    if builder is None:
        raise KeyError(template_id)
    return builder(float(origin_x), float(origin_y))


def template_catalog() -> List[Dict[str, Any]]:
    """範本目錄（給前端範本庫面板）。"""
    return [
        {"id": tid, "name": meta["name"], "desc": meta["desc"], "emoji": meta["emoji"]}
        for tid, meta in TEMPLATES.items()
    ]


_MD_HEADING = re.compile(r"^(#{1,4})\s+(.*)$")
_MD_TODO = re.compile(r"^\s*[-*]\s+\[( |x|X)\]\s+(.*)$")
_MD_BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
_MD_CODE_FENCE = re.compile(r"^\s*```(.*)$")


def markdown_to_elements(
    markdown: str,
    origin_x: float = 0.0,
    origin_y: float = 0.0,
    width: float = 720.0,
) -> List[Dict[str, Any]]:
    """把 Markdown 轉成 Excalidraw 元素。

    支援：
    - # 標題 → 標題文字（字級依層級遞減）
    - - [ ] 待辦 / - [x] 完成 → 方框符號清單（用 [ ] / [x]，避免字型缺字）
    - - 項目 → 項目符號清單
    - ```lang 程式碼區塊 → 等寬字（fontFamily 3 = Cascadia）+ 深色底矩形
    - 一般段落 → 內文文字
    """
    els: List[Dict[str, Any]] = []
    ox = float(origin_x)
    y = float(origin_y)
    in_code = False
    code_lines: List[str] = []
    code_lang = ""

    def flush_code() -> None:
        nonlocal y, code_lines, code_lang
        if not code_lines:
            code_lang = ""
            return
        height = max(40.0, len(code_lines) * 20 + 24)
        box = rectangle(_uid("tpl_md_code"), ox, y, width, height, "#1e1e1e", "#1e1e1e",
                        roundness=False)
        body = chr(10).join(code_lines)
        label = text(_uid("tpl_md_codetext"), ox + 12, y + 12, width - 24, height - 24,
                     body, font_size=14, color="#f8f9fa", text_align="left",
                     vertical_align="top")
        label["fontFamily"] = 3
        label["lineHeight"] = 1.25
        bind_text(box, label)
        els.extend([box, label])
        if code_lang:
            tag = text(_uid("tpl_md_codelang"), ox, y - 22, width, 20, code_lang,
                       font_size=12, color="#868e96", text_align="left", vertical_align="top")
            tag["fontFamily"] = 3
            els.append(tag)
        y += height + 40
        code_lines = []
        code_lang = ""

    for raw in (markdown or "").split(chr(10)):
        fence = _MD_CODE_FENCE.match(raw)
        if fence:
            if in_code:
                flush_code()
            else:
                in_code = True
                code_lang = (fence.group(1) or "").strip()
            continue
        if in_code:
            code_lines.append(raw)
            continue

        heading = _MD_HEADING.match(raw)
        if heading:
            level = len(heading.group(1))
            size = {1: 28, 2: 24, 3: 20, 4: 18}.get(level, 16)
            h = size * 1.25 + 12
            el = text(_uid("tpl_md_h"), ox, y, width, h, heading.group(2).strip(),
                      font_size=size, color="#1864ab", text_align="left", vertical_align="top")
            els.append(el)
            y += h + 12
            continue

        todo = _MD_TODO.match(raw)
        if todo:
            mark = "[x]" if todo.group(1).lower() == "x" else "[ ]"
            body = f"{mark} {todo.group(2).strip()}"
            h = DEFAULT_FONT_SIZE * 1.25 + 6
            el = text(_uid("tpl_md_todo"), ox + 20, y, width - 20, h, body,
                      font_size=DEFAULT_FONT_SIZE, text_align="left", vertical_align="top")
            els.append(el)
            y += h + 6
            continue

        bullet = _MD_BULLET.match(raw)
        if bullet:
            h = DEFAULT_FONT_SIZE * 1.25 + 6
            el = text(_uid("tpl_md_li"), ox + 20, y, width - 20, h, f"• {bullet.group(1).strip()}",
                      font_size=DEFAULT_FONT_SIZE, text_align="left", vertical_align="top")
            els.append(el)
            y += h + 6
            continue

        if not raw.strip():
            y += 12
            continue

        h = DEFAULT_FONT_SIZE * 1.25 + 6
        el = text(_uid("tpl_md_p"), ox, y, width, h, raw.strip(),
                  font_size=DEFAULT_FONT_SIZE, text_align="left", vertical_align="top")
        els.append(el)
        y += h + 6

    flush_code()
    return els
