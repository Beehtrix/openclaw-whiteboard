"""六大模組新增功能的回歸測試（Module 1／4／5／6）。

涵蓋：
- Module 5：範本庫（唯一 id、元素完整性）與 Markdown → 元素轉換
- Module 4：討論串資料模型（CRUD、@提及、投票、倒數、表情）與 presence
- Module 6：版本快照清單／還原、JSON／Markdown 匯出
- 所有新增端點都必須要求白板權杖（未認證一律 401）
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

import discussions  # noqa: E402
import server  # noqa: E402
import templates  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AUTH = {"Authorization": "Bearer unit-test-token"}

def current_revision(client) -> int:
    """目前白板 revision（同步必須帶對的 baseRevision，否則會 409）。"""
    res = client.get("/api/board/state", headers=AUTH)
    return int(res.json().get("revision") or 0)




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
    monkeypatch.setattr(discussions, "DISCUSSIONS_FILE", tmp_path / "discussions.json")
    server.board_store = server.BoardStore()
    server.init_default_files()


def _client(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    return TestClient(server.app, client=("127.0.0.1", 40000))


# ══════════════════ Module 5：範本庫 ══════════════════
def test_template_catalog_lists_all_templates():
    catalog = templates.template_catalog()
    assert len(catalog) >= 6
    ids = {t["id"] for t in catalog}
    assert {"swot", "kanban", "mindmap", "journey", "flowchart", "architecture"} <= ids
    for item in catalog:
        assert item["name"] and item["desc"] and item["emoji"]


@pytest.mark.parametrize("tpl_id", templates.TEMPLATE_IDS)
def test_every_template_has_unique_ids(tpl_id):
    """元素 id 必須唯一。

    實測缺陷：只用毫秒時間戳時，同一毫秒內產生的多個元素會拿到同一個 id，
    後者覆蓋前者（流程圖 5 個節點只留下 1 個，文字全變成「結束」）。
    """
    els = templates.build_template(tpl_id, 0, 0)
    ids = [e["id"] for e in els]
    assert len(ids) == len(set(ids)), f"{tpl_id} 有重複 id"
    assert len(els) > 1


@pytest.mark.parametrize("tpl_id", templates.TEMPLATE_IDS)
def test_every_template_has_readable_text(tpl_id):
    """每個範本都要有可讀文字（否則會重演「方塊是空的」）。"""
    els = templates.build_template(tpl_id, 0, 0)
    texts = [e for e in els if e.get("type") == "text" and e.get("text")]
    assert texts, f"{tpl_id} 沒有文字元素"
    for el in texts:
        assert el.get("lineHeight") == 1.25, "lineHeight 必須是比例"
        assert el.get("originalText"), "originalText 必須保留原始內容"


def test_template_normalizes_into_renderable_elements():
    els = server.normalize_elements(templates.build_template("flowchart", 0, 0))
    texts = [e for e in els if e.get("type") == "text"]
    assert texts
    for el in texts:
        assert el["height"] > 0
        assert el.get("lineHeight") == 1.25


def test_flowchart_starts_and_ends_with_ellipse():
    els = templates.build_template("flowchart", 0, 0)
    ellipses = [e for e in els if e.get("type") == "ellipse"]
    assert len(ellipses) == 2, "流程圖的開始與結束應為橢圓"
    diamonds = [e for e in els if e.get("type") == "rectangle" and e.get("roundness") is None]
    assert diamonds, "流程圖的判斷節點應是菱形"


# ══════════════════ Module 5：Markdown → 元素 ══════════════════
def test_markdown_heading_todo_bullet_and_code():
    md = "# 標題\n\n- [ ] 待辦一\n- [x] 完成\n- 一般項目\n\n\u0060\u0060\u0060python\nprint(1)\n\u0060\u0060\u0060"
    els = templates.markdown_to_elements(md, 0, 0)
    kinds = [e.get("type") for e in els]
    assert "rectangle" in kinds, "程式碼區塊應有深色底矩形"
    texts = [e.get("text") or "" for e in els if e.get("type") == "text"]
    joined = "\n".join(texts)
    assert "標題" in joined
    assert "[ ] 待辦一" in joined
    assert "[x] 完成" in joined
    assert "print(1)" in joined
    code = [e for e in els if e.get("type") == "text" and e.get("fontFamily") == 3]
    assert code, "程式碼應使用等寬字型（fontFamily 3）"


def test_markdown_ids_are_unique():
    md = "\n".join(["- 項目 %d" % i for i in range(30)])
    els = templates.markdown_to_elements(md, 0, 0)
    ids = [e["id"] for e in els]
    assert len(ids) == len(set(ids))


# ══════════════════ Module 4：討論串 ══════════════════
def test_discussion_crud_and_features(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    thread = discussions.create_thread(
        title="要更新",
        body="請 @OpenClaw 確認",
        author="使用者",
        x=10.0,
        y=20.0,
        vote={"question": "用哪個？", "options": ["A", "B"], "counts": {}},
        timer_seconds=300,
    )
    assert thread["mentions"] == ["OpenClaw"], "應自動解析 @提及"
    assert thread["status"] == "open"
    assert thread["timer_remaining"] > 0
    assert thread["vote"]["options"] == ["A", "B"]

    listed = discussions.list_threads()
    assert len(listed) == 1

    replied = discussions.add_reply(thread["id"], "收到", "OpenClaw")
    assert replied["reply_count"] == 1

    reacted = discussions.toggle_reaction(thread["id"], "👍")
    assert reacted["reactions"]["👍"] == 1
    # 再按一次 → 取消
    assert discussions.toggle_reaction(thread["id"], "👍")["reactions"]["👍"] == 0

    voted = discussions.cast_vote(thread["id"], "A")
    assert voted["vote"]["counts"]["A"] == 1
    assert voted["vote_total"] == 1

    resolved = discussions.set_status(thread["id"], "resolved")
    assert resolved["status"] == "resolved"
    assert discussions.list_threads(include_resolved=False) == []

    assert discussions.delete_thread(thread["id"]) is True
    assert discussions.list_threads() == []


def test_discussion_rejects_unknown_reaction(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    thread = discussions.create_thread(title="t", body="b")
    with pytest.raises(ValueError):
        discussions.toggle_reaction(thread["id"], "💣")


def test_discussion_mentions_are_deduplicated():
    assert discussions.parse_mentions("@a @b @a 文字") == ["a", "b"]
    assert discussions.parse_mentions("沒有提及") == []


def test_discussion_treats_external_fields_safely(monkeypatch, tmp_path):
    """外部塞入的任意欄位不得進入資料模型。"""
    _patch_paths(monkeypatch, tmp_path)
    thread = discussions.create_thread(title="t", body="b")
    data = discussions._read_raw()
    data["threads"][0]["evil"] = "<script>"
    data["threads"][0]["reactions"] = {"💣": 99}
    discussions._write_raw(data)
    again = discussions.list_threads()[0]
    assert "evil" not in again
    assert "💣" not in (again.get("reactions") or {})


# ══════════════════ API 端點 ══════════════════
def test_new_endpoints_require_auth(monkeypatch, tmp_path):
    """所有新增端點未認證一律 401（安全邊界不得放寬）。"""
    with _client(monkeypatch, tmp_path) as client:
        for method, path in [
            ("get", "/api/board/templates"),
            ("get", "/api/board/snapshots"),
            ("get", "/api/board/export/json"),
            ("get", "/api/board/export/markdown"),
            ("get", "/api/board/discussions"),
            ("get", "/api/board/presence"),
        ]:
            res = getattr(client, method)(path)
            assert res.status_code == 401, f"{path} 未認證應為 401"
        res = client.post("/api/board/template", json={"template_id": "swot"})
        assert res.status_code == 401
        res = client.post("/api/board/markdown", json={"markdown": "# x"})
        assert res.status_code == 401
        res = client.post("/api/board/discussions", json={"title": "t"})
        assert res.status_code == 401
        res = client.post("/api/board/presence", json={"client_id": "c1"})
        assert res.status_code == 401


def test_template_endpoint_returns_elements(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/template", json={"template_id": "swot"}, headers=AUTH)
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["count"] > 1
        ids = [e["id"] for e in body["elements"]]
        assert len(ids) == len(set(ids))


def test_template_endpoint_unknown_id_404(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post("/api/board/template", json={"template_id": "nope"}, headers=AUTH)
        assert res.status_code == 404


def test_snapshots_list_and_restore(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        # 先寫入兩個元素並建立快照
        res = client.post(
            "/api/board/sync",
            json={
                "elements": server.normalize_elements(
                    templates.build_template("kanban", 0, 0)
                ),
                "baseRevision": current_revision(client),
            },
            headers=AUTH,
        )
        assert res.status_code == 200, res.text
        # 製造第二個狀態
        res = client.post(
            "/api/board/sync",
            json={"elements": [], "baseRevision": res.json()["revision"], "force": True},
            headers=AUTH,
        )
        assert res.status_code == 200

        listed = client.get("/api/board/snapshots", headers=AUTH).json()
        assert listed["ok"] is True
        assert len(listed["snapshots"]) >= 1
        name = listed["snapshots"][0]["name"]

        restored = client.post(f"/api/board/snapshots/{name}/restore", headers=AUTH)
        assert restored.status_code == 200
        assert restored.json()["element_count"] > 0


def test_snapshot_restore_rejects_path_traversal(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        for bad in ["../board_state.json", "board_x.json", "..%2Fboard_state.json"]:
            res = client.post(f"/api/board/snapshots/{bad}/restore", headers=AUTH)
            assert res.status_code in (400, 404), f"{bad} 應被拒絕"


def test_export_json_and_markdown(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        client.post(
            "/api/board/sync",
            json={
                "elements": server.normalize_elements(
                    templates.build_template("flowchart", 0, 0)
                ),
                "baseRevision": current_revision(client),
            },
            headers=AUTH,
        )
        js = client.get("/api/board/export/json", headers=AUTH).json()
        assert js["ok"] is True
        assert len(js["elements"]) > 1
        assert "topology" in js

        md = client.get("/api/board/export/markdown", headers=AUTH)
        assert md.status_code == 200
        assert "白板大綱" in md.text
        assert "開始" in md.text


def test_discussion_api_flow(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post(
            "/api/board/discussions",
            json={
                "title": "T",
                "body": "請 @OpenClaw 看",
                "x": 5,
                "y": 6,
                "vote_question": "Q",
                "vote_options": ["A", "B"],
                "timer_seconds": 60,
            },
            headers=AUTH,
        )
        assert res.status_code == 200
        tid = res.json()["thread"]["id"]
        assert res.json()["thread"]["mentions"] == ["OpenClaw"]

        assert client.get("/api/board/discussions", headers=AUTH).json()["threads"]
        res = client.post(f"/api/board/discussions/{tid}/reply",
                          json={"body": "ok"}, headers=AUTH)
        assert res.status_code == 200
        assert res.json()["thread"]["reply_count"] == 1
        res = client.post(f"/api/board/discussions/{tid}/react",
                          json={"emoji": "🚀"}, headers=AUTH)
        assert res.json()["thread"]["reactions"]["🚀"] == 1
        res = client.post(f"/api/board/discussions/{tid}/vote",
                          json={"option": "A"}, headers=AUTH)
        assert res.json()["thread"]["vote"]["counts"]["A"] == 1
        res = client.post(f"/api/board/discussions/{tid}/resolve",
                          json={"status": "resolved"}, headers=AUTH)
        assert res.json()["thread"]["status"] == "resolved"
        assert client.delete(f"/api/board/discussions/{tid}", headers=AUTH).status_code == 200


def test_presence_endpoint_tracks_clients(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post(
            "/api/board/presence",
            json={"client_id": "c1", "name": "使用者", "x": 3, "y": 4},
            headers=AUTH,
        )
        assert res.status_code == 200
        assert len(res.json()["presences"]) == 1
        listed = client.get("/api/board/presence", headers=AUTH).json()
        assert listed["presences"][0]["client_id"] == "c1"


def test_frontend_exposes_module_features():
    """前端必須真的提供這些功能（按鈕與處理器存在）。"""
    html = (PROJECT / "frontend" / "board.html").read_text(encoding="utf-8")
    for marker in [
        "縮放至適合畫面",
        "縮放至選取範圍",
        "scrollToContent",
        "gridSize",
        "objectsSnapModeEnabled",
        "comment-pin",
        "peer-cursor",
        "minimap",
        "restoreSnapshot",
        "exportToCanvas",
        "exportToSvg",
        "insertTemplate",
        "insertMarkdown",
        "discussions",
        "presence",
        "XMLSerializer",
        "restoreElementsSafe",
    ]:
        assert marker in html, f"前端缺少 {marker}"
