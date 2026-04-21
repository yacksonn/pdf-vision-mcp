"""
PDF Vision MCP Server

Exposes a `read_pdf` tool that rasterizes PDF pages to PNG and returns them
to Claude as image content blocks, so Claude can use its native vision to
OCR handwriting, read diagrams, and interpret scanned documents.

The server does NO text extraction or OCR itself — it's a dumb pipe that
hands Claude the rendered pages. Claude does the interpretation.
"""

import base64
import io
import os
import re
from pathlib import Path
from typing import Optional

from mcp.server.fastmcp import FastMCP
from mcp.types import ImageContent, TextContent

try:
    from pdf2image import convert_from_path
    from pdf2image.exceptions import (
        PDFInfoNotInstalledError,
        PDFPageCountError,
        PDFSyntaxError,
    )
except ImportError as e:
    raise SystemExit(
        "Missing dependency: pdf2image. Install with `pip install pdf2image`, "
        "and make sure poppler is installed on your system "
        "(`brew install poppler` on macOS, `apt install poppler-utils` on Linux)."
    ) from e


# ---------- Configuration ----------

# Directories the server is allowed to read from. Override via env var.
# Defaults to ~/Documents for a reasonable sandbox.
ALLOWED_ROOTS_ENV = os.environ.get("PDF_MCP_ALLOWED_ROOTS", "")
if ALLOWED_ROOTS_ENV:
    ALLOWED_ROOTS = [Path(p).expanduser().resolve() for p in ALLOWED_ROOTS_ENV.split(":")]
else:
    ALLOWED_ROOTS = [Path.home() / "Documents"]

# Hard safety cap on pages per request to avoid blowing up context or memory.
MAX_PAGES_PER_REQUEST = 100

# Default rasterization DPI. 150 is a good balance for handwriting legibility
# without bloating payload size. 100 works for clean printed text.
DEFAULT_DPI = 150
MIN_DPI = 72
MAX_DPI = 300


# ---------- Server ----------

mcp = FastMCP("pdf-vision")


def _is_path_allowed(path: Path) -> bool:
    """Check that `path` lives inside one of the allowed root directories."""
    try:
        resolved = path.resolve(strict=True)
    except (FileNotFoundError, RuntimeError):
        return False
    return any(
        str(resolved).startswith(str(root) + os.sep) or resolved == root
        for root in ALLOWED_ROOTS
    )


def _parse_page_range(spec: str, total_pages: int) -> list[int]:
    """
    Parse a page-range spec like '1-5', '3', '1-3,7,10-12' into a sorted
    list of 1-indexed page numbers, clamped to [1, total_pages].
    """
    spec = spec.strip()
    if not spec or spec.lower() == "all":
        return list(range(1, total_pages + 1))

    pages: set[int] = set()
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if re.fullmatch(r"\d+", chunk):
            pages.add(int(chunk))
        elif m := re.fullmatch(r"(\d+)\s*-\s*(\d+)", chunk):
            start, end = int(m.group(1)), int(m.group(2))
            if start > end:
                start, end = end, start
            pages.update(range(start, end + 1))
        else:
            raise ValueError(
                f"Invalid page range segment: {chunk!r}. "
                "Use formats like '1', '1-5', or '1-3,7,10-12'."
            )

    # Clamp to document bounds
    pages = {p for p in pages if 1 <= p <= total_pages}
    return sorted(pages)


@mcp.tool()
def read_pdf(
    file_path: str,
    pages: str = "all",
    dpi: int = MAX_DPI,
) -> list:
    """
    Load a PDF and return its pages as images so Claude can see them directly
    (for OCR, handwriting recognition, diagrams, layout, etc.).

    Args:
        file_path: Absolute path to the PDF. Must be inside an allowed root
            (defaults to ~/Documents; configurable via PDF_MCP_ALLOWED_ROOTS env var).
        pages: Which pages to return. Examples: "all", "1", "1-10", "1-3,7,10-12".
            Defaults to "all". Capped at 100 pages per request.
        dpi: Rendering DPI. 100-300 allowed. Default 150. Use higher (200-300)
            for dense or faint handwriting; lower (100) for clean printed text
            to save context.

    Returns:
        A list of image content blocks, one per page, that Claude processes
        with native vision.
    """
    # --- Validate inputs ---
    if not isinstance(dpi, int) or dpi < MIN_DPI or dpi > MAX_DPI:
        raise ValueError(f"dpi must be an integer between {MIN_DPI} and {MAX_DPI}.")

    path = Path(file_path).expanduser()
    if not path.is_absolute():
        raise ValueError(f"file_path must be absolute, got: {file_path!r}")

    if not _is_path_allowed(path):
        allowed = ", ".join(str(r) for r in ALLOWED_ROOTS)
        raise ValueError(
            f"Access denied. Path must be inside an allowed root. "
            f"Allowed: {allowed}"
        )

    if path.suffix.lower() != ".pdf":
        raise ValueError(f"File must be a .pdf, got: {path.suffix!r}")

    if not path.is_file():
        raise ValueError(f"File not found: {path}")

    # --- Figure out how many pages the PDF has ---
    # pdf2image doesn't expose page count without rendering, so use a cheap
    # first-page probe to also surface poppler/encryption errors early.
    try:
        probe = convert_from_path(str(path), dpi=50, first_page=1, last_page=1)
        if not probe:
            raise ValueError("PDF appears to have no pages.")
    except PDFInfoNotInstalledError as e:
        raise RuntimeError(
            "poppler is not installed or not on PATH. "
            "Install with `brew install poppler` (macOS) or "
            "`apt install poppler-utils` (Linux)."
        ) from e
    except (PDFPageCountError, PDFSyntaxError) as e:
        raise ValueError(
            f"Could not read PDF (possibly corrupted, encrypted, or password-protected): {e}"
        ) from e

    # Get the real page count via pdfinfo (shipped with poppler)
    from pdf2image.pdf2image import pdfinfo_from_path
    try:
        info = pdfinfo_from_path(str(path))
        total_pages = int(info.get("Pages", 0))
    except Exception as e:
        raise RuntimeError(f"Could not read PDF metadata: {e}") from e

    if total_pages < 1:
        raise ValueError("PDF reports zero pages.")

    # --- Resolve which pages to render ---
    page_numbers = _parse_page_range(pages, total_pages)
    if not page_numbers:
        raise ValueError(
            f"No valid pages selected from spec {pages!r} (document has {total_pages} pages)."
        )

    if len(page_numbers) > MAX_PAGES_PER_REQUEST:
        raise ValueError(
            f"Requested {len(page_numbers)} pages, but the per-request cap is "
            f"{MAX_PAGES_PER_REQUEST}. Narrow the range (e.g. pages='1-{MAX_PAGES_PER_REQUEST}') "
            f"and call again for the next batch."
        )

    # --- Render page-by-page so one bad page doesn't kill the batch ---
    results: list = [
        TextContent(
            type="text",
            text=(
                f"Loaded {path.name}: rendering pages {page_numbers[0]}-"
                f"{page_numbers[-1]} ({len(page_numbers)} of {total_pages}) at {dpi} DPI."
            ),
        )
    ]

    failures: list[str] = []
    for page_num in page_numbers:
        try:
            imgs = convert_from_path(
                str(path),
                dpi=dpi,
                first_page=page_num,
                last_page=page_num,
                fmt="png",
            )
            if not imgs:
                failures.append(f"page {page_num}: no image returned")
                continue

            buf = io.BytesIO()
            imgs[0].save(buf, format="PNG", optimize=True)
            encoded = base64.standard_b64encode(buf.getvalue()).decode("ascii")

            results.append(
                ImageContent(
                    type="image",
                    data=encoded,
                    mimeType="image/png",
                )
            )
        except Exception as e:  # noqa: BLE001 — we want to survive any per-page failure
            failures.append(f"page {page_num}: {type(e).__name__}: {e}")

    if failures:
        results.append(
            TextContent(
                type="text",
                text="Some pages failed to render:\n" + "\n".join(f"  - {f}" for f in failures),
            )
        )

    return results


if __name__ == "__main__":
    mcp.run()
