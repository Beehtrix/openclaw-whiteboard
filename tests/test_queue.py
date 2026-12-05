"""白板任務佇列的回歸測試。

第二輪複審 P2-6 指出的問題：「第一輪宣稱已補佇列測試，實際完全沒補」。
本檔鎖住佇列的關鍵行為，避免日後改動時靜默劣化：

- enqueue_task 的入隊排序與 queue_position 語意
- pump_queue 的 busy / empty 兩個分支
- Gateway admission timeout → 任務重新排隊 + 設定重試時間 + retry_note
- task_done.json 閘門 → 放行下一個任務（這是佇列能前進的唯一機制）
- 任務逾時 → 如實標記 failed
- 服務重啟 → 排隊中的任務復原、進行中的任務標記失敗
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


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


@pytest.fixture(autouse=True)
def _reset_queue_state(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    server.QUEUE.clear()
    server.JOBS.clear()
    server.INFLIGHT = None
    server._next_retry_at = 0.0
    yield
    server.QUEUE.clear()
    server.JOBS.clear()
    server.INFLIGHT = None
    server._next_retry_at = 0.0


def _stub_trigger(monkeypatch, result):
    async def _fake(message):
        _fake.messages.append(message)
        return result

    _fake.messages = []
    monkeypatch.setattr(server, "trigger_agent", _fake)
    return _fake


# ---------------------------------------------------------------------------
# enqueue_task
# ---------------------------------------------------------------------------
def test_enqueue_task_sets_queued_status_and_position(monkeypatch, tmp_path):
    job = server.enqueue_task("ask", "畫一張圖", [])
    assert job["status"] == "queued"
    # queue_position 是「整條管線中的順位」：沒有進行中任務時，第一個排隊者是第 1 位
    assert job["queue_position"] == 1
    assert len(server.QUEUE) == 1
    assert server.QUEUE[0]["task_id"] == job["id"]


def test_enqueue_task_preserves_fifo_order(monkeypatch, tmp_path):
    first = server.enqueue_task("ask", "第一個", [])
    second = server.enqueue_task("ask", "第二個", [])
    third = server.enqueue_task("ask", "第三個", [])
    assert [item["task_id"] for item in server.QUEUE] == [
        first["id"], second["id"], third["id"]
    ]
    # 位置依序遞增（base=0，因尚無進行中任務）
    assert [item["job"]["queue_position"] for item in server.QUEUE] == [1, 2, 3]


def test_update_positions_uses_inflight_base(monkeypatch, tmp_path):
    server.INFLIGHT = {"task_id": "job_running", "job": {"id": "job_running"}}
    server.enqueue_task("ask", "排隊中", [])
    server.enqueue_task("ask", "排隊中2", [])
    positions = [item["job"]["queue_position"] for item in server.QUEUE]
    # 有進行中任務時，它算第 1 位，排隊者依序為 2、3
    assert positions == [2, 3], "有進行中任務時，排隊順位要接在進行中任務之後"


# ---------------------------------------------------------------------------
# pump_queue 分支
# ---------------------------------------------------------------------------
def test_pump_queue_returns_empty_when_no_task(monkeypatch, tmp_path):
    result = asyncio.run(server.pump_queue())
    assert result["dispatched"] is False
    assert result["reason"] == "empty"


def test_pump_queue_returns_busy_when_inflight(monkeypatch, tmp_path):
    server.INFLIGHT = {"task_id": "job_running", "job": {"id": "job_running"}}
    server.enqueue_task("ask", "排隊中", [])
    result = asyncio.run(server.pump_queue())
    assert result["dispatched"] is False
    assert result["reason"] == "busy"
    assert result["inflight"] == "job_running"
    assert len(server.QUEUE) == 1, "busy 時不得取出佇列頭部"


def test_pump_queue_dispatches_head_and_marks_running(monkeypatch, tmp_path):
    stub = _stub_trigger(monkeypatch, {"ok": True, "detail": {"runId": "run-123"}})
    job = server.enqueue_task("ask", "畫一張圖", [])
    result = asyncio.run(server.pump_queue())
    assert result["dispatched"] is True
    assert len(server.QUEUE) == 0, "取出後應從佇列移除"
    assert server.INFLIGHT is not None
    assert server.INFLIGHT["task_id"] == job["id"]
    assert server.INFLIGHT["run_id"] == "run-123"
    assert server.JOBS[job["id"]]["status"] == "running"
    assert stub.messages, "應已送出 hook 訊息"


# ---------------------------------------------------------------------------
# admission timeout：Gateway 忙碌時自動重試而非判死
# ---------------------------------------------------------------------------
def test_admission_timeout_requeues_task_with_retry_note(monkeypatch, tmp_path):
    _stub_trigger(
        monkeypatch,
        {"ok": False, "error": "hook agent run did not start before admission timeout"},
    )
    job = server.enqueue_task("ask", "畫一張圖", [])
    head = server.QUEUE[0]
    before = time.time()
    asyncio.run(server.pump_queue())

    assert len(server.QUEUE) == 1, "admission timeout 後任務必須回到佇列"
    assert server.QUEUE[0]["task_id"] == job["id"]
    assert server.QUEUE[0] is head, "必須把原本的佇列頭部物件放回頭部（優先重試）"
    assert server.INFLIGHT is None, "admission timeout 不得視為已開始"
    assert server._next_retry_at >= before, "必須設定下次重試時間"
    assert server._next_retry_at <= time.time() + server.RETRY_DELAY_SEC + 1
    assert server.JOBS[job["id"]]["status"] == "queued"
    assert "重試" in (server.JOBS[job["id"]].get("retry_note") or "")


def test_admission_timeout_error_keeps_task_at_queue_head(monkeypatch, tmp_path):
    _stub_trigger(monkeypatch, {"ok": False, "error": "did not start before admission timeout"})
    first = server.enqueue_task("ask", "第一個", [])
    second = server.enqueue_task("ask", "第二個", [])
    asyncio.run(server.pump_queue())
    assert server.QUEUE[0]["task_id"] == first["id"], "重試必須優先於新任務"
    assert server.QUEUE[1]["task_id"] == second["id"]


def test_non_timeout_failure_marks_job_failed(monkeypatch, tmp_path):
    _stub_trigger(monkeypatch, {"ok": False, "error": "hook 回應格式錯誤"})
    job = server.enqueue_task("ask", "畫一張圖", [])
    asyncio.run(server.pump_queue())
    assert len(server.QUEUE) == 0, "非 timeout 的失敗不得重新排隊"
    assert server.JOBS[job["id"]]["status"] == "failed"
    assert "hook 回應格式錯誤" in server.JOBS[job["id"]]["error"]


# ---------------------------------------------------------------------------
# task_done.json 閘門
# ---------------------------------------------------------------------------
def test_task_done_file_releases_next_task(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "TASK_WATCH_INTERVAL_SEC", 0.01)
    _stub_trigger(monkeypatch, {"ok": True, "detail": {"runId": "run-1"}})
    job = server.enqueue_task("ask", "畫一張圖", [])
    asyncio.run(server.pump_queue())
    assert server.INFLIGHT is not None

    # AI 寫入完成標記
    server.TASK_DONE_FILE.write_text(
        json.dumps({"task_id": job["id"], "status": "done", "summary": "完成"}),
        encoding="utf-8",
    )

    async def scenario():
        watcher = asyncio.create_task(server.watch_tasks())
        for _ in range(200):
            if server.INFLIGHT is None:
                break
            await asyncio.sleep(0.01)
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())

    assert server.INFLIGHT is None, "task_done.json 必須放行進行中的任務"
    assert server.JOBS[job["id"]]["status"] == "done"
    assert server.JOBS[job["id"]]["summary"] == "完成"


def test_task_done_file_with_wrong_task_id_does_not_release(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "TASK_WATCH_INTERVAL_SEC", 0.01)
    _stub_trigger(monkeypatch, {"ok": True, "detail": {"runId": "run-1"}})
    job = server.enqueue_task("ask", "畫一張圖", [])
    asyncio.run(server.pump_queue())

    server.TASK_DONE_FILE.write_text(
        json.dumps({"task_id": "job_其他任務", "status": "done"}),
        encoding="utf-8",
    )

    async def scenario():
        watcher = asyncio.create_task(server.watch_tasks())
        await asyncio.sleep(0.2)
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    assert server.INFLIGHT is not None, "task_id 不符不得放行"
    assert server.JOBS[job["id"]]["status"] == "running"


def test_task_timeout_marks_job_failed(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "TASK_WATCH_INTERVAL_SEC", 0.01)
    _stub_trigger(monkeypatch, {"ok": True, "detail": {"runId": "run-1"}})
    job = server.enqueue_task("ask", "畫一張圖", [])
    asyncio.run(server.pump_queue())
    # 把截止時間設為過去
    server.INFLIGHT["deadline"] = time.time() - 1

    async def scenario():
        watcher = asyncio.create_task(server.watch_tasks())
        for _ in range(200):
            if server.INFLIGHT is None:
                break
            await asyncio.sleep(0.01)
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())
    assert server.INFLIGHT is None
    assert server.JOBS[job["id"]]["status"] == "failed"
    assert "逾時" in server.JOBS[job["id"]]["error"]


def test_task_done_dispatches_next_queued_task(monkeypatch, tmp_path):
    """task_done.json 不只是放行進行中任務，還必須真的派出下一個排隊任務。

    這是佇列能前進的關鍵路徑（server.watch_tasks 在清掉 INFLIGHT 後會
    呼叫 pump_queue）；若這裡壞掉，佇列會卡住不再前進。
    """
    monkeypatch.setattr(server, "TASK_WATCH_INTERVAL_SEC", 0.01)
    stub = _stub_trigger(monkeypatch, {"ok": True, "detail": {"runId": "run-1"}})

    first = server.enqueue_task("ask", "第一個任務", [])
    second = server.enqueue_task("ask", "第二個任務", [])
    asyncio.run(server.pump_queue())
    assert server.INFLIGHT["task_id"] == first["id"]

    server.TASK_DONE_FILE.write_text(
        json.dumps({"task_id": first["id"], "status": "done", "summary": "第一個完成"}),
        encoding="utf-8",
    )

    async def scenario():
        watcher = asyncio.create_task(server.watch_tasks())
        for _ in range(300):
            if server.INFLIGHT is not None and server.INFLIGHT["task_id"] == second["id"]:
                break
            await asyncio.sleep(0.01)
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass

    asyncio.run(scenario())

    assert server.JOBS[first["id"]]["status"] == "done"
    assert server.INFLIGHT is not None, "下一個任務必須被派出成為進行中任務"
    assert server.INFLIGHT["task_id"] == second["id"], "必須派出的是佇列中的下一筆"
    assert server.JOBS[second["id"]]["status"] == "running"
    assert len(stub.messages) == 2, "第二個任務必須真的送出 hook 訊息"


# ---------------------------------------------------------------------------
# 服務重啟恢復
# ---------------------------------------------------------------------------
def test_lifespan_restores_queued_and_fails_running_jobs(monkeypatch, tmp_path):
    _stub_trigger(monkeypatch, {"ok": True, "detail": {"runId": "run-restart"}})

    queued_job = {
        "id": "job_queued_1", "kind": "ask", "status": "queued",
        "prompt": "恢復用的任務", "created_at": "2026-11-23T00:00:00",
        "updated_at": "2026-11-23T00:00:00", "run_id": None, "error": None,
    }
    running_job = {
        "id": "job_running_1", "kind": "ask", "status": "running",
        "prompt": "重啟前進行中的任務", "created_at": "2026-11-23T00:00:00",
        "updated_at": "2026-11-23T00:00:00", "run_id": "run-x", "error": None,
    }
    server.JOB_STATE_FILE.write_text(
        json.dumps({"jobs": [queued_job, running_job]}), encoding="utf-8"
    )

    with TestClient(server.app) as client:
        assert client.get("/api/health").status_code == 200

    queued_ids = [item["task_id"] for item in server.QUEUE]
    assert "job_queued_1" in queued_ids, "排隊中的任務必須在重啟後復原"
    assert server.JOBS["job_running_1"]["status"] == "failed"
    assert "服務重啟" in server.JOBS["job_running_1"]["error"]
