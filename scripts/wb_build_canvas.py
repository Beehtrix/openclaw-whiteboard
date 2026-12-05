#!/usr/bin/env python3
"""依 board_topology.json 產生單頁成品 HTML（data/canvas_output.html）。

流程：讀拓撲 + 狀態 → 依 connections 推導箭頭流程鏈 → 依分區範圍分組其餘節點
→ 組出卡片、流程帶與表格列 → 套進 scripts/canvas_template.html → 原子寫入。

流程順位優先採信白板箭頭連線；無連線的節點依座標閱讀順序（上→下、左→右）排列。
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path(Path(__file__).resolve().parent.parent)
DATA = BASE / "data"
TEMPLATE = BASE / "scripts" / "canvas_template.html"
OUT = DATA / "canvas_output.html"
TZ = timezone(timedelta(hours=8))

TYPE_LABELS = {
    "sticky_note": "便利貼",
    "rectangle": "矩形說明",
    "text": "文字標籤",
    "diamond": "菱形",
    "ellipse": "橢圝",
}
HEX_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")


def esc(value) -> str:
    return html.escape(str(value), quote=True)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def section_title(section: dict, elements: list) -> str:
    title = (section.get("title") or "").strip()
    if title and title != "未命名分區":
        return title
    x, y, w, h = section.get("bounds", [0, 0, 0, 0])
    for el in elements:
        if el.get("type") != "text" or el.get("containerId"):
            continue
        text = (el.get("text") or "").strip()
        if not text:
            continue
        ex, ey = float(el.get("x") or 0), float(el.get("y") or 0)
        if x <= ex <= x + w and y <= ey <= y + h:
            return text.splitlines()[0].strip()
    return title or "未命名分區"


def node_title(node: dict) -> str:
    text = (node.get("text") or "").strip()
    if not text:
        return "（未命名節點）"
    return text.splitlines()[0].strip()


def full_text(node: dict) -> str:
    return " ".join(
        l.strip() for l in (node.get("text") or "").splitlines() if l.strip()
    )


def node_kind(node: dict) -> str:
    return TYPE_LABELS.get(node.get("type"), node.get("type") or "節點")


def node_body(node: dict, group_label: str, step) -> str:
    kind = node_kind(node)
    if step:
        return "白板%s「%s」，位於%s的第 %d 順位。" % (kind, node_title(node), group_label, step)
    return "白板%s「%s」，位於%s。" % (kind, node_title(node), group_label)


def search_blob(node: dict, group_label: str) -> str:
    parts = [node_title(node), node_kind(node), group_label, node.get("id", ""),
             str(node.get("x")), str(node.get("y"))]
    return " ".join(parts).lower()


def color_meta(node: dict, by_id: dict):
    el = by_id.get(node.get("id"), {})
    color = str(el.get("backgroundColor") or "")
    if not HEX_RE.match(color):
        return None
    swatch = '<span class="swatch" style="background:%s" aria-hidden="true"></span>' % color
    return swatch + "<code>%s</code>" % esc(color)


def build_chains(nodes: list, connections: list):
    """依箭頭連線推導流程鏈；回傳 [(chain_ids, ...)] 與 node_id -> (chain_index, step)。"""
    by_id = {n["id"]: n for n in nodes if n.get("id")}
    outgoing, incoming = {}, {}
    for conn in connections:
        src, dst = conn.get("from"), conn.get("to")
        if src in by_id and dst in by_id:
            outgoing.setdefault(src, []).append(dst)
            incoming.setdefault(dst, []).append(src)

    visited = set()
    chains = []
    for node in nodes:
        nid = node.get("id")
        if not nid or nid in visited:
            continue
        head = nid
        guard = 0
        while incoming.get(head) and incoming[head][0] not in visited and guard < 100:
            head = incoming[head][0]
            guard += 1
        chain = []
        seen = set()
        cur = head
        while cur and cur not in seen:
            chain.append(cur)
            seen.add(cur)
            visited.add(cur)
            nxt = [x for x in outgoing.get(cur, []) if x not in seen]
            cur = nxt[0] if nxt else None
        if len(chain) >= 2:
            chains.append(chain)
    return chains


def card_html(node, step, group_label, section_key, chapter_key, by_id) -> str:
    nid = esc(node.get("id"))
    kind = esc(node_kind(node))
    step_label = "流程 %d" % step if step else "流程 —"
    meta_rows = [
        ("類型", node_kind(node)),
        ("所屬分區", group_label),
        ("座標", "x %s · y %s" % (node.get("x"), node.get("y"))),
        ("尺寸", "%s × %s" % (node.get("w"), node.get("h"))),
    ]
    color = color_meta(node, by_id)
    if color:
        meta_rows.append(("色票", color))
    original = full_text(node)
    if original and original != node_title(node):
        meta_rows.append(("完整文字", original))
    meta_rows.append(("元素 ID", "<code>%s</code>" % nid))
    meta_html = "".join(
        "<dt>%s</dt><dd>%s</dd>" % (esc(k), v if v.startswith("<") else esc(v))
        for k, v in meta_rows
    )
    return (
        '<li class="card-item" data-node-id="%s" data-section-key="%s" data-chapter-key="%s" '
        'data-type="%s" data-search="%s" style="view-transition-name: card-%s;">\n'
        '  <article class="card">\n'
        '    <header class="card__head">\n'
        '      <p class="step">%s</p>\n'
        '      <h3>%s</h3>\n'
        '      <p class="card__tags"><span class="tag">%s</span><span class="tag">%s</span></p>\n'
        '    </header>\n'
        '    <div class="card__content">\n'
        '      <p>%s</p>\n'
        '      <dl class="meta">%s</dl>\n'
        '    </div>\n'
        '  </article>\n'
        '</li>'
    ) % (
        nid, esc(section_key), esc(chapter_key), esc(node.get("type")),
        esc(search_blob(node, group_label)), nid,
        esc(step_label), esc(node_title(node)), kind, esc(group_label),
        esc(node_body(node, group_label, step)), meta_html,
    )


def row_html(node, step, group_label, section_key, chapter_key) -> str:
    nid = esc(node.get("id"))
    flow = str(step) if step else "—"
    original = full_text(node)
    name_cell = esc(node_title(node))
    if original and original != node_title(node):
        name_cell += '<br><small class="sub">%s</small>' % esc(original)
    return (
        '<tr data-node-id="%s" data-section-key="%s" data-chapter-key="%s" data-type="%s" '
        'data-search="%s" style="view-transition-name: row-%s;">\n'
        '  <td style="--label-n:\'節點\'">%s</td>\n'
        '  <td style="--label-n:\'類型\'">%s</td>\n'
        '  <td style="--label-n:\'分區\'">%s</td>\n'
        '  <td style="--label-n:\'流程\'">%s</td>\n'
        '  <td style="--label-n:\'座標\'">%s, %s</td>\n'
        '  <td style="--label-n:\'元素 ID\'"><code>%s</code></td>\n'
        '</tr>'
    ) % (
        nid, esc(section_key), esc(chapter_key), esc(node.get("type")),
        esc(search_blob(node, group_label)), nid,
        name_cell, esc(node_kind(node)), esc(group_label), esc(flow),
        esc(node.get("x")), esc(node.get("y")), nid,
    )


def flow_strip(chain_nodes: list) -> str:
    items = "".join(
        "<li>%s</li>" % esc(node_title(n)) for n in chain_nodes
    )
    return (
        '<ol class="flow" aria-label="流程順序">%s</ol>\n'
    ) % items


def chapter_html(chapter_key, title, meta, note, extra, cards) -> str:
    return (
        '    <section class="chapter" data-chapter-key="%s" aria-labelledby="chapter-%s">\n'
        '      <div class="chapter__head">\n'
        '        <h2 id="chapter-%s">%s</h2>\n'
        '        <p class="chapter__meta">%s</p>\n'
        '      </div>\n'
        '%s%s'
        '      <ol class="cards">\n%s\n      </ol>\n'
        '    </section>'
    ) % (esc(chapter_key), esc(chapter_key), esc(chapter_key), esc(title), esc(meta),
         note, extra, cards)


def main() -> int:
    parser = argparse.ArgumentParser(description="產生白板成品 HTML")
    parser.add_argument("--topology", default=str(DATA / "board_topology.json"))
    parser.add_argument("--state", default=str(DATA / "board_state.json"))
    parser.add_argument("--note", default="", help="頁首提示（HTML 片段會跳脫）")
    parser.add_argument("--out", default=str(OUT))
    args = parser.parse_args()

    topo = read_json(Path(args.topology), {})
    state = read_json(Path(args.state), {})
    elements = state.get("elements") or []
    by_id = {el.get("id"): el for el in elements if el.get("id")}

    sections = topo.get("sections") or []
    nodes = topo.get("nodes") or []
    connections = topo.get("connections") or []

    def section_of(node):
        for sec in sections:
            x, y, w, h = sec.get("bounds", [0, 0, 0, 0])
            if x <= node.get("x", 0) <= x + w and y <= node.get("y", 0) <= y + h:
                return sec
        return None

    by_node_id = {n.get("id"): n for n in nodes if n.get("id")}
    chains = build_chains(nodes, connections)
    chain_step = {}
    chain_nodes = {}
    for idx, chain in enumerate(chains):
        for step, nid in enumerate(chain, 1):
            chain_step[nid] = step
            chain_nodes[nid] = idx

    chapters = []
    rows = []
    options = ['<label><input type="radio" name="section" value="all" checked> 全部</label>']

    # 1) 箭頭流程鏈
    for idx, chain in enumerate(chains):
        key = "flow-%d" % idx
        label = "流程圖 %d" % (idx + 1)
        items = [by_node_id[nid] for nid in chain if nid in by_node_id]
        cards = "\n".join(
            card_html(node, chain_step.get(node["id"]), label, "loose", key, by_id)
            for node in items
        )
        meta = "%d 個節點 · %d 條連線 · 流程順位依白板箭頭連線推導" % (
            len(items), max(len(items) - 1, 0))
        note = ""
        chapters.append(chapter_html(key, label, meta, note, flow_strip(items) + "\n", cards))
        rows.extend(
            row_html(node, chain_step.get(node["id"]), label, "loose", key)
            for node in items
        )

    # 2) 分區（排除已在流程鏈中的節點）
    used = set(chain_step)
    for sec in sections:
        title = section_title(sec, elements)
        items = [
            n for n in nodes
            if n.get("id") not in used and section_of(n) is sec
        ]
        items.sort(key=lambda n: (n.get("y", 0), n.get("x", 0)))
        if not items:
            continue
        key = sec["id"]
        cards = "\n".join(
            card_html(node, idx + 1, title, key, key, by_id)
            for idx, node in enumerate(items)
        )
        bounds = sec.get("bounds", [0, 0, 0, 0])
        meta = "分區範圍 x %s · y %s · %s × %s · %d 個節點" % (
            bounds[0], bounds[1], bounds[2], bounds[3], len(items))
        note = '<p class="chapter__note">分區內無箭頭連線，流程順位依座標閱讀順序（上→下、左→右）推導。</p>\n'
        chapters.append(chapter_html(key, title, meta, note, "", cards))
        options.append(
            '<label><input type="radio" name="section" value="%s"> %s</label>'
            % (esc(key), esc(title))
        )
        rows.extend(
            row_html(node, idx + 1, title, key, key) for idx, node in enumerate(items)
        )

    # 3) 未分區、且不在流程鏈中的節點
    loose = [n for n in nodes if n.get("id") not in used and section_of(n) is None]
    loose.sort(key=lambda n: (n.get("y", 0), n.get("x", 0)))
    if loose:
        cards = "\n".join(
            card_html(node, None, "未分區", "loose", "loose", by_id) for node in loose
        )
        meta = "%d 個節點 · 位於分區框之外且未連入流程" % len(loose)
        chapters.append(chapter_html("loose", "未分區節點", meta, "", "", cards))
        options.append('<label><input type="radio" name="section" value="loose"> 未分區</label>')
        rows.extend(row_html(node, None, "未分區", "loose", "loose") for node in loose)

    template = TEMPLATE.read_text(encoding="utf-8")
    now = datetime.now(TZ)
    replacements = {
        "{{REVISION}}": str(topo.get("revision", "")),
        "{{TOPOLOGY_UPDATED_AT}}": str(topo.get("updated_at", "")),
        "{{GENERATED_AT}}": now.strftime("%Y-%m-%d %H:%M:%S %z"),
        "{{NODE_COUNT}}": str(len(nodes)),
        "{{SECTION_COUNT}}": str(len(sections)),
        "{{CONNECTION_COUNT}}": str(len(connections)),
        "{{EXPORT_NOTE}}": (
            '<p class="export-note">%s</p>' % esc(args.note) if args.note else ""
        ),
        "{{FILTER_SECTION_OPTIONS}}": "          " + "\n          ".join(options),
        "{{CHAPTERS}}": "\n".join(chapters),
        "{{ROWS}}": "\n".join(rows),
    }
    for key, value in replacements.items():
        if key not in template:
            print("MISSING_PLACEHOLDER", key)
            return 2
        template = template.replace(key, value)
    leftover = re.findall(r"\{\{[A-Z_]+\}\}", template)
    if leftover:
        print("UNRESOLVED", sorted(set(leftover)))
        return 3
    out_path = Path(args.out)
    tmp = out_path.with_name(out_path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(template)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, out_path)
    print("PUBLISHED", out_path)
    print("BYTES", len(template.encode("utf-8")))
    print("REVISION", replacements["{{REVISION}}"], "NODES", len(nodes),
          "SECTIONS", len(sections), "CONNECTIONS", len(connections), "CHAINS", len(chains))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
