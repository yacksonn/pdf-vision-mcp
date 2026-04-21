# PDF Vision MCP

A tiny MCP server that lets Claude Desktop "see" PDF pages directly — including **handwritten** ones — using its native vision instead of relying on text extraction.

## How it works

The server exposes one tool: `read_pdf`. When Claude calls it, the server rasterizes the requested pages to PNG and returns them as image content blocks. Claude then OCRs / interprets them with its own vision pipeline. No server-side OCR, no text parsing — the server is a dumb pipe.

This is the reliable path because `ImageContent` with `image/png` is universally supported by Claude Desktop, unlike passing raw PDF bytes (which may or may not be handled as a document attachment depending on the client version).

## Setup

### 1. Install poppler (required by pdf2image)

**macOS:**
```bash
brew install poppler
```

**Linux (Debian/Ubuntu):**
```bash
sudo apt install poppler-utils
```

**Windows:** download poppler binaries and add the `bin/` directory to PATH. (macOS/Linux strongly recommended.)

### 2. Install Python deps

From this directory:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. Register with Claude Desktop

Edit `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) or the equivalent on your OS, and add:

```json
{
  "mcpServers": {
    "pdf-vision": {
      "command": "/ABSOLUTE/PATH/TO/pdf-vision-mcp/.venv/bin/python",
      "args": ["/ABSOLUTE/PATH/TO/pdf-vision-mcp/server.py"],
      "env": {
        "PDF_MCP_ALLOWED_ROOTS": "/Users/YOU/Documents:/Users/YOU/Downloads"
      }
    }
  }
}
```

Replace the paths with your actual absolute paths. The `PDF_MCP_ALLOWED_ROOTS` env var is colon-separated — the server will refuse to read files outside these directories. If you omit it, it defaults to `~/Documents`.

Restart Claude Desktop. You should see `pdf-vision` in the MCP tools list.

## Usage

Just ask in chat:

> Read ~/Documents/notes/handwritten-lecture.pdf and summarize page 3.

Claude will call `read_pdf` under the hood. For larger PDFs, you can guide it:

> Use the pdf-vision tool to load pages 10-30 of ~/Documents/book.pdf at 200 DPI.

### Tool parameters

- `file_path` (required): absolute path to the PDF, inside an allowed root
- `pages` (default `"all"`): e.g. `"1"`, `"1-10"`, `"1-3,7,10-12"`
- `dpi` (default `150`): `72–300`. Use `200–300` for faint/dense handwriting, `100` for clean printed text to save context

### Limits

- **100 pages per call** (hard cap). For bigger docs, batch: `pages="1-100"`, then `"101-200"`, etc.
- At 150 DPI each page is roughly 200–500 KB as PNG. Very large batches may hit context limits; drop DPI or page count if so.

## Failure modes it handles

- Missing poppler → clear install hint
- Encrypted / password-protected PDFs → readable error
- Corrupted pages → skips the bad page, continues the batch, reports failures at the end
- Paths outside allowed roots → refused with the list of allowed roots
- Non-PDF files, relative paths, missing files → rejected with a specific reason

## What it does not do

- No text extraction (`pdf-parse` / `pypdf` style) — that's Claude's job via vision
- No merging, splitting, editing, or form-filling
- No server-side OCR (Tesseract etc.) — Claude's vision is the OCR
