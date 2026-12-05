"""Excalidraw 元素 schema 產生器。

所有寫入白板的元素都必須經由本模組建構，以保證欄位完整
(seed / version / versionNonce / isDeleted / roughness / strokeStyle / ...)。
缺 seed 會讓 Excalidraw 視為不同物件，boundElements 配對也會壞掉，
導致文字脫框、框選失效。

另提供 normalize_elements() 作為安全網：讀到舊版或 AI 手寫的
不完整元素時自動補齊缺漏欄位，並修復文字與外框的雙向綁定。
"""
from __future__ import annotations

import hashlib
import random
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SEED_MIN = 1_000_000
SEED_MAX = 9_999_999

STICKY_COLORS = ("#fff3bf", "#ffec99", "#b2f2bb", "#ffc9c9", "#d0bfff")
SECTION_COLOR = "#f1f3f5"
SECTION_STROKE = "#adb5bd"
DEFAULT_FONT_SIZE = 16
# Excalidraw 的預設行高比例（實際儲存的 lineHeight 單位是像素 = fontSize * 此值）
DEFAULT_LINE_HEIGHT = 1.25
DEFAULT_TEXT_COLOR = "#1e1e1e"
DEFAULT_STROKE = "#1e1e1e"


def new_seed() -> int:
    """產生 Excalidraw 用的隨機 seed（同一元素必須固定，重繪才不會變形）。"""
    return random.randint(SEED_MIN, SEED_MAX)


def stable_seed(el_id: str, salt: str = "") -> int:
    """由元素 id 推導的固定 seed。

    normalize_element 補欄位時必須用「可重現」的 seed：若用隨機值，
    每次讀檔都會得到不同的元素內容，導致內容指紋每次都變、revision 被
    誤判為「外部改寫」而產生假衝突。
    """
    digest = hashlib.sha1((str(el_id) + "|" + salt).encode("utf-8")).hexdigest()
    return SEED_MIN + (int(digest[:8], 16) % (SEED_MAX - SEED_MIN + 1))


def make_id(prefix: str, *parts: Any) -> str:
    """以內容雜湊產生穩定且唯一的元素 id。"""
    raw = "|".join([prefix, *[str(p) for p in parts]])
    return prefix + "_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def el_id_default(el_type: str) -> str:
    """缺少 id 的元素用的預設 id（由型別推導，穩定可重現）。"""
    return make_id(el_type)


def _base(
    el_id: str,
    el_type: str,
    x: float,
    y: float,
    width: float,
    height: float,
    stroke_color: str,
    background_color: str,
    roundness: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "id": el_id,
        "type": el_type,
        "x": float(x),
        "y": float(y),
        "width": float(width),
        "height": float(height),
        "angle": 0,
        "strokeColor": stroke_color,
        "backgroundColor": background_color,
        "fillStyle": "solid",
        "strokeWidth": 2,
        "strokeStyle": "solid",
        "roughness": 1,
        "opacity": 100,
        "groupIds": [],
        "frameId": None,
        "roundness": roundness,
        "seed": new_seed(),
        "version": 1,
        "versionNonce": new_seed(),
        "isDeleted": False,
        "boundElements": [],
        "updated": 1,
        "link": None,
        "locked": False,
        # scale：線性元素的縮放比例。SPEC §5 W2 明列此欄位，故統一產出。
        "scale": [1, 1],
    }


def rectangle(
    el_id: str,
    x: float,
    y: float,
    width: float,
    height: float,
    background_color: str = "transparent",
    stroke_color: str = DEFAULT_STROKE,
    roundness: bool = True,
    stroke_style: str = "solid",
) -> Dict[str, Any]:
    el = _base(
        el_id,
        "rectangle",
        x,
        y,
        width,
        height,
        stroke_color,
        background_color,
        {"type": 3} if roundness else None,
    )
    el["strokeStyle"] = stroke_style
    return el


def text(
    el_id: str,
    x: float,
    y: float,
    width: float,
    height: float,
    content: str,
    font_size: int = DEFAULT_FONT_SIZE,
    color: str = DEFAULT_TEXT_COLOR,
    text_align: str = "center",
    vertical_align: str = "middle",
    container_id: Optional[str] = None,
) -> Dict[str, Any]:
    el = _base(
        el_id,
        "text",
        x,
        y,
        width,
        height,
        color,
        "transparent",
        None,
    )
    el.update(
        {
            "fontSize": font_size,
            "fontFamily": 1,
            "text": content,
            "originalText": content,
            "textAlign": text_align,
            "verticalAlign": vertical_align,
            "containerId": container_id,
            # lineHeight 是「比例」（Excalidraw 以 fontSize * lineHeight 取得像素行高）。
            # 寫成像素會讓 restore 階段算出的 baseline 暴增（實測 20 → baseline 164），
            # 文字被畫到容器之外。
            "lineHeight": DEFAULT_LINE_HEIGHT,
            "autoResize": True,
        }
    )
    return el


def arrow(
    el_id: str,
    x: float,
    y: float,
    width: float,
    height: float,
    start_element_id: Optional[str] = None,
    end_element_id: Optional[str] = None,
) -> Dict[str, Any]:
    el = _base(
        el_id,
        "arrow",
        x,
        y,
        width,
        height,
        DEFAULT_STROKE,
        "transparent",
        {"type": 2},
    )
    el.update(
        {
            "points": [[0, 0], [float(width), float(height)]],
            "lastCommittedPoint": None,
            "startBinding": (
                {"elementId": start_element_id, "focus": 0, "gap": 1}
                if start_element_id
                else None
            ),
            "endBinding": (
                {"elementId": end_element_id, "focus": 0, "gap": 1}
                if end_element_id
                else None
            ),
            "startArrowhead": None,
            "endArrowhead": "arrow",
            "elbowed": False,
        }
    )
    return el


def _char_width(ch: str, font_size: int) -> float:
    """估算單一字元的寬度（近似 Excalidraw 的字型度量）。

    全形（中日韓／全形標點／假名）約 1.0 em，拉丁字元約 0.5 em。
    這是近似值：Excalidraw 以 element.height 推算 baseline 偏移，
    估算偏差只會讓文字稍微偏高或偏低，不會讓文字消失。
    """
    code = ord(ch)
    if (
        0x1100 <= code <= 0x115F
        or 0x2E80 <= code <= 0xA4CF
        or 0xAC00 <= code <= 0xD7A3
        or 0xF900 <= code <= 0xFAFF
        or 0xFE30 <= code <= 0xFE6F
        or 0xFF00 <= code <= 0xFF60
        or 0xFFE0 <= code <= 0xFFE6
    ):
        return font_size * 1.0
    if ch == " ":
        return font_size * 0.30
    if ch.isupper():
        return font_size * 0.58
    if ch.isdigit():
        return font_size * 0.55
    if ch.isalpha():
        return font_size * 0.50
    return font_size * 0.40


def measure_text(
    content: str,
    font_size: int,
    max_width: float,
    line_height: float = DEFAULT_LINE_HEIGHT,
) -> Tuple[int, float, str]:
    """估算文字在指定寬度下的行數、像素高度，並回傳換行後的文字。

    為什麼需要它：Excalidraw 渲染文字時，baseline 偏移是
    fillText(line, x, (行序+1) * 行高px - (element.height - baseline))。
    也就是說 **綁定文字的 height 必須等於實際文字高度**，
    否則整段文字會被畫到容器之外 —— 使用者看到的就是「方塊是空的」。
    這是實測確認過的缺陷（height=90 而實際只有 2 行 x 20px = 40px）。

    另外 Excalidraw 在渲染時 **只依換行符斷行、不會自動換行**
    （自動換行只發生在 WYSWYG 編輯器內），因此長文字必須由這裡
    插入換行，否則會溢出容器寬度。
    """
    line_px = font_size * line_height
    max_width = max(float(max_width), 1.0)
    total_lines = 0
    wrapped_lines: List[str] = []
    for para in (content or "").split(chr(10)):
        if not para:
            total_lines += 1
            wrapped_lines.append("")
            continue
        cur = 0.0
        line = []
        for ch in para:
            w = _char_width(ch, font_size)
            if cur > 0 and cur + w > max_width:
                wrapped_lines.append("".join(line))
                line = [ch]
                cur = w
                total_lines += 1
            else:
                line.append(ch)
                cur += w
        wrapped_lines.append("".join(line))
        total_lines += 1
    return total_lines, total_lines * line_px, chr(10).join(wrapped_lines)


BOUND_TEXT_PADDING = 15


def fit_bound_text(container: Dict[str, Any], label: Dict[str, Any]) -> None:
    """依容器尺寸修正綁定文字的寬、高與位置（就地修改）。

    這是讓「AI 產生的方塊看得到文字」的關鍵：
    文字高度必須等於量測高度，否則 Excalidraw 會把它畫到框外。
    """
    try:
        font_size = int(label.get("fontSize") or DEFAULT_FONT_SIZE)
    except (TypeError, ValueError):
        font_size = DEFAULT_FONT_SIZE
    try:
        container_w = float(container.get("width") or 0)
        container_h = float(container.get("height") or 0)
        container_x = float(container.get("x") or 0)
        container_y = float(container.get("y") or 0)
    except (TypeError, ValueError):
        return
    inner_w = max(container_w - BOUND_TEXT_PADDING * 2, 10)
    _, text_h, wrapped = measure_text(
        label.get("originalText") or label.get("text") or "", font_size, inner_w
    )
    # text = 換行後的版本（實際渲染用）；originalText 保留原始內容（編輯時用）
    label["text"] = wrapped
    label["width"] = inner_w
    label["height"] = text_h
    label["x"] = container_x + BOUND_TEXT_PADDING
    label["y"] = container_y + max((container_h - text_h) / 2.0, 0)
    # 容器裝不下文字時撐開容器
    needed = text_h + BOUND_TEXT_PADDING * 2
    if container_h < needed:
        container["height"] = needed


def bind_text(box: Dict[str, Any], label: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """建立文字與外框的雙向綁定（containerId <-> boundElements）。"""
    bindings = [
        b for b in (box.get("boundElements") or []) if b.get("type") != "text"
    ]
    bindings.append({"id": label["id"], "type": "text"})
    box["boundElements"] = bindings
    label["containerId"] = box["id"]
    fit_bound_text(box, label)
    return box, label


def bind_arrow(
    arrow_el: Dict[str, Any],
    start_el: Optional[Dict[str, Any]],
    end_el: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """把箭頭兩端綁到起訖元素，並在起訖元素的 boundElements 登記 arrow。"""
    for key, target in (("startBinding", start_el), ("endBinding", end_el)):
        if not target:
            arrow_el[key] = None
            continue
        arrow_el[key] = {"elementId": target["id"], "focus": 0, "gap": 1}
        bindings = list(target.get("boundElements") or [])
        if not any(b.get("id") == arrow_el["id"] for b in bindings):
            bindings.append({"id": arrow_el["id"], "type": "arrow"})
        target["boundElements"] = bindings
    return arrow_el


def estimate_text_height(content: str, width: float, font_size: int = DEFAULT_FONT_SIZE) -> float:
    """粗估文字高度（CJK 以字寬計，西文以半字寬計）。"""
    if width <= 0:
        return float(font_size) * 1.25
    per_line = max(1, int(width // (font_size * 0.95)))
    lines = 0
    for raw_line in str(content).split("\n"):
        units = sum(1.0 if ord(ch) > 0x2E80 else 0.5 for ch in raw_line)
        lines += max(1, int(units // per_line) + (1 if units % per_line else 0))
    return max(font_size * 1.25, lines * font_size * 1.25)


def make_box_with_text(
    box_id: str,
    text_id: str,
    x: float,
    y: float,
    width: float,
    height: float,
    content: str,
    background_color: str = "transparent",
    stroke_color: str = DEFAULT_STROKE,
    font_size: int = DEFAULT_FONT_SIZE,
) -> List[Dict[str, Any]]:
    box = rectangle(box_id, x, y, width, height, background_color, stroke_color)
    inner_w = max(float(width) - 30, 10)
    inner_h = max(float(height) - 30, 10)
    label = text(
        text_id,
        x + 15,
        y + 15,
        inner_w,
        inner_h,
        content,
        font_size=font_size,
    )
    bind_text(box, label)
    return [box, label]


def make_sticky(
    sticky_id: str,
    text_id: str,
    x: float,
    y: float,
    width: float,
    height: float,
    content: str,
    color: str = "#fff3bf",
    font_size: int = DEFAULT_FONT_SIZE,
) -> List[Dict[str, Any]]:
    """便利貼（Excalidraw 的便利貼就是黃色矩形 + 綁定文字）。"""
    box = rectangle(sticky_id, x, y, width, height, color, "#f08c00")
    label = text(
        text_id,
        x + 12,
        y + 12,
        max(float(width) - 24, 10),
        max(float(height) - 24, 10),
        content,
        font_size=font_size,
        text_align="center",
        vertical_align="top",
    )
    bind_text(box, label)
    return [box, label]


def make_section(
    section_id: str,
    title_id: str,
    x: float,
    y: float,
    width: float,
    height: float,
    title: str,
) -> List[Dict[str, Any]]:
    """分區框：低飽和度虛線大矩形 + 左上角標題文字（標題不綁定容器）。"""
    sec = rectangle(
        section_id,
        x,
        y,
        width,
        height,
        SECTION_COLOR,
        SECTION_STROKE,
        roundness=True,
        stroke_style="dashed",
    )
    sec["opacity"] = 70
    ttl = text(
        title_id,
        x + 24,
        y + 16,
        max(float(width) - 48, 10),
        34,
        title,
        font_size=22,
        color="#495057",
        text_align="left",
        vertical_align="top",
    )
    ttl["containerId"] = None
    return [sec, ttl]


def grid_positions(
    x: float,
    y: float,
    columns: int,
    rows: int,
    cell_width: float,
    cell_height: float,
    gap_x: float = 24,
    gap_y: float = 24,
) -> List[Tuple[float, float]]:
    """回傳 2 欄網格（或 cols x rows）座標清單。"""
    positions: List[Tuple[float, float]] = []
    for r in range(max(1, rows)):
        for c in range(max(1, columns)):
            positions.append(
                (
                    x + c * (cell_width + gap_x),
                    y + r * (cell_height + gap_y),
                )
            )
    return positions


def _repair_bindings(elements: Sequence[Dict[str, Any]]) -> None:
    """修復文字 <-> 外框、箭頭 <-> 起訖 的綁定一致性。

    以「文字元素」為主體逐一声明綁定。
    """
    by_id = {el.get("id"): el for el in elements if el.get("id")}
    for el in elements:
        el_id = el.get("id")
        if not el_id:
            continue
        container_id = el.get("containerId")
        if container_id and container_id in by_id:
            box = by_id[container_id]
            # 只追加不刪除：同一個外框可以綁多個文字，刪除既有綁定會讓
            # 前一個文字的綁定被永久遺失。
            bindings = list(box.get("boundElements") or [])
            if not any(
                b.get("id") == el_id and b.get("type") == "text" for b in bindings
            ):
                bindings.append({"id": el_id, "type": "text"})
            box["boundElements"] = bindings
        for key in ("startBinding", "endBinding"):
            binding = el.get(key)
            if binding and binding.get("elementId") in by_id:
                target = by_id[binding["elementId"]]
                bindings = list(target.get("boundElements") or [])
                if not any(b.get("id") == el_id for b in bindings):
                    bindings.append({"id": el_id, "type": "arrow"})
                target["boundElements"] = bindings


def normalize_element(el: Dict[str, Any]) -> Dict[str, Any]:
    """補齊單一元素缺漏的欄位（安全網）。"""
    if not isinstance(el, dict):
        return el
    out = dict(el)
    el_type = out.get("type") or "rectangle"
    el_id = out.get("id") or make_id(el_id_default(el_type))
    defaults = _base(
        el_id,
        el_type,
        out.get("x", 0),
        out.get("y", 0),
        out.get("width", 100),
        out.get("height", 100),
        out.get("strokeColor", DEFAULT_STROKE),
        out.get("backgroundColor", "transparent"),
    )
    # seed / versionNonce 必須「可重現」：若補的是隨機值，每次讀檔都會得到
    # 不同的元素內容 → 內容指紋每次都變 → revision 被誤判為「外部改寫」而
    # 產生假衝突。因此缺 seed 的元素一律用 stable_seed 由 id 推導。
    defaults["seed"] = stable_seed(el_id)
    defaults["versionNonce"] = stable_seed(el_id, "nonce")
    for key, value in defaults.items():
        if key not in out or out[key] is None:
            out[key] = value
    out["type"] = el_type
    if not isinstance(out.get("seed"), int):
        out["seed"] = stable_seed(out.get("id") or "")
    if not isinstance(out.get("version"), int):
        out["version"] = 1
    if not isinstance(out.get("versionNonce"), int):
        out["versionNonce"] = stable_seed(out.get("id") or "", "nonce")
    out["isDeleted"] = bool(out.get("isDeleted", False))
    if not isinstance(out.get("boundElements"), list):
        out["boundElements"] = []
    if not isinstance(out.get("groupIds"), list):
        out["groupIds"] = []
    if out.get("type") == "text":
        out.setdefault("text", "")
        out.setdefault("originalText", out.get("text", ""))
        out.setdefault("fontSize", DEFAULT_FONT_SIZE)
        out.setdefault("fontFamily", 1)
        # lineHeight 是「比例」；舊資料若誤寫成像素（> 5）則換算回比例。
        lh = out.get("lineHeight")
        fs = out.get("fontSize", DEFAULT_FONT_SIZE)
        if isinstance(lh, (int, float)) and lh > 5:
            lh = round(float(lh) / float(fs or DEFAULT_FONT_SIZE), 4)
        out["lineHeight"] = lh if isinstance(lh, (int, float)) and lh > 0 else DEFAULT_LINE_HEIGHT
        out.setdefault("textAlign", "center")
        out.setdefault("verticalAlign", "middle")
    if out.get("type") == "arrow":
        if not isinstance(out.get("points"), list) or not out["points"]:
            out["points"] = [[0, 0], [float(out.get("width", 0)), float(out.get("height", 0))]]
    return out


def normalize_elements(elements: Iterable[Any]) -> List[Dict[str, Any]]:
    """批次正規化元素並修復綁定關係。"""
    cleaned: List[Dict[str, Any]] = []
    for el in elements or []:
        if isinstance(el, dict):
            cleaned.append(normalize_element(el))
    _repair_bindings(cleaned)
    # 綁定文字的第二輪修正：依容器尺寸重算文字高度與位置。
    # Excalidraw 以 element.height 推算 baseline 偏移，高度不對文字就會被畫到框外。
    by_id = {el.get("id"): el for el in cleaned if el.get("id")}
    for el in cleaned:
        container_id = el.get("containerId")
        if not container_id:
            continue
        container = by_id.get(container_id)
        if not container:
            continue
        fit_bound_text(container, el)
    return cleaned


def container_text_map(elements: Iterable[Dict[str, Any]]) -> Dict[str, str]:
    """建立 containerId -> 文字內容 的對應表（拓撲重建用）。"""
    mapping: Dict[str, str] = {}
    for el in elements or []:
        if el.get("type") == "text" and el.get("containerId"):
            mapping[el["containerId"]] = el.get("text", "")
    return mapping
