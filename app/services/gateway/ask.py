"""`ask_user`: a tool whose result comes from the human.

The model ends a turn with a clarifying question and a few options; the SPA
renders chips plus an "or type your own" field; what the user picks becomes
the next user turn.

WHY IT IS DIFFERENT FROM THE OTHER TWO TOOLS
--------------------------------------------
`web_search` and the document builder are SERVER-executed: the gateway runs
them and feeds the result back into the same turn. `ask_user` is
CLIENT-rendered and TERMINAL. It ends the turn, the lease is released, and
nothing happens until a human clicks.

That makes it cheaper, not more expensive -- no second generation, no held
slot, no disturbance to the admission arithmetic that design/13 section 4
derives. The accurate description is a CLIENT-RENDERED TERMINAL TOOL: the
gateway parses the block out of the stream and ends the turn; the browser
renders it and starts the next one.

NOT A COMMAND, and the word is avoided deliberately. There is no invocable
object here -- this module is a regex, a validator and three pure functions.
design/08_course-mapping.md section "what is not in the code" already had to
retract exactly this claim once ("admission is a lease, not a Command"), and
re-introducing it in a new file is the most expensive kind of wrong comment
in a course graded on pattern fidelity. A missing pattern name costs less
than a wrong one.

It also means this ships WITHOUT native tool calling. The transport already
carries typed events and StreamSplitter already withholds fenced blocks, so
an ```ask block is a second user of a mechanism that is already written and
tested.

OVER-ASKING IS THE FAILURE MODE
-------------------------------
A 14B model handed "you may ask a clarifying question" will turn every turn
into a questionnaire. This is the same failure the artifact gate exists to
prevent, and the same answer applies: INSTRUCTING THE MODEL IS NOT
ENFORCEMENT. The prompt asks for restraint; this module imposes it.

  * one question per turn, hard -- the first valid block wins and the rest
    are discarded
  * never on a turn that produced a file, and never when the user attached
    something (they supplied the material; asking them to clarify it is
    answering a question they did not ask)
  * a malformed block is dropped silently, never shown. The answer the model
    already streamed stands on its own; a question is an enhancement, and an
    enhancement never becomes a reason to fail.

Everything here is bounded, because it all arrives from a model that is
repeating text from somewhere -- a web page, an uploaded PDF -- that nobody
in this system wrote.
"""
import json
import re
from typing import List, Optional

# Bounds. Each one is a thing a prompt-injected model will try to exceed.
MAX_QUESTION_CHARS = 300
MAX_OPTION_CHARS = 80
MAX_OPTIONS = 5
MIN_OPTIONS = 2

# The block, as the model is told to write it. Non-greedy body so the FIRST
# complete block wins -- see the one-per-turn rule above.
_BLOCK = re.compile(r"(?:^|\n)[ \t]*```[ \t]*ask[ \t]*\n(.*?)\n[ \t]*```[ \t]*(?:\n|$)",
                    re.S)


def instructions() -> str:
    """The prompt rules. Lives in AGENT_PROMPT, so it is a constant prefix.

    Deliberately phrased around when NOT to ask. A capability described
    neutrally gets used at every opportunity; the useful half of this text
    is the half that says "answer instead".

    Concatenated rather than .format()ed: the text contains a JSON example,
    and str.format reads its braces as fields.
    """
    return (
        "When a request is genuinely ambiguous and the ambiguity changes your "
        "answer, you may end your reply with ONE question block:\n"
        "```ask\n"
        '{"question": "...", "options": ["...", "..."], "allow_text": true}\n'
        "```\n"
        "Rules. Ask at most once per reply, and only as the very last thing "
        "you write. Give " + str(MIN_OPTIONS) + " to " + str(MAX_OPTIONS) +
        " short, concrete options that differ in "
        "a way that matters. Prefer stating an assumption and answering over "
        "asking: if the request is actionable, act on it and say what you "
        "assumed. Never ask when the user has attached a file, and never ask "
        "a question whose answer you could look up or reasonably guess. Write "
        "nothing after the block."
    )


def eligible(wants_file: bool, has_files: bool) -> bool:
    """Whether a question may be shown at all on this turn.

    Checked on the server, after generation. The model is told these rules
    and will still break them, which is the entire point of having them
    here as well."""
    return not wants_file and not has_files


def _clean(value: object, limit: int) -> str:
    """A model-supplied string, bounded and flattened to one line."""
    if not isinstance(value, str):
        return ""
    # Newlines would let one option render as several lines in a chip, which
    # is a layout bug a model can cause on purpose.
    return " ".join(value.split())[:limit].strip()


def parse(block: str) -> Optional[dict]:
    """One block body -> a validated question, or None.

    None for anything that is not exactly right. There is no partial
    acceptance: half a question is worse than no question, because the user
    is asked to choose between options that may not be the real ones.
    """
    try:
        raw = json.loads(block)
    except (ValueError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None

    question = _clean(raw.get("question"), MAX_QUESTION_CHARS)
    if not question:
        return None

    options: List[str] = []
    seen = set()
    for item in raw.get("options") or []:
        text = _clean(item, MAX_OPTION_CHARS)
        if not text:
            continue
        key = text.lower()
        # Two chips reading the same thing is a choice that is not a choice.
        if key in seen:
            continue
        seen.add(key)
        options.append(text)
        if len(options) == MAX_OPTIONS:
            break
    if len(options) < MIN_OPTIONS:
        # One option is not a question, it is a prompt to agree.
        return None

    # Default TRUE. If the model forgets the field, the user keeps the escape
    # hatch rather than being trapped in someone else's multiple choice.
    allow_text = raw.get("allow_text", True)
    return {
        "question": question,
        "options": options,
        "allow_text": bool(allow_text) if isinstance(allow_text, bool) else True,
    }


def extract(full: str) -> Optional[dict]:
    """The first valid question in a complete answer, or None.

    `full` is StreamSplitter.full -- the whole answer including the fences
    the user never saw. Scanning for the FIRST valid block is the one
    question per turn cap: later blocks are not errors to report, they are
    just not rendered.
    """
    for match in _BLOCK.finditer(full or ""):
        parsed = parse(match.group(1).strip())
        if parsed:
            return parsed
    return None


def strip(full: str) -> str:
    """`full` with every ask block removed.

    The visible answer never contained these -- StreamSplitter withheld them
    live, so on the ordinary path there is nothing here to remove.

    THE CALLER IS THE ERROR PATH, which is the only place the raw answer is
    handed to anyone. When artifact collection degrades, stream_epilogue
    returns StreamSplitter.full as `source` so the user does not lose the
    work -- and `full` is the unfiltered text, fences included. Without this
    the one turn that both asked a question and failed to build its file
    would print the ask block's JSON into the transcript.

    The docstring used to claim this guarded stored history and "the copy
    synced to the account". It never did: the server does not store
    assistant text at all -- the browser PUTs the ChatSession it already
    holds, which was assembled from the FILTERED stream.
    """
    return _BLOCK.sub("\n", full or "").strip()
