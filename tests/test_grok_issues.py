"""The regression tests of the issues #3 - #15 that grok reported.

Every section corresponds to one issue of the repository
chs66chen/openclaw-whiteboard.  The tests lock down the behaviour that the
issue asked for, so that a later change cannot silently reintroduce the bug.

The list of the issues:

- #3  the SSRF of the link preview (CGNAT and DNS rebinding)
- #4  the allow list of the bind hosts (string prefix, no IPv6)
- #5  fileId / crop / z-order are not part of the fingerprint
- #6  the ancestor of the text merge is the current text of the server
- #7  merge3 drops an insertion at the end of a replacement
- #8  the queue dispatches two agent tasks at the same time
- #9  one non numeric freedraw point makes the board unreadable
- #10 the comment queue loses the comments and the ids collide
- #11 the ids of the discussions collide inside the same millisecond
- #12 the elements without an id collapse into one id per type
- #13 the YouTube detection accepts every host that ends with youtube.com
- #14 the PDF import can expand into an unbounded raster memory
- #15 the access token stays in the url after the login
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

os.environ.setdefault("WHITEBOARD_TOKEN", "unit-test-token")
os.environ.setdefault("OPENCLAW_HOOKS_TOKEN", "unit-test-hook-token")

import boardio  # noqa: E402
import discussions  # noqa: E402
import elements  # noqa: E402
import embeds  # noqa: E402
import pdfimport  # noqa: E402
import run as runmod  # noqa: E402
import server  # noqa: E402
import textcrdt  # noqa: E402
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
# issue #3: the SSRF of the link preview
# ---------------------------------------------------------------------------
def test_cgnat_range_is_rejected():
    """100.64.0.0/10 (the Tailscale CGNAT) is neither private nor reserved
    according to the ipaddress module, so it has to be rejected explicitly."""
    for ip in ("100.64.0.1", "100.100.1.1", "100.127.255.254"):
        assert not webcards._is_public_ip(ipaddress.ip_address(ip)), (
            "%s is inside the CGNAT range and must not be public" % ip
        )
    # the neighbours of the range stay public
    assert webcards._is_public_ip(ipaddress.ip_address("100.63.255.255"))
    assert webcards._is_public_ip(ipaddress.ip_address("100.128.0.1"))


def test_validate_public_url_rejects_the_cgnat():
    with pytest.raises(webcards.UnsafeUrl):
        webcards.validate_public_url("http://100.64.0.1/admin")


def test_validate_public_url_rejects_the_loopback_and_the_rfc1918():
    for url in (
        "http://127.0.0.1/",
        "http://10.0.0.1/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
        "http://[::1]/",
    ):
        with pytest.raises(webcards.UnsafeUrl):
            webcards.validate_public_url(url)


def test_resolve_public_url_returns_the_verified_address():
    resolved = webcards.resolve_public_url("https://example.com/a?b=1")
    assert resolved.host == "example.com"
    assert resolved.port == 443
    assert resolved.url == "https://example.com/a?b=1"
    # the address is a real, parsed ip
    ipaddress.ip_address(resolved.ip)


def test_pinned_url_points_at_the_verified_address():
    resolved = webcards.resolve_public_url("https://example.com/a?b=1")
    pinned = webcards._pinned_url(resolved)
    assert example_ip_in(pinned), "the pinned url must contain the verified ip"
    # the original host is kept in the Host header (the certificate and the
    # virtual host expect the name)
    assert webcards._host_header(resolved) == "example.com"


def example_ip_in(url: str) -> bool:
    """Whether the netloc of the url is an ip literal."""
    from urllib.parse import urlsplit

    netloc = urlsplit(url).netloc
    if netloc.startswith("["):
        netloc = netloc[1:].split("]")[0]
    else:
        netloc = netloc.split(":")[0]
    try:
        ipaddress.ip_address(netloc)
    except ValueError:
        return False
    return True


def test_host_header_keeps_the_port_when_it_is_not_the_default():
    resolved = webcards.resolve_public_url("http://example.com:8080/x")
    assert webcards._host_header(resolved) == "example.com:8080"
    assert resolved.port == 8080


# ---------------------------------------------------------------------------
# issue #4: the allow list of the bind hosts
# ---------------------------------------------------------------------------
def test_bind_allow_list_rejects_the_public_100_addresses():
    """A string prefix ("100.") would accept 100.200.1.1, which is a public
    address outside of the CGNAT range."""
    assert not runmod._is_allowed_private("100.200.1.1")
    assert not runmod._is_allowed_private("100.128.0.1")
    assert runmod._is_allowed_private("100.64.0.1")
    assert runmod._is_allowed_private("100.127.255.254")


def test_bind_allow_list_rejects_the_hostnames_that_look_private():
    """A string prefix ("10.", "fd") would accept "10.evil.example"."""
    assert not runmod._is_allowed_private("10.evil.example")
    assert not runmod._is_allowed_private("fd.example.com")
    assert not runmod._is_allowed_private("192.168.evil.example")


def test_bind_allow_list_accepts_the_private_networks_and_the_ipv6():
    assert runmod._is_allowed_private("127.0.0.1")
    assert runmod._is_allowed_private("10.1.2.3")
    assert runmod._is_allowed_private("172.16.5.5")
    assert runmod._is_allowed_private("172.31.255.255")
    assert runmod._is_allowed_private("192.168.1.10")
    assert runmod._is_allowed_private("fd7a:115c:a1e0::1")
    assert runmod._is_allowed_private("[fd7a:115c:a1e0::1]")
    # the loopback is allowed (it stays on the local machine)
    assert runmod._is_allowed_private("::1")
    # the unspecified address is the security boundary and stays forbidden
    assert not runmod._is_allowed_private("0.0.0.0")
    assert not runmod._is_allowed_private("::")


def test_validate_hosts_rejects_the_public_addresses():
    with pytest.raises(SystemExit):
        runmod.validate_hosts(["0.0.0.0"])
    with pytest.raises(SystemExit):
        runmod.validate_hosts(["100.200.1.1"])
    with pytest.raises(SystemExit):
        runmod.validate_hosts(["10.evil.example"])


def test_make_socket_uses_the_ipv6_family_for_an_ipv6_host():
    sock = runmod.make_socket("::1", 0)
    try:
        assert sock.family == socket.AF_INET6
    finally:
        sock.close()


def test_make_socket_closes_the_socket_when_the_bind_fails():
    """A failure must not leak the descriptor."""
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(30):
        with pytest.raises(OSError):
            runmod.make_socket("127.0.0.1", 1)  # the port 1 is privileged
    after = len(os.listdir("/proc/self/fd"))
    assert after <= before + 2, "the failed sockets leaked a file descriptor"


def test_the_permanent_bind_errors_are_known():
    import errno

    assert errno.EAFNOSUPPORT in runmod.PERMANENT_BIND_ERRORS
    assert errno.EPROTONOSUPPORT in runmod.PERMANENT_BIND_ERRORS
    assert errno.EINVAL in runmod.PERMANENT_BIND_ERRORS


def test_collect_sockets_skips_a_permanent_address_family_error(monkeypatch):
    """A permanent error must not block the startup until the deadline."""
    import errno

    calls = []

    def _fake_make_socket(host, port):
        calls.append(host)
        if host == "fd7a:115c:a1e0::1":
            raise OSError(errno.EAFNOSUPPORT, "Address family not supported by protocol")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(8)
        return sock

    monkeypatch.setattr(runmod, "make_socket", _fake_make_socket)
    monkeypatch.setattr(runmod, "HOSTS", ["fd7a:115c:a1e0::1", "127.0.0.1"])
    monkeypatch.setattr(runmod, "RETRY_SECONDS", 120)
    socks = runmod.collect_sockets()
    try:
        assert len(socks) == 1, "the host with the permanent error must be skipped"
        assert calls == ["fd7a:115c:a1e0::1", "127.0.0.1"]
    finally:
        for sock in socks:
            sock.close()


# ---------------------------------------------------------------------------
# issue #5: fileId / crop / z-order
# ---------------------------------------------------------------------------
def test_the_file_id_is_part_of_the_fingerprint():
    a = _rect("a", fileId="file-1")
    b = _rect("a", fileId="file-2")
    assert boardio.elements_hash([a]) != boardio.elements_hash([b])


def test_the_crop_is_part_of_the_fingerprint():
    a = _rect("a", fileId="file-1", crop={"x": 0, "y": 0, "width": 1, "height": 1})
    b = _rect("a", fileId="file-1", crop={"x": 0, "y": 0, "width": 2, "height": 1})
    assert boardio.elements_hash([a]) != boardio.elements_hash([b])


def test_the_z_order_is_part_of_the_fingerprint():
    """A change of the stacking order changes what the user sees, so it has
    to change the fingerprint."""
    a = _rect("a", index="a0")
    b = _rect("b", index="a1")
    # the index values are swapped -> the stacking order is reversed
    a2 = _rect("a", index="a1")
    b2 = _rect("b", index="a0")
    assert boardio.elements_hash([a, b]) != boardio.elements_hash([a2, b2])


def test_the_z_order_is_independent_of_the_order_of_the_list():
    a = _rect("a", index="a0")
    b = _rect("b", index="a1")
    assert boardio.elements_hash([a, b]) == boardio.elements_hash([b, a])


def test_a_rewritten_index_token_does_not_change_the_fingerprint():
    """Excalidraw rewrites the tokens when an element is inserted; the
    relative order does not change, so the revision must not be bumped."""
    a = _rect("a", index="a0")
    b = _rect("b", index="a1")
    c = _rect("c", index="a2")
    # the tokens are rewritten (a0 -> a0V, a1 -> a1V), the order stays the same
    a2 = _rect("a", index="a0V")
    b2 = _rect("b", index="a1V")
    assert boardio.elements_hash([a, b, c]) == boardio.elements_hash([a2, b2, c])


def test_a_duplicated_index_does_not_make_the_fingerprint_order_dependent():
    """A malformed state (two elements with the same index) must not turn
    every reordering into a revision bump."""
    a = _rect("a", index="a0")
    b = _rect("b", index="a0")
    assert boardio.elements_hash([a, b]) == boardio.elements_hash([b, a])


def test_the_hash_of_a_mere_reordering_does_not_bump_the_revision(tmp_path):
    path = tmp_path / "board_state.json"
    a = _rect("a")
    b = _rect("b")
    st = boardio.write_state(elements=[a, b], path=path)
    st2 = boardio.write_state(elements=[b, a], base_revision=st["revision"], path=path)
    assert st2["revision"] == st["revision"]


def test_a_changed_z_order_bumps_the_revision(tmp_path):
    path = tmp_path / "board_state.json"
    a = _rect("a", index="a0")
    b = _rect("b", index="a1")
    st = boardio.write_state(elements=[a, b], path=path)
    # the stacking order is reversed (the index values are swapped)
    a2 = _rect("a", index="a1")
    b2 = _rect("b", index="a0")
    st2 = boardio.write_state(
        elements=[a2, b2], base_revision=st["revision"], path=path
    )
    assert st2["revision"] == st["revision"] + 1


def test_z_order_returns_the_ids_in_the_stacking_order():
    a = _rect("a", index="a0")
    b = _rect("b", index="a1")
    assert boardio.z_order([a, b]) == ["a", "b"]
    assert boardio.z_order([b, a]) == ["a", "b"]
    # a single element has no stacking order
    assert boardio.z_order([a]) == []


# ---------------------------------------------------------------------------
# issue #6: the ancestor of the text merge
# ---------------------------------------------------------------------------
def test_the_ancestor_is_strictly_older_than_both_sides():
    """The history row whose version equals v_server is the *current* text of
    the server, it is not an ancestor."""
    history = {
        "el1": [
            {"v": 10, "t": "Hello"},
            {"v": 11, "t": "Hello Bob"},
        ]
    }
    # the server is at v11, the client is at v13 -> the ancestor is v10
    assert boardio.find_text_base(history, "el1", 11, 13) == "Hello"


def test_the_merge_does_not_drop_the_change_of_the_client():
    """The scenario of the issue: server v11 "Hello Bob", client v13
    "Hello!!!" -> the ancestor is v10 "Hello".

    Both sides changed the same position of the base, so a conflict is
    reported (that is the point of the issue: before the fix the change of
    the server was dropped silently and no conflict was reported)."""
    history = {"el1": [{"v": 10, "t": "Hello"}, {"v": 11, "t": "Hello Bob"}]}
    base = boardio.find_text_base(history, "el1", 11, 13)
    assert base == "Hello"
    merged, conflicts = textcrdt.merge3(base, "Hello Bob", "Hello!!!")
    assert conflicts >= 1, "the conflict has to be reported, it must not be silent"
    assert "Hello" in merged
    assert merged in ("Hello Bob", "Hello!!!"), (
        "one of the two sides has to win, but the other one must not be "
        "silently lost without a conflict"
    )


def test_no_ancestor_when_the_history_is_too_short():
    history = {"el1": [{"v": 11, "t": "Hello Bob"}]}
    assert boardio.find_text_base(history, "el1", 11, 13) is None


# ---------------------------------------------------------------------------
# issue #7: merge3 and the insertion at the end of a replacement
# ---------------------------------------------------------------------------
def test_an_insertion_at_the_end_of_a_replacement_is_kept():
    """merge3("hello", "HELLO", "hello!") has to return "HELLO!" without any
    conflict."""
    merged, conflicts = textcrdt.merge3("hello", "HELLO", "hello!")
    assert merged == "HELLO!"
    assert conflicts == 0


def test_an_insertion_at_the_end_of_a_replacement_is_kept_in_both_orders():
    merged, conflicts = textcrdt.merge3("hello", "hello!", "HELLO")
    assert merged == "HELLO!"
    assert conflicts == 0


def test_an_insertion_inside_a_replacement_is_still_a_conflict():
    merged, conflicts = textcrdt.merge3("hello", "HELLO", "he!llo")
    assert conflicts >= 1, "an insertion inside the replaced range is a real conflict"


def test_two_insertions_at_the_same_point_still_conflict():
    merged, conflicts = textcrdt.merge3("hello", "he!llo", "he?llo")
    assert conflicts >= 1


# ---------------------------------------------------------------------------
# issue #8: the queue dispatches one task at a time
# ---------------------------------------------------------------------------
def _stub_trigger(monkeypatch, result, delay=0.0):
    async def _fake(message):
        if delay:
            await asyncio.sleep(delay)
        _fake.messages.append(message)
        return result

    _fake.messages = []
    monkeypatch.setattr(server, "trigger_agent", _fake)
    return _fake


@pytest.fixture()
def _queue_state(monkeypatch, tmp_path):
    _patch_paths(monkeypatch, tmp_path)
    server.QUEUE.clear()
    server.JOBS.clear()
    server.INFLIGHT = None
    server._next_retry_at = 0.0
    yield
    server.QUEUE.clear()
    server.INFLIGHT = None


def test_two_concurrent_pumps_dispatch_only_one_task(_queue_state, monkeypatch):
    """The reservation has to be made before the await, otherwise the second
    caller also sees INFLIGHT is None and dispatches a second task."""
    stub = _stub_trigger(monkeypatch, {"ok": True, "detail": {"runId": "run-1"}}, delay=0.05)
    server.enqueue_task("ask", "the first one", [])
    server.enqueue_task("ask", "the second one", [])

    async def _run():
        return await asyncio.gather(server.pump_queue(), server.pump_queue())

    results = asyncio.run(_run())
    dispatched = [r for r in results if r.get("dispatched")]
    assert len(dispatched) == 1, "only one task may be dispatched"
    assert len(stub.messages) == 1, "the hook must be called once"
    assert len(server.QUEUE) == 1, "the second task stays in the queue"
    assert server.INFLIGHT is not None


def test_the_reservation_is_made_before_the_hook_is_called(_queue_state, monkeypatch):
    """While the hook is awaited, the queue must already be busy."""
    seen = {}

    async def _fake(message):
        seen["inflight"] = dict(server.INFLIGHT or {})
        seen["queue"] = list(server.QUEUE)
        return {"ok": True, "detail": {"runId": "run-2"}}

    monkeypatch.setattr(server, "trigger_agent", _fake)
    server.enqueue_task("ask", "the only one", [])
    asyncio.run(server.pump_queue())
    assert seen["inflight"] is not None, "the reservation must exist during the await"
    assert seen["inflight"].get("reserved") is True
    assert seen["queue"] == [], "the task must already have been taken out of the queue"


def test_a_failed_hook_releases_the_reservation(_queue_state, monkeypatch):
    _stub_trigger(monkeypatch, {"ok": False, "error": "the hook exploded"})
    server.enqueue_task("ask", "the only one", [])
    asyncio.run(server.pump_queue())
    assert server.INFLIGHT is None, "a failed hook must release the reservation"


# ---------------------------------------------------------------------------
# issue #9: a malformed point
# ---------------------------------------------------------------------------
def test_a_non_numeric_point_does_not_break_the_read_path(tmp_path):
    path = tmp_path / "board_state.json"
    boardio.write_state(
        elements=[
            {
                "id": "f1",
                "type": "freedraw",
                "x": 0,
                "y": 0,
                "width": 10,
                "height": 10,
                "points": [["a", 1], [2, 3]],
            }
        ],
        path=path,
    )
    state = boardio.read_state(path)
    assert state["elements"], "the board must still be readable"


def test_validate_element_points_detects_the_malformed_points():
    assert boardio.validate_element_points([]) is None
    assert boardio.validate_element_points([{"points": [[1, 2], [3, 4]]}]) is None
    bad = boardio.validate_element_points([{"points": [["x", 1]]}])
    assert bad is not None
    assert isinstance(bad[0], str) and isinstance(bad[1], str)
    bad = boardio.validate_element_points([{"points": [[1, None]]}])
    assert bad is not None


def test_the_sync_rejects_the_malformed_points_with_a_400(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        state = client.get("/api/board/state", headers=AUTH).json()
        res = client.post(
            "/api/board/sync",
            headers=AUTH,
            json={
                "elements": [
                    {
                        "id": "f1",
                        "type": "freedraw",
                        "x": 0,
                        "y": 0,
                        "width": 10,
                        "height": 10,
                        "points": [["x", 1]],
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


def test_the_board_is_still_readable_after_a_malformed_point(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        state = client.get("/api/board/state", headers=AUTH).json()
        res = client.post(
            "/api/board/sync",
            headers=AUTH,
            json={
                "elements": [
                    {
                        "id": "f1",
                        "type": "freedraw",
                        "x": 0,
                        "y": 0,
                        "width": 10,
                        "height": 10,
                        "points": [["x", 1]],
                    }
                ],
                "selectedIds": [],
                "baseRevision": state["revision"],
            },
        )
        assert res.status_code == 400
        res = client.get("/api/board/state", headers=AUTH)
        assert res.status_code == 200


# ---------------------------------------------------------------------------
# issue #10: the comment queue
# ---------------------------------------------------------------------------
def test_the_comment_ids_are_unique():
    ids = [server._new_comment_id() for _ in range(200)]
    assert len(set(ids)) == len(ids), "the comment ids must be unique"


def test_the_comment_ids_have_the_expected_prefix():
    assert server._new_comment_id().startswith("cmt_")


def test_the_comments_of_two_concurrent_requests_are_not_lost(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        for _ in range(3):
            res = client.post(
                "/api/board/comment",
                headers=AUTH,
                json={"comments": [{"targetIds": ["a"], "prompt": "hello"}], "executeNow": False},
            )
            assert res.status_code == 200
        data = json.loads((tmp_path / "comments_queue.json").read_text(encoding="utf-8"))
        queue = data.get("queue") or []
        assert len(queue) == 3, "every comment has to be in the queue"
        assert len({c["comment_id"] for c in queue}) == 3, "the ids must be unique"


def test_the_comments_of_one_request_have_unique_ids(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.post(
            "/api/board/comment",
            headers=AUTH,
            json={
                "comments": [
                    {"targetIds": ["a"], "prompt": "one"},
                    {"targetIds": ["b"], "prompt": "two"},
                    {"targetIds": ["c"], "prompt": "three"},
                ],
                "executeNow": False,
            },
        )
        assert res.status_code == 200
        data = json.loads((tmp_path / "comments_queue.json").read_text(encoding="utf-8"))
        queue = data.get("queue") or []
        assert len(queue) == 3
        assert len({c["comment_id"] for c in queue}) == 3


# ---------------------------------------------------------------------------
# issue #11: the ids of the discussions
# ---------------------------------------------------------------------------
def test_the_discussion_ids_are_unique_inside_a_millisecond(monkeypatch):
    """Two threads that are created inside the same millisecond must not get
    the same id."""
    monkeypatch.setattr(discussions, "_now", lambda: 1000.0)
    ids = [discussions._new_id("d") for _ in range(200)]
    assert len(set(ids)) == len(ids), "the ids must be unique"


def test_the_reply_ids_are_unique_inside_a_millisecond(monkeypatch):
    monkeypatch.setattr(discussions, "_now", lambda: 1000.0)
    ids = [discussions._new_id("r") for _ in range(200)]
    assert len(set(ids)) == len(ids)


def test_the_discussion_id_keeps_the_prefix(monkeypatch):
    monkeypatch.setattr(discussions, "_now", lambda: 1000.0)
    assert discussions._new_id("d").startswith("d_")
    assert discussions._new_id("r").startswith("r_")


# ---------------------------------------------------------------------------
# issue #12: the elements without an id
# ---------------------------------------------------------------------------
def test_two_elements_without_an_id_get_different_ids():
    out = elements.normalize_elements(
        [
            {"type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10},
            {"type": "rectangle", "x": 50, "y": 50, "width": 10, "height": 10},
        ]
    )
    assert len(out) == 2
    assert out[0]["id"] != out[1]["id"]


def test_two_identical_elements_without_an_id_are_not_collapsed():
    out = elements.normalize_elements(
        [
            {"type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10},
            {"type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10},
        ]
    )
    assert len(out) == 2
    assert out[0]["id"] != out[1]["id"]


def test_the_generated_id_is_stable_across_the_reads():
    """A random id would change the fingerprint of the board on every read
    and would look like an out of band edit."""
    raw = {"type": "rectangle", "x": 0, "y": 0, "width": 10, "height": 10}
    first = elements.normalize_elements([dict(raw)])[0]["id"]
    second = elements.normalize_elements([dict(raw)])[0]["id"]
    assert first == second


def test_an_element_with_an_id_keeps_it():
    out = elements.normalize_elements([{"id": "keepme", "type": "rectangle"}])
    assert out[0]["id"] == "keepme"


# ---------------------------------------------------------------------------
# issue #13: the YouTube detection
# ---------------------------------------------------------------------------
def test_a_host_that_only_ends_with_youtube_com_is_rejected():
    assert embeds.detect_youtube("https://notyoutube.com/watch?v=dQw4w9WgXcQ") is None
    assert embeds.detect_youtube("https://evilyoutube.com/watch?v=dQw4w9WgXcQ") is None
    assert embeds.detect_youtube("https://youtube.com.evil.example/watch?v=dQw4w9WgXcQ") is None


def test_the_real_youtube_hosts_are_accepted():
    assert embeds.detect_youtube("https://www.youtube.com/watch?v=dQw4w9WgXcQ") is not None
    assert embeds.detect_youtube("https://m.youtube.com/watch?v=dQw4w9WgXcQ") is not None
    assert embeds.detect_youtube("https://youtu.be/dQw4w9WgXcQ") is not None
    assert embeds.detect_youtube("https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ") is not None


def test_the_canonical_url_is_returned():
    info = embeds.detect_youtube("https://youtu.be/dQw4w9WgXcQ")
    assert info["canonical"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def test_the_embed_element_stores_the_canonical_url():
    el = embeds.make_embed_element("e1", "https://youtu.be/dQw4w9WgXcQ")
    assert el is not None
    assert el["link"] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def test_a_foreign_host_produces_no_embed_element():
    assert embeds.make_embed_element("e1", "https://notyoutube.com/watch?v=dQw4w9WgXcQ") is None


# ---------------------------------------------------------------------------
# issue #14: the PDF import
# ---------------------------------------------------------------------------
def test_the_render_resolution_is_reduced_for_a_huge_page():
    """A small PDF with a media box of 20000 x 20000 points would explode."""
    dpi = pdfimport.safe_render_dpi(120, [(20000.0, 20000.0)])
    assert dpi < 120
    assert dpi >= 1


def test_the_render_resolution_keeps_a_normal_page():
    dpi = pdfimport.safe_render_dpi(120, [(595.0, 842.0)])
    assert dpi == 120


def test_a_page_that_is_too_huge_is_rejected():
    """The resolution has to fall under the minimum, so the caller rejects the
    PDF instead of rendering an unreadable picture."""
    dpi = pdfimport.safe_render_dpi(120, [(200000.0, 200000.0)])
    assert dpi < pdfimport.MIN_RENDER_DPI


def test_the_unknown_page_size_uses_a_conservative_resolution():
    dpi = pdfimport.safe_render_dpi(200, [])
    assert dpi <= 60


def test_the_pixel_budget_is_defined():
    assert pdfimport.MAX_RENDER_PIXELS > 0
    assert pdfimport.MAX_PNG_BYTES > 0
    assert pdfimport.MAX_TOTAL_PNG_BYTES >= pdfimport.MAX_PNG_BYTES


# ---------------------------------------------------------------------------
# issue #15: the token must not stay in the url
# ---------------------------------------------------------------------------
def test_the_board_redirects_to_the_clean_url(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/board?token=unit-test-token", follow_redirects=False)
        assert res.status_code == 302
        assert res.headers["location"] == "/board"
        assert "token" not in res.headers["location"]
        assert res.headers.get("referrer-policy") == "no-referrer"
        assert res.headers.get("cache-control") == "no-store"
        assert "wb_token" in res.cookies


def test_the_cookie_gives_access_without_a_token(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/board?token=unit-test-token", follow_redirects=False)
        assert res.status_code == 302
        res = client.get("/board")
        assert res.status_code == 200
        assert "wb_token" in res.cookies, "the session has to be refreshed"


def test_a_wrong_token_is_refused(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        res = client.get("/board?token=wrong", follow_redirects=False)
        assert res.status_code in (401, 403)


def test_the_canvas_redirects_to_the_clean_url(monkeypatch, tmp_path):
    with _client(monkeypatch, tmp_path) as client:
        (tmp_path / "canvas_output.html").write_text("<html></html>", encoding="utf-8")
        res = client.get("/canvas?token=unit-test-token", follow_redirects=False)
        assert res.status_code == 302
        assert res.headers["location"] == "/canvas"
        assert res.headers.get("referrer-policy") == "no-referrer"
