"""元素級合併的回歸測試（多人協作基礎）。

背景：原本同步是「整份替換 + revision 樂觀鎖」，兩個使用者同時改**不同**元素時，
第二個送出必定 409，使用者只會看到「白板已被其他端更新」而被迫重新載入 ——
等於多人協作不可用。

本測試驗證合併規則與 API 行為。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import boardio  # noqa: E402
import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AUTH = {"Authorization": "Bearer unit-test-token"}


def _el(eid, version=1, updated=1000.0, x=0.0, text="a", deleted=False):
    return {
        "id": eid,
        "type": "rectangle",
        "x": x,
        "y": 0.0,
        "width": 100.0,
        "height": 50.0,
        "angle": 0,
        "strokeColor": "#1e1e1e",
        "backgroundColor": "transparent",
        "fillStyle": "solid",
        "strokeWidth": 2,
        "strokeStyle": "solid",
        "roughness": 1,
        "opacity": 100,
        "groupIds": [],
        "frameId": None,
        "roundness": None,
        "seed": 1,
        "version": version,
        "versionNonce": 2,
        "isDeleted": deleted,
        "updated": updated,
        "link": None,
        "locked": False,
        "boundElements": [],
    }


def _text(elid, container, version=1, updated=1000.0, content="x"):
    el = _el(elid, version=version, updated=updated)
    el.update({
        "type": "text",
        "fontSize": 16,
        "fontFamily": 1,
        "text": content,
        "originalText": content,
        "textAlign": "center",
        "verticalAlign": "middle",
        "containerId": container,
        "lineHeight": 1.25,
        "autoResize": True,
    })
    return el


# ══════════════ 合併規則 ══════════════
def test_merge_keeps_both_parties_edits_on_different_elements():
    """核心情境：兩人同時改不同元素 → 兩邊的改動都要保留。"""
    server_side = [_el("a", version=2, updated=1000.0), _el("b", version=2, updated=1000.0)]
    client_side = [_el("a", version=2, updated=1000.0), _el("b", version=3, updated=2000.0)]
    merged, stats = boardio.merge_elements(server_side, client_side)
    by_id = {e["id"]: e for e in merged}
    assert set(by_id) == {"a", "b"}
    assert by_id["b"]["version"] == 3, "客戶端對 b 的新版本應被採用"
    assert stats["updated"] == ["b"]
    assert "a" not in stats["updated"], "未變動的元素不應被計入更新"


def test_merge_takes_newer_version_from_client():
    merged, _ = boardio.merge_elements(
        [_el("a", version=5, updated=1000.0)], [_el("a", version=6, updated=1500.0)]
    )
    assert merged[0]["version"] == 6


def test_merge_keeps_server_when_client_version_is_older():
    merged, stats = boardio.merge_elements(
        [_el("a", version=9, updated=3000.0)], [_el("a", version=4, updated=1000.0)]
    )
    assert merged[0]["version"] == 9
    assert stats["kept_server"] == ["a"]


def test_merge_same_version_uses_updated_timestamp():
    """同版本但內容不同 → 以 updated 較新者為準。"""
    server_side = [_el("a", version=3, updated=1000.0, x=0.0)]
    client_side = [_el("a", version=3, updated=5000.0, x=300.0)]
    merged, _ = boardio.merge_elements(server_side, client_side)
    assert merged[0]["x"] == 300.0, "updated 較新的客戶端應勝出"

    older_client = [_el("a", version=3, updated=500.0, x=999.0)]
    merged2, _ = boardio.merge_elements(server_side, older_client)
    assert merged2[0]["x"] == 0.0, "updated 較舊的客戶端應被拒絕"


def test_merge_keeps_elements_only_on_server():
    """客戶端尚未載入的元素不可被刪掉。"""
    merged, _ = boardio.merge_elements(
        [_el("a"), _el("b")], [_el("a")]
    )
    assert {e["id"] for e in merged} == {"a", "b"}


def test_merge_adds_elements_only_on_client():
    merged, stats = boardio.merge_elements([_el("a")], [_el("a"), _el("new")])
    assert {e["id"] for e in merged} == {"a", "new"}
    assert stats["added"] == ["new"]


def test_merge_propagates_deletion():
    """Excalidraw 刪除元素是 isDeleted=true + version 遞增 → 必須跟著合併。"""
    server_side = [_el("a", version=2), _el("b", version=2)]
    client_side = [_el("a", version=3, deleted=True), _el("b", version=2)]
    merged, _ = boardio.merge_elements(server_side, client_side)
    by_id = {e["id"]: e for e in merged}
    assert by_id["a"]["isDeleted"] is True, "刪除必須被合併進去"


def test_merge_is_order_stable():
    server_side = [_el("a"), _el("b"), _el("c")]
    merged, _ = boardio.merge_elements(server_side, [_el("c"), _el("a")])
    assert [e["id"] for e in merged] == ["a", "b", "c"]


# ══════════════ API 行為 ══════════════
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
    monkeypatch.setattr(server, "TASK_DONE_FILE", tmp_path / "task_done.json")
    monkeypatch.setattr(server, "FRONTEND_DIR", PROJECT / "frontend")
    server.board_store = server.BoardStore()
    server.init_default_files()


def _client(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    return TestClient(server.app, client=("127.0.0.1", 40000))


def _revision(client) -> int:
    res = client.get("/api/board/state", headers=AUTH)
    return int(res.json().get("revision") or 0)


def test_sync_with_stale_revision_merges_instead_of_409(monkeypatch, tmp_path):
    """兩個端各自改不同元素 → 第二個端應合併成功，不是 409。"""
    with _client(monkeypatch, tmp_path) as client:
        base = _revision(client)
        # 端 A：放入元素 a
        res_a = client.post(
            "/api/board/sync",
            json={"elements": [_el("a", version=1)], "baseRevision": base},
            headers=AUTH,
        )
        assert res_a.status_code == 200, res_a.text
        rev_a = res_a.json()["revision"]

        # 端 B：手上是舊的場景（只有自己的 b），baseRevision 過期
        res_b = client.post(
            "/api/board/sync",
            json={
                "elements": [_el("b", version=1)],
                "baseRevision": rev_a - 1,
            },
            headers=AUTH,
        )
        assert res_b.status_code == 200, f"過期 baseRevision 應合併而非 409：{res_b.text}"
        body = res_b.json()
        assert body["merged"] is True
        assert "b" in body["merge_stats"]["added"]

        state = client.get("/api/board/state", headers=AUTH).json()
        ids = {e["id"] for e in state["elements"]}
        assert {"a", "b"} <= ids, "雙方的元素都必須保留"


def test_sync_merge_is_idempotent(monkeypatch, tmp_path):
    """重送同一份內容不應無意義 bump revision。"""
    with _client(monkeypatch, tmp_path) as client:
        base = _revision(client)
        elements = [_el("a", version=1)]
        res1 = client.post(
            "/api/board/sync",
            json={"elements": elements, "baseRevision": base},
            headers=AUTH,
        )
        assert res1.status_code == 200
        rev1 = res1.json()["revision"]

        res2 = client.post(
            "/api/board/sync",
            json={"elements": elements, "baseRevision": rev1},
            headers=AUTH,
        )
        assert res2.status_code == 200
        assert res2.json()["revision"] == rev1, "內容未變不應 bump revision"


def test_force_overwrite_still_replaces_everything(monkeypatch, tmp_path):
    """force 仍是整份覆蓋（使用者明確指定），不受合併影響。"""
    with _client(monkeypatch, tmp_path) as client:
        base = _revision(client)
        client.post(
            "/api/board/sync",
            json={"elements": [_el("a", version=1)], "baseRevision": base},
            headers=AUTH,
        )
        rev = _revision(client)
        res = client.post(
            "/api/board/sync",
            json={"elements": [_el("z", version=1)], "baseRevision": rev, "force": True},
            headers=AUTH,
        )
        assert res.status_code == 200
        state = client.get("/api/board/state", headers=AUTH).json()
        ids = {e["id"] for e in state["elements"]}
        assert "z" in ids
        assert "a" not in ids, "force 應整份覆蓋"


def test_empty_scene_still_refused_without_force(monkeypatch, tmp_path):
    """空場景保護不可因合併而被繞過。"""
    with _client(monkeypatch, tmp_path) as client:
        base = _revision(client)
        client.post(
            "/api/board/sync",
            json={"elements": [_el("a", version=1)], "baseRevision": base},
            headers=AUTH,
        )
        rev = _revision(client)
        res = client.post(
            "/api/board/sync",
            json={"elements": [], "baseRevision": rev - 1},
            headers=AUTH,
        )
        # 合併路徑不會刪掉伺服器端元素 → 不是空場景覆蓋
        assert res.status_code == 200
        state = client.get("/api/board/state", headers=AUTH).json()
        assert {e["id"] for e in state["elements"]} >= {"a"}, "伺服器端元素不可被空場景清掉"


def test_missing_base_revision_still_428(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/sync", json={"elements": [_el("a")]}, headers=AUTH)
        assert res.status_code == 428
