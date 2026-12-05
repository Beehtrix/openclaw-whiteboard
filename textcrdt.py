"""同一文字元素的「字元級」三方合併。

為什麼需要
----------
Excalidraw 的元素是「整份覆寫」語意：兩個使用者同時改同一個文字方塊時，
元素級 LWW（updated 時間戳最後寫者勝）會讓其中一方的**整段文字**被蓋掉，
連對方沒有動到的字也一起消失。這是「多人協作」最刺眼的缺陷。

本模組把「同一個文字元素的衝突」改成**字元級三方合併**：

    base   = 客戶端修改前看到的文字（共同祖先，由客戶端提供）
    ours   = 伺服器端目前的文字
    theirs = 客戶端送來的文字

- 兩邊改到不同位置 → 兩邊的修改都保留。
- 兩邊改到同一位置 → 以 updated 時間戳決定，並回報衝突數（前端可提示）。
- 沒有 base（舊客戶端 / AI 直接改寫）→ 退回元素級 LWW，維持既有行為。

語意說明（誠實揭露）
--------------------
這是「以伺服器為序列點（single serialization point）的三方合併」，
不是去中心化的 op-based CRDT：所有寫入都經 boardio.write_state 的跨行程鎖，
伺服器是唯一的合併仲裁者，因此結果具決定性、可重現。
嚴格意義的 CRDT 還需要 op log 與無中心化合併，本專案的架構不適用。

前置提醒：文字元素有兩個欄位 —— `text`（實際渲染，含換行）與
`originalText`（使用者原始內容）。Excalidraw 不會自動換行，本專案由後端
插入換行（elements.measure_text）。因此**合併一律在 originalText 層級進行**，
合併後再依容器寬度重算 text 與高度，避免「方塊看起來是空的」。
"""

from __future__ import annotations

import difflib
from typing import Any, Dict, List, Optional, Sequence, Tuple

from elements import fit_bound_text


# --------------------------------------------------------------------------
# 差異抽取
# --------------------------------------------------------------------------
def _edits(base: str, other: str) -> List[Dict[str, Any]]:
    """把 base → other 的差異轉成「編輯清單」。

    每個編輯：{start, end, text}，代表把 base[start:end] 換成 text。
    字元級：以字串序列做 SequenceMatcher，比 diff 預設的行級更細。
    """
    matcher = difflib.SequenceMatcher(None, base, other, autojunk=False)
    out: List[Dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        out.append({"start": i1, "end": i2, "text": other[j1:j2]})
    return out


def _overlaps(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """兩個編輯的基準區間是否重疊（插入點也算重疊）。"""
    a_s, a_e, b_s, b_e = a["start"], a["end"], b["start"], b["end"]
    if a_s < b_e and b_s < a_e:
        return True
    if a_s == a_e and b_s == b_e:
        return a_s == b_s
    if a_s == a_e:
        return b_s <= a_s <= b_e
    if b_s == b_e:
        return a_s <= b_s <= a_e
    return False


def _clusters(
    ours: Sequence[Dict[str, Any]],
    theirs: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """把 ours / theirs 的編輯聚成「衝突群組」。

    群組內同一側的編輯彼此不重疊；跨側重疊者會落在同一群組 → 視為衝突。
    """
    items: List[Dict[str, Any]] = []
    for e in ours:
        items.append({"start": e["start"], "end": e["end"], "text": e["text"], "side": "ours"})
    for e in theirs:
        items.append({"start": e["start"], "end": e["end"], "text": e["text"], "side": "theirs"})
    items.sort(key=lambda it: (it["start"], it["end"], it["side"]))

    # 以聯集（union-find）分組：若新項目同時重��多個既有群組，
    # 這幾個群組必須合併 —— 否則同一段基準區間會被切成兩組，
    # 導致「兩邊改同一處」被誤判成兩段獨立修改。
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(len(items)):
        for j in range(i):
            if _overlaps(items[i], items[j]):
                union(i, j)

    buckets: Dict[int, List[Dict[str, Any]]] = {}
    for idx, item in enumerate(items):
        buckets.setdefault(find(idx), []).append(item)

    groups: List[Dict[str, Any]] = [{"items": v} for v in buckets.values()]
    groups.sort(key=lambda g: min(i["start"] for i in g["items"]))
    return groups


def _apply_edits(
    base: str,
    edits: Sequence[Dict[str, Any]],
    start: int,
    end: int,
) -> str:
    """把某側的編輯套用到 base[start:end] 區間，回傳該區間的結果文字。"""
    parts: List[str] = []
    cursor = start
    for edit in sorted(edits, key=lambda e: (e["start"], e["end"])):
        if edit["start"] < cursor:
            continue
        parts.append(base[cursor:edit["start"]])
        parts.append(edit["text"])
        cursor = max(cursor, edit["end"])
    parts.append(base[cursor:end])
    return "".join(parts)


# --------------------------------------------------------------------------
# 三方合併
# --------------------------------------------------------------------------
def merge3(
    base: str,
    ours: str,
    theirs: str,
    ours_ts: float = 0.0,
    theirs_ts: float = 0.0,
) -> Tuple[str, int]:
    """字元級三方合併。回傳 (合併結果, 衝突數)。"""
    base = base or ""
    ours = ours or ""
    theirs = theirs or ""

    if ours == theirs:
        return ours, 0
    if base == ours:
        return theirs, 0
    if base == theirs:
        return ours, 0

    our_edits = _edits(base, ours)
    their_edits = _edits(base, theirs)

    out: List[str] = []
    pos = 0
    conflicts = 0
    for group in _clusters(our_edits, their_edits):
        g_start = min(i["start"] for i in group["items"])
        g_end = max(i["end"] for i in group["items"])
        out.append(base[pos:g_start])
        pos = g_start

        ours_items = [i for i in group["items"] if i["side"] == "ours"]
        theirs_items = [i for i in group["items"] if i["side"] == "theirs"]

        if not ours_items:
            out.append(_apply_edits(base, theirs_items, g_start, g_end))
        elif not theirs_items:
            out.append(_apply_edits(base, ours_items, g_start, g_end))
        else:
            ours_text = _apply_edits(base, ours_items, g_start, g_end)
            theirs_text = _apply_edits(base, theirs_items, g_start, g_end)
            if ours_text == theirs_text:
                out.append(ours_text)
            else:
                conflicts += 1
                out.append(ours_text if ours_ts >= theirs_ts else theirs_text)
        pos = g_end
    out.append(base[pos:])
    return "".join(out), conflicts


# --------------------------------------------------------------------------
# 元素層級
# --------------------------------------------------------------------------
def extract_content(el: Dict[str, Any]) -> str:
    """取出元素的「使用者原始內容」（合併的比較基準）。"""
    if not isinstance(el, dict):
        return ""
    original = el.get("originalText")
    if isinstance(original, str):
        return original
    text = el.get("text")
    return text if isinstance(text, str) else ""


def _ts(el: Dict[str, Any]) -> float:
    try:
        return float(el.get("updated") or 0)
    except (TypeError, ValueError):
        return 0.0


def _version(el: Dict[str, Any]) -> int:
    try:
        return int(el.get("version") or 0)
    except (TypeError, ValueError):
        return 0


def merge_element_text(
    ours_el: Dict[str, Any],
    theirs_el: Dict[str, Any],
    base: Optional[str],
    now: float = 0.0,
) -> Tuple[Optional[Dict[str, Any]], int]:
    """合併同一元素的文字。

    回傳 (合併後的元素, 衝突數)；不適用時元素為 None（呼叫端應退回元素級 LWW）。
    """
    if base is None:
        return None, 0
    if not isinstance(ours_el, dict) or not isinstance(theirs_el, dict):
        return None, 0
    if ours_el.get("type") != "text" or theirs_el.get("type") != "text":
        return None, 0

    ours_content = extract_content(ours_el)
    theirs_content = extract_content(theirs_el)
    if ours_content == theirs_content:
        return None, 0

    merged, conflicts = merge3(
        base,
        ours_content,
        theirs_content,
        ours_ts=_ts(ours_el),
        theirs_ts=_ts(theirs_el),
    )

    # 以版本較新的一側為載體（非文字屬性），文字則用合併結果。
    carrier = theirs_el if _version(theirs_el) >= _version(ours_el) else ours_el
    out = dict(carrier)
    out["originalText"] = merged
    out["text"] = merged
    out["version"] = max(_version(ours_el), _version(theirs_el)) + 1
    out["updated"] = now or max(_ts(ours_el), _ts(theirs_el))
    return out, conflicts


def refit_bound_text(elements: Sequence[Dict[str, Any]], element: Dict[str, Any]) -> None:
    """綁定文字合併後重算換行與高度（就地修改 element 與其容器）。"""
    container_id = element.get("containerId")
    if not container_id:
        return
    by_id = {el.get("id"): el for el in elements if isinstance(el, dict)}
    container = by_id.get(container_id)
    if isinstance(container, dict):
        fit_bound_text(container, element)
