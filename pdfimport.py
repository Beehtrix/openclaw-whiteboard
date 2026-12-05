"""PDF 展開成多頁圖片（Module 3）。

用 poppler 的 @@pdftoppm@@ 把 PDF 逐頁轉成 PNG，再回傳給前端當成圖片元素嵌入。

安全考量：
- 檔案大小上限（避免被塞爆記憶體／磁碟）。
- 頁數上限（避免惡意 PDF 產生數千頁耗盡 CPU）。
- 轉檔在暫存目錄進行，完成後立即清除（不落地到資料目錄）。
"""
from __future__ import annotations

import base64
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List

MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 30
DEFAULT_DPI = 120
RENDER_TIMEOUT_SEC = 60


def pdf_page_count(pdf_path: Path) -> int:
    """讀取 PDF 頁數（pdfinfo）。"""
    try:
        out = subprocess.run(
            ["pdfinfo", str(pdf_path)],
            capture_output=True,
            timeout=20,
            check=False,
        ).stdout.decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return 0
    for line in out.splitlines():
        if line.startswith("Pages:"):
            try:
                return int(line.split(":", 1)[1].strip())
            except ValueError:
                return 0
    return 0


def render_pdf_pages(pdf_bytes: bytes, dpi: int = DEFAULT_DPI) -> List[Dict[str, Any]]:
    """把 PDF 逐頁轉成 PNG（回傳 data URL 與尺寸）。"""
    if len(pdf_bytes) > MAX_PDF_BYTES:
        raise ValueError("PDF 超過大小上限（%d MB）" % (MAX_PDF_BYTES // (1024 * 1024)))
    if not pdf_bytes.startswith(b"%PDF"):
        raise ValueError("不是有效的 PDF 檔案")

    workdir = Path(tempfile.mkdtemp(prefix="wb_pdf_"))
    try:
        pdf_path = workdir / "in.pdf"
        pdf_path.write_bytes(pdf_bytes)

        pages = pdf_page_count(pdf_path)
        if pages <= 0:
            raise ValueError("無法讀取 PDF 頁數")
        if pages > MAX_PDF_PAGES:
            raise ValueError("PDF 頁數超過上限（%d）" % MAX_PDF_PAGES)

        dpi = max(60, min(int(dpi or DEFAULT_DPI), 200))
        prefix = workdir / "page"
        proc = subprocess.run(
            ["pdftoppm", "-png", "-r", str(dpi), str(pdf_path), str(prefix)],
            capture_output=True,
            timeout=RENDER_TIMEOUT_SEC,
            check=False,
        )
        if proc.returncode != 0:
            raise ValueError(
                "PDF 轉檔失敗：" + proc.stderr.decode("utf-8", errors="replace")[:200]
            )

        out: List[Dict[str, Any]] = []
        for idx, png in enumerate(sorted(workdir.glob("page-*.png")), start=1):
            data = png.read_bytes()
            if not data:
                continue
            width, height = _png_size(data)
            out.append({
                "page": idx,
                "data_url": "data:image/png;base64," + base64.b64encode(data).decode("ascii"),
                "width": width,
                "height": height,
                "mime": "image/png",
            })
        if not out:
            raise ValueError("PDF 沒有可轉換的頁面")
        return out
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _png_size(data: bytes) -> tuple:
    """從 PNG 檔頭讀出寬高（IHDR）。"""
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return (0, 0)
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    return (width, height)
