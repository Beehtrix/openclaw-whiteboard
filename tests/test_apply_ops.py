"""AI 通道新 op（update / highlight / comment）與唯讀查詢的測試。

背景
----
2026-11-26 盤點發現 AI 寫入通道（apply_board.py）只能「建立／刪除」，
無法就地更新既有元素、无法加高亮、无法留言，也沒有唯讀查詢 ——
AI 等於在盲改畫面。本輪補上三個 op 與 --query。

安全邊界
--------
- update 只接受**既有**元素 id；找不到就中止（不靜默建立同名元素）。
- update 走既有的 upsert 機制（id 命中即替換），既有元素一律保留。
- comment 只寫 discussions.json，不動畫布元素、不 bump revision。
- highlight 的矩形必須排在目標文字之前，否則半透明黃色會蓋住文字。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
sys.path.insert(0, str(PROJECT / "scripts"))
os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import apply_board  # noqa: E402
import boardio  # noqa: E402
import discussions  # noqa: E402
import elements  # noqa: E402
import server  # noqa: E402


def _patch(monkeypatch, tmp_path):
    snaps = tmp_path / "snapshots"
    snaps.mkdir(parents=True, exist_ok=True)
    trash = tmp_path / "trash"
    trash.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)
    monkeypatch.setattr(server, "SNAPSHOTS_DIR", snaps)
    monkeypatch.setattr(server, "TRASH_DIR", trash)
    monkeypatch.setattr(server, "BOARD_STATE_FILE", tmp_path / "board_state.json")
    monkeypatch.setattr(server, "BOARD_TOPOLOGY_FILE", tmp_path / "board_topology.json")
    monkeypatch.setattr(server, "COMMENTS_QUEUE_FILE", tmp_path / "comments_queue.json")
    monkeypatch.setattr(server, "CANVAS_OUTPUT_FILE", tmp_path / "canvas_output.html")
    monkeypatch.setattr(server, "JOB_STATE_FILE", tmp_path / "job_state.json")
    monkeypatch.setattr(discussions, "DISCUSSIONS_FILE", tmp_path / "discussions.json")


def _seed(els):
    boardio.write_state(els, path=server.BOARD_STATE_FILE)


def _by_id(elements):
    return {e["id"]: e for e in elements}


def _state():
    return boardio.read_state(server.BOARD_STATE_FILE)


def _sticky(text="原始便利貼", x=100, y=100):
    return elements.make_sticky("st1", "st1_text", x, y, 180, 120, text, "#fff3bf", 16)


# ── 唯讀查詢 ────────────────────────────────────────────────
def test_query_returns_container_text_and_skips_deleted(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    els = _sticky()
    els.append({
        "id": "gone", "type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10,
        "isDeleted": True,
    })
    _seed(els)

    result = apply_board.query_board()
    ids = [e["id"] for e in result["elements"]]
    assert "st1" in ids
    assert "gone" not in ids, "已刪除元素不應出現在摘要"
    assert "st1_text" not in ids, "綁定文字子元素應由容器代表，不重複列出"
    sticky = next(e for e in result["elements"] if e["id"] == "st1")
    assert sticky["text"] == "原始便利貼"


def test_query_does_not_write(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    before = _state()
    apply_board.query_board()
    after = _state()
    assert before["revision"] == after["revision"]
    assert len(before["elements"]) == len(after["elements"])


# ── update：就地更新 ────────────────────────────────────────
def test_update_changes_bound_text_of_container(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    result = apply_board.apply_spec({
        "operations": [{"op": "update", "id": "st1", "text": "改後的內容"}]
    })
    els = _by_id(_state()["elements"])
    assert "st1" in els, "既有元素必須保留"
    assert els["st1_text"]["originalText"] == "改後的內容"
    assert els["st1_text"]["containerId"] == "st1", "綁定關係不得斷掉"
    assert result["revision_after"] == result["revision_before"] + 1


def test_update_expands_container_when_text_needs_more_height(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky(text="短"))
    before = _by_id(_state()["elements"])["st1"]["height"]
    long_text = "這是一段非常長的文字，用來確認容器會被自動撐開而不是讓文字溢出框外。" * 3
    apply_board.apply_spec({
        "operations": [{
            "op": "update", "id": "st1",
            "text": long_text,
        }]
    })
    els = _by_id(_state()["elements"])
    assert els["st1"]["height"] > before, "文字變長時容器必須撐開"
    assert els["st1_text"]["height"] <= els["st1"]["height"], "文字不得溢出容器"


def test_update_moves_element_position(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    apply_board.apply_spec({
        "operations": [{"op": "update", "id": "st1", "x": 500, "y": 600}]
    })
    els = _by_id(_state()["elements"])
    assert els["st1"]["x"] == 500
    assert els["st1"]["y"] == 600


def test_update_group_moves_members_together(monkeypatch, tmp_path):
    """同群組元素必須跟著位移。

    注意：不可用「容器 + 綁定文字」測 —— 正規化每次寫入都會依容器尺寸
    重算綁定文字的位置（fit_bound_text），會蓋掉群組位移的效果。
    因此這裡用兩個獨立的矩形驗證純位移語意。
    """
    _patch(monkeypatch, tmp_path)
    _seed([
        {"id": "r1", "type": "rectangle", "x": 100, "y": 100,
         "width": 50, "height": 50, "groupIds": ["g1"]},
        {"id": "r2", "type": "rectangle", "x": 400, "y": 400,
         "width": 50, "height": 50, "groupIds": ["g1"]},
    ])
    apply_board.apply_spec({
        "operations": [{"op": "update", "id": "r1", "x": 300, "y": 400, "group": True}]
    })
    els = _by_id(_state()["elements"])
    assert els["r1"]["x"] == 300
    assert els["r1"]["y"] == 400
    assert els["r2"]["x"] == 600, "同群組元素必須跟著位移（dx=200）"
    assert els["r2"]["y"] == 700, "同群組元素必須跟著位移（dy=300）"


def test_update_without_group_leaves_other_elements_untouched(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed([
        {"id": "r1", "type": "rectangle", "x": 100, "y": 100,
         "width": 50, "height": 50, "groupIds": ["g1"]},
        {"id": "r2", "type": "rectangle", "x": 400, "y": 400,
         "width": 50, "height": 50, "groupIds": ["g1"]},
    ])
    apply_board.apply_spec({
        "operations": [{"op": "update", "id": "r1", "x": 300, "y": 400}]
    })
    els = _by_id(_state()["elements"])
    assert els["r2"]["x"] == 400, "未指定 group 時其他元素不得跟著動"
    assert els["r2"]["y"] == 400


def test_update_unknown_id_aborts(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    before = _state()
    try:
        apply_board.apply_spec({
            "operations": [{"op": "update", "id": "nope", "text": "x"}]
        })
    except SystemExit as exc:
        assert "nope" in str(exc)
    else:
        raise AssertionError("update 找不到元素時必須中止")
    after = _state()
    assert before["revision"] == after["revision"]
    assert len(after["elements"]) == len(before["elements"])


def test_update_does_not_silently_create_new_element(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    try:
        apply_board.apply_spec({
            "operations": [{"op": "update", "id": "brand_new", "x": 10}]
        })
    except SystemExit:
        pass
    else:
        raise AssertionError("update 不得建立新元素")
    ids = {e["id"] for e in _state()["elements"]}
    assert "brand_new" not in ids


# ── highlight：螢光筆 ───────────────────────────────────────
def test_highlight_created_with_expected_style(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    apply_board.apply_spec({
        "operations": [{"op": "highlight", "id": "st1_text"}]
    })
    els = _by_id(_state()["elements"])
    hl = [e for e in els.values() if (e.get("customData") or {}).get("kind") == "highlight"]
    assert len(hl) == 1
    el = hl[0]
    assert el["backgroundColor"] == "#ffd43b"
    assert el["opacity"] == 45
    assert el["strokeColor"] == "transparent"


def test_highlight_is_layered_before_target_text(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    apply_board.apply_spec({
        "operations": [{"op": "highlight", "id": "st1_text"}]
    })
    order = [e["id"] for e in _state()["elements"]]
    hl_id = next(
        e["id"] for e in _state()["elements"]
        if (e.get("customData") or {}).get("kind") == "highlight"
    )
    assert order.index(hl_id) < order.index("st1_text"), "高亮必須排在文字之前"


def test_highlight_target_must_be_text(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    try:
        apply_board.apply_spec({
            "operations": [{"op": "highlight", "id": "st1"}]
        })
    except SystemExit as exc:
        assert "文字" in str(exc)
    else:
        raise AssertionError("highlight 目標不是文字元素時必須中止")


# ── comment：留言 ──────────────────────────────────────────
def test_comment_creates_thread_without_touching_canvas(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    before = _state()
    result = apply_board.apply_spec({
        "operations": [{
            "op": "comment", "id": "cmt1", "title": "這張有問題",
            "body": "請補上時程", "element_id": "st1",
        }]
    })
    after = _state()
    assert after["revision"] == before["revision"], "留言不應 bump 畫布 revision"
    assert len(after["elements"]) == len(before["elements"])
    threads = discussions.list_threads()
    assert len(threads) == 1
    assert threads[0]["title"] == "這張有問題"
    assert threads[0]["element_id"] == "st1"
    assert result["comments_created"] and result["comments_created"][0] == threads[0]["id"]


# ── 回歸：既有 op 仍可用 ───────────────────────────────────
def test_existing_ops_still_work(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed([])
    apply_board.apply_spec({
        "operations": [
            {"op": "section", "id": "sec1", "title": "分區", "x": 0, "y": 0,
             "width": 600, "height": 400},
            {"op": "sticky", "id": "stA", "text": "便利貼", "x": 10, "y": 20},
            {"op": "box", "id": "bA", "text": "方塊", "x": 30, "y": 40},
            {"op": "arrow", "id": "arA", "from": "stA", "to": "bA", "x": 60, "y": 50},
            {"op": "todo", "id": "tdA", "items": ["買牛奶"], "x": 100, "y": 200},
            {"op": "code", "id": "cdA", "code": "print('hi')", "x": 300, "y": 200},
        ]
    })
    ids = {e["id"] for e in _state()["elements"]}
    for expected in ("sec1", "sec1_title", "stA", "stA_text", "bA", "bA_text",
                     "arA", "tdA", "cdA"):
        assert expected in ids, "缺少元素: " + expected


def test_delete_still_works(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    apply_board.apply_spec({"operations": [{"op": "delete", "id": "st1"}]})
    ids = {e["id"] for e in _state()["elements"]}
    assert "st1" not in ids


def test_dry_run_does_not_write(monkeypatch, tmp_path):
    _patch(monkeypatch, tmp_path)
    _seed(_sticky())
    before = _state()
    result = apply_board.apply_spec(
        {"operations": [{"op": "sticky", "id": "st9", "text": "預覽"}]},
        dry_run=True,
    )
    assert result["dry_run"] is True
    after = _state()
    assert before["revision"] == after["revision"]
    assert "st9" not in {e["id"] for e in after["elements"]}
