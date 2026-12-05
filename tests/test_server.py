"""server.py 整合測試：revision 樂觀鎖、拓撲重建、認證。"""
from __future__ import annotations

import pytest

import os
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AUTH = {"Authorization": "Bearer unit-test-token"}


def _patch_paths(monkeypatch, tmp_path):
    snaps = tmp_path / "snapshots"
    trash = snaps / ".trash"
    snaps.mkdir(parents=True, exist_ok=True)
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
    server.board_store = server.BoardStore()
    server.init_default_files()


def _client(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    return TestClient(server.app)


def test_health_ok(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/api/health")
        assert res.status_code == 200
        assert res.json()["status"] == "ok"


def test_state_requires_auth(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/api/board/state")
        assert res.status_code == 401


def test_state_returns_revision(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/api/board/state", headers=AUTH)
        assert res.status_code == 200
        assert res.json()["revision"] >= 1


def test_sync_accepts_matching_revision(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        state = client.get("/api/board/state", headers=AUTH).json()
        rev = state["revision"]
        res = client.post(
            "/api/board/sync",
            headers=AUTH,
            json={
                "elements": state["elements"],
                "appState": {"viewBackgroundColor": "#ffffff"},
                "selectedIds": [],
                "baseRevision": rev,
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        # 內容未變更 → 不 bump revision（修掉無意義回寫迴圈）
        assert body["revision"] == rev


def test_sync_with_changed_content_bumps_revision(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        state = client.get("/api/board/state", headers=AUTH).json()
        rev = state["revision"]
        elements = list(state["elements"]) + [
            {"id": "new1", "type": "rectangle", "x": 10, "y": 10, "width": 50, "height": 50}
        ]
        res = client.post(
            "/api/board/sync",
            headers=AUTH,
            json={
                "elements": elements,
                "selectedIds": [],
                "baseRevision": rev,
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["revision"] == rev + 1


def test_sync_with_stale_revision_merges_without_data_loss(monkeypatch, tmp_path):
    """過期的 baseRevision 改為「元素級合併」，而不是整份 409。

    理由：整份 409 讓「兩人同時改不同元素」完全不可用（第二個送出必失敗）。
    合併以元素 version 為準，既保留雙方變更，也不會丟掉伺服器端既有元素。
    """
    with _client(monkeypatch, tmp_path) as client:
        state = client.get("/api/board/state", headers=AUTH).json()
        rev = state["revision"]
        before_ids = {el["id"] for el in state["elements"]}
        stale = rev - 1 if rev > 1 else rev + 99
        res = client.post(
            "/api/board/sync",
            headers=AUTH,
            json={
                "elements": state["elements"],
                "selectedIds": [],
                "baseRevision": stale,
            },
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["merged"] is True
        after = client.get("/api/board/state", headers=AUTH).json()
        after_ids = {el["id"] for el in after["elements"]}
        assert before_ids <= after_ids, "合併不得遺失伺服器端既有元素"
        assert after["revision"] >= rev, "revision 不得倒退"


def test_write_state_still_raises_on_stale_base_revision(tmp_path):
    """底層 write_state 仍維持嚴格語意（無合併策略時拋 RevisionConflict）。"""
    import boardio as _boardio

    path = tmp_path / "board_state.json"
    _boardio.write_state([], path=path)
    first = _boardio.read_state(path)
    with pytest.raises(_boardio.RevisionConflict):
        _boardio.write_state([], path=path, base_revision=first["revision"] - 1)


def test_sync_without_base_revision_is_rejected(monkeypatch, tmp_path):
    """baseRevision 為必填：缺少版本號的請求不得無條件覆寫整張白板。"""
    with _client(monkeypatch, tmp_path) as client:
        state = client.get("/api/board/state", headers=AUTH).json()
        res = client.post(
            "/api/board/sync",
            headers=AUTH,
            json={"elements": state["elements"], "selectedIds": []},
        )
        assert res.status_code == 428


def test_topology_marks_large_rectangle_as_section(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        from elements import make_box_with_text, make_section

        sec, title = make_section("secA", "secAt", 0, 0, 600, 400, "分區A")
        sticky_box, sticky_label = make_sticky_pair()
        elements = [sec, title, sticky_box, sticky_label]
        rev = client.get("/api/board/state", headers=AUTH).json()["revision"]
        res = client.post(
            "/api/board/sync",
            headers=AUTH,
            json={"elements": elements, "selectedIds": [], "baseRevision": rev},
        )
        assert res.status_code == 200
        topo = client.get("/api/board/topology", headers=AUTH).json()
        assert any(s["id"] == "secA" for s in topo["sections"])
        assert any(n["id"] == "sticky1" for n in topo["nodes"])


def make_sticky_pair():
    from elements import make_sticky

    return make_sticky("sticky1", "sticky1t", 50, 50, 160, 120, "便利貼內容")


def test_board_route_sets_cookie(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/board")
        assert res.status_code == 401
        res2 = client.get("/board", params={"token": "unit-test-token"})
        assert res2.status_code == 200
        assert "wb_token" in res2.cookies
