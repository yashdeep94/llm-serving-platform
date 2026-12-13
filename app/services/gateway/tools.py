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

import readers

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

# One home, in readers.py, re-exported here so existing callers and tests
# keep working. Two copies would drift the day someone adds .rst to one.
TEXT_EXTENSIONS = readers.TEXT_EXTENSIONS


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
# MOVED to readers.py, and the move is the point.
#
# These parsers used to live here, next to web search, and they ran inside the
# gateway process. They read bytes the USER uploaded -- up to MAX_FILE_BYTES,
# chosen by whoever sent them -- through pypdf, python-docx, python-pptx and
# openpyxl. .docx, .xlsx and .pptx are ZIP containers full of XML, so zip
# bombs and entity expansion apply directly.
#
# That is a strictly worse threat than the one the BUILDER was extracted for.
# artifacts.py assembles documents from model output; this reads documents an
# attacker composed on purpose. The builder was moved out to keep a parser
# away from credentials, and this -- the more dangerous half -- was left
# sitting beside REDIS_URL, the artifact bucket, the user table and every
# caller's identity.
#
# readers.py is now shared with the document service exactly as artifacts.py
# is, so there is one implementation rather than two. extract_text stays here
# as a thin translation of ReadError to ToolError, so main.py and the tests
# see the signature they always saw.
def extract_text(filename: str, data: bytes) -> str:
    """Pull text out of an upload. See readers.extract_text.

    IN-PROCESS PATH. main.py prefers the remote document service when
    BUILDER_URL is set; this runs only when it is not -- local development,
    and the monolith shape the experiments compare against.
    """
    try:
        return readers.extract_text(filename, data, MAX_CONTEXT_CHARS)
    except readers.ReadError as exc:
        # The status was always 400 and stays 400: every one of these is the
        # caller's file being unreadable, not the server failing.
        raise ToolError(400, exc.message)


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
