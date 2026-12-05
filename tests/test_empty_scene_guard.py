"""空場景保護與載入護欄的回歸測試。

背景：實測發現「開啟白板頁面會把伺服器上的白板清空」。
根因：Excalidraw 掛載時先觸發一次空場景 onChange；前端同步延遲 700ms，
等它送出時 baseRevision 已是伺服器最新值 → 空場景被當成合法覆蓋寫入。

修法兩層：
1. 前端：載入護欄（初始場景套用完成前不同步）
2. 伺服器：空場景保護（任何整份替換路徑若帶空元素清單且伺服器非空 → 明確失敗）
"""
from __future__ import annotations

import json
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


def _el(el_id="e1"):
    return {
        "id": el_id, "type": "rectangle", "x": 10, "y": 10,
        "width": 100, "height": 80, "angle": 0,
        "strokeColor": "#1b1b1f", "backgroundColor": "#a5d8ff",
        "fillStyle": "solid", "strokeWidth": 2, "strokeStyle": "solid",
        "roughness": 1, "opacity": 100, "frameId": None,
        "isDeleted": False, "locked": False, "seed": 3, "version": 1,
        "versionNonce": 4, "scale": [1, 1],
    }


def test_empty_scene_cannot_replace_non_empty_board(monkeypatch, tmp_path):
    """空場景不得覆蓋非空白板。"""
    _patch_paths(monkeypatch, tmp_path)
    path = tmp_path / "board_state.json"
    st = boardio.write_state(elements=[_el()], path=path)

    with pytest.raises(boardio.EmptySceneRefused):
        boardio.write_state(elements=[], base_revision=st["revision"], path=path)

    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert len(on_disk["elements"]) >= 1, "白板內容必須完好"


def test_force_allows_empty_scene(monkeypatch, tmp_path):
    """使用者明確要求清空時（force）仍可執行。"""
    _patch_paths(monkeypatch, tmp_path)
    path = tmp_path / "board_state.json"
    boardio.write_state(elements=[_el()], path=path)

    st = boardio.write_state(elements=[], force=True, path=path)
    assert st["elements"] == []


def test_empty_scene_allowed_when_board_already_empty(monkeypatch, tmp_path):
    """本來就空的白板，空場景同步是正常的。"""
    _patch_paths(monkeypatch, tmp_path)
    path = tmp_path / "board_state.json"
    # init_default_files() 會先建立預設歡迎元素 → 先以 force 清空
    boardio.write_state(elements=[], force=True, path=path)
    st = boardio.write_state(elements=[], path=path)
    assert st["elements"] == []


def test_sync_endpoint_returns_409_for_empty_scene(monkeypatch, tmp_path):
    """API 層：空場景同步 → 409，且白板內容不變。"""
    _patch_paths(monkeypatch, tmp_path)
    with TestClient(server.app) as client:
        before = client.get("/api/board/state", headers=AUTH).json()
        rev = before["revision"]
        count_before = len(before["elements"])

        res2 = client.post(
            "/api/board/sync", headers=AUTH,
            json={"baseRevision": rev, "elements": []},
        )
        assert res2.status_code == 409
        body = res2.json()
        assert body["ok"] is False
        assert body["conflict"] is True
        assert "空場景" in body["error"]

        state = client.get("/api/board/state", headers=AUTH).json()
        assert len(state["elements"]) == count_before, "白板內容必須完好"
        assert state["revision"] == rev, "被拒絕的寫入不得 bump revision"


def test_frontend_has_hydration_guard():
    """前端必須有載入護欄，且在同步前就擋下。"""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    assert "var hydrating = useRef(true)" in html, "前端缺少載入護欄"
    assert "if (hydrating.current) {" in html, "handleChange 必須先檢查載入護欄"
    # 護欄必須在 scheduleSync 之前
    guard = html.index("if (hydrating.current) {")
    sync = html.index("scheduleSync(elements, appState, selected);")
    assert guard < sync, "護欄必須在同步呼叫之前"


def test_frontend_layout_does_not_cover_excalidraw_ui():
    """Excalidraw 容器不可再用 inset:0 疊在固定列底下，否則原生 UI 會被蓋住。"""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    assert ".canvas-host { position: absolute; inset: 0; }" not in html, \
        "canvas-host 仍佔滿視窗，Excalidraw 原生 UI 會被固定列遮蔽"
    assert "grid-template-rows: auto minmax(0, 1fr) auto;" in html, \
        "應以三列 grid 讓 Excalidraw 拿到扣除上下列後的空間"
    assert ".topbar {" in html and "position: fixed;" not in html.split(".topbar {")[1].split("}")[0], \
        "topbar 應為 grid 列而非 fixed overlay"
