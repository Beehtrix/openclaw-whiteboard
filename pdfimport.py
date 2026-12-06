"""The expansion of a PDF into multiple page images (Module 3).

It uses the @@pdftoppm@@ of poppler to convert the PDF into a PNG per page,
and then returns them to the frontend as the image elements to embed.

The security considerations:
- An upper limit of the file size (to avoid flooding the memory/the disk).
- An upper limit of the number of pages (to avoid a malicious PDF that
  produces thousands of pages and exhausts the CPU).
- The conversion happens in a temporary directory, which is removed right
  after it is done (nothing is written to the data directory).
"""
from __future__ import annotations

import base64
import math
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

MAX_PDF_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 30
DEFAULT_DPI = 120
RENDER_TIMEOUT_SEC = 60
# The pixel budget of one page.  The size of the file says nothing about the
# size of the media box: a PDF of a few kilobytes with a media box of
# 20000 x 20000 points would be rasterised into a raster of billions of
# pixels (gigabytes of memory) at 120 DPI.
MAX_RENDER_PIXELS = 16_000_000
# The upper limit of the PNG of one page and of all the pages together (the
# pages are returned as base64 data URLs, so they all sit in the memory).
MAX_PNG_BYTES = 12 * 1024 * 1024
MAX_TOTAL_PNG_BYTES = 48 * 1024 * 1024
# Below this resolution the page cannot be read any more: the PDF is
# rejected instead of being rendered into an unreadable picture.
MIN_RENDER_DPI = 12

_PAGE_SIZE_RE = re.compile(
    r"Page(?:\s+\d+)?\s+size:\s+([0-9.]+)\s+x\s+([0-9.]+)\s+pts"
)


def pdf_page_count(pdf_path: Path) -> int:
    """Read the number of pages of the PDF (pdfinfo)."""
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


def pdf_page_sizes(pdf_path: Path, pages: int) -> List[Tuple[float, float]]:
    """The size (in points) of every page of the PDF (pdfinfo -box).

    The size of the media box is what decides how much memory the
    rasterisation needs, so it has to be known before the rendering.
    """
    try:
        out = subprocess.run(
            ["pdfinfo", "-box", "-f", "1", "-l", str(max(1, pages)), str(pdf_path)],
            capture_output=True,
            timeout=20,
            check=False,
        ).stdout.decode("utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return []
    sizes: List[Tuple[float, float]] = []
    for line in out.splitlines():
        match = _PAGE_SIZE_RE.search(line)
        if not match:
            continue
        try:
            sizes.append((float(match.group(1)), float(match.group(2))))
        except ValueError:
            continue
    return sizes


def safe_render_dpi(dpi: int, sizes: List[Tuple[float, float]]) -> int:
    """The resolution that keeps the raster of the biggest page inside the
    pixel budget.

    The resolution is reduced instead of the page being scaled up, so that
    the pages keep their physical size on the canvas.
    """
    requested = max(1, int(dpi or DEFAULT_DPI))
    if not sizes:
        # The size of the pages is unknown -> a conservative resolution is
        # used, the result is verified after the rendering.
        return min(requested, 60)
    worst = 0.0
    for width, height in sizes:
        worst = max(worst, max(width, 1.0) * max(height, 1.0))
    allowed = math.sqrt(MAX_RENDER_PIXELS * 72.0 * 72.0 / worst)
    return max(1, min(requested, int(allowed)))


def render_pdf_pages(pdf_bytes: bytes, dpi: int = DEFAULT_DPI) -> List[Dict[str, Any]]:
    """Convert the PDF into a PNG per page (returns the data URL and the
    size)."""
    if len(pdf_bytes) > MAX_PDF_BYTES:
        err = ValueError(
            "PDF 超過大小上限（%d MB）" % (MAX_PDF_BYTES // (1024 * 1024))
        )
        err.en = "The PDF is over the size limit (%d MB)" % (
            MAX_PDF_BYTES // (1024 * 1024)
        )
        raise err
    if not pdf_bytes.startswith(b"%PDF"):
        err = ValueError("不是有效的 PDF 檔案")
        err.en = "This is not a valid PDF file"
        raise err

    workdir = Path(tempfile.mkdtemp(prefix="wb_pdf_"))
    try:
        pdf_path = workdir / "in.pdf"
        pdf_path.write_bytes(pdf_bytes)

        pages = pdf_page_count(pdf_path)
        if pages <= 0:
            err = ValueError("無法讀取 PDF 頁數")
            err.en = "The number of pages of the PDF could not be read"
            raise err
        if pages > MAX_PDF_PAGES:
            err = ValueError("PDF 頁數超過上限（%d）" % MAX_PDF_PAGES)
            err.en = "The number of pages of the PDF is over the limit (%d)" % (
                MAX_PDF_PAGES
            )
            raise err

        dpi = max(60, min(int(dpi or DEFAULT_DPI), 200))
        sizes = pdf_page_sizes(pdf_path, pages)
        if len(sizes) < pages:
            # The size of every page has to be known before the rendering:
            # without it the memory of the raster cannot be bounded, so the
            # PDF is refused instead of being rendered at a blind resolution.
            err = ValueError("無法讀取 PDF 每一頁的尺寸")
            err.en = "The page sizes of the PDF could not be read"
            raise err
        dpi = safe_render_dpi(dpi, sizes)
        if dpi < MIN_RENDER_DPI:
            err = ValueError("PDF 頁面尺寸過大，超過算繪上限")
            err.en = "The page size of the PDF is over the rendering limit"
            raise err
        prefix = workdir / "page"
        proc = subprocess.run(
            ["pdftoppm", "-png", "-r", str(dpi), str(pdf_path), str(prefix)],
            capture_output=True,
            timeout=RENDER_TIMEOUT_SEC,
            check=False,
        )
        if proc.returncode != 0:
            err = ValueError(
                "PDF 轉檔失敗：" + proc.stderr.decode("utf-8", errors="replace")[:200]
            )
            err.en = (
                "The PDF conversion failed: "
                + proc.stderr.decode("utf-8", errors="replace")[:200]
            )
            raise err

        out: List[Dict[str, Any]] = []
        total_bytes = 0
        for idx, png in enumerate(sorted(workdir.glob("page-*.png")), start=1):
            data = png.read_bytes()
            if not data:
                continue
            if len(data) > MAX_PNG_BYTES:
                err = ValueError("PDF 轉檔後的圖片超過大小上限")
                err.en = "The image of the converted PDF is over the size limit"
                raise err
            width, height = _png_size(data)
            if width * height > MAX_RENDER_PIXELS:
                err = ValueError("PDF 轉檔後的圖片像素超過上限")
                err.en = (
                    "The pixel count of the converted PDF is over the limit"
                )
                raise err
            total_bytes += len(data)
            if total_bytes > MAX_TOTAL_PNG_BYTES:
                err = ValueError("PDF 轉檔後的圖片總大小超過上限")
                err.en = (
                    "The total size of the converted PDF images is over the limit"
                )
                raise err
            out.append({
                "page": idx,
                "data_url": "data:image/png;base64," + base64.b64encode(data).decode("ascii"),
                "width": width,
                "height": height,
                "mime": "image/png",
            })
        if not out:
            err = ValueError("PDF 沒有可轉換的頁面")
            err.en = "The PDF has no page that can be converted"
            raise err
        return out
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _png_size(data: bytes) -> tuple:
    """Read the width and the height out of the header of the PNG (IHDR)."""
    if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
        return (0, 0)
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    return (width, height)
