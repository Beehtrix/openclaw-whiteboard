"""同一元素字元級合併的端到端測試（多人協作同時編輯同一段文字）。

情境
----
兩位使用者同時編輯**同一個**文字元素：

- A 在中間插入字：hello world → hello brave world
- B 在結尾補字：hello world → hello world!

元素級 LWW 會讓其中一方的修改整段消失；字元級三方合併（textcrdt）
以共同祖先「hello world」為基準，兩邊的修改都保留。

流程
----
1. 伺服器建立文字元素（version 1）→ 寫入文字歷史
2. A、B 各自在 version 1 的基礎上改出 version 2
3. A 先送出（baseRevision 過期 → 走合併路徑）
4. B 再送出（baseRevision 更過期 → 走合併路徑）→ 應保留 A 與 B 兩邊的修改
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import boardio  # noqa: E402
import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AUTH = {"Authorization": "Bearer unit-test-token"}


def _patch_paths(monkeypatch, tmp_path):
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
    monkeypatch.setattr(server, "FRONTEND_DIR", PROJECT / "frontend")


def _client(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    return TestClient(server.app)


def _text_el(content, version=1, updated=1000.0, eid="t1"):
    return {
        "id": eid,
        "type": "text",
        "x": 0.0,
        "y": 0.0,
        "width": 200.0,
        "height": 25.0,
        "angle": 0,
        "strokeColor": "#1e1e1e",
        "backgroundColor": "transparent",
        "fillStyle": "solid",
        "strokeWidth": 2,
        "strokeStyle": "solid",
        "roughness": 0,
        "opacity": 100,
        "groupIds": [],
        "frameId": None,
        "roundness": None,
        "seed": 1,
        "version": version,
        "versionNonce": version,
        "isDeleted": False,
        "updated": updated,
        "link": None,
        "locked": False,
        "boundElements": [],
        "fontSize": 20,
        "fontFamily": 2,
        "text": content,
        "originalText": content,
        "textAlign": "left",
        "verticalAlign": "top",
        "containerId": None,
        "lineHeight": 1.25,
        "autoResize": True,
    }


def _text_of(elements, eid="t1"):
    for el in elements:
        if el.get("id") == eid:
            return el.get("originalText") or el.get("text")
    return None


def _elements(client):
    """同步回應不含 elements，需另外讀 state。"""
    resp = client.get("/api/board/state", headers=AUTH)
    assert resp.status_code == 200, resp.text
    return resp.json()["elements"]


def test_text_history_is_recorded_on_write(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        resp = client.post(
            "/api/board/sync",
            json={"baseRevision": 0, "elements": [_text_el("hello world")]},
            headers=AUTH,
        )
        assert resp.status_code == 200, resp.text
        history_file = tmp_path / "text_history.json"
        assert history_file.exists()
        history = boardio.read_text_history(history_file)
        assert "t1" in history
        assert history["t1"][-1]["t"] == "hello world"


def test_concurrent_edits_to_same_text_are_merged(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        # 步驟 1：建立基礎元素（version 1）
        base = client.post(
            "/api/board/sync",
            json={"baseRevision": 0, "elements": [_text_el("hello world")]},
            headers=AUTH,
        )
        assert base.status_code == 200, base.text
        rev1 = base.json()["revision"]

        # 步驟 2：兩位使用者各自從 rev1 的內容改出 version 2
        a_el = _text_el("hello brave world", version=2, updated=2000.0)
        b_el = _text_el("hello world!", version=2, updated=2100.0)

        # 步驟 3：A 送出（baseRevision 仍填 rev1 → 走合併路徑）
        a_resp = client.post(
            "/api/board/sync",
            json={"baseRevision": rev1, "elements": [a_el]},
            headers=AUTH,
        )
        assert a_resp.status_code == 200, a_resp.text
        a_body = a_resp.json()
        assert _text_of(_elements(client)) == "hello brave world"

        # 步驟 4：B 送出（baseRevision 仍是過期的 rev1）
        b_resp = client.post(
            "/api/board/sync",
            json={"baseRevision": rev1, "elements": [b_el]},
            headers=AUTH,
        )
        assert b_resp.status_code == 200, b_resp.text
        b_body = b_resp.json()

        # 關鍵斷言：A 與 B 對同一段文字的修改都必須保留
        assert _text_of(_elements(client)) == "hello brave world!"
        # 第二次合併確實走的是字元級路徑
        assert "t1" in (b_body.get("merge_stats") or {}).get("text_merged", [])


def test_merge_without_common_ancestor_falls_back_to_element_lww(monkeypatch, tmp_path):
    """找不到共同祖先（無文字歷史）時退回元素級 LWW，不得拋錯。"""
    with _client(monkeypatch, tmp_path) as client:
        base = client.post(
            "/api/board/sync",
            json={"baseRevision": 0, "elements": [_text_el("hello world")]},
            headers=AUTH,
        )
        rev1 = base.json()["revision"]

        # 人為清掉文字歷史 → 沒有共同祖先可用
        history_file = tmp_path / "text_history.json"
        if history_file.exists():
            history_file.unlink()

        b_el = _text_el("hello world!", version=2, updated=2100.0)
        resp = client.post(
            "/api/board/sync",
            json={"baseRevision": rev1, "elements": [b_el]},
            headers=AUTH,
        )
        assert resp.status_code == 200, resp.text
        # LWW：版本相同（2 vs 2）時以 updated 較新者為準
        assert _text_of(_elements(client)) == "hello world!"
        # 沒有共同祖先 → 不得宣稱走過字元級合併
        assert not (resp.json().get("merge_stats") or {}).get("text_merged")


def test_text_merge_does_not_touch_other_elements(monkeypatch, tmp_path):
    """字元級合併只能影響被雙方同時改動的那個元素。"""
    with _client(monkeypatch, tmp_path) as client:
        other = _text_el("untouched", version=1, updated=1000.0, eid="t2")
        base = client.post(
            "/api/board/sync",
            json={"baseRevision": 0, "elements": [_text_el("hello world"), other]},
            headers=AUTH,
        )
        rev1 = base.json()["revision"]

        a_el = _text_el("hello brave world", version=2, updated=2000.0)
        b_el = _text_el("hello world!", version=2, updated=2100.0)

        client.post(
            "/api/board/sync",
            json={"baseRevision": rev1, "elements": [a_el]},
            headers=AUTH,
        )
        resp = client.post(
            "/api/board/sync",
            json={"baseRevision": rev1, "elements": [b_el]},
            headers=AUTH,
        )
        elements = _elements(client)
        assert _text_of(elements) == "hello brave world!"
        assert _text_of(elements, "t2") == "untouched"
