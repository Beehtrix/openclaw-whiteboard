"""第二輪複審修正的回歸測試。

第二輪複審結論為「有條件通過」，放行條件為 N1、N2、P2-6。本檔鎖住
N2（指紋漏判語意欄位導致修改被靜默丟棄）、N3（指紋順序敏感）、
N5（SSE 連線計數洩漏）、N8（force 覆蓋無快照與稽核），
以及 flock 可重入防護與指紋演算法版本遷移。

N1（409 後 SSE 覆蓋本機場景）與 N4/N9 屬前端行為，
以 static 檢查鎖定關鍵程式片段，避免日後被改回去。
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import boardio  # noqa: E402
import server  # noqa: E402
from elements import normalize_elements  # noqa: E402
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


def _client(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    return TestClient(server.app)


def _arrow(el_id="arrow_1", end_arrowhead="arrow"):
    return {
        "id": el_id,
        "type": "arrow",
        "x": 0, "y": 0, "width": 100, "height": 0, "angle": 0,
        "strokeColor": "#1b1b1f", "backgroundColor": "transparent",
        "fillStyle": "solid", "strokeWidth": 2, "strokeStyle": "solid",
        "roughness": 1, "opacity": 100, "frameId": None,
        "isDeleted": False, "locked": False,
        "points": [[0, 0], [100, 0]],
        "startArrowhead": None,
        "endArrowhead": end_arrowhead,
        "seed": 11, "version": 1, "versionNonce": 22,
    }


# ---------------------------------------------------------------------------
# N2：指紋不得漏判語意欄位（否則修改會被靜默丟棄）
# ---------------------------------------------------------------------------
def test_only_arrowhead_change_is_persisted_and_bumps_revision(monkeypatch, tmp_path):
    """只改箭頭樣式：revision 必須 bump，且新值必須真的落到檔案上。

    這是第二輪複審點名的 P1 —— 舊實作會「revision 不 bump、檔案不重寫、
    修改完全消失」。
    """
    path = tmp_path / "board_state.json"
    st = boardio.write_state(elements=[_arrow()], path=path)
    rev1 = st["revision"]

    changed = [dict(_arrow(), **{"endArrowhead": "triangle"})]
    st2 = boardio.write_state(elements=changed, base_revision=rev1, path=path)

    assert st2["revision"] == rev1 + 1, "只改 endArrowhead 必須 bump revision"

    on_disk = json.loads(path.read_text(encoding="utf-8"))
    stored = [e for e in on_disk["elements"] if e["id"] == "arrow_1"][0]
    assert stored["endArrowhead"] == "triangle", "新值必須真的落盤"


def test_only_scale_change_is_persisted(monkeypatch, tmp_path):
    path = tmp_path / "board_state.json"
    st = boardio.write_state(elements=[_arrow()], path=path)
    rev1 = st["revision"]

    changed = [dict(_arrow(), scale=[2, 2])]
    st2 = boardio.write_state(elements=changed, base_revision=rev1, path=path)
    assert st2["revision"] == rev1 + 1, "只改 scale 必須 bump revision"

    on_disk = json.loads(path.read_text(encoding="utf-8"))
    stored = [e for e in on_disk["elements"] if e["id"] == "arrow_1"][0]
    assert stored["scale"] == [2, 2]


@pytest.mark.parametrize(
    "field,value",
    [
        ("roundness", {"type": 2}),
        ("startArrowhead", "arrow"),
        ("elbowed", True),
        ("autoResize", True),
        ("link", "https://example.com"),
        ("name", "我的命名元素"),
    ],
)
def test_other_semantic_fields_are_covered_by_fingerprint(monkeypatch, tmp_path, field, value):
    path = tmp_path / "board_state.json"
    st = boardio.write_state(elements=[_arrow()], path=path)
    rev1 = st["revision"]
    changed = [dict(_arrow(), **{field: value})]
    st2 = boardio.write_state(elements=changed, base_revision=rev1, path=path)
    assert st2["revision"] == rev1 + 1, "語意欄位 %s 變更必須 bump revision" % field


def test_non_semantic_fields_do_not_bump_revision(monkeypatch, tmp_path):
    """前端會自補 index / updated / seed / version 等非語意欄位，
    這些不得造成無意義 bump（否則形成自激迴圈）。"""
    path = tmp_path / "board_state.json"
    st = boardio.write_state(elements=[_arrow()], path=path)
    rev1 = st["revision"]

    noisy = [dict(_arrow(), index="a0", updated=1234567890, seed=999, version=7)]
    st2 = boardio.write_state(elements=noisy, base_revision=rev1, path=path)
    assert st2["revision"] == rev1, "非語意欄位變更不得 bump revision"


# ---------------------------------------------------------------------------
# N3：指紋必須與元素順序無關
# ---------------------------------------------------------------------------
def test_elements_hash_is_order_independent():
    a = {"id": "a", "type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10}
    b = {"id": "b", "type": "rectangle", "x": 5, "y": 5, "width": 10, "height": 10}
    assert boardio.elements_hash([a, b]) == boardio.elements_hash([b, a])


def test_reordered_elements_do_not_bump_revision(monkeypatch, tmp_path):
    path = tmp_path / "board_state.json"
    a = {"id": "a", "type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10}
    b = {"id": "b", "type": "rectangle", "x": 5, "y": 5, "width": 10, "height": 10}
    st = boardio.write_state(elements=[a, b], path=path)
    rev1 = st["revision"]
    st2 = boardio.write_state(elements=[b, a], base_revision=rev1, path=path)
    assert st2["revision"] == rev1, "僅順序不同不得 bump revision"


# ---------------------------------------------------------------------------
# flock 可重入防護
# ---------------------------------------------------------------------------
def test_file_lock_is_reentrant_within_same_thread(tmp_path):
    """flock 本身不可重入（同行程不同 fd 仍互斥）。

    若沒有重入防護，巢狀取同一把鎖會自我死鎖 —— 這是「目前恰好沒有巢狀
    呼叫鏈」的脆弱前提，本層加了 thread-local 計數器讓它結構性安全。
    """
    target = tmp_path / "state.json"
    target.write_text("{}", encoding="utf-8")
    done = []

    def worker():
        with boardio.file_lock(target):
            with boardio.file_lock(target):
                done.append("ok")

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    th.join(timeout=5)
    assert done == ["ok"], "同一執行緒巢狀取鎖必須放行（否則自我死鎖）"
    assert not th.is_alive(), "巢狀取鎖不得卡住"


@pytest.mark.parametrize("exc", [ValueError("boom"), KeyboardInterrupt()])
def test_file_lock_reentrancy_counter_resets_on_exception(tmp_path, exc):
    """巢狀取鎖時內層拋例外，重入計數必須歸零且鎖仍可取得。

    若計數卡在非零，後續所有同執行緒的取鎖都會被誤判為「已持有」而直接放行
    → 跨區段的互斥保護失效。
    """
    target = tmp_path / "state.json"
    target.write_text("{}", encoding="utf-8")
    with pytest.raises(type(exc)):
        with boardio.file_lock(target):
            with boardio.file_lock(target):
                raise exc
    assert boardio.lock_depth(target) == 0, "例外後重入計數必須歸零"
    with boardio.file_lock(target):
        pass
    assert boardio.lock_depth(target) == 0


def test_file_lock_nested_depth_counts_correctly(tmp_path):
    """巢狀層數要正確累加與回退（不是每層直接歸零）。"""
    target = tmp_path / "state.json"
    target.write_text("{}", encoding="utf-8")
    with boardio.file_lock(target):
        with boardio.file_lock(target):
            with boardio.file_lock(target):
                assert boardio.lock_depth(target) == 3
            assert boardio.lock_depth(target) == 2
        assert boardio.lock_depth(target) == 1
    assert boardio.lock_depth(target) == 0


def test_file_lock_is_per_path_not_per_thread(tmp_path):
    """重入計數必須是 per-path：持有 A 的鎖時取 B 的鎖，仍要真的取 B 的 flock。

    若計數是單一 per-thread 值，取 B 時會被誤判為「已持有」而直接放行，
    等於 B 的跨行程互斥完全失效（第三輪複審 D1）。
    """
    a = tmp_path / "a.json"
    b = tmp_path / "b.json"
    a.write_text("{}", encoding="utf-8")
    b.write_text("{}", encoding="utf-8")
    with boardio.file_lock(a):
        assert boardio.lock_depth(a) == 1
        assert boardio.lock_depth(b) == 0, "不同路徑的深度必須獨立"
        with boardio.file_lock(b):
            assert boardio.lock_depth(b) == 1, "不同路徑必須真的取得自己的鎖"
            assert boardio.lock_depth(a) == 1
        assert boardio.lock_depth(b) == 0
        assert boardio.lock_depth(a) == 1


def test_file_lock_still_serializes_across_threads(tmp_path):
    """重入防護不得放寬「不同執行緒互斥」這個性質。"""
    target = tmp_path / "state.json"
    target.write_text("{}", encoding="utf-8")
    order = []

    def worker(tag):
        with boardio.file_lock(target):
            order.append(tag + "-in")
            time.sleep(0.05)
            order.append(tag + "-out")

    t1 = threading.Thread(target=worker, args=("a",))
    t2 = threading.Thread(target=worker, args=("b",))
    t1.start(); t2.start(); t1.join(timeout=5); t2.join(timeout=5)
    assert order in (["a-in", "a-out", "b-in", "b-out"], ["b-in", "b-out", "a-in", "a-out"]),         "不同執行緒的臨界區不得交錯：%r" % (order,)


# ---------------------------------------------------------------------------
# 指紋演算法版本遷移
# ---------------------------------------------------------------------------
def test_hash_version_migration_does_not_bump_revision(tmp_path):
    path = tmp_path / "board_state.json"
    els = normalize_elements([_arrow()])
    raw = {
        "type": "excalidraw", "version": 2, "source": "test",
        "revision": 7, "updated_at": "2026-11-23T00:00:00",
        "elements": els,
        "appState": {"viewBackgroundColor": "#fff"},
        "viewport": {"scrollX": 0, "scrollY": 0, "zoom": 1},
        # 舊版檔案沒有 hash_version
    }
    path.write_text(json.dumps(raw), encoding="utf-8")

    st = boardio.read_state(path)
    assert st["tampered"] is False, "未記錄 hash_version 時不得判定為被改檔"
    assert st["revision"] == 7, "對外 revision 不得因演算法升級而 +1"

    assert boardio.migrate_hash_version(path) is True
    raw2 = json.loads(path.read_text(encoding="utf-8"))
    assert raw2["hash_version"] == boardio.HASH_VERSION
    assert raw2["revision"] == 7, "遷移不得 bump revision"

    st2 = boardio.read_state(path)
    assert st2["tampered"] is False
    assert st2["revision"] == 7
    assert boardio.migrate_hash_version(path) is False, "已遷移者不得重複遷移"


# ---------------------------------------------------------------------------
# N5：SSE 連線計數必須在串流結束後釋放
# ---------------------------------------------------------------------------
def test_sse_endpoint_attaches_background_release_task(monkeypatch, tmp_path):
    """連線計數的釋放必須掛在 BackgroundTask 上。

    若放在 generator 的 finally，當 generator 在第一次迭代前就被中止
    （client 在 response body 開始前斷線），frame 從未進入 → finally 永不
    執行 → 計數永久 +1 → 累積到上限後該 IP 被永久 429。
    """
    _patch_paths(monkeypatch, tmp_path)

    class FakeClient:
        host = "9.9.9.9"

    class FakeRequest:
        client = FakeClient()
        headers = {"authorization": "Bearer unit-test-token"}
        cookies = {}

        async def is_disconnected(self):
            return True

    server._SSE_CONNECTIONS.pop("9.9.9.9", None)
    resp = asyncio.run(server.sse_events(FakeRequest()))
    assert server._SSE_CONNECTIONS.get("9.9.9.9") == 1, "endpoint 應遞增連線計數"
    assert resp.background is not None, "SSE 必須掛 BackgroundTask 以釋放連線計數"

    asyncio.run(resp.background())
    assert "9.9.9.9" not in server._SSE_CONNECTIONS, "BackgroundTask 必須釋放連線計數"


def _sse_response(monkeypatch, tmp_path, host="9.9.9.9"):
    """建立一個 SSE 回應物件（不啟動串流）。"""

    class FakeClient:
        pass

    class FakeRequest:
        client = FakeClient()
        headers = {"authorization": "Bearer unit-test-token"}
        cookies = {}

        async def is_disconnected(self):
            return True

    FakeClient.host = host
    _patch_paths(monkeypatch, tmp_path)
    server._SSE_CONNECTIONS.pop(host, None)
    return asyncio.run(server.sse_events(FakeRequest()))


def test_sse_release_when_generator_never_started(monkeypatch, tmp_path):
    """generator 未啟動就中止 → finally 不執行，必須靠 BackgroundTask 釋放。"""
    resp = _sse_response(monkeypatch, tmp_path)
    assert server._SSE_CONNECTIONS.get("9.9.9.9") == 1

    asyncio.run(resp.body_iterator.aclose())
    assert server._SSE_CONNECTIONS.get("9.9.9.9") == 1, \
        "未啟動的 generator 不會執行 finally（這正是需要 BackgroundTask 的原因）"

    asyncio.run(resp.background())
    assert "9.9.9.9" not in server._SSE_CONNECTIONS, "BackgroundTask 必須釋放連線計數"


def test_sse_release_is_idempotent_across_both_paths(monkeypatch, tmp_path):
    """兩條釋放路徑都走過時，計數只能遞減一次（不得變成負數或重複釋放）。"""
    resp = _sse_response(monkeypatch, tmp_path)
    assert server._SSE_CONNECTIONS.get("9.9.9.9") == 1

    async def _drain():
        try:
            await resp.body_iterator.__anext__()
        except StopAsyncIteration:
            pass

    asyncio.run(_drain())
    assert "9.9.9.9" not in server._SSE_CONNECTIONS, "generator 結束應釋放計數"

    asyncio.run(resp.background())
    assert "9.9.9.9" not in server._SSE_CONNECTIONS, "BackgroundTask 的釋放必須冪等"
    assert sum(server._SSE_CONNECTIONS.values()) == 0, "計數不得被重複遞減"


# ---------------------------------------------------------------------------
# N8：force 覆蓋必須留下快照與稽核紀錄
# ---------------------------------------------------------------------------
def test_force_overwrite_creates_snapshot_and_audit_record(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        state = client.get("/api/board/state", headers=AUTH).json()
        rev = state["revision"]

        res = client.post(
            "/api/board/sync", headers=AUTH,
            json={"baseRevision": rev, "elements": state["elements"] + [_arrow()]},
        )
        assert res.status_code == 200
        rev2 = res.json()["revision"]

        before_snaps = list((tmp_path / "snapshots").glob("board_*.json"))
        res2 = client.post(
            "/api/board/sync", headers=AUTH,
            json={"baseRevision": rev2, "elements": [], "force": True},
        )
        assert res2.status_code == 200

        after_snaps = list((tmp_path / "snapshots").glob("board_*.json"))
        assert len(after_snaps) > len(before_snaps), "force 覆蓋前必須建立快照"

        raw = json.loads((tmp_path / "board_state.json").read_text(encoding="utf-8"))
        assert "last_overwrite" in raw, "force 覆蓋必須留下稽核紀錄"
        audit = raw["last_overwrite"]
        assert audit["snapshot"], "稽核紀錄必須指向快照路徑"
        assert audit["at"]


# ---------------------------------------------------------------------------
# N1 / N4 / N9：前端關鍵行為（靜態檢查）
# ---------------------------------------------------------------------------
def test_frontend_sse_handler_guards_against_conflict_overwrite():
    """N1：409 之後 SSE 不得套用遠端場景，否則會清掉使用者未送出的本機修改。"""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    idx = html.index('payload.event === "board_updated"')
    # 取整個 onmessage 處理區塊（不要用固定字元數切邊界，會因註解變動而誤判）
    end = html.index("es.onerror", idx)
    branch = html[idx:end]
    assert "conflictRef.current" in branch, "SSE 的 board_updated 分支必須檢查 conflictRef.current（N1）"
    guard_at = branch.index("conflictRef.current")
    # 比對真正的呼叫點（註解中也會出現 applyRemoteScene 字樣）
    apply_at = branch.index("applyRemoteScene(excalidrawAPI.current, data)")
    assert guard_at < apply_at, "衝突檢查必須在套用遠端場景之前"
    # 續段（.then 內）也要再檢查一次（第三輪複審 D3：
    # 409 可能發生在 API.state() 往返期間，同步點的守衛擋不住）
    then_at = branch.index(".then(function (data)")
    assert branch.index("conflictRef.current", then_at) < apply_at,         "SSE 的 async 續段內也必須再檢查 conflictRef.current（D3）"


def test_frontend_signature_excludes_unstable_fields():
    """N4：簽章不得含 version / versionNonce（Excalidraw restore 會 mutate 它們）。"""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    start = html.index("function sceneSignature")
    body = html[start: html.index("function confirmDialog")]
    assert "el.version" not in body, "簽章不得含 el.version（N4）"
    assert "el.versionNonce" not in body, "簽章不得含 el.versionNonce（N4）"


def test_frontend_conflict_banner_shows_remote_revision():
    """N9：409 時必須把遠端 revision 寫回 client 並顯示出來。"""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    assert "lastKnownRevision.current = remoteRev" in html,         "409 時必須把遠端 revision 寫回 client（N9）"
    assert "conflict.revision" in html, "衝突橫幅必須顯示遠端 revision（N9）"
