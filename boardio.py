"""白板狀態的跨行程共用 I/O 層。

這一層存在的理由是複審指出的兩個阻斷問題：

* **P0-2（TOCTOU）**：舊實作在 `/api/board/sync` 先讀檔比對 baseRevision，
  再呼叫會「重新讀一次」的 write()，兩次讀取之間若 AI 在另一行程改寫檔案，
  AI 的元素會被無聲覆蓋且前端收到 200 而非 409。
  → 本層以 `fcntl.flock` 跨行程獨佔鎖包住「讀取 → 比對 → 寫入」整段臨界區，
  server 與 `apply_board.py`（AI 端）走的是同一把鎖、同一段程式碼。

* **P1-5 / P1-6（讀寫副作用與量測基準不一致）**：舊實作的 read() 會在偵測到
  指紋變化時回寫檔案，導致「讀」不再是純讀；而 server 的「有效 revision」
  與 apply_board.py 的「檔案原始 revision」量測基準不同，會產生假 409。
  → 本層把 revision 的真實來源定為「檔案內容」：寫入者一律在同一臨界區內
  讀一次、比對一次、寫一次，read() 保持純讀。

revision 語意
-------------
* `revision`：檔案內最後一次提交成功的版本號，由所有寫入者遞增 1。
* `elements_hash`：寫入時一併記錄「實際寫入檔案的元素」的正規化指紋。
  若之後有人繞過 sanctioned 通道直接改檔，指紋會對不上 → 視為未經流程的
  改檔，此時對外揭露的 revision 自動 +1，讓樂觀鎖察覺衝突，
  而不是靜默吃掉對方的修改。
* 對外 revision = 檔案 revision + (1 if 偵測到未經流程的改檔 else 0)。
  server 與 AI 端使用同一份實作，故兩邊量測基準一致。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from elements import fit_bound_text, normalize_elements
from textcrdt import extract_content as _text_content
from textcrdt import merge_element_text as _merge_text_element

DATA_DIR = Path(__file__).resolve().parent / "data"
BOARD_STATE_FILE = DATA_DIR / "board_state.json"

DEFAULT_APP_STATE: Dict[str, Any] = {"viewBackgroundColor": "#f8f9fa"}
DEFAULT_VIEWPORT: Dict[str, Any] = {"scrollX": 0, "scrollY": 0, "zoom": 1}


class RevisionConflict(Exception):
    """樂觀鎖衝突：baseRevision 與目前版本不符。"""

    def __init__(self, current_revision: int) -> None:
        super().__init__("revision conflict: current=%s" % current_revision)
        self.current_revision = current_revision


class EmptySceneRefused(Exception):
    """拒絕以空場景覆蓋非空白板。

    這是資料保護的最後一道防線。任何「整份替換」路徑（前端同步、指令列、
    外部腳本）若帶著空元素清單，而伺服器上已有內容，就必須明確失敗而不是
    靜默清空 —— 實測曾發生「開啟頁面就清空白板」的前端競態。
    真的想清空時，呼叫端須顯式傳 force=True（使用者明確選擇）。
    """

    def __init__(self, current_revision: int) -> None:
        super().__init__("refusing to replace a non-empty board with an empty scene")
        self.current_revision = current_revision


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def lock_path_for(path: Path) -> Path:
    """狀態檔對應的跨行程鎖檔（同一個狀態檔共用同一把鎖）。"""
    path = Path(path)
    return path.parent / (path.stem + ".lock")


# 同執行緒的重入計數（flock 不可重入，巢狀取得會自我死鎖）。
# 用 thread-local：不同執行緒之間仍然互斥（各自開新的 fd），
# 只有「同一執行緒已經持有**這一把**鎖」時才直接放行。
#
# 重要：計數必須 **per-path**。若用單一 per-thread 計數，
# 持有路徑 A 的鎖時再取路徑 B 的鎖會被誤判為「已持有」而直接放行，
# 等於 B 的 flock 完全沒被取到 → 跨路徑互斥失效。
_lock_state = threading.local()


def _lock_counts() -> Dict[str, int]:
    """取得本執行緒的 per-path 重入計數表。"""
    counts = getattr(_lock_state, "counts", None)
    if counts is None:
        counts = {}
        _lock_state.counts = counts
    return counts


def lock_depth(path: Path) -> int:
    """目前執行緒對此路徑的重入深度（0 = 未持有）。診斷與測試用。"""
    lock_file = lock_path_for(path)
    key = os.path.abspath(str(lock_file))
    return int(_lock_counts().get(key, 0) or 0)


@contextmanager
def file_lock(path: Path):
    """跨行程獨佔鎖（fcntl.flock）。

    flock 綁在 open file description 上，同一行程用不同 fd 取得的鎖彼此仍會
    互斥 —— 也就是說這把鎖**本身不可重入**。若呼叫端出現巢狀取鎖
    （例：A 持鎖時呼叫 B，而 B 也取同一把鎖），會自我死鎖。

    為此本層加了 per-path 的 thread-local 重入計數：同一執行緒已持有
    **同一把**鎖時直接放行；不同執行緒、或同一執行緒取**不同**鎖時，
    仍走真正的 flock 互斥。這是「結構性防護」，
    而非依賴「目前恰好沒有巢狀呼叫鏈」這個脆弱前提。
    """
    lock_file = lock_path_for(path)
    key = os.path.abspath(str(lock_file))
    counts = _lock_counts()
    depth = int(counts.get(key, 0) or 0)
    if depth > 0:
        # 同一執行緒已持有**這一把**鎖 → 放行（否則自我死鎖）
        counts[key] = depth + 1
        try:
            yield
        finally:
            counts[key] = depth
        return

    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_file), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        counts[key] = 1
        try:
            yield
        finally:
            # 解鎖與計數歸零各自保護：即使 flock(LOCK_UN) 拋例外，
            # 計數仍必須歸零，否則該執行緒會永久失去鎖保護。
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                counts[key] = 0
    finally:
        os.close(fd)


# 正規化指紋只取「語意欄位」：Excalidraw 前端會自行補上 index / updated /
# customData 等非語意欄位，若把整份元素物件雜湊進去，前端每次回寫都會被
# 誤判成「內容有變」而無意義地 bump revision（自激迴圈）。
# 反之 seed / versionNonce / version 這類識別與版本欄位也不列入，
# 避免後端補欄位（normalize）造成假差異。
CANONICAL_FIELDS = (
    "id",
    "type",
    "x",
    "y",
    "width",
    "height",
    "angle",
    "scale",
    "strokeColor",
    "backgroundColor",
    "fillStyle",
    "strokeWidth",
    "strokeStyle",
    "roughness",
    "roundness",
    "opacity",
    "frameId",
    "isDeleted",
    "locked",
    "text",
    "originalText",
    "fontSize",
    "fontFamily",
    "textAlign",
    "verticalAlign",
    "lineHeight",
    "containerId",
    "autoResize",
    "link",
    "name",
    "status",
    "startArrowhead",
    "endArrowhead",
    "elbowed",
)

# ⚠️ 升級 Excalidraw 版本時必須重新掃描元素欄位全集。
# 目前釘住的是 @excalidraw/excalidraw@0.17.6；0.18.0 起新增 status
# （元素狀態徽章），已預先納入，但未來仍須重新比對。

# 刻意排除的欄位（非語意，會造成假差異）：
#   index / updated / seed / version / versionNonce
#     → Excalidraw 每次操作都會變動的識別與時間戳。
#   customData
#     → Excalidraw 在 restore 階段可能注入空物件，若納入指紋，
#       前端每次回寫都會被判定成「內容有變」而無意義 bump revision。
# 注意：scale / roundness / startArrowhead / endArrowhead / elbowed / link
#   屬於「會改變視覺或拓撲」的語意欄位，必須納入，否則只改箭頭樣式這類
#   變更會因為指紋不變而「revision 不 bump、檔案不重寫、修改完全消失」。
CANONICAL_EXCLUDED = (
    "index",
    "updated",
    "seed",
    "version",
    "versionNonce",
    "customData",
    # lastCommittedPoint：繪製中的暫態游標位置，非語意
    "lastCommittedPoint",
)

# 指紋演算法版本：演算法改變時，指紋值會與舊版寫入的不同。
# 若不記版本，舊檔會被誤判為「未經流程的改檔」→ 對外 revision +1 → 對所有
# 用戶端產生假衝突。升級時以 HASH_VERSION 判斷並做一次無 bump 的遷移。
HASH_VERSION = 6


def _canonical_element(el: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key in CANONICAL_FIELDS:
        value = el.get(key)
        if value is not None:
            out[key] = value
    out["groupIds"] = sorted(el.get("groupIds") or [])
    out["boundElements"] = sorted(
        [
            str(b.get("id")) + ":" + str(b.get("type"))
            for b in (el.get("boundElements") or [])
        ]
    )
    for key in ("startBinding", "endBinding"):
        binding = el.get(key)
        if isinstance(binding, dict):
            out[key] = [
                binding.get("elementId"),
                binding.get("focus"),
                binding.get("gap"),
            ]
        else:
            out[key] = None
    points = el.get("points")
    if isinstance(points, list):
        out["points"] = [
            [round(float(p[0]), 4), round(float(p[1]), 4)]
            for p in points
            if isinstance(p, (list, tuple)) and len(p) >= 2
        ]
    return out


def elements_hash(elements: Iterable[Dict[str, Any]]) -> str:
    """元素的正規化指紋（語意欄位依 id 排序後 JSON 的 sha1）。

    依 id 排序是必要的：apply_board 的 upsert 會把被替換的元素移到清單尾端，
    若指紋順序敏感，內容完全相同也會被判為「有變更」而無意義 bump revision
    並重寫檔案、額外推播 SSE 事件。
    """
    canonical = sorted(
        (_canonical_element(el) for el in elements),
        key=lambda d: str(d.get("id") or ""),
    )
    payload = json.dumps(
        canonical,
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def _elem_version(el: Dict[str, Any]) -> int:
    try:
        return int(el.get("version") or 0)
    except (TypeError, ValueError):
        return 0


def _elem_updated(el: Dict[str, Any]) -> float:
    try:
        return float(el.get("updated") or 0)
    except (TypeError, ValueError):
        return 0.0


# --------------------------------------------------------------------------
# 文字元素的字元級合併：需要「共同祖先」文字
# --------------------------------------------------------------------------
TEXT_HISTORY_FILE = DATA_DIR / "text_history.json"
TEXT_HISTORY_MAX = 8


def _now_ms() -> float:
    """Excalidraw 的 updated 是毫秒時間戳。"""
    return datetime.now().timestamp() * 1000.0


def text_history_path(path: Path = BOARD_STATE_FILE) -> Path:
    """文字歷史檔與狀態檔同目錄（測試用 tmp 檔時不會污染正式資料）。"""
    return Path(path).parent / "text_history.json"


def _refit_bound_text(elements: Sequence[Dict[str, Any]], element: Dict[str, Any]) -> None:
    """就地重算綁定文字的換行與容器高度。"""
    container_id = element.get("containerId")
    if not container_id:
        return
    for el in elements:
        if isinstance(el, dict) and el.get("id") == container_id:
            fit_bound_text(el, element)
            return


def read_text_history(path: Path = TEXT_HISTORY_FILE) -> Dict[str, List[Dict[str, Any]]]:
    """讀取「元素 id → [{version, text}, ...]」的文字版本歷史。

    用途：同一文字元素被兩個使用者同時改動時，需要知道「雙方共同祖先」的
    文字內容，才能做字元級三方合併；否則只能整段 LWW，一方的字會整段消失。
    """
    path = Path(path)
    with file_lock(path):
        raw = read_json(path, {})
    if not isinstance(raw, dict):
        return {}
    return raw


def record_text_history(
    elements: Sequence[Dict[str, Any]],
    path: Path = TEXT_HISTORY_FILE,
) -> None:
    """把目前場景中每個文字元素的 (version, text) 記錄進歷史。

    同版本的不同內容（例如 AI 直接改寫）以最後一次為準 —— 那是伺服器端的
    事實。歷史只用來提供「共同祖先」線索，不參與版本判定。
    """
    entries: Dict[str, List[Dict[str, Any]]] = {}
    for el in elements:
        if not isinstance(el, dict):
            continue
        if el.get("type") != "text" or el.get("isDeleted"):
            continue
        eid = str(el.get("id") or "")
        if not eid:
            continue
        entries.setdefault(eid, []).append(
            {"v": _elem_version(el), "t": _text_content(el)}
        )
    if not entries:
        return
    path = Path(path)
    with file_lock(path):
        history = read_json(path, {})
        if not isinstance(history, dict):
            history = {}
        for eid, items in entries.items():
            cur = history.get(eid)
            cur = list(cur) if isinstance(cur, list) else []
            for item in items:
                cur = [x for x in cur if int(x.get("v") or 0) != item["v"]]
                cur.append(item)
            cur.sort(key=lambda x: int(x.get("v") or 0))
            history[eid] = cur[-TEXT_HISTORY_MAX:]
        for eid in list(history.keys()):
            if eid not in entries:
                del history[eid]
        write_json_atomic(path, history)


def find_text_base(
    history: Dict[str, List[Dict[str, Any]]],
    eid: str,
    v_server: int,
    v_client: int,
) -> Optional[str]:
    """找出雙方的共同祖先文字。

    版本界線的推導：

    - 客戶端元素版本 v_client 是由「它上一個看見的版本」改出來的，
      所以它的祖先版本必然 ≤ v_client - 1。
    - 伺服器元素版本 v_server：伺服器只有 v ≤ v_server 的狀態才曾存在過。

    因此共同祖先的版本上限是 min(v_server, v_client - 1)，
    取歷史中「版本 ≤ 上限」的最大者作為祖先內容。

    回傳 None 代表找不到共同祖先 → 呼叫端應退回元素級 LWW。
    """
    entries = history.get(eid) if isinstance(history, dict) else None
    if not isinstance(entries, list):
        return None
    limit = min(int(v_server), int(v_client) - 1)
    if limit < 0:
        return None
    best_v = -1
    best_t: Optional[str] = None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        v = int(entry.get("v") or 0)
        if v <= limit and v >= best_v:
            best_v = v
            best_t = entry.get("t") if isinstance(entry.get("t"), str) else ""
    return best_t


def merge_elements(
    existing: Sequence[Dict[str, Any]],
    incoming: Sequence[Dict[str, Any]],
    text_history: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """元素級合併：以伺服器現況為基準，併入客戶端的變更。

    為什麼需要：目前同步是「整份替換 + revision 樂觀鎖」，兩個使用者同時改
    **不同**的元素時，第二個送出會拿到 409，於是「多人協作」根本不可用 ——
    使用者會看到「白板已被其他端更新」而被迫重新載入。

    合併規則（依 Excalidraw 的元素版本語意）：
    - 客戶端元素的 version 較新 → 採用客戶端版本。
    - version 相同但內容不同 → 以 updated 時間戳較新者為準（最後寫者勝，只作用在
      **單一元素**上，不影響其他元素）。
    - version 較舊 → 保留伺服器版本。
    - 只存在於客戶端 → 新增（AI 尚未看到的新元素）。
    - 只存在於伺服器 → 保留（不可因客戶端尚未載入就刪除）。

    刪除的處理：Excalidraw 刪除元素時是把它標成 isDeleted=true 並保留在場景中，
    因此刪除會隨著 version 規則一起被合併，不會漏掉。

    回傳：(合併後的元素清單, 統計)。
    """
    by_id: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for el in existing:
        eid = str(el.get("id") or "")
        if not eid or eid in by_id:
            continue
        by_id[eid] = el
        order.append(eid)

    added: List[str] = []
    updated: List[str] = []
    kept_server: List[str] = []
    text_merged: List[str] = []
    text_conflicts = 0

    for el in incoming:
        eid = str(el.get("id") or "")
        if not eid:
            continue
        cur = by_id.get(eid)
        if cur is None:
            by_id[eid] = el
            order.append(eid)
            added.append(eid)
            continue
        v_new = _elem_version(el)
        v_cur = _elem_version(cur)

        # ── 同一文字元素被雙方同時改過 → 字元級三方合併 ──
        #
        # 元素級 LWW 會讓「只動了幾個字」的一方整段被蓋掉；
        # 有共同祖先時改用字元級合併，兩邊沒動到的字都保留。
        if (
            text_history is not None
            and cur.get("type") == "text"
            and el.get("type") == "text"
            and not cur.get("isDeleted")
            and not el.get("isDeleted")
        ):
            base = find_text_base(text_history, eid, v_cur, v_new)
            if base is not None:
                ours_content = _text_content(cur)
                theirs_content = _text_content(el)
                if ours_content != theirs_content:
                    merged_el, conflicts = _merge_text_element(
                        cur, el, base, now=_now_ms()
                    )
                    if merged_el is not None:
                        by_id[eid] = merged_el
                        updated.append(eid)
                        text_merged.append(eid)
                        text_conflicts += conflicts
                        continue
        if v_new > v_cur:
            by_id[eid] = el
            updated.append(eid)
        elif v_new == v_cur:
            # 同一版本但內容不同 → 以 updated 較新者為準
            if _canonical_element(el) != _canonical_element(cur):
                if _elem_updated(el) > _elem_updated(cur):
                    by_id[eid] = el
                    updated.append(eid)
                else:
                    kept_server.append(eid)
        else:
            kept_server.append(eid)

    merged = [by_id[eid] for eid in order]

    # 綁定文字合併後需重算換行與容器高度（否則文字會畫到框外）
    if text_merged:
        for eid in text_merged:
            el = by_id.get(eid)
            if isinstance(el, dict):
                _refit_bound_text(merged, el)

    return merged, {
        "added": added,
        "updated": updated,
        "kept_server": kept_server,
        "text_merged": text_merged,
        "text_conflicts": text_conflicts,
    }


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def write_json_atomic(path: Path, data: Any) -> None:
    """原子寫入，並確保權限為 0600（tmp+replace 不會繼承原檔權限）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def read_state(path: Path = BOARD_STATE_FILE) -> Dict[str, Any]:
    """純讀取白板狀態（不寫檔、不改 revision）。

    回傳鍵：revision（對外版本）、stored_revision（檔案內版本）、
    tampered（是否偵測到未經流程的改檔）、content_hash（正規化元素指紋）、
    elements（正規化後）、appState、viewport、raw。
    """
    path = Path(path)
    raw = read_json(path, {})
    if not isinstance(raw, dict):
        raw = {}
    raw_elements = raw.get("elements")
    file_elements = raw_elements if isinstance(raw_elements, list) else []
    elements = normalize_elements(file_elements)
    stored_revision = int(raw.get("revision") or 0)
    stored_hash = raw.get("elements_hash")
    hash_version = int(raw.get("hash_version") or 0)
    content_hash = elements_hash(elements)
    # 指紋演算法版本不符 → 指紋不可比較，視為「尚未建立基準」而非「被改檔」，
    # 避免升級後對所有用戶端產生假衝突。migrate_hash_version() 會在啟動時補齊。
    hash_comparable = hash_version == HASH_VERSION
    tampered = bool(stored_hash) and hash_comparable and stored_hash != content_hash
    revision = stored_revision + (1 if tampered else 0)
    return {
        "revision": revision,
        "stored_revision": stored_revision,
        "tampered": tampered,
        "hash_version": hash_version,
        "hash_comparable": hash_comparable,
        "content_hash": content_hash,
        "elements": elements,
        "appState": raw.get("appState") or dict(DEFAULT_APP_STATE),
        "viewport": raw.get("viewport") or dict(DEFAULT_VIEWPORT),
        "raw": raw,
    }


def migrate_hash_version(path: Path = BOARD_STATE_FILE) -> bool:
    """把舊版指紋演算法寫入的狀態檔升級到現行 HASH_VERSION。

    只補寫 elements_hash / hash_version，**不 bump revision**（內容未變），
    避免「指紋演算法升級」本身對所有用戶端製造假衝突。
    回傳 True 表示有實際升級。
    """
    path = Path(path)
    if not path.exists():
        return False
    with file_lock(path):
        raw = read_json(path, {})
        if not isinstance(raw, dict):
            return False
        if int(raw.get("hash_version") or 0) == HASH_VERSION:
            return False
        elements = normalize_elements(raw.get("elements") or [])
        raw["elements"] = elements
        raw["elements_hash"] = elements_hash(elements)
        raw["hash_version"] = HASH_VERSION
        raw["updated_at"] = now_iso()
        write_json_atomic(path, raw)
    return True


def write_state(
    elements: Optional[Iterable[Dict[str, Any]]] = None,
    *,
    base_revision: Optional[int] = None,
    app_state: Optional[Dict[str, Any]] = None,
    viewport: Optional[Dict[str, Any]] = None,
    force: bool = False,
    merge: Optional[
        Callable[[List[Dict[str, Any]], Dict[str, Any]], List[Dict[str, Any]]]
    ] = None,
    # merge_on_conflict：base_revision 不符時的合併策略
    #   Callable[[現有元素, 目前狀態, 客戶端元素], 合併後元素]
    merge_on_conflict: Optional[
        Callable[
            [List[Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]]],
            List[Dict[str, Any]],
        ]
    ] = None,
    audit: Optional[Dict[str, Any]] = None,
    path: Path = BOARD_STATE_FILE,
) -> Dict[str, Any]:
    """在跨行程鎖內完成「讀取 → 比對 → 寫入」。

    * `base_revision` 與目前對外 revision 不符 → 丟出 RevisionConflict。
    * `force=True` 時略過版本比對（使用者明確要求以本機內容覆蓋）。
    * `merge` 可在鎖內以目前元素為基準做 upsert，避免讀改寫的競態。
    * 內容未變更時不會 bump revision，也不會重寫檔案（消除無意義回寫迴圈）。
    """
    path = Path(path)
    with file_lock(path):
        current = read_state(path)
        conflict = (
            not force
            and base_revision is not None
            and int(base_revision) != int(current["revision"])
        )
        merged_conflict = False
        kept_missing = 0
        if conflict:
            if merge_on_conflict is None:
                raise RevisionConflict(int(current["revision"]))
            # 元素級合併：以伺服器現況為基準，把客戶端變更併進去，
            # 避免「兩人同時改不同元素」就整份 409（多人協作的前提）。
            merged_conflict = True

        if merge is not None:
            cleaned = normalize_elements(merge(list(current["elements"]), current))
        elif merged_conflict:
            cleaned = normalize_elements(
                merge_on_conflict(
                    list(current["elements"]),
                    current,
                    list(elements or []),
                )
            )
        else:
            cleaned = normalize_elements(elements or [])
            # 整份替換路徑的空場景保護（AI 端走 merge，不受影響）
            if not force and not cleaned and current["elements"]:
                raise EmptySceneRefused(int(current["revision"]))
            # 「不得靜默遺失元素」保護（2026-11-25 實測事故）：
            #
            # 實測：前端載入失敗（場景是空的）後回寫，因 baseRevision 相符而走
            # 整份替換 → 伺服器上 21 個元素被 1 個元素整份蓋掉，資料全毀。
            #
            # Excalidraw 的刪除**一定**以 isDeleted=true + version 遞增表達，
            # 因此「incoming 裡不見了、卻沒有 isDeleted」只可能是：
            #   - 客戶端載入失敗後回寫的殘缺場景
            #   - 舊版客戶端不理解 isDeleted 語意
            # 兩者都不該造成資料永久消失 → 一律保留這些元素。
            # force（使用者明確要求整份覆蓋）不受此限制。
            if not force:
                incoming_ids = {str(el.get("id")) for el in cleaned}
                missing = [
                    el for el in current["elements"]
                    if str(el.get("id")) not in incoming_ids
                    and not el.get("isDeleted")
                ]
                if missing:
                    cleaned = cleaned + missing
                    kept_missing = len(missing)

        new_hash = elements_hash(cleaned)
        content_changed = new_hash != current["content_hash"]
        app_changed = app_state is not None and app_state != current["appState"]
        view_changed = viewport is not None and viewport != current["viewport"]

        if (
            not content_changed
            and not app_changed
            and not view_changed
            and not current["tampered"]
            and path.exists()
        ):
            # 完全沒有變更：不 bump revision、不重寫檔案。
            # 仍要帶出 merged 旗標：呼叫端需要知道「這次走的是合併路徑」。
            unchanged = dict(current)
            unchanged["merged"] = merged_conflict
            unchanged["kept_missing"] = 0
            return unchanged

        state = dict(current["raw"])
        state["type"] = state.get("type") or "excalidraw"
        state["version"] = state.get("version") or 2
        state["source"] = state.get("source") or "openclaw-whiteboard"
        state["elements"] = cleaned
        state["elements_hash"] = new_hash
        state["hash_version"] = HASH_VERSION
        state["updated_at"] = now_iso()
        state.setdefault("appState", dict(DEFAULT_APP_STATE))
        state.setdefault("viewport", dict(DEFAULT_VIEWPORT))
        if app_state is not None:
            state["appState"] = app_state
        if viewport is not None:
            state["viewport"] = viewport
        state["revision"] = int(current["revision"]) + (
            1 if (content_changed or not path.exists()) else 0
        )
        if audit:
            # 覆蓋是整份替換，會永久蓋掉其他端/AI 的元素；
            # 留下稽核紀錄（時間、快照路徑、原因）以供追溯與回復。
            state["last_overwrite"] = audit

        write_json_atomic(path, state)

        # 記錄每個文字元素的 (version, text) → 下次字元級合併時
        # 才能找出「雙方共同祖先」。放在狀態寫入成功之後，
        # 避免狀態寫失敗卻留下不存在的版本紀錄。
        try:
            record_text_history(cleaned, text_history_path(path))
        except OSError:
            # 歷史只是最佳化用的線索，寫不進去不該讓整次同步失敗
            pass

        return {
            "merged": merged_conflict,
            "kept_missing": kept_missing,
            "revision": int(state["revision"]),
            "stored_revision": int(state["revision"]),
            "tampered": False,
            "content_hash": new_hash,
            "elements": cleaned,
            "appState": state.get("appState", {}),
            "viewport": state.get("viewport", {}),
            "raw": state,
        }
