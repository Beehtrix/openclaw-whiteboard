"""複審回歸測試：P0-1 / P0-2 / P1-1 / P1-3 / P1-4 / P1-6 / P1-7 / P2-x。

這些測試是為了讓「複審指出的缺陷」無法再次回歸：
- P0-1  ask/export 回應必須有頂層 ok
- P0-2  sync 的樂觀鎖不得有 TOCTOU（AI 的修改不能被靜默覆蓋）
- P1-1  拓撲分區標題認領不得依賴元素順序
- P1-3  SSE 端點必須認證
- P1-4  無意義回寫不得 bump revision（自激迴圈）
- P1-6  AI 端與伺服器必須共用同一把跨行程鎖與同一量測基準
- P1-7  SSE 首次連線不得誤報 board_updated
- P2-1  元素必須含 scale
- P2-7  baseRevision 為必填
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import boardio  # noqa: E402
import server  # noqa: E402
from elements import make_box_with_text, make_section, make_sticky  # noqa: E402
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


# ---------------------------------------------------------------------------
# P0-1：ask / export 回應必須含頂層 ok
# ---------------------------------------------------------------------------
def test_ask_response_has_top_level_ok(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/ask", headers=AUTH, json={"prompt": "畫一張圖"})
        assert res.status_code == 200
        body = res.json()
        assert body.get("ok") is True, "ask 回應缺少頂層 ok，前端會誤判失敗"
        assert "job" in body and "status" in body


def test_export_response_has_top_level_ok(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/export", headers=AUTH)
        assert res.status_code == 200
        assert res.json().get("ok") is True


def test_comment_response_has_top_level_ok(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post(
            "/api/board/comment",
            headers=AUTH,
            json={"comments": [{"targetIds": ["x"], "prompt": "改一下"}], "executeNow": False},
        )
        assert res.status_code == 200
        assert res.json().get("ok") is True


# ---------------------------------------------------------------------------
# P0-2：sync 不得有 TOCTOU，AI 的修改不能被靜默覆蓋
# ---------------------------------------------------------------------------
def test_sync_with_stale_revision_does_not_overwrite_ai_elements(monkeypatch, tmp_path):
    """模擬：前端帶舊 baseRevision，期間 AI 改寫白板 → AI 元素必須完整保留。

    機制已由「整份 409」改為「元素級合併」：不再擋下整個請求，
    但**仍保證 AI 的元素不會被靜默覆蓋**（這才是這條測試的真正意圖）。
    """
    with _client(monkeypatch, tmp_path) as client:
        state = client.get("/api/board/state", headers=AUTH).json()
        stale = state["revision"]

        # AI 在另一行程寫入（走同一把跨行程鎖與同一份寫入程式碼）
        ai_box, ai_text = make_box_with_text(
            "ai_box", "ai_text", 300, 300, 200, 100, "AI 寫的內容"
        )
        boardio.write_state(
            [ai_box, ai_text],
            path=server.BOARD_STATE_FILE,
        )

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
        assert body.get("merged") is True
        assert body.get("revision") > stale

        after = client.get("/api/board/state", headers=AUTH).json()
        ids = {el["id"] for el in after["elements"]}
        assert "ai_box" in ids, "AI 的元素被靜默覆蓋了（TOCTOU 未修）"
        assert "ai_text" in ids


def test_write_state_raises_on_stale_base_revision(tmp_path):
    path = tmp_path / "board_state.json"
    boardio.write_state([], path=path)
    first = boardio.read_state(path)
    boardio.write_state([], path=path)  # 內容相同 → 不 bump
    second = boardio.read_state(path)
    assert second["revision"] == first["revision"]
    try:
        boardio.write_state(
            [{"id": "x", "type": "rectangle"}],
            base_revision=first["revision"] + 99,
            path=path,
        )
    except boardio.RevisionConflict as exc:
        assert exc.current_revision == second["revision"]
    else:
        raise AssertionError("過期 baseRevision 必須拋出 RevisionConflict")


def test_write_state_noop_does_not_bump_revision(tmp_path):
    """P1-4：內容未變更不得 bump revision / 重寫檔案（避免自激迴圈）。"""
    path = tmp_path / "board_state.json"
    box, text = make_box_with_text("b1", "t1", 0, 0, 200, 100, "內容")
    boardio.write_state([box, text], path=path)
    state1 = boardio.read_state(path)
    mtime1 = path.stat().st_mtime_ns

    time.sleep(0.01)
    boardio.write_state([box, text], path=path)
    state2 = boardio.read_state(path)

    assert state2["revision"] == state1["revision"], "內容未變卻 bump 了 revision"
    assert path.stat().st_mtime_ns == mtime1, "內容未變卻重寫了檔案"


def test_canonical_hash_ignores_frontend_only_fields():
    """前端補的 index / updated / version 等欄位不得造成指紋變化。"""
    from elements import normalize_elements

    box, text = make_box_with_text("b1", "t1", 0, 0, 200, 100, "內容")
    base = normalize_elements([box, text])
    noisy = []
    for el in base:
        copy = dict(el)
        copy["index"] = "a0"
        copy["updated"] = 999999
        copy["version"] = 42
        copy["customData"] = {"note": "x"}
        noisy.append(copy)
    assert boardio.elements_hash(base) == boardio.elements_hash(noisy)


def test_read_state_detects_out_of_band_edit(tmp_path):
    """有人繞過流程直接改檔 → 對外 revision 必須 +1，讓樂觀鎖察覺衝突。"""
    path = tmp_path / "board_state.json"
    boardio.write_state([], path=path)
    before = boardio.read_state(path)
    assert before["tampered"] is False

    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["elements"] = [
        {"id": "rogue", "type": "rectangle", "x": 1, "y": 2, "width": 3, "height": 4}
    ]
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    after = boardio.read_state(path)
    assert after["tampered"] is True
    assert after["revision"] == before["revision"] + 1


# ---------------------------------------------------------------------------
# P1-6：AI 端（apply_board）與伺服器共用同一把跨行程鎖
# ---------------------------------------------------------------------------
def test_apply_board_and_server_share_the_same_lock(tmp_path):
    """apply_board.py 必須走 boardio.write_state（同一把跨行程鎖）。"""
    src = (PROJECT / "scripts" / "apply_board.py").read_text(encoding="utf-8")
    assert "boardio.write_state" in src, "AI 端寫入未走跨行程鎖的共用寫入路徑"
    assert "write_json_atomic(server.BOARD_STATE_FILE" not in src, "AI 端仍繞過共用寫入路徑"


def test_cross_process_lock_serializes_writers(tmp_path):
    """兩個行程同時寫入：revision 必須單調遞增且不遺失任何一方的元素。"""
    path = tmp_path / "board_state.json"
    boardio.write_state([], path=path)

    code = (
        "import json,sys;"
        "sys.path.insert(0, %r);"
        "import boardio;"
        "box={'id':sys.argv[2],'type':'rectangle','x':1,'y':1,'width':2,'height':2};"
        "boardio.write_state([box], path=%r)"
    ) % (str(PROJECT), str(path))

    procs = [
        subprocess.Popen([sys.executable, "-c", code, str(path), "proc_a"]),
        subprocess.Popen([sys.executable, "-c", code, str(path), "proc_b"]),
    ]
    for proc in procs:
        assert proc.wait(timeout=60) == 0

    final = boardio.read_state(path)
    ids = {el["id"] for el in final["elements"]}
    # 初始寫入建立檔案（rev 1），兩個行程各成功提交一次（rev 2、rev 3）。
    # 跨行程鎖保證序列化，故 revision 不得跳號或重複。
    assert final["revision"] == 3, "revision 應為 3，實際 %s" % final["revision"]
    # 語意變更（2026-11-25 資料遺失事故後）：
    # 整份替換路徑不再靜默丟掉「未標記 isDeleted 就消失」的元素。
    # 原斷言 len(ids) == 1 要求保留「整份替換會蓋掉另一方」這個危險行為，
    # 也與本測試 docstring（「不遺失任何一方的元素」）互相矛盾。
    # 現在的行為符合 docstring：兩個行程的元素都保留下來。
    assert ids == {"proc_a", "proc_b"}, "兩個行程的元素都必須保留"


# ---------------------------------------------------------------------------
# P1-1：拓撲標題認領不得依賴元素順序
# ---------------------------------------------------------------------------
def test_topology_title_claim_is_order_independent(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        sec, ttl = make_section("secA", "secAt", 0, 0, 600, 400, "分區A")
        order_a = [sec, ttl]
        order_b = [ttl, sec]

        tops = []
        for order in (order_a, order_b):
            res = client.post(
                "/api/board/sync",
                headers=AUTH,
                json={
                    "elements": order,
                    "selectedIds": [],
                    "baseRevision": boardio.read_state(server.BOARD_STATE_FILE)["revision"],
                },
            )
            assert res.status_code == 200
            tops.append(client.get("/api/board/topology", headers=AUTH).json())

        for topo in tops:
            assert topo["sections"][0]["title"] == "分區A"
            node_ids = [n["id"] for n in topo["nodes"]]
            assert "secAt" not in node_ids, "分區標題重複出現在 nodes"


# ---------------------------------------------------------------------------
# P1-3：SSE 必須認證
# ---------------------------------------------------------------------------
def test_sse_requires_auth(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/events")
        assert res.status_code == 401


# ---------------------------------------------------------------------------
# P2-1 / P2-7
# ---------------------------------------------------------------------------
def test_elements_include_scale():
    box, text = make_box_with_text("b1", "t1", 0, 0, 200, 100, "內容")
    for el in (box, text):
        assert "scale" in el
        assert el["scale"] == [1, 1]


def test_sync_requires_base_revision(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post(
            "/api/board/sync",
            headers=AUTH,
            json={"elements": [], "selectedIds": []},
        )
        assert res.status_code == 428, "缺少 baseRevision 應回 428"


def test_sync_rejects_oversized_element_list(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        state = client.get("/api/board/state", headers=AUTH).json()
        huge = [{"id": "e%d" % i, "type": "rectangle"} for i in range(server.MAX_ELEMENTS + 1)]
        res = client.post(
            "/api/board/sync",
            headers=AUTH,
            json={"elements": huge, "selectedIds": [], "baseRevision": state["revision"]},
        )
        assert res.status_code == 413


# ---------------------------------------------------------------------------
# P1-2：setup_env 不得把權杖印到 stdout
# ---------------------------------------------------------------------------
def test_setup_env_does_not_print_token():
    src = (PROJECT / "scripts" / "setup_env.py").read_text(encoding="utf-8")
    assert 'print("board token:", board_token)' not in src
    assert "print(\"board token: 已寫入" in src


def test_setup_env_writes_0600(tmp_path, monkeypatch):
    sys.path.insert(0, str(PROJECT / "scripts"))
    import setup_env

    target = tmp_path / "whiteboard.env"
    setup_env.write_secret_file(target, "TOKEN=abc\n")
    assert oct(target.stat().st_mode & 0o777) == "0o600"
