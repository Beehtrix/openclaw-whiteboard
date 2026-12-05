"""網頁連結預覽卡片（Module 3 嵌入 / Module 5 內容）。

**安全重點：防 SSRF。**
白板服務可對外（僅 Tailscale），但仍可能被用來探測內部網路。
因此抓取外部網址前必須：
1. 只允許 http／https（拒絕 file:、gopher:、ftp: 等）。
2. 解析 DNS 後逐一檢查 IP 是否為公開位址（拒絕 loopback／private／link-local／
   reserved／multicast）。
3. **手動處理重新導向**，每一跳都重新驗證（自動導向可繞過第 2 點）。
4. 限制回應大小與逾時，避免被回應塞爆記憶體。

縮圖同樣要走這套驗證，並限制大小。
"""
from __future__ import annotations

import ipaddress
import re
import socket
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

import httpx

MAX_HTML_BYTES = 2 * 1024 * 1024
MAX_IMAGE_BYTES = 3 * 1024 * 1024
FETCH_TIMEOUT_SEC = 10.0
MAX_REDIRECTS = 3
USER_AGENT = "OpenClaw-Whiteboard/1.0 (+link-preview)"


class UnsafeUrl(ValueError):
    """網址不允許抓取（SSRF 防護）。"""


def _is_public_ip(ip: ipaddress._BaseAddress) -> bool:
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def validate_public_url(url: str) -> str:
    """驗證網址可安全抓取；通過則回傳正規化網址。"""
    raw = (url or "").strip()
    if not raw:
        raise UnsafeUrl("網址不可為空")
    if "://" not in raw:
        raw = "https://" + raw
    parsed = urlsplit(raw)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeUrl(f"不允許的協定：{parsed.scheme}")
    host = parsed.hostname
    if not host:
        raise UnsafeUrl("網址缺少主機名")
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise UnsafeUrl(f"DNS 解析失敗：{host}") from exc
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            raise UnsafeUrl(f"無法解析的位址：{addr}")
        if not _is_public_ip(ip):
            raise UnsafeUrl(f"拒絕存取內部／保留位址：{addr}")
    return raw


_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_META_RE = re.compile(
    r"<meta[^>]+(?:property|name)\s*=\s*[\"']?([^\"'>\s]+)[\"']?[^>]*"
    r"content\s*=\s*[\"']?([^\"'>]*)",
    re.I | re.S,
)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _clean_text(value: str, limit: int = 300) -> str:
    text = _WS_RE.sub(" ", (value or "")).strip()
    return text[:limit]


_YT_HOSTS = ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be")
# 查詢字串可能是 "v=xxx"（開頭，沒有 ? 或 &）或 "a=1&v=xxx"
_YT_ID_RE = re.compile(r"(?:^|[?&])v=([A-Za-z0-9_-]{6,20})")
_YT_PATH_RE = re.compile(r"^/([A-Za-z0-9_-]{6,20})")


def detect_youtube(url: str) -> Optional[str]:
    """從 YouTube 網址取出影片 ID；不是 YouTube 回 None。"""
    parsed = urlsplit(url or "")
    host = (parsed.hostname or "").lower()
    if host not in _YT_HOSTS:
        return None
    if host == "youtu.be":
        m = _YT_PATH_RE.match(parsed.path or "")
        return m.group(1) if m else None
    m = _YT_ID_RE.search(parsed.query or "")
    if m:
        return m.group(1)
    if parsed.path.startswith("/embed/") or parsed.path.startswith("/shorts/"):
        seg = parsed.path.rstrip("/").split("/")[-1]
        if re.fullmatch(r"[A-Za-z0-9_-]{6,20}", seg or ""):
            return seg
    return None


def extract_metadata(html: str) -> Dict[str, str]:
    """從 HTML 抽出 title / description / og:image / site name。"""
    meta: Dict[str, str] = {}
    for match in _META_RE.finditer(html or ""):
        key = (match.group(1) or "").strip().lower()
        value = _clean_text(match.group(2) or "", 500)
        if key and value and key not in meta:
            meta[key] = value
    title_match = _TITLE_RE.search(html or "")
    title = _clean_text(title_match.group(1) if title_match else "", 200)
    if not title:
        title = _clean_text(meta.get("og:title") or meta.get("twitter:title") or "", 200)
    description = (
        meta.get("og:description")
        or meta.get("description")
        or meta.get("twitter:description")
        or ""
    )
    image = meta.get("og:image") or meta.get("twitter:image") or ""
    site = meta.get("og:site_name") or ""
    return {
        "title": title,
        "description": _clean_text(description, 300),
        "image": image,
        "site_name": _clean_text(site, 80),
    }


async def _fetch_follow(
    client: httpx.AsyncClient,
    url: str,
    max_bytes: int,
) -> Tuple[bytes, str, str]:
    """手動處理重新導向的抓取；每一跳都重新做 SSRF 驗證。"""
    current = url
    for _hop in range(MAX_REDIRECTS + 1):
        safe = validate_public_url(current)
        async with client.stream("GET", safe, headers={"User-Agent": USER_AGENT}) as resp:
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                if not location:
                    raise UnsafeUrl("重新導向缺少 Location")
                current = urljoin(safe, location)
                continue
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "")
            chunks: List[bytes] = []
            total = 0
            async for chunk in resp.aiter_bytes():
                chunks.append(chunk)
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("回應內容超過大小上限")
            return b"".join(chunks), content_type, str(resp.url)
    raise UnsafeUrl("重新導向次數過多")


async def fetch_link_card(url: str) -> Dict[str, Any]:
    """抓取網址並回傳預覽資訊。

    回傳：{url, final_url, title, description, site_name, image_data_url, image_mime}
    """
    safe = validate_public_url(url)
    limits = httpx.Limits(max_connections=4, max_keepalive_connections=2)
    timeout = httpx.Timeout(FETCH_TIMEOUT_SEC, connect=5.0)
    async with httpx.AsyncClient(limits=limits, timeout=timeout, follow_redirects=False) as client:
        body, content_type, final_url = await _fetch_follow(client, safe, MAX_HTML_BYTES)
        text = body.decode("utf-8", errors="replace")
        meta = extract_metadata(text)

        image_data_url = None
        image_mime = None
        if meta.get("image"):
            try:
                img_url = urljoin(final_url, meta["image"])
                img_bytes, img_type, _ = await _fetch_follow(client, img_url, MAX_IMAGE_BYTES)
                if img_bytes[:3] == b"\xff\xd8\xff":
                    image_mime = "image/jpeg"
                elif img_bytes[:8] == b"\x89PNG\r\n\x1a\n":
                    image_mime = "image/png"
                elif img_bytes[:6] in (b"GIF87a", b"GIF89a"):
                    image_mime = "image/gif"
                elif img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP":
                    image_mime = "image/webp"
                if image_mime:
                    import base64
                    image_data_url = (
                        f"data:{image_mime};base64,"
                        + base64.b64encode(img_bytes).decode("ascii")
                    )
            except Exception:  # noqa: BLE001
                # 縮圖抓不到不影響預覽卡片本身
                image_data_url = None
                image_mime = None

    parsed = urlsplit(final_url)
    youtube_id = detect_youtube(final_url)
    if youtube_id:
        # YouTube：標題與縮圖都由影片 ID 決定，不依賴頁面 HTML
        thumb_url = f"https://img.youtube.com/vi/{youtube_id}/hqdefault.jpg"
        try:
            img_bytes, _img_type, _ = await _fetch_follow(client, thumb_url, MAX_IMAGE_BYTES)
            image_mime = "image/jpeg" if img_bytes[:3] == b"\xff\xd8\xff" else None
            if image_mime:
                import base64
                image_data_url = (
                    f"data:{image_mime};base64,"
                    + base64.b64encode(img_bytes).decode("ascii")
                )
        except Exception:  # noqa: BLE001
            image_data_url = None
            image_mime = None
        meta["title"] = meta.get("title") or f"YouTube 影片 {youtube_id}"
    return {
        "url": safe,
        "final_url": final_url,
        "title": meta.get("title") or parsed.netloc,
        "description": meta.get("description", ""),
        "site_name": meta.get("site_name") or parsed.netloc,
        "image_data_url": image_data_url,
        "image_mime": image_mime,
        "content_type": content_type,
        "youtube_id": detect_youtube(final_url),
    }
