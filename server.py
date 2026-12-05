"""OpenClaw 互動白板後端（FastAPI）。

設計重點（對應 docs/SPEC.md）：
- revision 樂觀鎖：前端同步帶 baseRevision，不符回 409，避免 AI 的修改被靜默覆蓋。
- 專屬 hook mapping 喚醒 agent：POST /hooks/whiteboard（見 hooks.mappings）。
- 認證：Bearer token 或 wb_token cookie（HttpOnly），僅綁 loopback + Tailscale IP。
- SSE：mtime 變化推送 + 15 秒 keepalive。
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import Body, FastAPI, HTTPException, Request, Response
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).resolve().parent))

from elements import (  # noqa: E402
    STICKY_COLORS,
    container_text_map,
    make_box_with_text,
    make_id,
    normalize_elements,
    rectangle,
    text,
)

import boardio  # noqa: E402
import blocks  # noqa: E402
import discussions  # noqa: E402
import embeds  # noqa: E402
import excalidraw_io  # noqa: E402
import filestore  # noqa: E402
import pdfimport  # noqa: E402
import pdfwriter  # noqa: E402
import sketch  # noqa: E402
import webcards  # noqa: E402
import templates  # noqa: E402

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
SNAPSHOTS_DIR = DATA_DIR / "snapshots"
TRASH_DIR = SNAPSHOTS_DIR / ".trash"
FRONTEND_DIR = BASE_DIR / "frontend"

BOARD_STATE_FILE = DATA_DIR / "board_state.json"
# 現行 Control UI 入口網址（Portal 每次重開的隨機網址）。
# Portal 是 Gateway 記憶體狀態，Gateway 端不落地保存 → 由自癒回合寫入此檔。
PORTAL_URL_FILE = DATA_DIR / "portal_url.json"
BOARD_TOPOLOGY_FILE = DATA_DIR / "board_topology.json"
COMMENTS_QUEUE_FILE = DATA_DIR / "comments_queue.json"
CANVAS_OUTPUT_FILE = DATA_DIR / "canvas_output.html"
JOB_STATE_FILE = DATA_DIR / "job_state.json"

GATEWAY_URL = os.getenv("OPENCLAW_GATEWAY_URL", "http://127.0.0.1:18789").rstrip("/")
HOOK_PATH = os.getenv("OPENCLAW_HOOK_PATH", "/hooks/whiteboard")
HOOK_TOKEN = os.getenv("OPENCLAW_HOOKS_TOKEN", "")
BOARD_TOKEN = os.getenv("WHITEBOARD_TOKEN", "")
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("WHITEBOARD_ALLOWED_ORIGINS", "").split(",") if o.strip()]

MAX_SNAPSHOTS = 20
MAX_ELEMENTS = 5000
SECTION_MIN_W = 520
SECTION_MIN_H = 360
SSE_POLL_INTERVAL = 0.4
SSE_KEEPALIVE_SEC = 15.0
TASK_DONE_FILE = DATA_DIR / "task_done.json"
# 任務監看器的輪詢間隔（秒）。做成常數以便測試快速執行。
TASK_WATCH_INTERVAL_SEC = 2.0
TASK_TIMEOUT_SEC = int(os.getenv("WHITEBOARD_TASK_TIMEOUT_SEC", "900"))
SSE_MAX_CONNECTIONS_PER_IP = int(os.getenv("WHITEBOARD_SSE_MAX_CONN_PER_IP", "8"))
_SSE_CONNECTIONS: Dict[str, int] = {}

# 任務佇列（重要）：OpenClaw 對同一邏輯 sessionKey 的請求會序列化到前一個跑完，
# 後到的請求會撞 15 秒 admission timeout 而回 "did not start before admission timeout"。
# 共用同一塊白板時必須一次只讓一個 agent 執行，因此在白板服務端自行排隊。
QUEUE: List[Dict[str, Any]] = []
INFLIGHT: Optional[Dict[str, Any]] = None
RETRY_DELAY_SEC = 20
_next_retry_at = 0.0

board_lock = asyncio.Lock()
JOBS: Dict[str, Dict[str, Any]] = {}
HTTP_CLIENT: Optional[httpx.AsyncClient] = None


# --------------------------------------------------------------------------
# 工具函式
# --------------------------------------------------------------------------
def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def write_json_atomic(path: Path, data: Any) -> None:
    """原子寫入 + 0600 權限（tmp+replace 不會繼承原檔權限）。"""
    boardio.write_json_atomic(path, data)


def read_json(path: Path, default: Any) -> Any:
    return boardio.read_json(path, default)


def fingerprint(elements: List[Dict[str, Any]]) -> str:
    return boardio.elements_hash(elements)


def _mtime(path: Path) -> float:
    """檔案 mtime（檔案不存在時回 0）。"""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def safe_eq(a: Optional[str], b: Optional[str]) -> bool:
    return hmac.compare_digest((a or "").encode("utf-8"), (b or "").encode("utf-8"))


# --------------------------------------------------------------------------
# 白板狀態儲存（含 revision 樂觀鎖）
# --------------------------------------------------------------------------
class BoardStore:
    """白板狀態存取（委派給 boardio 的跨行程安全實作）。

    revision 規則（server 與 AI 端一致，細節見 boardio.py）：
    - 寫入一律在 fcntl 跨行程鎖內完成「讀取 → 比對 baseRevision → 寫入」，
      杜絕檢查與寫入之間被另一行程插入（TOCTOU，會靜默吃掉 AI 的修改）。
    - 內容未變更時不 bump revision、不重寫檔案（消除無意義回寫迴圈）。
    - read() 為純讀，不寫檔（修掉「讀取會改檔」的副作用）。
    """

    def read(self) -> Dict[str, Any]:
        return boardio.read_state(BOARD_STATE_FILE)

    def write(
        self,
        elements: List[Dict[str, Any]],
        app_state: Optional[Dict[str, Any]] = None,
        viewport: Optional[Dict[str, Any]] = None,
        base_revision: Optional[int] = None,
        force: bool = False,
        audit: Optional[Dict[str, Any]] = None,
        merge_on_conflict: Optional[Any] = None,
    ) -> Dict[str, Any]:
        return boardio.write_state(
            elements,
            base_revision=base_revision,
            app_state=app_state,
            viewport=viewport,
            force=force,
            audit=audit,
            merge_on_conflict=merge_on_conflict,
            path=BOARD_STATE_FILE,
        )


board_store = BoardStore()


def files_path() -> Path:
    """圖片檔案庫路徑。

    在執行期由 DATA_DIR 推導（而不是 module 級常數），
    測試只要改 DATA_DIR 就會自動把檔案庫指到暫存目錄，
    不會污染正式資料。
    """
    return DATA_DIR / "files.json"


# --------------------------------------------------------------------------
# 拓撲重建（供 AI 低 Token 讀取）
# --------------------------------------------------------------------------
def rebuild_topology(state: Dict[str, Any], selected_ids: List[str]) -> Dict[str, Any]:
    """由白板元素重建語意拓撲（供 AI 低 Token 讀取）。

    兩階段處理，結果與元素順序無關（修掉「標題排在矩形之前就會重複出現在
    nodes」的順序相依缺陷）：
    1. 先辨識所有分區矩形並「認領」分區標題。
    2. 再輸出 sections / nodes / connections；已被認領的標題不會重複出現在 nodes。
    """
    elements = [el for el in state.get("elements", []) if not el.get("isDeleted")]
    texts = container_text_map(elements)

    # 沒有 containerId 的自由文字元素（分區標題屬於這種），供分區認領
    free_texts = [
        el for el in elements
        if el.get("type") == "text" and not el.get("containerId")
    ]

    section_rects = [
        el
        for el in elements
        if el.get("type") == "rectangle"
        and float(el.get("width") or 0) >= SECTION_MIN_W
        and float(el.get("height") or 0) >= SECTION_MIN_H
    ]

    # ── 階段一：認領分區標題（先於節點輸出，故與元素順序無關）──
    claimed_text_ids: set = set()
    section_titles: Dict[str, str] = {}
    for sec in section_rects:
        sx = float(sec.get("x") or 0)
        sy = float(sec.get("y") or 0)
        sw = float(sec.get("width") or 0)
        sh = float(sec.get("height") or 0)
        best = None
        best_key = None
        for cand in free_texts:
            cid = cand.get("id")
            if cid in claimed_text_ids:
                continue
            cx = float(cand.get("x") or 0)
            cy = float(cand.get("y") or 0)
            if sx <= cx <= sx + sw and sy <= cy <= sy + sh:
                key = (cy, cx)
                if best_key is None or key < best_key:
                    best_key = key
                    best = cand
        if best is not None:
            claimed_text_ids.add(best.get("id"))
            section_titles[sec.get("id")] = best.get("text", "") or ""

    sections: List[Dict[str, Any]] = []
    nodes: List[Dict[str, Any]] = []
    connections: List[Dict[str, Any]] = []

    # ── 階段二：輸出拓撲 ──
    for el in elements:
        el_type = el.get("type")
        el_id = el.get("id")
        if el_type in ("rectangle", "diamond", "ellipse"):
            label = texts.get(el_id, "")
            width = float(el.get("width") or 0)
            height = float(el.get("height") or 0)
            is_section = (
                el_type == "rectangle"
                and width >= SECTION_MIN_W
                and height >= SECTION_MIN_H
            )
            if is_section:
                sections.append(
                    {
                        "id": el_id,
                        "title": section_titles.get(el_id) or label or "未命名分區",
                        "bounds": [
                            round(float(el.get("x") or 0)),
                            round(float(el.get("y") or 0)),
                            round(width),
                            round(height),
                        ],
                    }
                )
            else:
                kind = (
                    "sticky_note"
                    if el.get("backgroundColor") in STICKY_COLORS
                    else el_type
                )
                nodes.append(
                    {
                        "id": el_id,
                        "type": kind,
                        "text": label,
                        "x": round(float(el.get("x") or 0)),
                        "y": round(float(el.get("y") or 0)),
                        "w": round(width),
                        "h": round(height),
                    }
                )
        elif el_type == "text" and not el.get("containerId"):
            if el_id in claimed_text_ids:
                continue
            nodes.append(
                {
                    "id": el_id,
                    "type": "text",
                    "text": el.get("text", ""),
                    "x": round(float(el.get("x") or 0)),
                    "y": round(float(el.get("y") or 0)),
                }
            )
        elif el_type in ("arrow", "line"):
            connections.append(
                {
                    "id": el_id,
                    "from": (el.get("startBinding") or {}).get("elementId"),
                    "to": (el.get("endBinding") or {}).get("elementId"),
                    "label": texts.get(el_id, ""),
                }
            )

    topology = {
        "updated_at": now_iso(),
        "revision": state.get("revision"),
        "selected_ids": selected_ids,
        "sections": sections,
        "nodes": nodes,
        "connections": connections,
    }
    write_json_atomic(BOARD_TOPOLOGY_FILE, topology)
    return topology


def take_snapshot() -> Optional[Path]:
    """建立白板快照；失敗時回傳 None（不可回傳不存在的路徑）。"""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = SNAPSHOTS_DIR / f"board_{ts}.json"
    try:
        shutil.copy2(BOARD_STATE_FILE, dest)
    except OSError:
        # 快照失敗不可吞掉後仍回傳 dest：那會讓稽核紀錄指向不存在的檔案，
        # 稽核形同虛設。回傳 None 讓呼叫端能明確標記失敗。
        return None
    prune_snapshots()
    return dest


def prune_snapshots(keep: int = MAX_SNAPSHOTS) -> None:
    """保留最近 keep 份快照；多出的移到 .trash（不直接刪除，符合可回復原則）。"""
    try:
        files = sorted(
            SNAPSHOTS_DIR.glob("board_*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    for old in files[keep:]:
        try:
            TRASH_DIR.mkdir(parents=True, exist_ok=True)
            old.replace(TRASH_DIR / old.name)
        except OSError:
            pass


# --------------------------------------------------------------------------
# 工作狀態
# --------------------------------------------------------------------------
def save_jobs() -> None:
    try:
        write_json_atomic(JOB_STATE_FILE, {"jobs": list(JOBS.values())[-30:]})
    except OSError:
        pass


# job id 序號：毫秒時間戳在同一毫秒內會碰撞，兩個先後建立的任務會拿到同一個 id。
# 會共用同一個 id → JOBS 互相覆寫、狀態錯置。故補上行程內唯一序號。
_job_seq = 0


def new_job(kind: str, prompt: str) -> Dict[str, Any]:
    global _job_seq
    _job_seq += 1
    job_id = f"job_{int(time.time() * 1000)}_{_job_seq}"
    job = {
        "id": job_id,
        "kind": kind,
        "status": "dispatched",
        # 完整保存指令，服務重啟後才能復原排隊任務
        "prompt": prompt,
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "run_id": None,
        "error": None,
    }
    JOBS[job_id] = job
    save_jobs()
    return job


def update_job(job: Dict[str, Any], **fields: Any) -> Dict[str, Any]:
    job.update(fields)
    job["updated_at"] = now_iso()
    save_jobs()
    return job


def update_positions() -> None:
    """更新佇列中各任務的排隊位置。"""
    base = 1 if INFLIGHT is not None else 0
    for index, item in enumerate(QUEUE):
        item["job"]["queue_position"] = base + index + 1
        item["job"]["status"] = "queued"
    save_jobs()


def enqueue_task(kind: str, prompt: str, selected_ids: List[str]) -> Dict[str, Any]:
    """把任務放進白板端的佇列（保證同一時間只有一個 agent 在改板）。"""
    job = new_job(kind, prompt)
    job["status"] = "queued"
    QUEUE.append(
        {
            "task_id": job["id"],
            "job": job,
            "kind": kind,
            "prompt": prompt,
            "selected_ids": selected_ids,
            "created_at": time.time(),
        }
    )
    update_positions()
    return job


async def pump_queue() -> Dict[str, Any]:
    """若沒有進行中的任務，把佇列頭部送給 agent。"""
    global INFLIGHT
    if INFLIGHT is not None:
        return {"dispatched": False, "reason": "busy", "inflight": INFLIGHT["task_id"]}
    if not QUEUE:
        return {"dispatched": False, "reason": "empty"}

    task = QUEUE.pop(0)
    update_positions()
    message = compose_message(
        task["kind"], task["prompt"], task["selected_ids"], task["task_id"]
    )
    result = await trigger_agent(message)
    if result.get("ok"):
        detail = result.get("detail") or {}
        INFLIGHT = {
            **task,
            "run_id": detail.get("runId"),
            "started_at": time.time(),
            "deadline": time.time() + TASK_TIMEOUT_SEC,
        }
        update_job(task["job"], status="running", run_id=detail.get("runId"), queue_position=0)
    else:
        reason = str(result.get("error") or result.get("detail"))
        if "admission timeout" in reason or "did not start" in reason:
            # Gateway 端同一 sessionKey 還有前一個 run 在跑，稍後自動重試而不是判死
            global _next_retry_at
            QUEUE.insert(0, task)
            _next_retry_at = time.time() + RETRY_DELAY_SEC
            update_job(
                task["job"],
                status="queued",
                error=None,
                retry_note="Gateway 忙碌中，稍後自動重試",
            )
            update_positions()
        else:
            update_job(task["job"], status="failed", error=reason)
    save_jobs()
    return {"dispatched": True, "hook": result}


async def watch_tasks() -> None:
    """背景監看任務完成標記，完成後放行下一個任務。"""
    global INFLIGHT, _next_retry_at
    while True:
        await asyncio.sleep(TASK_WATCH_INTERVAL_SEC)
        try:
            if INFLIGHT is None:
                if QUEUE and time.time() >= _next_retry_at:
                    await pump_queue()
                continue

            done = read_json(TASK_DONE_FILE, {})
            if done.get("task_id") == INFLIGHT["task_id"]:
                update_job(
                    INFLIGHT["job"],
                    status=done.get("status", "done"),
                    error=done.get("error"),
                    summary=done.get("summary"),
                )
                INFLIGHT = None
                save_jobs()
                await pump_queue()
                continue

            if time.time() > INFLIGHT["deadline"]:
                update_job(
                    INFLIGHT["job"],
                    status="failed",
                    error="任務逾時（超過 %d 秒未回報完成）" % TASK_TIMEOUT_SEC,
                )
                INFLIGHT = None
                save_jobs()
                await pump_queue()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------
# 認證
# --------------------------------------------------------------------------
def extract_token(request: Request) -> Optional[str]:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    header_token = request.headers.get("x-openclaw-token")
    if header_token:
        return header_token.strip()
    return request.cookies.get("wb_token")


# 可信任的反向代理對端（僅 loopback）。
#
# OpenClaw 的 Portal 代理在本機以 loopback 連回白板，並帶 x-forwarded-* 轉送標頭；
# 它已在 Gateway 端完成自己的 bearer 驗證（portal token），因此白板可信任這條路徑。
#
# 為什麼必須限定 loopback：白板同時以 Tailscale IP 對外提供服務，若無條件信任
# x-forwarded-*，任何遠端客戶端都能自帶該標頭繞過白板權杖 —— 那是可被遠端
# 觸發的認證繞過。只信任 loopback 對端送來的轉送標頭即無此風險
# （能從本機發出請求者本來就擁有主機完整控制權）。
TRUSTED_PROXY_PEERS = frozenset({"127.0.0.1", "::1"})


def _peer_is_trusted_proxy(request: Request) -> bool:
    client = request.client
    if client is None:
        return False
    host = (client.host or "").strip()
    if host.lower().startswith("::ffff:"):
        host = host[7:]
    return host in TRUSTED_PROXY_PEERS


def request_via_trusted_proxy(request: Request) -> bool:
    """判斷請求是否經由本機可信反向代理（OpenClaw Portal）轉送。

    必須同時滿足：
    1. TCP 對端是 loopback（代理就在本機，遠端無法直接連成 loopback）
    2. 帶有 x-forwarded-host 與 x-forwarded-proto（OpenClaw Portal 轉送標頭）
    """
    if not _peer_is_trusted_proxy(request):
        return False
    return bool(request.headers.get("x-forwarded-host")) and bool(
        request.headers.get("x-forwarded-proto")
    )


def require_auth(request: Request) -> None:
    if not BOARD_TOKEN:
        raise HTTPException(503, "WHITEBOARD_TOKEN 未設定，服務尚未完成初始化")
    token = extract_token(request)
    if token and safe_eq(token, BOARD_TOKEN):
        return
    # 經由本機可信代理（OpenClaw Portal）轉送：Gateway 端已完成 bearer 驗證
    if request_via_trusted_proxy(request):
        return
    raise HTTPException(401, "需要白板存取權杖")


# --------------------------------------------------------------------------
# 喚醒 agent
# --------------------------------------------------------------------------
async def trigger_agent(message: str) -> Dict[str, Any]:
    if not HOOK_TOKEN:
        return {"ok": False, "error": "OPENCLAW_HOOKS_TOKEN 未設定"}
    if HTTP_CLIENT is None:
        return {"ok": False, "error": "HTTP client 未初始化"}
    url = f"{GATEWAY_URL}{HOOK_PATH}"
    headers = {
        "Authorization": f"Bearer {HOOK_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {"message": message}
    try:
        resp = await HTTP_CLIENT.post(url, headers=headers, json=payload, timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    try:
        detail = resp.json()
    except Exception:  # noqa: BLE001
        detail = {"raw": resp.text[:400]}
    return {
        "ok": resp.status_code < 400,
        "status_code": resp.status_code,
        "detail": detail,
    }


def compose_message(
    task: str, prompt: str, selected_ids: List[str], task_id: str = ""
) -> str:
    lines = [
        f"[Whiteboard {task}]",
        f"任務編號 task_id：{task_id}",
        f"白板根目錄：{DATA_DIR}",
        f"語意拓撲檔（先讀這個）：{BOARD_TOPOLOGY_FILE}",
        f"白板狀態檔（寫回這個）：{BOARD_STATE_FILE}",
        f"使用者指令：{prompt}",
        f"目前框選的元素 id：{json.dumps(selected_ids, ensure_ascii=False)}",
        "",
        "請使用 whiteboard-collab 技能處理，規範摘要：",
        "1. 先讀 board_topology.json 與 board_state.json，保留既有元素，嚴禁清空整張白板。",
        "2. 新元素一律用 elements.py 的產生器建構（make_box_with_text / make_sticky / make_section / arrow），不要手寫裸 JSON。",
        "3. 【唯一寫入通道】一律把變更寫成 spec JSON，再執行 "
        + str(BASE_DIR / "scripts" / "apply_board.py")
        + " --spec <spec路徑>。"
        + "絕對不要直接寫 board_state.json —— 直接寫檔不會取得跨行程鎖、"
        + "不會更新 elements_hash，會被系統判定為「未經流程的改檔」而對所有用戶端製造假衝突。",
        "4. 完成後回覆本次變更摘要（新增／修改了哪些元素）。",
        "5. 【必須】任務結束時（成功或失敗都要）寫入 "
        + str(DATA_DIR)
        + "/task_done.json，內容為 "
        + '{"task_id": "'
        + str(task_id)
        + '", "status": "done 或 failed", "summary": "<摘要>"}。'
        + "此檔是白板服務判斷任務完成、並放行下一個排隊任務的唯一依據，務必寫入。",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 初始化
# --------------------------------------------------------------------------
def init_default_files() -> None:
    for d in (DATA_DIR, SNAPSHOTS_DIR, TRASH_DIR, FRONTEND_DIR):
        d.mkdir(parents=True, exist_ok=True)

    if not BOARD_STATE_FILE.exists():
        elements: List[Dict[str, Any]] = make_box_with_text(
            "welcome_box",
            "welcome_text",
            120,
            120,
            340,
            120,
            "OpenClaw 互動白板已就緒\n框選物件後，使用下方指令列與 AI 協作",
            background_color="#a5d8ff",
            stroke_color="#1971c2",
        )
        state = {
            "type": "excalidraw",
            "version": 2,
            "source": "openclaw-whiteboard",
            "revision": 1,
            "updated_at": now_iso(),
            "elements": elements,
            "appState": {"viewBackgroundColor": "#f8f9fa"},
            "viewport": {"scrollX": 0, "scrollY": 0, "zoom": 1},
        }
        write_json_atomic(BOARD_STATE_FILE, state)

    # 指紋演算法升級後，把舊檔的 elements_hash 補齊（不 bump revision，
    # 避免升級本身對所有用戶端製造假衝突）。
    try:
        boardio.migrate_hash_version(BOARD_STATE_FILE)
    except Exception:  # noqa: BLE001
        pass

    if not BOARD_TOPOLOGY_FILE.exists():
        rebuild_topology(read_json(BOARD_STATE_FILE, {}), [])

    if not COMMENTS_QUEUE_FILE.exists():
        write_json_atomic(COMMENTS_QUEUE_FILE, {"queue": []})

    if not CANVAS_OUTPUT_FILE.exists():
        CANVAS_OUTPUT_FILE.write_text(
            "<!DOCTYPE html><html lang=\"zh-TW\"><head><meta charset=\"utf-8\">"
            "<title>成品畫布</title></head><body style=\"font-family:sans-serif;padding:2rem\">"
            "<h2>尚無轉換的成品畫布</h2>"
            "<p>請先在 <a href=\"/board\">/board</a> 白板規劃大綱後點擊「一鍵轉成品」。</p>"
            "</body></html>",
            encoding="utf-8",
        )

    if not JOB_STATE_FILE.exists():
        write_json_atomic(JOB_STATE_FILE, {"jobs": []})


@asynccontextmanager
async def lifespan(app: FastAPI):
    global HTTP_CLIENT
    init_default_files()
    HTTP_CLIENT = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0))
    saved = read_json(JOB_STATE_FILE, {"jobs": []})
    for job in saved.get("jobs", []):
        if job.get("id"):
            JOBS[job["id"]] = job

    # 服務重啟後復原佇列：排隊中的任務不能遺失
    for job in list(JOBS.values()):
        if job.get("status") == "queued":
            QUEUE.append(
                {
                    "task_id": job["id"],
                    "job": job,
                    "kind": job.get("kind", "ask"),
                    "prompt": job.get("prompt", ""),
                    "selected_ids": [],
                    "created_at": time.time(),
                }
            )
        elif job.get("status") == "running":
            # 重啟前的進行中任務已中斷，如實標記
            job["status"] = "failed"
            job["error"] = "服務重啟，任務中斷"
    update_positions()
    save_jobs()
    watcher = asyncio.create_task(watch_tasks())
    yield
    watcher.cancel()
    try:
        await watcher
    except asyncio.CancelledError:
        pass
    if HTTP_CLIENT is not None:
        await HTTP_CLIENT.aclose()
        HTTP_CLIENT = None


app = FastAPI(
    title="OpenClaw Interactive Whiteboard",
    version="1.0.0",
    lifespan=lifespan,
)

if ALLOWED_ORIGINS:
    from fastapi.middleware.cors import CORSMiddleware

    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_ORIGINS,
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "X-OpenClaw-Token"],
        allow_credentials=True,
    )


# --------------------------------------------------------------------------
# Payload 模型
# --------------------------------------------------------------------------
class SyncPayload(BaseModel):
    elements: List[Dict[str, Any]] = Field(default_factory=list)
    appState: Optional[Dict[str, Any]] = None
    viewport: Optional[Dict[str, Any]] = None
    selectedIds: List[str] = Field(default_factory=list)
    baseRevision: Optional[int] = None
    # 新增的圖片檔案（fileId -> {id, mimeType, dataURL}）。
    # 圖片元素本身只帶 fileId，實際資料要另外存 → 伺服器端檔案庫（filestore.py）。
    # 不放在 appState：前端每次 sync 都會重送 appState，會把既有檔案清掉。
    files: Optional[Dict[str, Any]] = None
    # force=True 代表使用者明確要求以本機內容覆蓋
    force: bool = False


class AskPayload(BaseModel):
    prompt: str
    selectedIds: List[str] = Field(default_factory=list)


class CommentItem(BaseModel):
    targetIds: List[str] = Field(default_factory=list)
    prompt: str


class CommentBatchPayload(BaseModel):
    comments: List[CommentItem] = Field(default_factory=list)
    executeNow: bool = True


# --------------------------------------------------------------------------
# 路由
# --------------------------------------------------------------------------
@app.get("/api/health")
async def health_check() -> Dict[str, Any]:
    state = await run_in_threadpool(read_json, BOARD_STATE_FILE, {})
    return {
        "status": "ok",
        "timestamp": now_iso(),
        "revision": state.get("revision"),
        "hook_configured": bool(HOOK_TOKEN),
        "auth_configured": bool(BOARD_TOKEN),
    }


TOKEN_PAGE = """<!DOCTYPE html><html lang="zh-TW"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>白板存取權杖</title>
<style>
body{font-family:system-ui,sans-serif;display:grid;place-items:center;min-height:100vh;margin:0;background:#f1f3f5}
form{background:#fff;padding:2rem;border-radius:12px;box-shadow:0 4px 24px rgba(0,0,0,.08);max-width:22rem}
input{width:100%;padding:.6rem;margin:.75rem 0;border:1px solid #ced4da;border-radius:6px;box-sizing:border-box}
button{width:100%;padding:.6rem;background:#1971c2;color:#fff;border:0;border-radius:6px;font-weight:600;cursor:pointer}
</style></head><body>
<form onsubmit="event.preventDefault();location.href='/board?token='+encodeURIComponent(this.t.value)">
<h2>OpenClaw 互動白板</h2>
<p style="color:#495057;font-size:.9rem">請輸入白板存取權杖</p>
<input name="t" type="password" autofocus placeholder="存取權杖" autocomplete="off">
<button type="submit">進入白板</button>
</form></body></html>"""


@app.get("/board", response_class=HTMLResponse)
async def serve_board(request: Request, token: Optional[str] = None) -> Response:
    if not BOARD_TOKEN:
        return HTMLResponse(
            "<h1>服務尚未完成初始化</h1><p>WHITEBOARD_TOKEN 未設定。</p>",
            status_code=503,
        )
    from_cookie = request.cookies.get("wb_token")
    authorized = safe_eq(token, BOARD_TOKEN) or safe_eq(from_cookie, BOARD_TOKEN)
    if not authorized and request_via_trusted_proxy(request):
        # 經 OpenClaw Portal 轉送（Gateway 端已驗證 bearer）
        authorized = True
    if not authorized:
        return HTMLResponse(TOKEN_PAGE, status_code=401)
    board_file = FRONTEND_DIR / "board.html"
    if not board_file.exists():
        raise HTTPException(404, "frontend/board.html 不存在")
    resp = HTMLResponse(board_file.read_text(encoding="utf-8"))
    if token:
        resp.set_cookie(
            "wb_token",
            BOARD_TOKEN,
            httponly=True,
            samesite="strict",
            max_age=60 * 60 * 24 * 30,
            path="/",
        )
    return resp


@app.get("/canvas", response_class=HTMLResponse)
async def serve_canvas(request: Request, token: Optional[str] = None) -> Response:
    if not BOARD_TOKEN:
        raise HTTPException(503, "WHITEBOARD_TOKEN 未設定，服務尚未完成初始化")
    if not safe_eq(token, BOARD_TOKEN):
        # 未提供有效的 query token 時，退回 header / cookie 認證（不退化既有行為）
        require_auth(request)
    if not CANVAS_OUTPUT_FILE.exists():
        raise HTTPException(404, "尚無成品畫布")
    resp = HTMLResponse(CANVAS_OUTPUT_FILE.read_text(encoding="utf-8"))
    if token:
        resp.set_cookie(
            "wb_token",
            BOARD_TOKEN,
            httponly=True,
            samesite="strict",
            max_age=60 * 60 * 24 * 30,
            path="/",
        )
    return resp


@app.get("/api/board/state")
async def get_board_state(request: Request) -> JSONResponse:
    require_auth(request)
    state = await run_in_threadpool(board_store.read)
    # 只回傳仍被元素引用的圖片檔案（孤兒檔案不外傳）
    files = await run_in_threadpool(
        filestore.read_files,
        excalidraw_io.referenced_file_ids(state.get("elements", [])),
        path=files_path(),
    )
    return JSONResponse(
        {
            "elements": state.get("elements", []),
            "appState": state.get("appState", {}),
            "viewport": state.get("viewport", {}),
            "revision": state.get("revision", 0),
            "files": files,
        }
    )



@app.get("/api/board/topology")
async def get_board_topology(request: Request) -> JSONResponse:
    require_auth(request)
    topology = await run_in_threadpool(read_json, BOARD_TOPOLOGY_FILE, {})
    return JSONResponse(topology)


@app.get("/api/board/portal-url")
async def get_portal_url(request: Request) -> JSONResponse:
    """現行 Control UI 入口網址（Portal 的隨機網址）。

    Portal 是 Gateway 的記憶體狀態：Gateway 重啟後 hostname/port/token 全部改變，
    且 Gateway 端不落地保存（實測 ~/.openclaw 下無任何持久化 token）。
    因此由自癒回合（scripts/wb_hook_portal_heal.py 觸發的 owner 回合）把當下的
    完整網址寫到 data/portal_url.json，這裡讀出來供前端顯示與複製。
    """
    require_auth(request)
    data = await run_in_threadpool(read_json, PORTAL_URL_FILE, {})
    if not isinstance(data, dict) or not data.get("url"):
        return JSONResponse({"available": False})
    return JSONResponse(
        {
            "available": True,
            "url": data.get("url"),
            "updatedAt": data.get("updatedAt"),
        }
    )


@app.post("/api/board/sync")
async def sync_board_state(request: Request, payload: SyncPayload) -> JSONResponse:
    require_auth(request)
    if payload.baseRevision is None:
        return JSONResponse(
            {"ok": False, "error": "缺少 baseRevision（樂觀鎖必要欄位）"},
            status_code=428,
        )
    if len(payload.elements) > MAX_ELEMENTS:
        return JSONResponse(
            {"ok": False, "error": "元素數量超過上限（%d）" % MAX_ELEMENTS},
            status_code=413,
        )
    audit = None
    if payload.force:
        # force 是「整份替換」：會永久蓋掉其他端與 AI 的元素。
        # 覆蓋前先建立快照，並在狀態檔留下稽核紀錄，確保可回復、可追溯。
        snapshot = await run_in_threadpool(take_snapshot)
        audit = {
            "at": now_iso(),
            "snapshot": str(snapshot) if snapshot else None,
            "snapshot_ok": bool(snapshot),
            "reason": "client force overwrite",
            "client_base_revision": payload.baseRevision,
        }
    # 元素級合併的統計（給前端回應與除錯用）
    merge_stats: Dict[str, Any] = {}

    def _merge_on_conflict(
        existing: List[Dict[str, Any]],
        current: Dict[str, Any],
        incoming: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """baseRevision 不符時，把客戶端變更併入伺服器現況。

        解決「兩人同時改不同元素 → 整份 409」的多人協作障礙：
        合併以元素的 version 為準，只套用真的有變動的元素。

        文字元素另外走字元級三方合併（textcrdt）：
        以「雙方共同祖先」為基準合併字元，避免元素級 LWW
        把只動了幾個字的一方整段蓋掉。
        """
        history = boardio.read_text_history(
            boardio.text_history_path(BOARD_STATE_FILE)
        )
        merged, stats = boardio.merge_elements(
            existing, incoming, text_history=history
        )
        merge_stats.update(stats)
        return merged

    try:
        # 「讀取 → 比對 baseRevision → 寫入」全部在跨行程鎖內完成
        # （boardio.write_state），杜絕 TOCTOU 視窗。
        state = await run_in_threadpool(
            board_store.write,
            payload.elements,
            app_state=payload.appState,
            viewport=payload.viewport,
            base_revision=payload.baseRevision,
            force=bool(payload.force),
            merge_on_conflict=_merge_on_conflict,
            audit=audit,
        )
    except boardio.RevisionConflict as exc:
        return JSONResponse(
            {
                "ok": False,
                "conflict": True,
                "revision": exc.current_revision,
                "error": "白板已被其他端更新，請重新載入",
            },
            status_code=409,
        )
    except boardio.EmptySceneRefused as exc:
        # 拒絕以空場景覆蓋非空白板（資料保護）。
        # 前端若真的要把白板清空，請用「以本機內容覆蓋」（force）。
        return JSONResponse(
            {
                "ok": False,
                "conflict": True,
                "revision": exc.current_revision,
                "error": "拒絕以空場景覆蓋非空白板；請改用「以本機內容覆蓋」",
            },
            status_code=409,
        )
    # 圖片檔案持久化（元素只帶 fileId，資料存在伺服器端檔案庫）
    file_stats: Dict[str, Any] = {}
    if payload.files:
        added_f, updated_f, file_errors = await run_in_threadpool(
            filestore.merge_files, payload.files, path=files_path()
        )
        file_stats = {
            "files_added": added_f,
            "files_updated": updated_f,
            "file_errors": file_errors,
        }
    await run_in_threadpool(rebuild_topology, state, payload.selectedIds)
    merged = bool(state.get("merged"))
    if file_stats:
        # 讓前端知道哪些圖片已落地（避免重複上傳同一張圖）
        state = dict(state)
        state["file_stats"] = file_stats
    if merged:
        # 合併後伺服器端可能含有其他端的新元素 → 立即推播，讓其他端同步。
        EVENT_BUS.publish(
            "board_updated",
            {"revision": state.get("revision"), "reason": "merged"},
        )
    return JSONResponse(
        {
            "ok": True,
            "revision": state.get("revision", 0),
            "node_count": len(state.get("elements", [])),
            "merged": merged,
            "kept_missing": int(state.get("kept_missing") or 0),
            "merge_stats": merge_stats,
            "file_stats": file_stats,
        }
    )



@app.post("/api/board/ask")
async def ask_openclaw(request: Request, payload: AskPayload) -> JSONResponse:
    require_auth(request)
    prompt = (payload.prompt or "").strip()
    if not prompt:
        raise HTTPException(400, "prompt 不可為空")
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
        await run_in_threadpool(take_snapshot)
        await run_in_threadpool(rebuild_topology, state, payload.selectedIds)
    job = enqueue_task("ask", prompt, payload.selectedIds)
    result = await pump_queue()
    return JSONResponse({"ok": True, "status": job["status"], "job": job, "hook": result})



@app.post("/api/board/comment")
async def submit_board_comments(request: Request, payload: CommentBatchPayload) -> JSONResponse:
    require_auth(request)
    if not payload.comments:
        raise HTTPException(400, "沒有可處理的評論")
    queue_data = await run_in_threadpool(read_json, COMMENTS_QUEUE_FILE, {"queue": []})
    queue = queue_data.get("queue") or []
    for item in payload.comments:
        queue.append(
            {
                "comment_id": f"cmt_{int(time.time() * 1000)}",
                "target_ids": item.targetIds,
                "prompt": item.prompt,
                "status": "pending",
                "created_at": now_iso(),
            }
        )
    queue_data["queue"] = queue
    await run_in_threadpool(write_json_atomic, COMMENTS_QUEUE_FILE, queue_data)

    pending_count = sum(1 for c in queue if c.get("status") == "pending")
    hook_result = None
    if payload.executeNow:
        prompt = (
            f"請依序處理 comments_queue.json 中所有 status=pending 的評論（共 "
            f"{pending_count} 則），完成後把該筆評論 status 改為 done。"
        )
        job = enqueue_task("comment", prompt, [])
        hook_result = await pump_queue()
    else:
        job = new_job("comment", f"{pending_count} 則評論")
        update_job(job, status="pending")
    return JSONResponse(
        {
            "ok": True,
            "status": job["status"],
            "pending_count": sum(1 for c in queue if c.get("status") == "pending"),
            "job": job,
            "hook": hook_result,
        }
    )



@app.post("/api/board/export")
async def export_board_to_canvas(request: Request) -> JSONResponse:
    require_auth(request)
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
        await run_in_threadpool(rebuild_topology, state, [])
    prompt = (
        "請依 board_topology.json 的分區、便利貼內容與箭頭流程順序，產生一份完整、美觀、"
        "具備互動篩選功能的單頁 HTML 成果報告，寫入 "
        f"{CANVAS_OUTPUT_FILE}。寫完後請在回覆中附上預覽網址。"
    )
    job = enqueue_task("export", prompt, [])
    result = await pump_queue()
    return JSONResponse({"ok": True, "status": job["status"], "job": job, "hook": result})



@app.get("/api/jobs")
async def list_jobs(request: Request) -> JSONResponse:
    require_auth(request)
    jobs = []
    for job in list(JOBS.values())[-20:]:
        item = dict(job)
        item["prompt"] = (item.get("prompt") or "")[:200]
        jobs.append(item)
    return JSONResponse({"jobs": jobs})


@app.get("/events")
async def sse_events(request: Request) -> StreamingResponse:
    # SSE 事件本文只有 mtime（不含白板內容），但仍需認證：
    # 未認證的訂閱會洩漏白板活動時序，且每條連線都是一個背景輪詢任務。
    require_auth(request)
    client_ip = request.client.host if request.client else "unknown"
    active = _SSE_CONNECTIONS.get(client_ip, 0)
    if active >= SSE_MAX_CONNECTIONS_PER_IP:
        raise HTTPException(429, "事件連線數已達上限，請稍後再試")
    _SSE_CONNECTIONS[client_ip] = active + 1

    released = False

    def _release_connection() -> None:
        """釋放本 IP 的連線計數（冪等）。

        釋放需要兩條路徑都接上，因為兩者各有失效情境：

        * generator 的 finally：只在 generator **曾被啟動**時才保證執行。
          ASGI spec_version >= 2.4 且 client 在串流中途斷線時，
          Starlette 會 raise ClientDisconnect() 直接跳過 background。
        * BackgroundTask：Starlette 在 ASGI spec_version < 2.4 的路徑才保證
          執行它（>= 2.4 的路徑在 ClientDisconnect 時會跳過）。

        因此兩邊都呼叫，並用 released 旗標保證只遞減一次。
        """
        nonlocal released
        if released:
            return
        released = True
        remaining = _SSE_CONNECTIONS.get(client_ip, 1) - 1
        if remaining <= 0:
            _SSE_CONNECTIONS.pop(client_ip, None)
        else:
            _SSE_CONNECTIONS[client_ip] = remaining

    async def generator():
        # 基準取「當前 mtime」，避免每次開頁都誤報一次 board_updated
        last_board = _mtime(BOARD_STATE_FILE)
        last_canvas = _mtime(CANVAS_OUTPUT_FILE)
        last_beat = time.time()
        # 訂閱事件匯流排：討論串更新、presence 游標等協作事件即時推送。
        # mtime 輪詢仍保留（AI 改板是外部行程寫檔，沒有事件可發）。
        event_queue = EVENT_BUS.subscribe()
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(
                        event_queue.get(), timeout=SSE_POLL_INTERVAL
                    )
                    yield "data: " + json.dumps(msg, ensure_ascii=False) + "\n\n"
                    continue
                except asyncio.TimeoutError:
                    pass
                try:
                    board_mtime = _mtime(BOARD_STATE_FILE)
                    if board_mtime != last_board:
                        last_board = board_mtime
                        yield "data: " + json.dumps(
                            {"event": "board_updated", "ts": board_mtime}, ensure_ascii=False
                        ) + "\n\n"
                    canvas_mtime = _mtime(CANVAS_OUTPUT_FILE)
                    if canvas_mtime != last_canvas:
                        last_canvas = canvas_mtime
                        yield "data: " + json.dumps(
                            {"event": "canvas_updated", "ts": canvas_mtime}, ensure_ascii=False
                        ) + "\n\n"
                    now = time.time()
                    if now - last_beat >= SSE_KEEPALIVE_SEC:
                        last_beat = now
                        yield ": keepalive\n\n"
                except Exception:  # noqa: BLE001
                    pass
                await asyncio.sleep(SSE_POLL_INTERVAL)
        except Exception:  # noqa: BLE001
            pass
        finally:
            EVENT_BUS.unsubscribe(event_queue)
            # 冪等釋放：與 BackgroundTask 共用同一個 released 旗標，誰先到算誰。
            _release_connection()

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
        background=BackgroundTask(_release_connection),
    )




# --------------------------------------------------------------------------
# 事件匯流排：讓「討論串更新」「presence 游標」即時推送到所有用戶端
#
# 原本 SSE 只靠 mtime 輪詢偵測檔案變化，適合偵測 AI 改板（外部行程寫檔），
# 但不適合低延遲的協作事件。因此保留 mtime 輪詢作為後備，另加一條事件佇列。
# --------------------------------------------------------------------------
class EventBus:
    """極簡 asyncio 事件匯流排（多訂閱者、單一事件源）。"""

    def __init__(self) -> None:
        self._subs = set()

    def subscribe(self):
        queue = asyncio.Queue(maxsize=200)
        self._subs.add(queue)
        return queue

    def unsubscribe(self, queue) -> None:
        self._subs.discard(queue)

    def publish(self, event: str, payload: Optional[Dict[str, Any]] = None) -> None:
        msg: Dict[str, Any] = {"event": event, "ts": time.time()}
        if payload:
            msg.update(payload)
        for queue in list(self._subs):
            try:
                queue.put_nowait(msg)
            except asyncio.QueueFull:
                # 慢客戶端：丟棄最舊一則再放新的一則，避免阻塞整個廣播
                try:
                    queue.get_nowait()
                    queue.put_nowait(msg)
                except Exception:  # noqa: BLE001
                    pass


EVENT_BUS = EventBus()

# 在線狀態（presence）：游標位置與身分，僅存記憶體、不落地。
PRESENCE: Dict[str, Dict[str, Any]] = {}
PRESENCE_TTL_SEC = 30.0


def _prune_presence(now: Optional[float] = None) -> None:
    now = time.time() if now is None else now
    for cid in list(PRESENCE):
        if now - float(PRESENCE[cid].get("ts") or 0) > PRESENCE_TTL_SEC:
            PRESENCE.pop(cid, None)


def _presence_list() -> List[Dict[str, Any]]:
    _prune_presence()
    return list(PRESENCE.values())


def topology_to_markdown(topology: Dict[str, Any]) -> str:
    """把語意拓撲轉成 Markdown 大綱（Module 6 匯出）。"""
    lines: List[str] = ["# 白板大綱", ""]
    sections = topology.get("sections") or []
    nodes = topology.get("nodes") or []
    connections = topology.get("connections") or []
    if sections:
        for sec in sections:
            lines.append(f"## {sec.get('title') or '未命名分區'}")
            lines.append("")
            bounds = sec.get("bounds") or [0, 0, 0, 0]
            bx, by, bw, bh = bounds
            for node in nodes:
                nx = float(node.get("x") or 0)
                ny = float(node.get("y") or 0)
                if bx <= nx <= bx + bw and by <= ny <= by + bh:
                    text = (node.get("text") or "").strip()
                    if text:
                        lines.append(f"- {text}")
            lines.append("")
    else:
        for node in nodes:
            text = (node.get("text") or "").strip()
            if text:
                lines.append(f"- {text}")
        lines.append("")
    if connections:
        lines.append("## 連結流程")
        lines.append("")
        id2text = {n.get("id"): (n.get("text") or "").strip() for n in nodes}
        for conn in connections:
            src = id2text.get(conn.get("from")) or conn.get("from") or "?"
            dst = id2text.get(conn.get("to")) or conn.get("to") or "?"
            lines.append(f"- {src} → {dst}")
        lines.append("")
    return chr(10).join(lines)


# --------------------------------------------------------------------------
# 新增 payload 模型
# --------------------------------------------------------------------------
class TemplatePayload(BaseModel):
    template_id: str
    x: float = 0.0
    y: float = 0.0


class MarkdownPayload(BaseModel):
    markdown: str
    x: float = 0.0
    y: float = 0.0
    width: float = 720.0


class DiscussionPayload(BaseModel):
    title: str = ""
    body: str = ""
    author: str = "使用者"
    element_id: Optional[str] = None
    x: float = 0.0
    y: float = 0.0
    mentions: List[str] = Field(default_factory=list)
    vote_question: Optional[str] = None
    vote_options: List[str] = Field(default_factory=list)
    timer_seconds: Optional[int] = None
    timer_label: str = ""


class ReplyPayload(BaseModel):
    body: str
    author: str = "使用者"


class ReactionPayload(BaseModel):
    emoji: str


class VotePayload(BaseModel):
    option: str


class PresencePayload(BaseModel):
    client_id: str
    name: str = "使用者"
    color: str = "#1971c2"
    x: float = 0.0
    y: float = 0.0
    zoom: float = 1.0
    viewport: Optional[Dict[str, Any]] = None


# --------------------------------------------------------------------------
# Module 5：範本庫 + Markdown 轉圖
# --------------------------------------------------------------------------
class EmbedPayload(BaseModel):
    url: str
    x: float = 0.0
    y: float = 0.0
    width: Optional[float] = None
    height: Optional[float] = None


@app.post("/api/board/embed")
async def create_embed(request: Request, payload: EmbedPayload) -> JSONResponse:
    """建立外部內容嵌入元素（YouTube／Figma／Vimeo）。

    Excalidraw 0.17.6 原生支援 embeddable 型別：畫布上顯示灰色占位方塊，
    點選後出現「Click to interact」，點擊即在元素內渲染 iframe。
    """
    require_auth(request)
    element = embeds.make_embed_element(
        "",
        payload.url,
        payload.x,
        payload.y,
        payload.width,
        payload.height,
        now=boardio._now_ms(),
    )
    if element is None:
        return JSONResponse(
            {"ok": False, "error": "不支援的網址（僅支援 YouTube／Figma／Vimeo）"},
            status_code=400,
        )
    elements = normalize_elements([element])
    return JSONResponse(
        {"ok": True, "elements": elements, "count": len(elements)}
    )


class TodoPayload(BaseModel):
    items: List[str] = []
    title: str = ""
    x: float = 0.0
    y: float = 0.0
    width: float = 280.0


class CodePayload(BaseModel):
    code: str = ""
    x: float = 0.0
    y: float = 0.0
    width: Optional[float] = None
    show_line_numbers: bool = True


@app.post("/api/board/todo")
async def create_todo(request: Request, payload: TodoPayload) -> JSONResponse:
    """建立待辦清單（勾選框造型取自 Excalidraw Libraries 的 html-input-elements）。

    Excalidraw 0.17.6 沒有原生待辦／markdown 元素，因此以矩形 + 勾號線 + 文字組合。
    """
    require_auth(request)
    items = [str(i) for i in (payload.items or []) if str(i).strip()]
    if not items:
        return JSONResponse(
            {"ok": False, "error": "至少需要一項待辦事項"},
            status_code=400,
        )
    # make_id 是內容雜湊 → 同內容必得同 id；兩次建立相同待辦會產生重複 id，
    # Excalidraw 會把後者改寫成隨機 id（AI 以 id upsert 就會命中不到）。
    # 因此補一段隨機識別碼，確保每次呼叫都是全新 id。
    el_id = make_id("todo", os.urandom(4).hex())
    elements = blocks.make_todo_list(
        el_id, items, payload.x, payload.y, payload.width,
        payload.title or None,
    )
    elements = normalize_elements(elements)
    return JSONResponse(
        {"ok": True, "elements": elements, "count": len(elements), "id": el_id}
    )


@app.post("/api/board/code-block")
async def create_code_block(request: Request, payload: CodePayload) -> JSONResponse:
    """建立程式碼區塊（外框造型取自 Excalidraw Libraries 的 code-essentials）。

    文字使用 Excalidraw 的 Cascadia 等寬字體（fontFamily 3）。
    """
    require_auth(request)
    if not str(payload.code or "").strip():
        return JSONResponse(
            {"ok": False, "error": "程式碼內容不可為空"},
            status_code=400,
        )
    el_id = make_id("code", os.urandom(4).hex())
    elements = blocks.make_code_block(
        el_id, payload.code, payload.x, payload.y,
        payload.width, bool(payload.show_line_numbers),
    )
    elements = normalize_elements(elements)
    return JSONResponse(
        {"ok": True, "elements": elements, "count": len(elements), "id": el_id}
    )


@app.get("/api/board/templates")
async def list_templates(request: Request) -> JSONResponse:
    require_auth(request)
    return JSONResponse({"ok": True, "templates": templates.template_catalog()})


@app.post("/api/board/template")
async def insert_template(request: Request, payload: TemplatePayload) -> JSONResponse:
    require_auth(request)
    try:
        elements = templates.build_template(payload.template_id, payload.x, payload.y)
    except KeyError:
        raise HTTPException(404, f"找不到範本：{payload.template_id}")
    elements = normalize_elements(elements)
    return JSONResponse({"ok": True, "elements": elements, "count": len(elements)})


@app.post("/api/board/markdown")
async def insert_markdown(request: Request, payload: MarkdownPayload) -> JSONResponse:
    require_auth(request)
    elements = templates.markdown_to_elements(
        payload.markdown, payload.x, payload.y, payload.width
    )
    elements = normalize_elements(elements)
    return JSONResponse({"ok": True, "elements": elements, "count": len(elements)})


# --------------------------------------------------------------------------
# Module 6：版本歷史（快照時間軸 + 還原）
# --------------------------------------------------------------------------
SNAPSHOT_NAME_RE = __import__("re").compile(r"^board_\d{8}_\d{6}\.json$")


def _snapshot_entries() -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    try:
        files = sorted(
            SNAPSHOTS_DIR.glob("board_*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return entries
    for path in files:
        if not SNAPSHOT_NAME_RE.match(path.name):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        data = read_json(path, {})
        elements = data.get("elements") if isinstance(data, dict) else []
        elements = elements if isinstance(elements, list) else []
        entries.append({
            "name": path.name,
            "size": stat.st_size,
            "mtime": stat.st_mtime,
            "revision": int((data or {}).get("revision") or 0),
            "element_count": len(elements),
        })
    return entries


@app.get("/api/board/snapshots")
async def list_snapshots(request: Request) -> JSONResponse:
    require_auth(request)
    return JSONResponse({"ok": True, "snapshots": await run_in_threadpool(_snapshot_entries)})


@app.post("/api/board/snapshots/{name}/restore")
async def restore_snapshot(request: Request, name: str) -> JSONResponse:
    require_auth(request)
    # 只允許快照目錄內、且符合命名規則的檔名（防路徑穿越）
    if not SNAPSHOT_NAME_RE.match(name):
        raise HTTPException(400, "快照檔名格式不合法")
    path = (SNAPSHOTS_DIR / name).resolve()
    try:
        path.relative_to(SNAPSHOTS_DIR.resolve())
    except ValueError:
        raise HTTPException(400, "快照檔名格式不合法")
    if not path.exists():
        raise HTTPException(404, "找不到該快照")
    data = read_json(path, {})
    elements = data.get("elements") if isinstance(data, dict) else None
    if not isinstance(elements, list):
        raise HTTPException(422, "快照內容不合法")
    # 還原前先建立當前狀態的快照 → 還原動作本身可逆
    await run_in_threadpool(take_snapshot)
    state = await run_in_threadpool(
        board_store.write,
        elements,
        force=True,
        audit={"at": now_iso(), "reason": f"restore snapshot {name}", "snapshot": name},
    )
    await run_in_threadpool(rebuild_topology, state, [])
    EVENT_BUS.publish("board_updated", {"revision": state.get("revision"), "reason": "restore"})
    return JSONResponse({
        "ok": True,
        "revision": state.get("revision"),
        "element_count": len(state.get("elements", [])),
        "restored": name,
    })


# --------------------------------------------------------------------------
# Module 6：結構化匯出（JSON / Markdown）
# --------------------------------------------------------------------------
@app.get("/api/board/export/json")
async def export_json(request: Request) -> JSONResponse:
    require_auth(request)
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
        topology = await run_in_threadpool(rebuild_topology, state, [])
    return JSONResponse({
        "ok": True,
        "revision": state.get("revision"),
        "exported_at": now_iso(),
        "elements": state.get("elements", []),
        "topology": topology,
    })


@app.get("/api/board/export/excalidraw")
async def export_excalidraw(request: Request) -> Response:
    """匯出 Excalidraw 原生檔（.excalidraw），可直接用 Excalidraw 開啟編輯。"""
    require_auth(request)
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
    # 圖片檔案要一起帶出去，否則匯出的檔案開啟後圖片是空的
    files = await run_in_threadpool(
        filestore.read_files,
        excalidraw_io.referenced_file_ids(state.get("elements", [])),
        path=files_path(),
    )
    payload = excalidraw_io.build_native_file(state, files)
    body = json.dumps(payload, ensure_ascii=False, indent=2)
    return Response(
        content=body,
        media_type="application/json",
        headers={
            "Content-Disposition": 'attachment; filename="whiteboard.excalidraw"',
        },
    )


@app.post("/api/board/import/excalidraw")
async def import_excalidraw(
    request: Request, payload: Dict[str, Any] = Body(default_factory=dict)
) -> JSONResponse:
    """匯入 Excalidraw 原生檔（.excalidraw）。

    安全邊界：
    - 只接受 JSON 物件；元素數量、檔案大小都有上限（excalidraw_io）。
    - **只新增、不覆蓋**：既有元素一律保留；匯入元素的 id 會重新編號，
      避免與畫布既有 id 撞號而把既有元素整個蓋掉（upsert 語意在此不適用）。
    - 匯入內容平移到既有內容右側，避免疊在一起看不到。
    """
    require_auth(request)
    try:
        parsed = excalidraw_io.parse_native_file(payload)
    except excalidraw_io.NativeFileError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    elements = parsed["elements"]
    if not elements:
        return JSONResponse(
            {"ok": False, "error": "檔案內沒有可匯入的元素"}, status_code=400
        )

    async with board_lock:
        state = await run_in_threadpool(board_store.read)
        existing = state.get("elements", [])
        if len(existing) + len(elements) > MAX_ELEMENTS:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "匯入後元素數量超過上限（%d）" % MAX_ELEMENTS,
                },
                status_code=413,
            )
        # 平移到既有內容右側，避免直接疊在既有元素上
        dx, dy = _import_offset(existing, elements)
        elements = excalidraw_io.offset_elements(elements, dx, dy)
        # id 重新編號 → 不可能覆蓋既有元素
        elements = excalidraw_io.remap_ids(elements)
        # 圖片檔案的 fileId 也要重新編號：
        # 匯入檔的 fileId 可能與既有檔案庫撞號 → 撞號會讓畫布上原本的圖片變破圖。
        elements, import_files = excalidraw_io.remap_file_ids(
            elements, parsed["files"]
        )

        # 圖片檔案併入伺服器端檔案庫
        added, updated, file_errors = await run_in_threadpool(
            filestore.merge_files, import_files, path=files_path()
        )

        def _merge(existing_list: List[Dict[str, Any]], _current: Dict[str, Any]):
            # 既有元素一律保留，匯入內容附加在後
            return list(existing_list) + elements

        try:
            new_state = await run_in_threadpool(
                boardio.write_state,
                None,
                merge=_merge,
                path=BOARD_STATE_FILE,
            )
        except boardio.RevisionConflict as exc:
            return JSONResponse(
                {
                    "ok": False,
                    "conflict": True,
                    "revision": exc.current_revision,
                    "error": "白板已被其他端更新，請重新載入",
                },
                status_code=409,
            )

    await run_in_threadpool(rebuild_topology, new_state, [])
    await run_in_threadpool(take_snapshot)
    EVENT_BUS.publish(
        "board_updated", {"revision": new_state.get("revision"), "reason": "imported"}
    )
    return JSONResponse(
        {
            "ok": True,
            "revision": new_state.get("revision", 0),
            "imported": len(elements),
            "files_added": added,
            "files_updated": updated,
            "file_errors": file_errors,
            "offset": {"dx": dx, "dy": dy},
        }
    )


def _import_offset(
    existing: List[Dict[str, Any]], incoming: List[Dict[str, Any]]
) -> Tuple[float, float]:
    """算出匯入內容的平移量：放在既有內容右側、垂直對齊頂端。"""
    if not existing:
        return (0.0, 0.0)
    right = 0.0
    top = None
    for el in existing:
        if not isinstance(el, dict) or el.get("isDeleted"):
            continue
        x = float(el.get("x") or 0)
        y = float(el.get("y") or 0)
        right = max(right, x + float(el.get("width") or 0))
        top = y if top is None else min(top, y)
    if not incoming:
        return (0.0, 0.0)
    left = min(float(el.get("x") or 0) for el in incoming)
    top_in = min(float(el.get("y") or 0) for el in incoming)
    dx = right + 80 - left
    dy = (top if top is not None else 0.0) - top_in
    return (dx, dy)


@app.get("/api/board/export/markdown")
async def export_markdown(request: Request) -> Response:
    require_auth(request)
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
        topology = await run_in_threadpool(rebuild_topology, state, [])
    markdown = topology_to_markdown(topology)
    return Response(
        content=markdown,
        media_type="text/markdown; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="whiteboard-outline.md"',
        },
    )


# --------------------------------------------------------------------------
# Module 4：畫布討論串（釘選評論、@提及、Resolve、表情、投票、倒數）
# --------------------------------------------------------------------------
def _publish_discussions() -> None:
    EVENT_BUS.publish("discussions_updated", {"count": len(discussions.list_threads())})


@app.get("/api/board/discussions")
async def get_discussions(request: Request) -> JSONResponse:
    require_auth(request)
    include_resolved = request.query_params.get("resolved", "1") != "0"
    threads = await run_in_threadpool(discussions.list_threads, include_resolved)
    return JSONResponse({"ok": True, "threads": threads})


@app.post("/api/board/discussions")
async def post_discussion(request: Request, payload: DiscussionPayload) -> JSONResponse:
    require_auth(request)
    vote = None
    if payload.vote_question and payload.vote_options:
        vote = {
            "question": payload.vote_question,
            "options": payload.vote_options,
            "counts": {},
        }
    thread = await run_in_threadpool(
        discussions.create_thread,
        title=payload.title,
        body=payload.body,
        author=payload.author,
        element_id=payload.element_id,
        x=payload.x,
        y=payload.y,
        mentions=payload.mentions or None,
        vote=vote,
        timer_seconds=payload.timer_seconds,
        timer_label=payload.timer_label,
    )
    _publish_discussions()
    return JSONResponse({"ok": True, "thread": thread})


@app.post("/api/board/discussions/{thread_id}/reply")
async def post_reply(request: Request, thread_id: str, payload: ReplyPayload) -> JSONResponse:
    require_auth(request)
    if not (payload.body or "").strip():
        raise HTTPException(400, "回覆內容不可為空")
    thread = await run_in_threadpool(
        discussions.add_reply, thread_id, payload.body, payload.author
    )
    if thread is None:
        raise HTTPException(404, "找不到該討論串")
    _publish_discussions()
    return JSONResponse({"ok": True, "thread": thread})


@app.post("/api/board/discussions/{thread_id}/resolve")
async def post_resolve(request: Request, thread_id: str) -> JSONResponse:
    require_auth(request)
    body = await request.json() if request.headers.get("content-length") else {}
    status = "resolved" if (body or {}).get("status", "resolved") == "resolved" else "open"
    thread = await run_in_threadpool(discussions.set_status, thread_id, status)
    if thread is None:
        raise HTTPException(404, "找不到該討論串")
    _publish_discussions()
    return JSONResponse({"ok": True, "thread": thread})


@app.post("/api/board/discussions/{thread_id}/react")
async def post_react(request: Request, thread_id: str, payload: ReactionPayload) -> JSONResponse:
    require_auth(request)
    try:
        thread = await run_in_threadpool(discussions.toggle_reaction, thread_id, payload.emoji)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if thread is None:
        raise HTTPException(404, "找不到該討論串")
    _publish_discussions()
    return JSONResponse({"ok": True, "thread": thread})


@app.post("/api/board/discussions/{thread_id}/vote")
async def post_vote(request: Request, thread_id: str, payload: VotePayload) -> JSONResponse:
    require_auth(request)
    thread = await run_in_threadpool(discussions.cast_vote, thread_id, payload.option)
    if thread is None:
        raise HTTPException(404, "找不到該討論串")
    _publish_discussions()
    return JSONResponse({"ok": True, "thread": thread})


@app.delete("/api/board/discussions/{thread_id}")
async def remove_discussion(request: Request, thread_id: str) -> JSONResponse:
    require_auth(request)
    ok = await run_in_threadpool(discussions.delete_thread, thread_id)
    if not ok:
        raise HTTPException(404, "找不到該討論串")
    _publish_discussions()
    return JSONResponse({"ok": True})


# --------------------------------------------------------------------------
# Module 4：多人游標 presence（在線狀態）
# --------------------------------------------------------------------------
@app.post("/api/board/presence")
async def post_presence(request: Request, payload: PresencePayload) -> JSONResponse:
    require_auth(request)
    if not payload.client_id:
        raise HTTPException(400, "缺少 client_id")
    now = time.time()
    PRESENCE[payload.client_id] = {
        "client_id": payload.client_id,
        "name": (payload.name or "使用者")[:32],
        "color": (payload.color or "#1971c2")[:16],
        "x": float(payload.x or 0),
        "y": float(payload.y or 0),
        "zoom": float(payload.zoom or 1),
        "viewport": payload.viewport or {},
        "ts": now,
    }
    _prune_presence(now)
    EVENT_BUS.publish("presence", {"presences": _presence_list()})
    return JSONResponse({"ok": True, "presences": _presence_list()})


@app.get("/api/board/presence")
async def get_presence(request: Request) -> JSONResponse:
    require_auth(request)
    return JSONResponse({"ok": True, "presences": _presence_list()})


# --------------------------------------------------------------------------
# Module 3／5：網頁連結預覽卡片
# --------------------------------------------------------------------------
class LinkPayload(BaseModel):
    url: str


class PdfExportPayload(BaseModel):
    # 每頁一張 JPEG（base64，可含 data URI 前綴）
    pages: List[str] = Field(default_factory=list)
    filename: str = "whiteboard.pdf"


MAX_PDF_PAGES = 60
MAX_PDF_BYTES = 48 * 1024 * 1024


@app.post("/api/board/link")
async def preview_link(request: Request, payload: LinkPayload) -> JSONResponse:
    """抓取網址並回傳預覽資訊（供前端產生預覽卡片）。

    安全：webcards 會做 SSRF 防護（僅 http/https、DNS 解析後拒絕內部位址、
    手動處理重新導向並逐跳驗證、限制回應大小）。
    """
    require_auth(request)
    try:
        card = await webcards.fetch_link_card(payload.url)
    except webcards.UnsafeUrl as exc:
        raise HTTPException(400, f"不允許的網址：{exc}")
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"來源回應 {exc.response.status_code}")
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"抓取失敗：{exc}")
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return JSONResponse({"ok": True, "card": card})


# --------------------------------------------------------------------------
# Module 6：多頁 PDF 匯出（前端逐頁渲染 JPEG → 伺服器組 PDF）
# --------------------------------------------------------------------------
@app.post("/api/board/export/pdf")
async def export_pdf(request: Request, payload: PdfExportPayload) -> Response:
    require_auth(request)
    if not payload.pages:
        raise HTTPException(400, "沒有可匯出的頁面")
    if len(payload.pages) > MAX_PDF_PAGES:
        raise HTTPException(413, f"頁數超過上限（{MAX_PDF_PAGES}）")
    jpegs: List[bytes] = []
    total = 0
    for raw in payload.pages:
        try:
            data = pdfwriter.decode_jpeg_payload(raw)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if not data.startswith(b"\xff\xd8\xff"):
            raise HTTPException(400, "頁面必須是 JPEG")
        total += len(data)
        if total > MAX_PDF_BYTES:
            raise HTTPException(413, "匯出內容超過大小上限")
        jpegs.append(data)
    try:
        pdf = pdfwriter.build_pdf_from_jpegs(jpegs)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    name = (payload.filename or "whiteboard.pdf").replace('"', "")
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


# --------------------------------------------------------------------------
# Module 3：PDF 展開成多頁圖片嵌入
# --------------------------------------------------------------------------
class PdfImportPayload(BaseModel):
    data: str
    dpi: int = 120


@app.post("/api/board/pdf/import")
async def import_pdf(request: Request, payload: PdfImportPayload) -> JSONResponse:
    """把 PDF 逐頁轉成 PNG，回傳給前端當成圖片元素嵌入。

    安全性：大小與頁數上限、暫存目錄轉換後立即清除、不落地到資料目錄。
    """
    require_auth(request)
    try:
        raw = pdfwriter.decode_jpeg_payload(payload.data)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    try:
        pages = await run_in_threadpool(pdfimport.render_pdf_pages, raw, payload.dpi)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "PDF 轉檔逾時")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"PDF 轉檔失敗：{exc}")
    return JSONResponse({"ok": True, "pages": pages, "count": len(pages)})


# --------------------------------------------------------------------------
# Module 5：手繪草稿 → 標準幾何圖形
# --------------------------------------------------------------------------
@app.post("/api/board/sketch-to-shapes")
async def sketch_to_shapes(request: Request) -> JSONResponse:
    """分析畫布上的手繪元素，提出要換成的標準幾何圖形。

    回傳「提案」而非直接改寫：前端先讓使用者預覽，套用後仍可復原
    （原始 draw 元素會被標記刪除，版本快照也可還原）。
    """
    require_auth(request)
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
    draws = [
        el for el in state.get("elements", [])
        if el.get("type") == "draw" and not el.get("isDeleted")
    ]
    proposals: List[Dict[str, Any]] = []
    add_elements: List[Dict[str, Any]] = []
    for el in draws:
        shape = sketch.classify_sketch(el.get("points") or [])
        if not shape:
            continue
        boxes = sketch.sketch_to_shape_element(
            el,
            shape,
            # 新 id 前綴：不可與原 draw 元素同 id，否則合併時會依版本判定而保留舊元素
            make_box=lambda bid, x, y, w, h: rectangle(
                "sk_" + str(bid), x, y, w, h, "#ffffff", "#495057", roundness=True
            ),
            make_text=lambda tid, x, y, w, h, content: text(
                "sk_" + str(tid), x, y, w, h, content, font_size=16
            ),
            label="",
        )
        add_elements.extend(boxes)
        proposals.append({
            "from_id": el.get("id"),
            "shape": shape,
            "box": {
                "x": boxes[0].get("x"),
                "y": boxes[0].get("y"),
                "width": boxes[0].get("width"),
                "height": boxes[0].get("height"),
            },
        })
    return JSONResponse({
        "ok": True,
        "proposals": proposals,
        "add_elements": normalize_elements(add_elements),
        "draw_count": len(draws),
    })


# --------------------------------------------------------------------------
# Module 6：外部任務系統（Redmine / Jira）雙向連動
# --------------------------------------------------------------------------
class ExternalIssuePayload(BaseModel):
    source: str = "jira"
    event: str = "issue_created"
    issue: Dict[str, Any] = Field(default_factory=dict)


@app.post("/api/board/webhook/external")
async def external_webhook(request: Request, payload: ExternalIssuePayload) -> JSONResponse:
    """接收 Redmine / Jira 的 webhook，在白板上建立討論串。

    這是「外部 → 白板」的方向；「白板 → 外部」由 export/jira 與
    export/redmine 產生 payload（不主動對外送出，避免未經授權的外部操作）。
    """
    require_auth(request)
    source = (payload.source or "jira").lower()[:20]
    issue = payload.issue or {}
    key = str(issue.get("key") or issue.get("id") or "外部議題")[:64]
    summary = str(issue.get("summary") or issue.get("subject") or "(無標題)")[:200]
    url = str(issue.get("url") or issue.get("self") or "")[:500]
    body_lines = [f"來源：{source}", f"事件：{payload.event}", f"議題：{key}", "", summary]
    if issue.get("status"):
        body_lines.append(f"狀態：{issue['status']}")
    if url:
        body_lines.append(f"連結：{url}")
    thread = await run_in_threadpool(
        discussions.create_thread,
        title=f"[{source}] {summary}"[:200],
        body=chr(10).join(body_lines)[:2000],
        author=source,
        element_id=None,
        x=0.0,
        y=0.0,
        mentions=None,
        vote=None,
        timer_seconds=None,
        timer_label="",
    )
    _publish_discussions()
    return JSONResponse({"ok": True, "thread": thread})


@app.get("/api/board/export/jira")
async def export_jira(request: Request) -> JSONResponse:
    """產生 Jira 建立議題用的 payload（不主動送出）。"""
    require_auth(request)
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
        topology = await run_in_threadpool(rebuild_topology, state, [])
    markdown = topology_to_markdown(topology)
    payload = {
        "fields": {
            "project": {"key": "WB"},
            "issuetype": {"name": "Task"},
            "summary": "白板規劃（rev %s）" % state.get("revision", 0),
            "description": markdown[:15000],
            "labels": ["openclaw-whiteboard"],
        }
    }
    return JSONResponse({"ok": True, "payload": payload, "revision": state.get("revision", 0)})


@app.get("/api/board/export/redmine")
async def export_redmine(request: Request) -> JSONResponse:
    """產生 Redmine 建立議題用的 payload（不主動送出）。"""
    require_auth(request)
    async with board_lock:
        state = await run_in_threadpool(board_store.read)
        topology = await run_in_threadpool(rebuild_topology, state, [])
    markdown = topology_to_markdown(topology)
    payload = {
        "issue": {
            "subject": "白板規劃（rev %s）" % state.get("revision", 0),
            "description": markdown[:15000],
            "priority_id": 3,
            "notes": "由 OpenClaw 互動白板匯出",
        }
    }
    return JSONResponse({"ok": True, "payload": payload, "revision": state.get("revision", 0)})
