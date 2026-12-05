"""OpenClaw Portal 整合的認證回歸測試。

背景：白板同時以兩種方式對外提供服務 ——
  1. 直接路徑：Tailscale IP（http://100.64.0.1:18790）→ 必須帶白板權杖
  2. Portal 路徑：經 OpenClaw Portal 代理（本機 loopback 轉送）→ Gateway 端已完成 bearer 驗證

關鍵安全性質：**遠端客戶端不得藉由自帶 x-forwarded-* 標頭繞過白板權杖**。
因此「代理信任」只對 loopback 對端生效。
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
PROXY_HEADERS = {"x-forwarded-host": "example-host.ts.net", "x-forwarded-proto": "https"}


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


def _client(monkeypatch, tmp_path, peer=("127.0.0.1", 40000)):
    _patch_paths(monkeypatch, tmp_path)
    return TestClient(server.app, client=peer)


def test_loopback_proxy_request_is_authorized(monkeypatch, tmp_path):
    """loopback 對端 + OpenClaw Portal 的轉送標頭 → 免權杖放行。"""
    with _client(monkeypatch, tmp_path, peer=("127.0.0.1", 40000)) as client:
        res = client.get("/api/board/state", headers=PROXY_HEADERS)
        assert res.status_code == 200, "loopback 代理轉送應被信任"


def test_remote_peer_cannot_spoof_proxy_headers(monkeypatch, tmp_path):
    """遠端客戶端自帶 x-forwarded-* 標頭 → 必須仍回 401（認證繞過防線）。"""
    with _client(monkeypatch, tmp_path, peer=("100.64.99.99", 40000)) as client:
        res = client.get("/api/board/state", headers=PROXY_HEADERS)
        assert res.status_code == 401, "遠端不得藉偽造轉送標頭繞過權杖"


def test_loopback_without_proxy_headers_still_requires_token(monkeypatch, tmp_path):
    """loopback 對端但沒有轉送標頭 → 仍需權杖（不能無條件放行 loopback）。"""
    with _client(monkeypatch, tmp_path, peer=("127.0.0.1", 40000)) as client:
        assert client.get("/api/board/state").status_code == 401


def test_token_still_works_from_any_peer(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path, peer=("100.64.99.99", 40000)) as client:
        assert client.get("/api/board/state", headers=AUTH).status_code == 200


def test_board_page_served_via_proxy_without_token(monkeypatch, tmp_path):
    """經代理轉送的 /board 應直接回白板頁面，而不是權杖輸入頁。"""
    with _client(monkeypatch, tmp_path, peer=("127.0.0.1", 40000)) as client:
        res = client.get("/board", headers=PROXY_HEADERS)
        assert res.status_code == 200
        assert "白板存取權杖" not in res.text, "不該回權杖輸入頁"
        assert "Excalidraw" in res.text or "excalidraw" in res.text.lower()


def test_canvas_served_via_proxy_without_token(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path, peer=("127.0.0.1", 40000)) as client:
        server.CANVAS_OUTPUT_FILE.write_text("<html>成品</html>", encoding="utf-8")
        res = client.get("/canvas", headers=PROXY_HEADERS)
        assert res.status_code == 200
        assert "成品" in res.text


def test_peer_ipv4_mapped_ipv6_is_trusted(monkeypatch, tmp_path):
    """::ffff:127.0.0.1 形式的對端也要視為 loopback。"""
    with _client(monkeypatch, tmp_path, peer=("::ffff:127.0.0.1", 40000)) as client:
        assert client.get("/api/board/state", headers=PROXY_HEADERS).status_code == 200
