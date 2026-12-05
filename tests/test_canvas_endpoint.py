"""成品畫布端點回歸測試。

背景：SPEC §3 預期入口包含 /canvas，但 /canvas 原本只認 header/cookie 認證，
不接受 ?token= 查詢參數，導致 SPEC 明列的入口 http://<tailscale>:18790/canvas
直接回 401，而 /board?token= 可用 — 入口行為不一致。

本測試鎖定：
- ?token=<正確> → 200，並設定 HttpOnly + SameSite=strict cookie
- ?token=<錯誤> → 401
- 無任何憑證 → 401
- Authorization / x-openclaw-token header → 仍為 200（不得退化既有行為）
"""
from __future__ import annotations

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
TOKEN = "unit-test-token"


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
    monkeypatch.setattr(server, "FRONTEND_DIR", PROJECT / "frontend")
    server.board_store = server.BoardStore()
    server.init_default_files()
    server.CANVAS_OUTPUT_FILE.write_text(
        "<!DOCTYPE html><html lang='zh-Hant-TW'><body><h1>成品</h1></body></html>",
        encoding="utf-8",
    )
    return TestClient(server.app)


def test_canvas_accepts_query_token(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/canvas", params={"token": TOKEN})
        assert res.status_code == 200, "/canvas?token= 必須可用（SPEC 明列入口）"
        assert "成品" in res.text
        assert "wb_token" in res.cookies, "帶 token 進入應設定 cookie"
        cookie = res.headers.get("set-cookie", "")
        assert "HttpOnly" in cookie
        assert "SameSite=strict" in cookie.replace("samesite", "SameSite")


def test_canvas_rejects_wrong_token(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/canvas", params={"token": "wrong-token"})
        assert res.status_code == 401


def test_canvas_requires_auth(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        assert client.get("/canvas").status_code == 401


def test_canvas_still_accepts_header_auth(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        assert client.get("/canvas", headers=AUTH).status_code == 200
        assert (
            client.get("/canvas", headers={"x-openclaw-token": TOKEN}).status_code
            == 200
        )
