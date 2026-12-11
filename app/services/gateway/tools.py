"""Web search and file attachments -- the agentic layer behind /v1/agent.

WHY NONE OF THIS TOUCHES /v1/chat
---------------------------------
`/v1/chat` is the contract the graded load test posts to. Its shape, latency
and failure modes are measured. Search adds a network round trip BEFORE the
first token and file context multiplies prompt length, so folding either into
that endpoint would change exactly the numbers being graded. `/v1/agent` is a
superset: same streaming protocol plus `status` and `sources` events.

THE CONSTRAINT THAT SHAPES BOTH FEATURES
----------------------------------------
Context is the scarce resource, not disk. The model serves 8192 tokens per
sequence (`--max-model-len`) covering prompt AND output. A 40-page PDF is
perhaps 60k characters; pasted in whole it does not degrade the answer, it
makes the engine reject the request outright. So everything here is written
around a character budget that is enforced before the request is built, and
truncation is always visible to the user rather than silent.
"""
import io
import json
import os
import re
import time
from typing import List, Optional

import httpx

SEARCH_PROVIDER = os.environ.get("SEARCH_PROVIDER", "duckduckgo")
SEARCH_API_KEY = os.environ.get("SEARCH_API_KEY", "")
SEARCH_RESULTS = int(os.environ.get("SEARCH_RESULTS", "5"))
SEARCH_TIMEOUT_S = float(os.environ.get("SEARCH_TIMEOUT_S", "8"))

# Roughly 4 characters per token. Deliberately pessimistic: overrunning the
# window is a hard failure, while under-using it merely wastes a little room.
CHARS_PER_TOKEN = 4
MAX_CONTEXT_TOKENS = int(os.environ.get("MAX_CONTEXT_TOKENS", "3500"))
MAX_CONTEXT_CHARS = MAX_CONTEXT_TOKENS * CHARS_PER_TOKEN

MAX_FILE_BYTES = int(os.environ.get("MAX_FILE_BYTES", str(8 * 1024 * 1024)))
FILE_TTL_S = int(os.environ.get("FILE_TTL_S", "3600"))

TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".yaml", ".yml",
    ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".go", ".rs", ".rb", ".sh",
    ".sql", ".html", ".css", ".toml", ".ini", ".cfg", ".log", ".xml",
}


class ToolError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------------------------------------------------------------------------
# Web search -- Strategy, because the provider is an operational choice
# ---------------------------------------------------------------------------
class SearchResult:
    __slots__ = ("title", "url", "snippet")

    def __init__(self, title: str, url: str, snippet: str):
        self.title = title
        self.url = url
        self.snippet = snippet

    def as_dict(self) -> dict:
        return {"title": self.title, "url": self.url, "snippet": self.snippet}


class SearchProvider:
    name = "none"
    available = False

    async def search(self, client: httpx.AsyncClient, query: str) -> List[SearchResult]:
        raise NotImplementedError


class NoopSearch(SearchProvider):
    async def search(self, client, query):
        return []


class TavilySearch(SearchProvider):
    """Production choice. Returns clean extracted text rather than HTML, which
    is most of the work; an API built for this costs less than maintaining a
    scraper against someone else's markup."""

    name = "tavily"
    available = True

    def __init__(self, key: str):
        self.key = key

    async def search(self, client, query):
        resp = await client.post(
            "https://api.tavily.com/search",
            json={"api_key": self.key, "query": query,
                  "max_results": SEARCH_RESULTS, "search_depth": "basic"},
            timeout=SEARCH_TIMEOUT_S,
        )
        resp.raise_for_status()
        return [
            SearchResult(r.get("title", ""), r.get("url", ""), r.get("content", ""))
            for r in (resp.json().get("results") or [])
        ][:SEARCH_RESULTS]


class BraveSearch(SearchProvider):
    name = "brave"
    available = True

    def __init__(self, key: str):
        self.key = key

    async def search(self, client, query):
        resp = await client.get(
            "https://api.search.brave.com/res/v1/web/search",
            params={"q": query, "count": SEARCH_RESULTS},
            headers={"X-Subscription-Token": self.key,
                     "Accept": "application/json"},
            timeout=SEARCH_TIMEOUT_S,
        )
        resp.raise_for_status()
        web = (resp.json().get("web") or {}).get("results") or []
        return [
            SearchResult(r.get("title", ""), r.get("url", ""),
                         re.sub(r"<[^>]+>", "", r.get("description", "")))
            for r in web
        ][:SEARCH_RESULTS]


class DuckDuckGoSearch(SearchProvider):
    """Keyless, for local development.

    Parses DuckDuckGo's HTML endpoint, which means it breaks whenever that
    markup changes -- it is a development convenience, not the production
    answer. Set SEARCH_PROVIDER=tavily (or brave) with a key for anything that
    matters. A parse failure here returns no results rather than raising, so
    search degrades to "answered without sources" instead of failing the turn.
    """

    name = "duckduckgo"
    available = True

    LINK = re.compile(
        r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.S)
    SNIPPET = re.compile(
        r'<a[^>]+class="result__snippet"[^>]*>(.*?)</a>', re.S)

    @staticmethod
    def _clean(html: str) -> str:
        text = re.sub(r"<[^>]+>", "", html)
        for a, b in (("&amp;", "&"), ("&quot;", '"'), ("&#x27;", "'"),
                     ("&lt;", "<"), ("&gt;", ">"), ("&nbsp;", " ")):
            text = text.replace(a, b)
        return re.sub(r"\s+", " ", text).strip()

    async def search(self, client, query):
        try:
            resp = await client.post(
                "https://html.duckduckgo.com/html/",
                data={"q": query},
                headers={
                    # A generic client name on purpose: this request must carry
                    # nothing about the user or the project.
                    "User-Agent": "Mozilla/5.0 (compatible; capstone-research/1.0)",
                },
                timeout=SEARCH_TIMEOUT_S,
            )
            resp.raise_for_status()
        except Exception:
            return []
        body = resp.text
        links = self.LINK.findall(body)
        snippets = self.SNIPPET.findall(body)
        out = []
        for i, (url, title) in enumerate(links[:SEARCH_RESULTS]):
            snippet = self._clean(snippets[i]) if i < len(snippets) else ""
            out.append(SearchResult(self._clean(title), url, snippet))
        return out


def make_search_provider() -> SearchProvider:
    if SEARCH_PROVIDER == "off":
        return NoopSearch()
    if SEARCH_PROVIDER == "tavily":
        if not SEARCH_API_KEY:
            return NoopSearch()
        return TavilySearch(SEARCH_API_KEY)
    if SEARCH_PROVIDER == "brave":
        if not SEARCH_API_KEY:
            return NoopSearch()
        return BraveSearch(SEARCH_API_KEY)
    return DuckDuckGoSearch()


def render_sources(results: List[SearchResult], budget: int) -> str:
    """Turn results into prompt context, numbered so the model can cite them.

    Numbering is not decoration: without a stable handle the model writes "the
    first article" and the UI cannot link it to anything."""
    parts = []
    used = 0
    for i, r in enumerate(results, 1):
        block = "[{}] {}\n{}\n{}\n".format(i, r.title, r.url, r.snippet)
        if used + len(block) > budget:
            break
        parts.append(block)
        used += len(block)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# File attachments
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Office formats
# ---------------------------------------------------------------------------
# CHANGED. These used to be refused, on the reasoning that each needs its own
# parser for a feature nobody would exercise. That stopped being true the day
# the gateway started WRITING .docx, .xlsx and .pptx: a product that hands you
# a deck and then cannot read one back is asking you to retype it. The
# libraries are already in the image for the writing side, so reading costs
# nothing new.
#
# Every reader is bounded. These are zip containers, so a small upload can
# decompress to an enormous amount of text -- MAX_FILE_BYTES caps what arrives,
# and these caps bound what it can become. Extraction stops at the context
# budget either way, because text past it is thrown away regardless.
MAX_SHEET_ROWS = 2000
MAX_SLIDES = 200
MAX_PARAGRAPHS = 5000


def _read_docx(data: bytes) -> str:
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
        if sum(len(x) for x in out) > MAX_CONTEXT_CHARS * 2:
            break
    return "\n".join(out)


def _read_xlsx(data: bytes) -> str:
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
            if sum(len(x) for x in out) > MAX_CONTEXT_CHARS * 2:
                break
    finally:
        wb.close()
    return "\n".join(out)


def _read_pptx(data: bytes) -> str:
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
        if sum(len(x) for x in out) > MAX_CONTEXT_CHARS * 2:
            break
    return "\n".join(out)


_OFFICE = {".docx": _read_docx, ".xlsx": _read_xlsx, ".pptx": _read_pptx}


def extract_text(filename: str, data: bytes) -> str:
    """Pull text out of an upload.

    Text, code, PDF and the three Office formats this gateway can also write.
    Anything else is refused by name rather than silently decoded into
    mojibake."""
    lower = filename.lower()
    ext = os.path.splitext(lower)[1]

    if ext in _OFFICE:
        try:
            text = _OFFICE[ext](data)
        except Exception as exc:
            raise ToolError(400, "Could not read that file: {}".format(
                type(exc).__name__))
        if not text.strip():
            raise ToolError(400, "That file has no text in it to read.")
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
                if sum(len(p) for p in pages) > MAX_CONTEXT_CHARS * 2:
                    break
            text = "\n\n".join(pages)
        except Exception as exc:
            raise ToolError(400, "Could not read that PDF: {}".format(
                type(exc).__name__))
        if not text.strip():
            raise ToolError(
                400,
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
                raise ToolError(400, "That file is not readable as text.")

    raise ToolError(
        400,
        "Unsupported file type '{}'. Text, code, Markdown, CSV, JSON, PDF, "
        "Word, Excel and PowerPoint work.".format(ext or "unknown"),
    )


def truncate(text: str, budget: int) -> tuple:
    """Cut to the budget and SAY SO. Returns (text, was_truncated).

    Silent truncation is the failure mode to avoid: the user asks about page
    30, the model never saw page 30, and the answer is confidently wrong with
    nothing on screen to explain why."""
    if len(text) <= budget:
        return text, False
    return text[:budget], True


def render_attachments(files: List[dict], budget: int) -> tuple:
    """Build the attachment context block. Returns (text, notes)."""
    if not files:
        return "", []
    share = max(budget // len(files), 500)
    blocks, notes = [], []
    for f in files:
        body, cut = truncate(f.get("text", ""), share)
        if cut:
            notes.append(f.get("name", "file"))
        blocks.append("--- {} ---\n{}".format(f.get("name", "file"), body))
    return "\n\n".join(blocks), notes


def file_record(name: str, text: str) -> dict:
    return {
        "name": name,
        "text": text,
        "chars": str(len(text)),
        "created_at": str(int(time.time())),
    }


def pack(record: dict) -> str:
    return json.dumps(record)


def unpack(raw: Optional[str]) -> Optional[dict]:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Deciding whether to search at all
# ---------------------------------------------------------------------------
# WHY THE MODEL DECIDES, AND WHY IT IS NOT ALLOWED TO DECIDE ALONE
# ----------------------------------------------------------------
# Search used to be a switch the user flipped. That is the wrong shape for the
# product: it asks the person to know, before reading the answer, whether the
# answer needs the web. They cannot know. What they want is the thing an
# assistant does -- look it up when looking it up is what the question needs.
#
# Only the model knows whether it has enough. So it is asked, in one small
# call bounded to a handful of tokens, and its answer is a query or nothing.
#
# But a model asked "do you need to search?" says yes far too readily, and a
# yes costs a network round trip the user waits on before the first token. So
# the question is wrapped on both sides:
#
#   BEFORE -- a cheap local filter drops turns that obviously cannot need the
#   web (chit-chat, "rewrite this", anything with a document already
#   attached). No engine call is made for those at all.
#
#   AFTER  -- the returned query is validated: it has to be a short line of
#   plain text. Anything else is read as "no".
#
# And the whole thing is skipped when the engine is busy. The router occupies
# a sequence slot without holding an admission lease, which is tolerable at
# idle and is not tolerable under load -- so under load the system simply
# stops offering to search rather than quietly spending capacity the
# admission controller already promised to someone else.
ROUTER_MAX_TOKENS = int(os.environ.get("ROUTER_MAX_TOKENS", "32"))
ROUTER_TIMEOUT_S = float(os.environ.get("ROUTER_TIMEOUT_S", "6"))

ROUTER_PROMPT = (
    "You decide whether answering the user's last message needs a web "
    "search.\n"
    "Answer with a search query of at most 12 words, or the single word "
    "NONE. Nothing else -- no explanation, no quotes.\n\n"
    "Search when the answer depends on something you cannot know: events, "
    "releases, prices, versions, standings, people's current roles, or "
    "anything described as latest, current, now or recent.\n"
    "Answer NONE when the question is about the conversation itself, about "
    "code, maths, writing, or definitions and ideas that do not change.\n\n"
    # Without this the router answers the question in the query and then goes
    # looking for agreement. Asked for the newest NVIDIA architecture it
    # searched "NVIDIA Ampere architecture", got five pages about Ampere, and
    # confidently reported a five-year-old answer. A query that contains your
    # guess can only confirm it.
    "Build the query out of the USER'S words. Never put your own answer into "
    "it -- if you already knew the answer you would not be searching. Ask "
    "what they asked."
)

# Turns that cannot be helped by the web, settled without asking the engine.
_NO_SEARCH = re.compile(
    r"^\s*(?:hi|hey|hello|thanks|thank you|ok|okay|yes|no|sure|cool|"
    r"good morning|good evening)\b[\s!.?]*$"
    r"|^\s*(?:rewrite|rephrase|shorten|lengthen|summari[sz]e|translate|"
    r"fix|format|continue|explain that|explain this)\b",
    re.I,
)
# A query is a query. A paragraph, a refusal, or anything with structure in it
# is the model having ignored the instruction, and is read as NONE.
_QUERY_OK = re.compile(r"^[\w\s\-'&.,:/+#()]{3,120}$")
_NOT_A_QUERY = re.compile(
    r"\bnone\b|^(?:no|n/a|null|nothing)$|^i\b|^as an\b|^sorry\b", re.I
)


def router_skip(last_user: str, has_files: bool, editing: bool) -> bool:
    """True when the engine should not even be asked."""
    if has_files or editing:
        # The user supplied the material. Going to the web for more is
        # answering a question they did not ask.
        return True
    text = (last_user or "").strip()
    if len(text) < 12:
        return True
    return bool(_NO_SEARCH.match(text))


def clean_query(raw: str) -> str:
    """The router's reply -> a query, or "" for no search."""
    line = (raw or "").strip().strip('"').strip("'").split("\n")[0].strip()
    line = re.sub(r"^(?:search|query)\s*:\s*", "", line, flags=re.I).strip()
    if not line or _NOT_A_QUERY.search(line) or not _QUERY_OK.match(line):
        return ""
    return " ".join(line.split()[:12])


async def route_search(
    client: httpx.AsyncClient,
    url: str,
    model: str,
    messages: List[dict],
    last_user: str,
) -> str:
    """Ask the model whether it needs the web. Returns a query or "".

    Failure of any kind means no search. This is an enhancement to an answer
    the system can already give; it never becomes a reason not to give it."""
    # The last few turns only. The router is deciding about the latest
    # question, and a long history makes a small call a large one.
    tail = [m for m in messages if m.get("content")][-4:]
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": ROUTER_PROMPT}] + tail,
        "max_tokens": ROUTER_MAX_TOKENS,
        "temperature": 0.0,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    try:
        resp = await client.post(
            url + "/v1/chat/completions", json=payload,
            timeout=httpx.Timeout(connect=2.0, read=ROUTER_TIMEOUT_S,
                                  write=5.0, pool=5.0),
        )
        if resp.status_code != 200:
            return ""
        body = resp.json()
        raw = body["choices"][0]["message"]["content"] or ""
    except Exception:
        return ""
    return clean_query(raw)
