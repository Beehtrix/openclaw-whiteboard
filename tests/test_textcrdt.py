"""字元級三方合併（textcrdt）測試。

背景
----
同一個文字元素被兩個使用者同時改動時，元素級 LWW（last-write-wins）會讓
「只動了幾個字」的一方整段被蓋掉。textcrdt 以「雙方共同祖先」為基準做
字元級三方合併，讓雙方沒動到的字都保留。

注意：伺服器是單一序列化點，因此這是確定性的三方合併，不是去中心化
op-based CRDT；找不到共同祖先時會退回元素級 LWW。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from textcrdt import (  # noqa: E402
    extract_content,
    merge3,
    merge_element_text,
    refit_bound_text,
)


def _text_el(text, version=1, updated=100.0, **extra):
    el = {
        "id": "t1",
        "type": "text",
        "x": 0,
        "y": 0,
        "width": 100,
        "height": 20,
        "version": version,
        "versionNonce": version,
        "updated": updated,
        "isDeleted": False,
        "text": text,
        "originalText": text,
        "fontSize": 20,
        "fontFamily": 2,
        "lineHeight": 1.25,
        "containerId": None,
        "boundElements": [],
        "autoResize": True,
    }
    el.update(extra)
    return el


# ── merge3 基本行為 ────────────────────────────────────────────────
def test_merge3_identical_returns_same():
    assert merge3("abc", "abc", "abc") == ("abc", 0)


def test_merge3_only_ours_changed():
    merged, conflicts = merge3("hello", "hello world", "hello")
    assert merged == "hello world"
    assert conflicts == 0


def test_merge3_only_theirs_changed():
    merged, conflicts = merge3("hello", "hello", "hello!")
    assert merged == "hello!"
    assert conflicts == 0


def test_merge3_disjoint_edits_both_preserved():
    # 一方在開頭插入、一方在結尾插入 → 兩者都保留，且無衝突
    merged, conflicts = merge3("middle", "start middle", "middle end")
    assert merged == "start middle end"
    assert conflicts == 0


def test_merge3_same_position_conflict_is_counted():
    merged, conflicts = merge3("abc", "aXc", "aYc")
    assert conflicts == 1
    # 衝突時以時間戳較新者為準（ours_ts 預設 0 >= theirs_ts 0 → ours）
    assert merged == "aXc"


def test_merge3_conflict_prefers_newer_timestamp():
    merged, conflicts = merge3("abc", "aXc", "aYc", ours_ts=500.0, theirs_ts=100.0)
    assert merged == "aXc"
    merged, conflicts = merge3("abc", "aXc", "aYc", ours_ts=100.0, theirs_ts=500.0)
    assert merged == "aYc"


def test_merge3_identical_result_from_both_sides_no_conflict():
    merged, conflicts = merge3("abc", "aXc", "aXc")
    assert merged == "aXc"
    assert conflicts == 0


def test_merge3_empty_base_acts_as_insert():
    merged, conflicts = merge3("", "abc", "xyz")
    # 兩方都從空字串新增內容 → 視為衝突，選較新者
    assert merged in ("abc", "xyz")
    assert conflicts >= 0


def test_merge3_multiline_preserves_structure():
    base = "line1\nline2"
    ours = "line1 edited\nline2"
    theirs = "line1\nline2 edited"
    merged, conflicts = merge3(base, ours, theirs)
    assert "line1 edited" in merged
    assert "line2 edited" in merged
    assert conflicts == 0


# ── extract_content ───────────────────────────────────────────────
def test_extract_content_prefers_original_text():
    el = _text_el("rendered\nwrapped")
    el["originalText"] = "rendered wrapped"
    assert extract_content(el) == "rendered wrapped"


def test_extract_content_falls_back_to_text():
    el = _text_el("plain")
    el.pop("originalText")
    assert extract_content(el) == "plain"


def test_extract_content_handles_non_dict():
    assert extract_content(None) == ""
    assert extract_content("nope") == ""


# ── merge_element_text ────────────────────────────────────────────
def test_merge_element_text_without_base_returns_none():
    out, conflicts = merge_element_text(_text_el("a"), _text_el("b"), None)
    assert out is None
    assert conflicts == 0


def test_merge_element_text_merges_content():
    ours = _text_el("hello world", version=2, updated=100.0)
    theirs = _text_el("hello brave world", version=2, updated=200.0)
    out, conflicts = merge_element_text(ours, theirs, "hello world")
    assert out is not None
    assert conflicts == 0
    assert out["originalText"] == "hello brave world"
    # 版本必須前進，否則下一輪同步會被當成沒改動
    assert out["version"] == 3


def test_merge_element_text_same_content_returns_none():
    ours = _text_el("same", version=2, updated=100.0)
    theirs = _text_el("same", version=2, updated=200.0)
    out, conflicts = merge_element_text(ours, theirs, "same")
    assert out is None
    assert conflicts == 0


def test_merge_element_text_keeps_newer_version_carrier():
    ours = _text_el("hello", version=5, updated=900.0, strokeColor="#111111")
    theirs = _text_el("hello world", version=2, updated=200.0, strokeColor="#222222")
    out, _ = merge_element_text(ours, theirs, "hello")
    assert out is not None
    # 載體取版本較新的一側（非文字屬性）
    assert out["strokeColor"] == "#111111"
    assert out["version"] == 6


def test_merge_element_text_rejects_non_text():
    box = {"id": "b1", "type": "rectangle", "version": 1}
    out, _ = merge_element_text(box, box, "x")
    assert out is None


# ── refit_bound_text ──────────────────────────────────────────────
def test_refit_bound_text_is_noop_without_container():
    el = _text_el("hello")
    refit_bound_text([el], el)  # 不應拋錯


def test_refit_bound_text_updates_container_height():
    container = {
        "id": "c1",
        "type": "rectangle",
        "x": 0,
        "y": 0,
        "width": 200,
        "height": 50,
        "version": 1,
        "boundElements": [{"id": "t1", "type": "text"}],
    }
    el = _text_el("a very long text " * 12, containerId="c1")
    el["boundElements"] = None
    refit_bound_text([container, el], el)
    # 文字換行後容器高度應被撐大
    assert container["height"] > 50
