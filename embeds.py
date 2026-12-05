"""YouTube / Figma / Vimeo 的外部內容嵌入。

為什麼後端先做網址判識
----------------------
Excalidraw 0.17.6 原生支援 `embeddable` 型別，但它的轉換規則（getEmbedLink）
寫在 App 內部、不是公開 API，而且只認得「原始網址」（watch 網址、figma 檔案頁）。
因此本模組在後端完成判識，產出符合 Excalidraw 期待的元素：

- `link`：**原始網址**（Excalidraw 渲染時會自行轉成 embed 網址並套 iframe）
- `width/height`：依 provider 的比例（Excalidraw 建立 embeddable 時的同樣數值）
- `customData.embedUrl`：後端算好的 embed 網址（供人檢視與除錯）

Excalidraw 的 embeddable 互動：畫布上先顯示灰色占位方塊，點選後出現
「Click to interact」提示，點擊即在該元素內渲染 iframe。

安全：本模組**不代任何外部主機抓取頁面**（純網址解析），不產生 SSRF 風險。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, quote, urlparse


YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
VIMEO_ID_RE = re.compile(r"^\d+$")

# 各 provider 的顯示比例（與 Excalidraw 建立 embeddable 時的數值一致）
ASPECT: Dict[str, Dict[str, int]] = {
    "youtube": {"w": 560, "h": 315},
    "youtube_short": {"w": 315, "h": 560},
    "figma": {"w": 550, "h": 550},
    "vimeo": {"w": 560, "h": 315},
}


def _normalize(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    if "//" not in raw:
        raw = "https://" + raw
    return raw.split()[0]


def detect_youtube(url: str) -> Optional[Dict[str, Any]]:
    """判識 YouTube 網址。回傳 {"id", "short"} 或 None。"""
    raw = _normalize(url)
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""

    if host == "youtu.be":
        candidate = path.lstrip("/").split("/")[0]
        return {"id": candidate, "short": False} if YOUTUBE_ID_RE.match(candidate) else None

    if host.endswith("youtube.com") or host.endswith("youtube-nocookie.com"):
        parts = [p for p in path.split("/") if p]
        if parts and parts[0] in ("embed", "shorts", "v") and len(parts) > 1:
            candidate = parts[1]
            if YOUTUBE_ID_RE.match(candidate):
                return {"id": candidate, "short": parts[0] == "shorts"}
        if path == "/watch":
            values = parse_qs(parsed.query or "").get("v") or []
            candidate = values[0] if values else ""
            if YOUTUBE_ID_RE.match(candidate):
                return {"id": candidate, "short": False}
    return None


def detect_vimeo(url: str) -> Optional[str]:
    raw = _normalize(url)
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host in ("vimeo.com", "www.vimeo.com", "player.vimeo.com"):
        parts = [p for p in (parsed.path or "").split("/") if p]
        if parts and VIMEO_ID_RE.match(parts[-1]):
            return parts[-1]
    return None


def detect_figma(url: str) -> Optional[str]:
    """判識 Figma 檔案網址，回傳原始網址。"""
    raw = _normalize(url)
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    if host not in ("figma.com", "www.figma.com"):
        return None
    path = parsed.path or ""
    if path.startswith(("/file/", "/design/", "/proto/", "/board/", "/slides/")):
        return raw
    return None


def detect_embed(url: str) -> Optional[Dict[str, Any]]:
    """判識可嵌入的外部內容；不支援則回傳 None。"""
    yt = detect_youtube(url)
    if yt:
        vid = yt["id"]
        embed = "https://www.youtube.com/embed/%s?enablejsapi=1" % vid
        size = ASPECT["youtube_short"] if yt["short"] else ASPECT["youtube"]
        return {
            "provider": "youtube",
            "embed_url": embed,
            "source_id": vid,
            "width": size["w"],
            "height": size["h"],
            "label": "YouTube",
        }

    figma_raw = detect_figma(url)
    if figma_raw:
        return {
            "provider": "figma",
            "embed_url": "https://www.figma.com/embed?embed_host=share&url=%s"
            % quote(figma_raw, safe=""),
            "source_id": figma_raw,
            "width": ASPECT["figma"]["w"],
            "height": ASPECT["figma"]["h"],
            "label": "Figma",
        }

    vimeo_id = detect_vimeo(url)
    if vimeo_id:
        return {
            "provider": "vimeo",
            "embed_url": "https://player.vimeo.com/video/%s" % vimeo_id,
            "source_id": vimeo_id,
            "width": ASPECT["vimeo"]["w"],
            "height": ASPECT["vimeo"]["h"],
            "label": "Vimeo",
        }

    return None


def make_embed_element(
    el_id: str,
    url: str,
    x: float = 0.0,
    y: float = 0.0,
    width: Optional[float] = None,
    height: Optional[float] = None,
    now: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """建立 embeddable 元素；不支援的網址回傳 None。"""
    info = detect_embed(url)
    if not info:
        return None
    from elements import make_id, stable_seed  # 局部匯入避免循環依賴

    eid = el_id or make_id("embed", info["provider"])
    return {
        "id": eid,
        "type": "embeddable",
        "x": float(x),
        "y": float(y),
        "width": float(width or info["width"]),
        "height": float(height or info["height"]),
        "angle": 0,
        "strokeColor": "transparent",
        "backgroundColor": "transparent",
        "fillStyle": "solid",
        "strokeWidth": 2,
        "strokeStyle": "solid",
        "roughness": 0,
        "opacity": 100,
        "groupIds": [],
        "frameId": None,
        "roundness": {"type": 3},
        "seed": stable_seed(eid),
        "version": 1,
        "versionNonce": stable_seed(eid, "nonce"),
        "isDeleted": False,
        "boundElements": [],
        "updated": now or 1,
        # Excalidraw 依 link 自行轉成 embed 網址 → 必須放「原始網址」
        "link": _normalize(url),
        "locked": False,
        "scale": [1, 1],
        "validated": None,
        "customData": {
            "provider": info["provider"],
            "sourceUrl": _normalize(url),
            "embedUrl": info["embed_url"],
            "label": info["label"],
        },
    }
