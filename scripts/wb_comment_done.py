#!/usr/bin/env python3
"""Set the status of a queued comment (data/comments_queue.json).

The server appends the comments to the queue file inside the cross-process
lock (boardio.file_lock), so the reader of the queue has to take **the same**
lock: otherwise a read modify write of the agent and an append of the server
can overwrite each other and the comments are lost.

Usage:
    python scripts/wb_comment_done.py <comment_id> [status]
    python scripts/wb_comment_done.py --all-pending [status]

The status defaults to "done".
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import boardio  # noqa: E402

QUEUE_FILE = boardio.DATA_DIR / "comments_queue.json"


def set_status(comment_ids, status: str, only_pending: bool = False) -> list:
    """Set the status of the given comments inside the cross-process lock.

    The read modify write has to happen inside the lock, exactly like the
    append of the server: the lock of the queue file is the only thing that
    keeps the two writers apart.
    """
    with boardio.file_lock(QUEUE_FILE):
        raw = boardio.read_json(QUEUE_FILE, {"queue": []})
        if not isinstance(raw, dict):
            raw = {"queue": []}
        queue = raw.get("queue") or []
        if not isinstance(queue, list):
            queue = []
        changed = []
        for item in queue:
            if not isinstance(item, dict):
                continue
            if comment_ids and str(item.get("comment_id")) not in comment_ids:
                continue
            if only_pending and str(item.get("status") or "") != "pending":
                continue
            item["status"] = status
            changed.append(str(item.get("comment_id") or ""))
        raw["queue"] = queue
        boardio.write_json_atomic(QUEUE_FILE, raw)
        return changed


def main(argv) -> int:
    args = [a for a in argv[1:] if a != "--all-pending"]
    status = "done"
    if args and args[-1] in ("pending", "done", "skipped", "error"):
        status = args.pop()
    if "--all-pending" in argv[1:]:
        ids = None
    elif args:
        ids = set(args)
    else:
        print("usage: wb_comment_done.py <comment_id>... [status]")
        print("       wb_comment_done.py --all-pending [status]")
        return 1
    changed = set_status(ids, status, only_pending=(ids is None))
    print(json.dumps({"updated": sorted(changed), "status": status}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
