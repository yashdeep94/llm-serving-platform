"""Reading text OUT of an upload -- the hostile-input half of the document work.

WHY THIS IS ITS OWN MODULE
--------------------------
These functions were part of tools.py, next to web search. They moved because
they now run in two places: here, and in the document service that the
gateway reaches over HTTP. Same reason artifacts.py is shared rather than
copied -- a second implementation of a parser is a second thing to keep
correct, and these are parsers whose correctness is a security property.

WHY THIS CODE IS THE MOST DANGEROUS IN THE PROJECT
--------------------------------------------------
artifacts.py builds documents from content the MODEL produced. This module
reads documents the USER uploaded, which is a materially worse threat:

    artifacts.py   model-generated, ~73 KB typical, bounded by what the
                   model will emit
    readers.py     attacker-controlled bytes, up to MAX_FILE_BYTES (8 MB),
                   chosen deliberately

and it reaches the same libraries -- pypdf, python-docx, python-pptx,
openpyxl -- which is where the CVEs live. .docx, .xlsx and .pptx are ZIP
containers full of XML, so the classic attacks apply directly: zip bombs,
entity expansion, quadratic blowup.

The bounds below are the first line of defence and they are not decorative.
MAX_FILE_BYTES caps what arrives; MAX_SHEET_ROWS, MAX_SLIDES and
MAX_PARAGRAPHS cap what it can BECOME after decompression, which is the part
an 8 MB limit does not constrain. Every reader also stops at twice the
context budget, because text past it is discarded anyway.

The second line of defence is not in this file: it is that this module runs
in the document service, in a container holding no credentials. See
services/builder/.

ReadError, NOT ToolError
------------------------
This module must import nothing from the gateway, or the document service
would have to carry the gateway's HTTP stack to read a .docx. tools.py
translates ReadError to ToolError at its boundary, so the gateway's public
behaviour is unchanged.
"""
import io
import os
from typing import List


class ReadError(Exception):
    """A file that cannot be read. Carries the user-facing sentence, because
    "Could not read that PDF: PdfReadError" is the only thing anyone can act
    on, and the caller should not have to reconstruct it."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".yaml", ".yml",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".go", ".rs", ".rb", ".sh",
    ".sql", ".html", ".css", ".toml", ".ini", ".cfg", ".log", ".xml",
}


MAX_SHEET_ROWS = 2000
MAX_SLIDES = 200
MAX_PARAGRAPHS = 5000


def _read_docx(data: bytes, max_context_chars: int = 14000) -> str:
    from docx import Document

    doc = Document(io.BytesIO(data))
    out: List[str] = []
    for para in doc.paragraphs[:MAX_PARAGRAPHS]:
        if para.text.strip():
            out.append(para.text)
    # Tables are content, not decoration: a runbook's timeouts usually live in
    # one, and dropping them loses the half of the document that matters.
    for table in doc.tables:
        for row in table.rows[:MAX_SHEET_ROWS]:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                out.append(" | ".join(cells))
        if sum(len(x) for x in out) > max_context_chars * 2:
            break
    return "\n".join(out)


def _read_xlsx(data: bytes, max_context_chars: int = 14000) -> str:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    out: List[str] = []
    try:
        for sheet in wb.worksheets:
            out.append("# " + str(sheet.title))
            for i, row in enumerate(sheet.iter_rows(values_only=True)):
                if i >= MAX_SHEET_ROWS:
                    out.append("... sheet truncated")
                    break
                cells = ["" if v is None else str(v) for v in row]
                if any(c.strip() for c in cells):
                    out.append(",".join(cells))
            if sum(len(x) for x in out) > max_context_chars * 2:
                break
    finally:
        wb.close()
    return "\n".join(out)


def _read_pptx(data: bytes, max_context_chars: int = 14000) -> str:
    from pptx import Presentation

    prs = Presentation(io.BytesIO(data))
    out: List[str] = []
    for n, slide in enumerate(prs.slides, 1):
        if n > MAX_SLIDES:
            break
        # Slide number first: "change slide 4" has to mean something.
        out.append("## Slide {}".format(n))
        for shape in slide.shapes:
            if shape.has_table:
                for row in shape.table.rows:
                    out.append(" | ".join(c.text.strip() for c in row.cells))
            elif shape.has_text_frame and shape.text_frame.text.strip():
                out.append(shape.text_frame.text)
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                out.append("Notes: " + notes)
        if sum(len(x) for x in out) > max_context_chars * 2:
            break
    return "\n".join(out)


_OFFICE = {".docx": _read_docx, ".xlsx": _read_xlsx, ".pptx": _read_pptx}


def extract_text(filename: str, data: bytes,
                 max_context_chars: int = 14000) -> str:
    """Pull text out of an upload.

    Text, code, PDF and the three Office formats this gateway can also write.
    Anything else is refused by name rather than silently decoded into
    mojibake."""
    lower = filename.lower()
    ext = os.path.splitext(lower)[1]

    if ext in _OFFICE:
        try:
            text = _OFFICE[ext](data, max_context_chars)
        except Exception as exc:
            raise ReadError("Could not read that file: {}".format(
                type(exc).__name__))
        if not text.strip():
            raise ReadError("That file has no text in it to read.")
        return text

    if ext == ".pdf":
        try:
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            pages = []
            for page in reader.pages:
                pages.append(page.extract_text() or "")
                # Stop early: pages past the context budget cannot be used, and
                # extracting a 400-page PDF to throw it away wastes the slot.
                if sum(len(p) for p in pages) > max_context_chars * 2:
                    break
            text = "\n\n".join(pages)
        except Exception as exc:
            raise ReadError("Could not read that PDF: {}".format(
                type(exc).__name__))
        if not text.strip():
            raise ReadError(
                "That PDF has no extractable text. Scanned pages need OCR, "
                "which this service does not do.",
            )
        return text

    if ext in TEXT_EXTENSIONS or not ext:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            try:
                return data.decode("latin-1")
            except Exception:
                raise ReadError("That file is not readable as text.")

    raise ReadError(
        "Unsupported file type '{}'. Text, code, Markdown, CSV, JSON, PDF, "
        "Word, Excel and PowerPoint work.".format(ext or "unknown"),
    )

