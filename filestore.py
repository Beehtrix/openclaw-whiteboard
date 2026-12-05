"""白板圖片檔案庫（Excalidraw 的 files）。

為什麼獨立於 board_state.json：
- 圖片是 base64 dataURL，體積大；放進狀態檔會讓狀態檔與每次同步都變大。
- 元素雜湊（elements_hash）不該被二進位內容影響。
- 檔案庫有自己的跨行程鎖與大小上限。

生命週期：
- 圖片元素只記 fileId；實際資料存在這裡 → 重新載入頁面後圖片仍在。
- 只保留仍被畫布元素引用的檔案（見 prune_unreferenced）。

容量計算注意：
- 既有檔案的體積一定要算進去，只算「本次新增」會讓總量上限形同虛設。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import boardio

FILES_FILE = Path(__file__).resolve().parent / "data" / "files.json"

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
# 軟上限：總量超過此值才會嘗試清除未引用的舊檔案（正常使用不觸發）
PRUNE_THRESHOLD_BYTES = 48 * 1024 * 1024
# 未引用的檔案至少要這麼舊才可清除：
# 離線客戶端可能已經持有圖片元素但尚未同步 → 太早清除會讓圖片變成破圖。
PRUNE_MIN_AGE_SECONDS = 24 * 3600


def _resolve(path: Optional[Path] = None) -> Path:
    return Path(path) if path is not None else FILES_FILE


def _read(path: Optional[Path] = None) -> Dict[str, Any]:
    target = _resolve(path)
    data = boardio.read_json(target, {})
    files = data.get("files") if isinstance(data, dict) else None
    return files if isinstance(files, dict) else {}


def _write(files: Dict[str, Any], path: Optional[Path] = None) -> None:
    target = _resolve(path)
    boardio.write_json_atomic(
        target, {"files": files, "updated_at": boardio.now_iso()}
    )


def _size(files: Dict[str, Any]) -> int:
    total = 0
    for meta in files.values():
        if isinstance(meta, dict):
            total += len(meta.get("dataURL") or "")
    return total


def read_files(ids: Any = None, path: Optional[Path] = None) -> Dict[str, Any]:
    """讀取檔案庫；給定 ids 時只回傳被引用的那些。"""
    target = _resolve(path)
    with boardio.file_lock(target):
        files = _read(target)
    if ids is None:
        return files
    wanted = set(ids)
    return {k: v for k, v in files.items() if k in wanted}


def merge_files(
    incoming: Any, path: Optional[Path] = None
) -> Tuple[int, int, List[str]]:
    """併入檔案；回傳 (新增數, 更新數, 略過原因)。"""
    if not isinstance(incoming, dict):
        return 0, 0, ["files 不是物件"]
    target = _resolve(path)
    added = 0
    updated = 0
    errors: List[str] = []
    with boardio.file_lock(target):
        files = _read(target)
        # 總量基準：既有檔案全部算進去（只算本次新增會讓上限失效）
        total = _size(files)
        for file_id, meta in incoming.items():
            if not isinstance(meta, dict):
                errors.append("%s：格式不合法" % file_id)
                continue
            data_url = meta.get("dataURL") or meta.get("dataUrl")
            if not isinstance(data_url, str) or not data_url.startswith("data:"):
                errors.append("%s：缺少 dataURL" % file_id)
                continue
            size = len(data_url)
            if size > MAX_FILE_BYTES:
                errors.append("%s：檔案過大（%.1f MB）" % (file_id, size / 1048576.0))
                continue
            existing = files.get(file_id)
            old_size = 0
            if isinstance(existing, dict):
                old_size = len(existing.get("dataURL") or "")
            if total - old_size + size > MAX_TOTAL_BYTES:
                errors.append(
                    "檔案庫已達 %d MB 上限，剩餘略過" % (MAX_TOTAL_BYTES // 1048576)
                )
                break
            total = total - old_size + size
            if existing:
                updated += 1
            else:
                added += 1
            files[file_id] = {
                "id": meta.get("id") or file_id,
                "mimeType": meta.get("mimeType") or "image/png",
                "dataURL": data_url,
                "created": meta.get("created") or 0,
            }
        _write(files, target)
    return added, updated, errors


def prune_unreferenced(
    referenced_ids: Any,
    path: Optional[Path] = None,
    min_age_seconds: int = PRUNE_MIN_AGE_SECONDS,
    threshold_bytes: int = PRUNE_THRESHOLD_BYTES,
) -> int:
    """清除不再被任何元素引用的舊檔案；回傳刪除數。

    只在總量超過軟上限時才動作，且只清除夠舊的檔案 ——
    離線客戶端可能已持有圖片元素但尚未同步，過早清除會讓圖片變成破圖。
    """
    target = _resolve(path)
    wanted = set(referenced_ids or [])
    removed = 0
    with boardio.file_lock(target):
        files = _read(target)
        if _size(files) <= threshold_bytes:
            return 0
        now = time.time()
        stale = []
        for key, meta in files.items():
            if key in wanted:
                continue
            created = 0
            if isinstance(meta, dict):
                created = meta.get("created") or 0
            try:
                created_ts = float(created) / 1000.0 if created else 0.0
            except (TypeError, ValueError):
                created_ts = 0.0
            # created 缺失或過舊才清；太新的不動
            if created_ts and (now - created_ts) < min_age_seconds:
                continue
            stale.append(key)
        for key in stale:
            files.pop(key, None)
            removed += 1
        if removed:
            _write(files, target)
    return removed
