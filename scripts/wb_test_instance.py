#!/usr/bin/env python3
"""白板測試實例：獨立 port + 獨立資料目錄。

用途：匯入／匯出等會寫入的 E2E 驗證，避免污染線上畫布
（線上畫布是 revision 110 / 21 個實存元素，不能被測試元素弄髒）。

用法：
    WHITEBOARD_TOKEN=test-token ./wb_test_instance.py 18795 /tmp/wb_test_data
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 18795
DATA = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("/tmp/wb_test_data")

os.environ.setdefault("WHITEBOARD_TOKEN", "test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "test-hook-token")

import server  # noqa: E402
import discussions  # noqa: E402
import boardio  # noqa: E402

SNAPS = DATA / "snapshots"
SNAPS.mkdir(parents=True, exist_ok=True)
(DATA / "snapshots" / ".trash").mkdir(parents=True, exist_ok=True)

server.DATA_DIR = DATA
server.SNAPSHOTS_DIR = SNAPS
server.TRASH_DIR = SNAPS / ".trash"
server.BOARD_STATE_FILE = DATA / "board_state.json"
server.BOARD_TOPOLOGY_FILE = DATA / "board_topology.json"
server.COMMENTS_QUEUE_FILE = DATA / "comments_queue.json"
server.CANVAS_OUTPUT_FILE = DATA / "canvas_output.html"
server.JOB_STATE_FILE = DATA / "job_state.json"
server.TASK_DONE_FILE = DATA / "task_done.json"
server.PORTAL_URL_FILE = DATA / "portal_url.json"
server.FRONTEND_DIR = PROJECT / "frontend"

boardio.DATA_DIR = DATA
boardio.BOARD_STATE_FILE = server.BOARD_STATE_FILE
boardio.TEXT_HISTORY_FILE = DATA / "text_history.json"
discussions.DISCUSSIONS_FILE = DATA / "discussions.json"

server.board_store = server.BoardStore()
server.init_default_files()

import uvicorn  # noqa: E402

# 寫 pid 檔：驗證腳本要精確收掉本程序，
# 用 pkill -f 會連帶殺掉「命令列裡含本檔名」的呼叫端 shell。
PID_FILE = DATA / "instance.pid"
PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

uvicorn.run(
    server.app,
    host="127.0.0.1",
    port=PORT,
    log_level="warning",
    access_log=False,
    proxy_headers=False,
)
