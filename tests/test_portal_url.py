"""現行 Control UI 入口網址（GET /api/board/portal-url）測試。

為什麼需要這個端點：
- Portal 是 Gateway 的記憶體狀態，Gateway 重啟後 hostname/port/token 全部改變。
- Gateway 端不落地保存（實測 ~/.openclaw 下無任何持久化 openclaw_portal token）。
- 因此由自癒回合把當下網址寫到 data/portal_url.json，端點讀出來供前端顯示與複製。

驗收重點：
1. 檔案不存在／內容不合法 → available=false（前端顯示「尚未取得」）。
2. 檔案含 url → available=true 且原樣回傳 url 與 updatedAt。
3. 端點需要認證（未帶 token → 401）。
"""
from __future__ import annotations

import json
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


def _client(monkeypatch, tmp_path):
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
    monkeypatch.setattr(server, "PORTAL_URL_FILE", tmp_path / "portal_url.json")
    monkeypatch.setattr(server, "FRONTEND_DIR", PROJECT / "frontend")
    server.board_store = server.BoardStore()
    server.init_default_files()
    return TestClient(server.app)


def test_portal_url_missing_file(monkeypatch, tmp_path):
    """沒有落地檔 → available=false（不是 500）。"""
    client = _client(monkeypatch, tmp_path)
    r = client.get("/api/board/portal-url", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"available": False}


def test_portal_url_returns_current_url(monkeypatch, tmp_path):
    """落地檔含 url → 原樣回傳。"""
    client = _client(monkeypatch, tmp_path)
    payload = {
        "url": "https://host.ts.net:33355/board?openclaw_portal=abc123",
        "updatedAt": "2026-11-27T17:05:26+08:00",
    }
    (tmp_path / "portal_url.json").write_text(json.dumps(payload), encoding="utf-8")
    r = client.get("/api/board/portal-url", headers=AUTH)
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is True
    assert body["url"] == payload["url"]
    assert body["updatedAt"] == payload["updatedAt"]


def test_portal_url_requires_auth(monkeypatch, tmp_path):
    """未帶 token → 401。"""
    client = _client(monkeypatch, tmp_path)
    r = client.get("/api/board/portal-url")
    assert r.status_code == 401


def test_portal_url_malformed(monkeypatch, tmp_path):
    """落地檔內容不是 dict 或缺 url → available=false。"""
    client = _client(monkeypatch, tmp_path)
    (tmp_path / "portal_url.json").write_text("[]", encoding="utf-8")
    r = client.get("/api/board/portal-url", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"available": False}

    (tmp_path / "portal_url.json").write_text(json.dumps({"updatedAt": "x"}), encoding="utf-8")
    r = client.get("/api/board/portal-url", headers=AUTH)
    assert r.status_code == 200
    assert r.json() == {"available": False}


def test_frontend_has_portal_url_ui():
    """前端必須有可發現的 UI：不能只有 API。"""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    assert "/api/board/portal-url" in html
    assert "Control UI 入口（現行）" in html
    assert "複製現行入口網址" in html