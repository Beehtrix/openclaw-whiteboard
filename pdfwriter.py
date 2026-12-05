"""最小 PDF 產生器：把 JPEG 影像組成多頁 PDF（Module 6 匯出）。

為什麼自己寫：環境沒有 reportlab / pypdf / img2pdf，
而 JPEG 可以直接以 DCTDecode 濾鏡嵌入 PDF，不需要重新編碼。
自己寫約 120 行、零相依，比裝相依套件更可控。

每頁一張 JPEG，頁面尺寸以影像像素換算（96 DPI → 點：pt = px * 72 / 96）。
"""
from __future__ import annotations

import base64
from typing import List, Optional, Sequence, Tuple

# 96 DPI → PostScript 點
PX_TO_PT = 72.0 / 96.0


def _jpeg_size(data: bytes) -> Optional[Tuple[int, int]]:
    """從 JPEG 檔頭讀出寬高（不需解碼整張圖）。

    掃描 SOF0..SOF15 標記；遇到標記長度後讀取 height(2 bytes) 與 width(2 bytes)。
    """
    idx = 2  # 跳過 SOI (FFD8)
    size = len(data)
    while idx < size - 1:
        if data[idx] != 0xFF:
            idx += 1
            continue
        marker = data[idx + 1]
        # 填位元組與獨立標記
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            idx += 2
            continue
        if marker == 0xD9:  # EOI
            break
        if idx + 4 > size:
            break
        seg_len = (data[idx + 2] << 8) | data[idx + 3]
        if marker in (
            0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
            0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
        ):
            if idx + 9 <= size:
                height = (data[idx + 5] << 8) | data[idx + 6]
                width = (data[idx + 7] << 8) | data[idx + 8]
                return width, height
            return None
        idx += 2 + seg_len
    return None


def build_pdf_from_jpegs(pages: Sequence[bytes]) -> bytes:
    """把多張 JPEG 組成一份多頁 PDF。

    pages：每頁一張 JPEG 的原始位元組。
    回傳：完整 PDF 位元組。
    """
    if not pages:
        raise ValueError("至少需要一頁")

    objects: List[bytes] = []

    def add(obj: bytes) -> int:
        objects.append(obj)
        return len(objects)  # 物件編號從 1 開始

    # 物件 1 = Catalog、2 = Pages（先佔位，稍後回填）
    catalog_id = add(b"")   # 1
    pages_id = add(b"")     # 2

    page_ids: List[int] = []
    for jpeg in pages:
        size = _jpeg_size(jpeg)
        if size is None:
            raise ValueError("無法解析 JPEG 尺寸（檔頭損毀？）")
        px_w, px_h = size
        pt_w = round(px_w * PX_TO_PT, 2)
        pt_h = round(px_h * PX_TO_PT, 2)

        image_id = add(
            b"<< /Type /XObject /Subtype /Image /Width %d /Height %d "
            b"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode "
            b"/Length %d >>\nstream\n" % (px_w, px_h, len(jpeg))
            + jpeg
            + b"\nendstream"
        )
        content = (
            b"q\n"
            + ("%.2f 0 0 %.2f 0 0 cm\n" % (pt_w, pt_h)).encode("ascii")
            + b"/Im0 Do\n"
            + b"Q\n"
        )
        content_id = add(
            b"<< /Length %d >>\nstream\n" % len(content) + content + b"endstream"
        )
        page_id = add(
            b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %.2f %.2f] "
            b"/Resources << /XObject << /Im0 %d 0 R >> >> /Contents %d 0 R >>"
            % (pages_id, pt_w, pt_h, image_id, content_id)
        )
        page_ids.append(page_id)

    objects[catalog_id - 1] = b"<< /Type /Catalog /Pages %d 0 R >>" % pages_id
    kids = b" ".join(b"%d 0 R" % pid for pid in page_ids)
    objects[pages_id - 1] = (
        b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids, len(page_ids))
    )

    out = bytearray()
    out += b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"
    offsets: List[int] = []
    for idx, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % idx
        out += obj
        out += b"\nendobj\n"

    xref_pos = len(out)
    count = len(objects) + 1
    out += b"xref\n0 %d\n" % count
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        count,
        catalog_id,
        xref_pos,
    )
    return bytes(out)


def decode_jpeg_payload(payload: str) -> bytes:
    """把 base64（可含 data URI 前綴）解成 JPEG 位元組。"""
    text = (payload or "").strip()
    if text.startswith("data:"):
        if "," not in text:
            raise ValueError("data URI 格式不合法")
        text = text.split(",", 1)[1]
    try:
        return base64.b64decode(text, validate=False)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"base64 解碼失敗：{exc}") from exc
