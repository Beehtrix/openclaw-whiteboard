#!/usr/bin/env python3
"""回報白板任務完成（data/task_done.json），供伺服端放行排隊任務。"""
import json
import os
import sys
from pathlib import Path

DATA = Path(Path(__file__).resolve().parent.parent) / "data"
OUT = DATA / "task_done.json"

if len(sys.argv) < 4:
    print("usage: wb_task_done.py <task_id> <status> <summary>")
    raise SystemExit(1)

task_id, status, summary = sys.argv[1], sys.argv[2], sys.argv[3]
payload = {"task_id": task_id, "status": status, "summary": summary}
tmp = OUT.with_name(OUT.name + ".tmp")
with open(tmp, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, ensure_ascii=False, indent=2)
    fh.write("\n")
    fh.flush()
    os.fsync(fh.fileno())
os.replace(tmp, OUT)
print("TASK_DONE", task_id, status)
