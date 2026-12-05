"""綁定文字渲染的回歸測試。

實測確認的三個缺陷（皆曾讓使用者看到「AI 產生的方塊是空的」）：

1. **updateScene 不做元素 restore** → 文字元素缺 baseline →
   Excalidraw 渲染時 (height - baseline) = NaN → 整段文字不繪製。
   修法：前端在 updateScene 前先呼叫 ExcalidrawLib.restoreElements()。
2. **綁定文字的 height 必須等於實際文字高度**（行數 × fontSize × 行高比例），
   否則 baseline 偏移把文字畫到容器之外。
3. **Excalidraw 渲染時只依換行符斷行、不會自動換行** →
   長文字會溢出容器寬度，必須由產生器插入換行。

另有 **lineHeight 的單位是「比例」**（Excalidraw 以 fontSize * lineHeight 取像素行高），
寫成像素會讓 restore 算出的 baseline 暴增（實測 20 → 164）。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

from elements import (  # noqa: E402
    DEFAULT_LINE_HEIGHT,
    fit_bound_text,
    make_box_with_text,
    measure_text,
    normalize_elements,
)


def test_line_height_is_ratio_not_pixels():
    """Excalidraw 的 lineHeight 是比例；寫成像素會讓 baseline 暴增。"""
    els = make_box_with_text("b1", "t1", 0, 0, 300, 100, "內容")
    label = [e for e in els if e["type"] == "text"][0]
    assert label["lineHeight"] == DEFAULT_LINE_HEIGHT
    assert label["lineHeight"] < 5, "lineHeight 必須是比例（1.25），不是像素"


def test_bound_text_height_matches_measured_lines():
    """綁定文字的 height 必須等於量測高度（行數 × fontSize × 行高）。"""
    content = "第一行\n第二行\n第三行"
    els = make_box_with_text("b1", "t1", 0, 0, 300, 200, content)
    label = [e for e in els if e["type"] == "text"][0]
    lines, px, _ = measure_text(content, 16, 300 - 30)
    assert label["height"] == px
    assert label["height"] == lines * 16 * DEFAULT_LINE_HEIGHT


def test_long_text_is_wrapped_to_fit_container():
    """長文字必須被插入換行，否則渲染時會溢出容器寬度。"""
    content = "這是一段很長的文字會超過容器的寬度所以必須自動換行才不會溢出來"
    els = make_box_with_text("b1", "t1", 0, 0, 200, 200, content)
    label = [e for e in els if e["type"] == "text"][0]
    assert chr(10) in label["text"], "長文字必須換行"
    assert label["originalText"] == content, "originalText 保留原始內容（編輯時用）"
    lines, px, wrapped = measure_text(content, 16, 200 - 30)
    assert label["text"] == wrapped
    assert label["height"] == px


def test_bound_text_is_centered_in_container():
    els = make_box_with_text("b1", "t1", 100, 200, 300, 120, "短文字")
    box = [e for e in els if e["type"] == "rectangle"][0]
    label = [e for e in els if e["type"] == "text"][0]
    assert label["x"] == box["x"] + 15
    assert label["y"] >= box["y"], "文字必須落在容器內"
    assert label["y"] + label["height"] <= box["y"] + box["height"] + 1


def test_container_grows_when_text_does_not_fit():
    els = make_box_with_text("b1", "t1", 0, 0, 300, 20, "a\nb\nc\nd\ne")
    box = [e for e in els if e["type"] == "rectangle"][0]
    label = [e for e in els if e["type"] == "text"][0]
    assert box["height"] >= label["height"], "容器必須容得下文字"


def test_normalize_repairs_legacy_bound_text_height():
    """舊資料（height 亂填、lineHeight 寫成像素）必須被修正。"""
    legacy = [
        {"id": "box", "type": "rectangle", "x": 120, "y": 120, "width": 300, "height": 120,
         "strokeColor": "#111", "backgroundColor": "#fff", "fillStyle": "solid",
         "strokeWidth": 2, "strokeStyle": "solid", "roughness": 1, "opacity": 100,
         "groupIds": [], "frameId": None, "roundness": None, "seed": 1, "version": 1,
         "versionNonce": 2, "isDeleted": False, "updated": 1, "link": None,
         "locked": False, "boundElements": [{"id": "t", "type": "text"}]},
        {"id": "t", "type": "text", "x": 135, "y": 135, "width": 330, "height": 90,
         "angle": 0, "strokeColor": "#111", "backgroundColor": "transparent",
         "fillStyle": "solid", "strokeWidth": 2, "strokeStyle": "solid", "roughness": 1,
         "opacity": 100, "groupIds": [], "frameId": None, "roundness": None, "seed": 1,
         "version": 1, "versionNonce": 2, "isDeleted": False, "updated": 1, "link": None,
         "locked": False, "boundElements": [], "fontSize": 16, "fontFamily": 1,
         "text": "abc", "originalText": "abc", "textAlign": "center",
         "verticalAlign": "middle", "containerId": "box", "lineHeight": 20,
         "autoResize": True},
    ]
    out = normalize_elements(legacy)
    text_el = [e for e in out if e["id"] == "t"][0]
    assert text_el["lineHeight"] == DEFAULT_LINE_HEIGHT, "像素 lineHeight 必須換算回比例"
    assert text_el["height"] < 90, "綁定文字高度必須依量測修正（不可沿用亂填的值）"
    assert text_el["y"] >= 120


def test_frontend_restores_elements_before_update_scene():
    """前端必須在 updateScene 前呼叫 ExcalidrawLib.restoreElements。"""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    assert "ExcalidrawLib.restoreElements" in html, \
        "缺少 restoreElements 呼叫 → 文字元素缺 baseline → 文字不繪製"
    restore_at = html.index("ExcalidrawLib.restoreElements")
    update_at = html.index("api.updateScene({")
    assert restore_at < update_at, "必須先 restore 再 updateScene"
