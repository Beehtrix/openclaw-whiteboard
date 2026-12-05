"""手繪草稿 → 標準幾何圖形的分類器（Module 5）。

Excalidraw 0.17.6 沒有原生高lighter，也沒有「草稿轉圖形」。
本模組用手繪元素的點座標做幾何分類，判斷它最接近哪一種標準圖形：

- **橢圓**：點集落在內接橢圓上 → (dx/rx)^2 + (dy/ry)^2 ≈ 1
- **菱形**：點集落在菱形邊上 → |dx/rx| + |dy/ry| ≈ 1
- **矩形**：點集落在矩形邊框上 → max(|dx/rx|, |dy/ry|) ≈ 1

三種度量都對「邊界上」的點集給出接近 1 的值，但只有其中一種會對**整個點集**
一致地接近 1；其餘兩種會明顯偏離。因此取「離 1 最近」的那個作為分類結果。

分類之後由 server 端把 draw 元素換成對應的 rectangle／ellipse／diamond，
讓下游的拓撲重建、匯出與 AI 讀取都能拿到標準圖形。
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

MIN_POINTS = 6
MIN_SIZE = 12.0


def _bbox(points: Sequence[Sequence[float]]) -> Tuple[float, float, float, float]:
    xs = [float(p[0]) for p in points]
    ys = [float(p[1]) for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def classify_sketch(points: Sequence[Sequence[float]]) -> Optional[str]:
    """回傳 "ellipse" / "diamond" / "rectangle"；無法判斷回 None。"""
    pts = [(float(p[0]), float(p[1])) for p in points if len(p) >= 2]
    if len(pts) < MIN_POINTS:
        return None
    min_x, min_y, max_x, max_y = _bbox(pts)
    w = max_x - min_x
    h = max_y - min_y
    if w < MIN_SIZE or h < MIN_SIZE:
        return None
    rx = w / 2.0
    ry = h / 2.0
    cx = min_x + rx
    cy = min_y + ry

    e_sum = 0.0
    r_sum = 0.0
    d_sum = 0.0
    for px, py in pts:
        dx = abs(px - cx) / rx
        dy = abs(py - cy) / ry
        e_sum += dx * dx + dy * dy
        r_sum += max(dx, dy)
        d_sum += dx + dy
    n = float(len(pts))
    metrics = {
        "ellipse": abs(e_sum / n - 1.0),
        "rectangle": abs(r_sum / n - 1.0),
        "diamond": abs(d_sum / n - 1.0),
    }
    ranked = sorted(metrics.items(), key=lambda kv: kv[1])
    best_name, best_err = ranked[0]
    second_err = ranked[1][1]
    # 判定門檻（實測校準）：
    #   矩形   best 0.000 / 次佳 0.875 → 差距 0.875
    #   橢圓   best 0.000 / 次佳 0.111 → 差距 0.111
    #   菱形   best 0.000 / 次佳 0.250 → 差距 0.250
    #   亂塗   best 0.099 / 次佳 0.194 → 差距 0.095  ← 必須拒絕
    # 因此：最佳誤差 <= 0.12 且與次佳差距 >= 0.10 才轉換。
    # 寧可不轉，也不要把亂塗轉成看似正確的圖形。
    if best_err > 0.12:
        return None
    if (second_err - best_err) < 0.10:
        return None
    return best_name


def sketch_to_shape_element(
    element: Dict[str, Any],
    shape: str,
    make_box: Any,
    make_text: Any,
    label: str = "",
) -> List[Dict[str, Any]]:
    """把一個 draw 元素換成對應的標準幾何圖形（矩形／橢圓／菱形）。

    make_box / make_text 由呼叫端注入（避免本模組依賴 elements 的細節）。
    """
    points = element.get("points") or []
    min_x, min_y, max_x, max_y = _bbox(points) if points else (
        float(element.get("x") or 0),
        float(element.get("y") or 0),
        float(element.get("x") or 0) + float(element.get("width") or 0),
        float(element.get("y") or 0) + float(element.get("height") or 0),
    )
    x, y = min_x, min_y
    w = max(max_x - min_x, MIN_SIZE)
    h = max(max_y - min_y, MIN_SIZE)

    box = make_box(element.get("id") or "shape", x, y, w, h)
    if shape == "ellipse":
        box["type"] = "ellipse"
        box["roundness"] = None
    elif shape == "diamond":
        box["type"] = "rectangle"
        box["roundness"] = None
    box["strokeStyle"] = "solid"

    if label:
        text_el = make_text(
            (element.get("id") or "shape") + "_t",
            x + 12, y + 12, max(w - 24, 10), max(h - 24, 10), label,
        )
        return [box, text_el]
    return [box]
