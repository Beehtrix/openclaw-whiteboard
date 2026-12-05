"""Excalidraw 原生檔（.excalidraw）格式的匯出／匯入轉換。

為什麼需要：
- 白板目前只能匯出 PNG／SVG／自訂 JSON／Markdown。
  自訂 JSON 不是 Excalidraw 原生格式 → 別的 Excalidraw 開不了。
- 沒有匯入 → 使用者帶不進別人做好的圖。

原生格式（Excalidraw 0.17.x）：
    {
      "type": "excalidraw",
      "version": 2,
      "source": "...",
      "elements": [ ...原生的元素... ],
      "appState": { "viewBackgroundColor": "#ffffff" },
      "files": { "<fileId>": { "id": ..., "mimeType": ..., "dataURL": ... } }
    }

注意：
- files 是**頂層**欄位（不是 appState 內），圖片元素以 fileId 指向它。
- 文字元素的 baseline 由 Excalidraw 自己的 restore 重算，匯出時不必自行計算。
"""
from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional, Tuple

NATIVE_TYPE = "excalidraw"
NATIVE_VERSION = 2
MAX_IMPORT_ELEMENTS = 2000
MAX_IMPORT_FILE_BYTES = 8 * 1024 * 1024
MAX_IMPORT_TOTAL_FILE_BYTES = 32 * 1024 * 1024

# 這些元素型別不該帶進畫布
SKIP_TYPES = ("selection",)

# 元素內部會引用其他元素 id 的欄位（匯入時需一併重編）
_BIND_REF_FIELDS = ("containerId", "frameId")


class NativeFileError(ValueError):
    """原生檔格式不合法（回應 400）。"""


def referenced_file_ids(elements: Any) -> List[str]:
    """回傳仍被元素引用的 fileId（圖片元素）。

    匯出只需要這些檔案；檔案庫裡已無引用的孤兒檔案不必帶出去。
    """
    ids: List[str] = []
    for el in elements or []:
        if not isinstance(el, dict):
            continue
        fid = el.get("fileId")
        if isinstance(fid, str) and fid and fid not in ids:
            ids.append(fid)
    return ids


def build_native_file(
    state: Dict[str, Any],
    files: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    """把白板狀態轉成 Excalidraw 原生檔結構。"""
    elements = [
        el
        for el in (state.get("elements") or [])
        if isinstance(el, dict) and not el.get("isDeleted")
    ]
    app = state.get("appState") or {}
    out_app: Dict[str, Any] = {
        "viewBackgroundColor": app.get("viewBackgroundColor") or "#ffffff",
    }
    grid = app.get("gridSize")
    if grid is not None:
        out_app["gridSize"] = grid
    return {
        "type": NATIVE_TYPE,
        "version": NATIVE_VERSION,
        "source": "openclaw-whiteboard",
        "elements": elements,
        "appState": out_app,
        "files": dict(files or {}),
    }


def parse_native_file(payload: Any) -> Dict[str, Any]:
    """解析並驗證原生檔；回傳 elements／files／appState。

    驗證目的是「不讓惡意或損壞的檔案把畫布弄壞」：
    - type 必須是 excalidraw（或未填）
    - version 不可高於目前支援的 2
    - 元素數量有上限
    - 檔案（圖片）大小有上限
    """
    if not isinstance(payload, dict):
        raise NativeFileError("檔案內容必須是 JSON 物件")

    ftype = payload.get("type")
    if ftype is not None and ftype != NATIVE_TYPE:
        raise NativeFileError("不是 Excalidraw 原生檔（type=%s）" % ftype)

    version = payload.get("version")
    if version is not None:
        try:
            version_int = int(version)
        except (TypeError, ValueError):
            raise NativeFileError("version 欄位不合法")
        if version_int > NATIVE_VERSION:
            raise NativeFileError("檔案版本過新（%s），目前只支援到 %d" % (version_int, NATIVE_VERSION))

    raw_elements = payload.get("elements")
    if not isinstance(raw_elements, list):
        raise NativeFileError("檔案缺少 elements 陣列")
    if len(raw_elements) > MAX_IMPORT_ELEMENTS:
        raise NativeFileError(
            "元素數量 %d 超過上限 %d" % (len(raw_elements), MAX_IMPORT_ELEMENTS)
        )

    elements: List[Dict[str, Any]] = []
    for el in raw_elements:
        if not isinstance(el, dict):
            continue
        if el.get("isDeleted"):
            continue
        etype = el.get("type")
        if not etype or etype in SKIP_TYPES:
            continue
        if not el.get("id"):
            continue
        elements.append(dict(el))

    files, file_errors = _parse_files(payload.get("files"))
    app_state = payload.get("appState")
    if not isinstance(app_state, dict):
        app_state = {}

    return {
        "elements": elements,
        "files": files,
        "appState": app_state,
        "file_errors": file_errors,
    }


def _parse_files(raw: Any) -> Tuple[Dict[str, Any], List[str]]:
    """驗證圖片檔案（base64 dataURL）並套用大小上限。"""
    out: Dict[str, Any] = {}
    errors: List[str] = []
    if raw is None:
        return out, errors
    if not isinstance(raw, dict):
        return out, ["files 欄位不是物件，已略過"]
    total = 0
    for file_id, meta in raw.items():
        if not isinstance(meta, dict):
            errors.append("%s：格式不合法，已略過" % file_id)
            continue
        data_url = meta.get("dataURL") or meta.get("dataUrl")
        if not isinstance(data_url, str) or not data_url.startswith("data:"):
            errors.append("%s：缺少 dataURL，已略過" % file_id)
            continue
        size = len(data_url)
        if size > MAX_IMPORT_FILE_BYTES:
            errors.append("%s：檔案過大（%.1f MB），已略過" % (file_id, size / 1048576.0))
            continue
        if total + size > MAX_IMPORT_TOTAL_FILE_BYTES:
            errors.append("圖片總量超過 %d MB，剩餘檔案已略過" % (MAX_IMPORT_TOTAL_FILE_BYTES // 1048576))
            break
        total += size
        out[file_id] = {
            "id": meta.get("id") or file_id,
            "mimeType": meta.get("mimeType") or "image/png",
            "dataURL": data_url,
            "created": meta.get("created") or 0,
        }
    return out, errors


def remap_ids(elements: List[Dict[str, Any]], prefix: str = "imp_") -> List[Dict[str, Any]]:
    """重編所有元素 id，避免匯入時覆蓋畫布既有元素。

    匯入的檔案可能帶著與既有畫布相同的 id（例如重複匯入同一個檔）。
    若直接沿用，upsert 語意會把既有元素整個蓋掉 → 既有資料遺失。
    因此：
    1. 每個元素配一個全新 id
    2. 一併重寫所有內部引用（containerId／boundElements／groupIds／
       startBinding／endBinding／frameId），否則綁定關係會斷掉
    """
    mapping: Dict[str, str] = {}
    for el in elements:
        old = str(el.get("id"))
        if old not in mapping:
            mapping[old] = prefix + uuid.uuid4().hex[:16]

    out: List[Dict[str, Any]] = []
    for el in elements:
        new_el = dict(el)
        new_el["id"] = mapping[str(el.get("id"))]
        for field in _BIND_REF_FIELDS:
            value = new_el.get(field)
            if isinstance(value, str) and value in mapping:
                new_el[field] = mapping[value]
        bound = new_el.get("boundElements")
        if isinstance(bound, list):
            new_el["boundElements"] = [
                dict(b, id=mapping.get(b.get("id"), b.get("id")))
                if isinstance(b, dict)
                else b
                for b in bound
            ]
        groups = new_el.get("groupIds")
        if isinstance(groups, list):
            new_el["groupIds"] = [mapping.get(g, g) if isinstance(g, str) else g for g in groups]
        for key in ("startBinding", "endBinding"):
            binding = new_el.get(key)
            if isinstance(binding, dict):
                target = binding.get("elementId")
                if isinstance(target, str) and target in mapping:
                    binding = dict(binding)
                    binding["elementId"] = mapping[target]
                    new_el[key] = binding
        out.append(new_el)
    return out


def remap_file_ids(
    elements: List[Dict[str, Any]],
    files: Optional[Dict[str, Any]] = None,
    prefix: str = "impf_",
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """重編圖片檔案的 fileId，避免與既有檔案庫撞號。

    為什麼必要：Excalidraw 匯出的檔案，其 fileId 只是雜湊／隨機字串，
    兩個不同來源的檔案很可能出現同一個 fileId。若直接沿用，
    匯入時覆蓋既有檔案 → 畫布上原本正常的圖片變成破圖。
    """
    mapping: Dict[str, str] = {}
    out: List[Dict[str, Any]] = []
    for el in elements:
        new_el = dict(el)
        fid = new_el.get("fileId")
        if isinstance(fid, str) and fid:
            if fid not in mapping:
                mapping[fid] = prefix + uuid.uuid4().hex[:16]
            new_el["fileId"] = mapping[fid]
        out.append(new_el)

    new_files: Dict[str, Any] = {}
    for old_id, meta in (files or {}).items():
        new_id = mapping.get(old_id, old_id)
        if isinstance(meta, dict):
            new_meta = dict(meta)
            new_meta["id"] = new_id
            new_files[new_id] = new_meta
        else:
            new_files[new_id] = meta
    return out, new_files


def offset_elements(elements: List[Dict[str, Any]], dx: float, dy: float) -> List[Dict[str, Any]]:
    """整批平移（用於把匯入內容放在畫布既有內容旁邊，避免重疊）。"""
    if not dx and not dy:
        return elements
    out = []
    for el in elements:
        new_el = dict(el)
        new_el["x"] = float(el.get("x") or 0) + dx
        new_el["y"] = float(el.get("y") or 0) + dy
        out.append(new_el)
    return out
