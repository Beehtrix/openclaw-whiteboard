"""資料遺失防護的回歸測試（2026-11-25 實測事故）。

事故經過：
前端在服務重啟瞬間開啟頁面 → GET /api/board/state 失敗 → 場景維持空場景 →
1.5 秒的「保險逾時」無條件解除載入護欄 → 空場景被同步回去 →
因 baseRevision 相符而走「整份替換」路徑 → 伺服器上 21 個元素被 1 個元素蓋掉。

修法兩層：
1. **前端**：載入失敗時保持護欄並停用自動同步（loadFailedRef）。
2. **伺服器**：整份替換路徑不得靜默遺失「未標記 isDeleted 就消失」的元素。

Excalidraw 的刪除語意（實測確認）：
- 刪除後的**第一次** onChange：元素帶 isDeleted=true 仍在陣列中。
- 之後的 onChange：已刪除的元素直接從陣列消失。
→ 因此「元素帶 isDeleted 消失」= 合法刪除；「元素無 isDeleted 而消失」= 載入失敗。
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

import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AUTH = {"Authorization": "Bearer unit-test-token"}


def _el(eid, version=1, deleted=False, x=0.0):
    return {
        "id": eid, "type": "rectangle", "x": x, "y": 0.0,
        "width": 100.0, "height": 50.0, "angle": 0,
        "strokeColor": "#1e1e1e", "backgroundColor": "transparent",
        "fillStyle": "solid", "strokeWidth": 2, "strokeStyle": "solid",
        "roughness": 1, "opacity": 100, "groupIds": [], "frameId": None,
        "roundness": None, "seed": 1, "version": version, "versionNonce": 2,
        "isDeleted": deleted, "updated": 1000.0, "link": None,
        "locked": False, "boundElements": [],
    }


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


def _state(client):
    return client.get("/api/board/state", headers=AUTH).json()


def _ids(client):
    return {e["id"] for e in _state(client)["elements"]}


# ══════════════ 伺服器端保護 ══════════════
def test_missing_elements_are_preserved(monkeypatch, tmp_path):
    """場景缺少的伺服器端元素（未標記刪除）必須被保留。"""
    with _client(monkeypatch, tmp_path) as client:
        base = _state(client)["revision"]
        res = client.post(
            "/api/board/sync",
            json={"elements": [_el("ghost")], "baseRevision": base},
            headers=AUTH,
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["kept_missing"] > 0, "必須回報保留了哪些元素"
        ids = _ids(client)
        assert "ghost" in ids
        assert "welcome_box" in ids, "伺服器端元素不可被靜默刪除"


def test_is_deleted_is_applied(monkeypatch, tmp_path):
    """帶 isDeleted=true 的元素：刪除必須生效（保護不可擋掉合法刪除）。

    貼近真實情境：前端送出**完整場景**，其中一個元素標記為已刪除
    （Excalidraw 刪除後的第一次 onChange 就是這樣）。
    """
    with _client(monkeypatch, tmp_path) as client:
        base = _state(client)["revision"]
        client.post(
            "/api/board/sync",
            json={"elements": [_el("victim")], "baseRevision": base},
            headers=AUTH,
        )
        rev = _state(client)["revision"]
        # 完整場景：victim 標記刪除，其餘原封不動
        elements = []
        for el in _state(client)["elements"]:
            if el["id"] == "victim":
                el = dict(el)
                el["isDeleted"] = True
                el["version"] = (el.get("version") or 1) + 1
            elements.append(el)
        res = client.post(
            "/api/board/sync",
            json={"elements": elements, "baseRevision": rev},
            headers=AUTH,
        )
        assert res.status_code == 200
        assert res.json()["kept_missing"] == 0, "完整場景不該有元素被保留"
        state = _state(client)
        deleted = {e["id"]: e.get("isDeleted") for e in state["elements"]}
        assert deleted.get("victim") is True, "isDeleted 必須被套用"


def test_force_still_replaces_everything(monkeypatch, tmp_path):
    """使用者明確要求的整份覆蓋不受保護限制。"""
    with _client(monkeypatch, tmp_path) as client:
        base = _state(client)["revision"]
        client.post(
            "/api/board/sync",
            json={"elements": [_el("a")], "baseRevision": base},
            headers=AUTH,
        )
        rev = _state(client)["revision"]
        res = client.post(
            "/api/board/sync",
            json={"elements": [_el("z")], "baseRevision": rev, "force": True},
            headers=AUTH,
        )
        assert res.status_code == 200
        ids = _ids(client)
        assert "z" in ids
        assert "a" not in ids, "force 應整份覆蓋"


def test_empty_scene_still_refused(monkeypatch, tmp_path):
    """空場景仍然被拒（既有保護不可因新保護而失效）。"""
    with _client(monkeypatch, tmp_path) as client:
        base = _state(client)["revision"]
        client.post(
            "/api/board/sync",
            json={"elements": [_el("a")], "baseRevision": base},
            headers=AUTH,
        )
        rev = _state(client)["revision"]
        res = client.post(
            "/api/board/sync",
            json={"elements": [], "baseRevision": rev},
            headers=AUTH,
        )
        assert res.status_code == 409
        assert "a" in _ids(client)


def test_merge_path_also_preserves(monkeypatch, tmp_path):
    """合併路徑同樣不得遺失伺服器端元素。"""
    with _client(monkeypatch, tmp_path) as client:
        base = _state(client)["revision"]
        client.post(
            "/api/board/sync",
            json={"elements": [_el("a")], "baseRevision": base},
            headers=AUTH,
        )
        rev = _state(client)["revision"]
        res = client.post(
            "/api/board/sync",
            json={"elements": [_el("b")], "baseRevision": rev - 1},
            headers=AUTH,
        )
        assert res.status_code == 200
        assert res.json()["merged"] is True
        assert {"a", "b"} <= _ids(client)


# ══════════════ 前端層（靜態檢查）══════════════
def test_frontend_blocks_sync_when_load_fails():
    """前端必須在載入失敗時停用自動同步（空場景不可回寫）。"""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    assert "loadFailedRef" in html
    assert "if (loadFailedRef.current && !force) { return; }" in html, \
        "scheduleSync 必須在載入失敗時拒絕同步"
    assert "白板載入失敗" in html, "必須有載入失敗的使用者提示"
    assert "重新載入" in html, "必須提供重新載入的入口"
    # 載入失敗時不得解除載入護欄
    assert "if (sceneEmpty && serverElementCount.current > 0)" in html, \
        "保險逾時必須先檢查場景是否為空"
    assert "loadCompleted" in html, "必須追蹤載入嘗試是否已完成"
    assert "if (!loadCompleted.current)" in html, \
        "載入尚未完成時絕不可解除載入護欄（背景分頁 fetch 被節流會延遲）"
