"""The regression tests of the second round of the grok review.

The findings of the second review of the issues #3 - #15:

- P0  #3  an IPv4-mapped IPv6 address (::ffff:100.64.0.1) slips through the
           rejection of the CGNAT range
- P1  #10 the agent side of the comment queue writes the queue file without
           the lock that the server uses
- P2  #5  a board in which only some of the elements carry an index does not
           detect a change of the stacking order
- P2  #9  a malformed binding (a string instead of an object) still makes the
           read path fail
- P2  #12 the suffix of a generated id can rewrite an id that the batch
           brings with it
- P2  #14 the pages are rendered before it is known that their size cannot be
           measured

The tests lock down the behaviour, so that a later change cannot silently
reintroduce the bug.
"""
from __future__ import annotations

import ipaddress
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
import elements  # noqa: E402
import pdfimport  # noqa: E402
import server  # noqa: E402
import webcards  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

AUTH = {"Authorization": "Bearer unit-test-token"}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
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


def _rect(eid, **kw):
    base = {"id": eid, "type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10}
    base.update(kw)
    return base


# ---------------------------------------------------------------------------
# P0 / issue #3: an IPv4-mapped IPv6 address
# ---------------------------------------------------------------------------
def test_the_mapped_cgnat_address_is_not_public():
    """::ffff:100.64.0.1 is an IPv4 address in disguise: judging it as IPv6
    would let the Tailscale CGNAT through."""
    ip = ipaddress.ip_address("::ffff:100.64.0.1")
    assert not webcards._is_public_ip(ip)


def test_the_mapped_private_addresses_are_not_public():
    for text in ("::ffff:10.0.0.1", "::ffff:192.168.1.1", "::ffff:127.0.0.1"):
        assert not webcards._is_public_ip(ipaddress.ip_address(text)), (
            "%s is an internal address and must not be public" % text
        )


def test_the_mapped_public_address_stays_public():
    assert webcards._is_public_ip(ipaddress.ip_address("::ffff:93.184.216.34"))


def test_the_mapped_cgnat_url_is_refused():
    with pytest.raises(webcards.UnsafeUrl):
        webcards.validate_public_url("http://[::ffff:100.64.0.1]/admin")


def test_the_mapped_loopback_url_is_refused():
    with pytest.raises(webcards.UnsafeUrl):
        webcards.validate_public_url("http://[::ffff:127.0.0.1]/admin")


# ---------------------------------------------------------------------------
# P1 / issue #10: the agent side of the comment queue
# ---------------------------------------------------------------------------
def _load_script(monkeypatch, tmp_path):
    """Load the script of the comment status with the queue of the test."""
    sys.path.insert(0, str(PROJECT / "scripts"))
    import importlib

    module = importlib.import_module("wb_comment_done")
    module = importlib.reload(module)
    monkeypatch.setattr(module, "QUEUE_FILE", tmp_path / "comments_queue.json")
    return module


def test_the_comment_script_takes_the_lock_of_the_queue_file(monkeypatch, tmp_path):
    """The agent side has to use the same lock as the server, otherwise the
    two writers overwrite each other."""
    queue_file = tmp_path / "comments_queue.json"
    queue_file.write_text(
        json.dumps({"queue": [{"comment_id": "c1", "status": "pending"}]}),
        encoding="utf-8",
    )
    module = _load_script(monkeypatch, tmp_path)
    taken = []
    original = boardio.file_lock

    def _spy(path):
        taken.append(Path(path))
        return original(path)

    monkeypatch.setattr(module.boardio, "file_lock", _spy)
    module.set_status({"c1"}, "done")
    assert taken, "the script has to take the lock of the queue file"
    assert Path(taken[0]) == queue_file
    raw = json.loads(queue_file.read_text(encoding="utf-8"))
    assert raw["queue"][0]["status"] == "done"


def test_the_lock_of_the_script_is_the_lock_of_the_server(monkeypatch, tmp_path):
    """The lock file has to be the one that the server uses for the same
    queue file."""
    _patch_paths(monkeypatch, tmp_path)
    module = _load_script(monkeypatch, tmp_path)
    assert module.QUEUE_FILE == server.COMMENTS_QUEUE_FILE
    assert boardio.lock_path_for(module.QUEUE_FILE) == boardio.lock_path_for(
        server.COMMENTS_QUEUE_FILE
    )


def test_the_comment_script_does_not_lose_a_comment(monkeypatch, tmp_path):
    """The update of the status keeps the other comments of the queue."""
    queue_file = tmp_path / "comments_queue.json"
    queue_file.write_text(
        json.dumps(
            {
                "queue": [
                    {"comment_id": "c1", "status": "pending"},
                    {"comment_id": "c2", "status": "pending"},
                ]
            }
        ),
        encoding="utf-8",
    )
    module = _load_script(monkeypatch, tmp_path)
    module.set_status({"c1"}, "done")
    raw = json.loads(queue_file.read_text(encoding="utf-8"))
    ids = [item["comment_id"] for item in raw["queue"]]
    assert ids == ["c1", "c2"]
    assert raw["queue"][0]["status"] == "done"
    assert raw["queue"][1]["status"] == "pending"


# ---------------------------------------------------------------------------
# P2 / issue #5: a board in which only some of the elements carry an index
# ---------------------------------------------------------------------------
def test_a_partially_indexed_board_ignores_the_rewrite_of_the_index_token():
    """Only one element carries an index: there is no second one to compare
    it with, so a rewritten token (a0 -> a0V, the rewrite that the frontend
    does when it inserts an element) says nothing about the stacking order
    and must not change the fingerprint."""
    a = _rect("a", index="a0")
    b = _rect("b")
    rewritten = _rect("a", index="a0V")
    moved = _rect("a", index="a5")
    assert boardio.elements_hash([a, b]) == boardio.elements_hash([rewritten, b])
    assert boardio.elements_hash([a, b]) == boardio.elements_hash([moved, b])


def test_a_partially_indexed_board_detects_the_change_of_the_indexed_element():
    """Which element carries the index is part of the fingerprint: the
    stacking order of a mixed board is not dropped completely."""
    a = _rect("a", index="a0")
    b = _rect("b")
    swapped = _rect("b", index="a0")
    assert boardio.elements_hash([a, b]) != boardio.elements_hash([swapped, _rect("a")])


def test_a_rewritten_index_token_does_not_look_like_an_out_of_band_edit(tmp_path):
    """The frontend rewrites the token of the index on every save: it must
    not make the board look tampered (a false conflict and a revision bump
    for the user).

    The stored hash is **not** recomputed here: the token of a lone index
    must not be part of the fingerprint at all, otherwise the rewrite of the
    frontend would change the content hash of the board.
    """
    path = tmp_path / "board_state.json"
    boardio.write_state(
        elements=[_rect("a", index="a0"), _rect("b")],
        path=path,
    )
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["elements"][0]["index"] = "a0V"
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    state = boardio.read_state(path)
    assert state["tampered"] is False
    assert state["revision"] == raw["revision"]


def test_a_partially_indexed_board_stays_independent_of_the_order_of_the_list():
    a = _rect("a", index="a0")
    b = _rect("b")
    assert boardio.elements_hash([a, b]) == boardio.elements_hash([b, a])


def test_a_single_element_has_no_stacking_order():
    """A single element has nothing to stack: its index must not change the
    fingerprint (a client rewrites the token of a lone element)."""
    a = _rect("a", index="a0")
    moved = _rect("a", index="a5")
    assert boardio.elements_hash([a]) == boardio.elements_hash([moved])


def test_a_duplicated_index_stays_ambiguous():
    """Two elements with the same index: the order cannot be derived, so the
    tokens are not part of the fingerprint."""
    a = _rect("a", index="a0")
    b = _rect("b", index="a0")
    assert boardio.elements_hash([a, b]) == boardio.elements_hash([b, a])


def test_the_index_of_a_single_element_does_not_break_the_frontend_fields():
    """The fields that the frontend fills in on its own must not change the
    fingerprint of a board that has no index at all."""
    base = elements.normalize_elements(
        [
            {"type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10},
            {"type": "text", "x": 0, "y": 0, "width": 10, "height": 10, "text": "a"},
        ]
    )
    noisy = []
    for el in base:
        copy = dict(el)
        copy["index"] = "a0"
        copy["updated"] = 999999
        copy["version"] = 42
        noisy.append(copy)
    assert boardio.elements_hash(base) == boardio.elements_hash(noisy)


# ---------------------------------------------------------------------------
# P2 / issue #9: a malformed binding
# ---------------------------------------------------------------------------
def test_a_malformed_binding_does_not_break_the_fingerprint():
    elements_hash = boardio.elements_hash(
        [{"id": "a", "type": "rectangle", "boundElements": ["nope"]}]
    )
    assert isinstance(elements_hash, str)


def test_a_malformed_binding_does_not_break_the_read_path(tmp_path):
    path = tmp_path / "board_state.json"
    path.write_text(
        json.dumps(
            {
                "revision": 1,
                "elements": [
                    {"id": "a", "type": "rectangle", "boundElements": ["nope"]}
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    state = boardio.read_state(path)
    assert state["elements"], "the board must still be readable"


def test_a_malformed_arrow_binding_does_not_break_the_read_path(tmp_path):
    path = tmp_path / "board_state.json"
    path.write_text(
        json.dumps(
            {
                "revision": 1,
                "elements": [
                    {"id": "a", "type": "arrow", "startBinding": "nope"}
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    state = boardio.read_state(path)
    assert state["elements"], "the board must still be readable"


def test_validate_element_bindings_detects_the_malformed_bindings():
    assert boardio.validate_element_bindings([]) is None
    assert (
        boardio.validate_element_bindings(
            [{"boundElements": [{"id": "t1", "type": "text"}]}]
        )
        is None
    )
    bad = boardio.validate_element_bindings([{"boundElements": ["nope"]}])
    assert bad is not None
    assert isinstance(bad[0], str) and isinstance(bad[1], str)
    bad = boardio.validate_element_bindings([{"startBinding": "nope"}])
    assert bad is not None


def test_the_sync_rejects_the_malformed_bindings_with_a_400(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        state = client.get("/api/board/state", headers=AUTH).json()
        res = client.post(
            "/api/board/sync",
            headers=AUTH,
            json={
                "elements": [
                    {
                        "id": "a",
                        "type": "rectangle",
                        "x": 0,
                        "y": 0,
                        "width": 10,
                        "height": 10,
                        "boundElements": ["nope"],
                    }
                ],
                "selectedIds": [],
                "baseRevision": state["revision"],
            },
        )
        assert res.status_code == 400
        body = res.json()
        assert body["ok"] is False
        assert body["error"] and body["error_en"]


# ---------------------------------------------------------------------------
# P2 / issue #12: the suffix of a generated id
# ---------------------------------------------------------------------------
def test_a_generated_id_does_not_take_the_id_of_the_batch():
    """The id that the batch brings with it must not be renamed by the
    suffix of a generated id."""
    raw = {"type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10}
    generated = elements.el_id_default("rectangle", raw)
    out = elements.normalize_elements(
        [
            dict(raw),
            dict(raw),
            {"id": generated + "~2", "type": "rectangle", "x": 5, "y": 5},
        ]
    )
    ids = [el["id"] for el in out]
    assert generated + "~2" in ids, "the id of the batch must be kept"
    assert len(set(ids)) == 3, "no element may be lost"
    for el in out:
        assert not el["id"].endswith("~2~2"), (
            "the id of the batch must not be renamed with a chain of suffixes"
        )


def test_an_element_with_an_id_keeps_it():
    out = elements.normalize_elements(
        [{"id": "rectangle_abc~2", "type": "rectangle", "x": 1, "y": 1}]
    )
    assert out[0]["id"] == "rectangle_abc~2"


def test_two_elements_with_the_same_id_do_not_collapse():
    out = elements.normalize_elements(
        [
            {"id": "same", "type": "rectangle", "x": 0, "y": 0},
            {"id": "same", "type": "rectangle", "x": 5, "y": 5},
        ]
    )
    assert len(out) == 2
    assert out[0]["id"] != out[1]["id"]


# ---------------------------------------------------------------------------
# P2 / issue #14: the pages are rendered before their size is known
# ---------------------------------------------------------------------------
def test_the_pdf_is_refused_when_the_page_size_cannot_be_measured(monkeypatch):
    """Without the size of every page the memory of the raster cannot be
    bounded: the PDF has to be refused before the rendering."""
    pdf = b"%PDF-1.4\n%test\n"
    monkeypatch.setattr(pdfimport, "pdf_page_count", lambda path: 1)
    monkeypatch.setattr(pdfimport, "pdf_page_sizes", lambda path, pages: [])
    with pytest.raises(ValueError):
        pdfimport.render_pdf_pages(pdf)


def test_the_pdf_is_refused_when_a_page_size_is_missing(monkeypatch):
    pdf = b"%PDF-1.4\n%test\n"
    monkeypatch.setattr(pdfimport, "pdf_page_count", lambda path: 3)
    monkeypatch.setattr(
        pdfimport, "pdf_page_sizes", lambda path, pages: [(612.0, 792.0)]
    )
    with pytest.raises(ValueError):
        pdfimport.render_pdf_pages(pdf)
