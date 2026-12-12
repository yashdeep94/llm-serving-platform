"""Native OpenAI-style tool calling, and the three things it costs.

WHAT THIS REPLACES
------------------
Today the two capabilities are gated in opposite ways and neither uses tool
calling:

  * web search IS the model's decision, but through a SIDE CALL --
    tools.route_search() asks a separate question with its own minimal
    prompt and searches whatever comes back.
  * document generation is NOT the model's decision at all.
    artifacts.wants_file() is a regex over the last user turn, and the model
    is only told the file protocol exists on turns that already matched.

Declaring both as tools is the industry-standard shape and is strictly more
expressive. It is also the most expensive item in design/15, and the cost is
not where people expect.

WHY IT IS OFF BY DEFAULT
------------------------
1. THE PARSER NAME IS NOT PINNED DOWN. vLLM needs
   `--enable-auto-tool-choice --tool-call-parser <name>`, and for this model
   the candidates disagree: vLLM's docs say `hermes` works for Qwen because
   the Qwen2.5 template carries Hermes-style tool use, the Qwen3 model card
   shows `qwen3_coder`, and a third-party wiki says `qwen3`. There is also
   an open vLLM issue reporting a JSONDecodeError out of the Hermes parser
   on Qwen3-32B. We additionally pass `--reasoning-parser qwen3`, and
   reasoning and tool parsers have collided before.

   None of that is answerable without the deployed engine. `vllm serve
   --help` on the pinned build lists what it actually supports, and that is
   a GPU away. So this ships verified against the mock and OFF, and is
   turned on by one environment variable once the engine confirms the name.

2. IT CHANGES THE ADMISSION ARITHMETIC. A tool-calling turn is two
   generations, not one. cdk/stack.py's synth assertion now takes
   `generations_per_turn`, and the numbers are in design/15 section 1: at
   g=2 the worst admitted request is 110.8s against a 120s ALB idle
   timeout, 9.2 seconds of margin. At g=3 -- two tool rounds, which is the
   expressiveness this feature is wanted FOR -- it is 166s and fails synth.
   Hence MAX_TOOL_ROUNDS.

3. IT OPENS AN EXFILTRATION CHANNEL THAT THE SIDE CALL CLOSES BY ACCIDENT.
   route_search() runs WITHOUT the system prompt, so the model picking a
   search query has never seen SAFETY_SECRET. Native tool calling puts that
   decision inside the main generation, where the secret is in context, and
   the argument goes to a third-party search API rather than to the user's
   screen. main.scan_outbound() is the defense: screen() takes it as a
   REQUIRED argument rather than looking it up, so this module cannot be
   wired in without one being supplied.

   THAT GUARANTEES THE CALL, NOT THE CHECK, and the gap is live in the
   default configuration. SAFETY_MODE defaults to "off" (main.py, and the
   cdk/stack.py DEFAULTS the deployment uses), which selects
   NoopSafetyFilter, whose inherited new_scan() returns the base OutputScan,
   whose feed() returns None for every input. So with NATIVE_TOOLS=on and
   SAFETY_MODE=off the argument is screened by a scanner that cannot refuse
   anything. The signature enforces that a function is supplied; nothing
   enforces that it is a scanner which actually scans. Turning NATIVE_TOOLS
   on for a demo without also setting SAFETY_MODE=input_output ships the
   exfiltration channel this section was written to close.
"""
import json
from typing import Callable, List, Optional

# One definition of the estimator's constant. tools.py does not import this
# module, so there is no cycle, and duplicating the number is how the two
# estimates drift apart.
from tools import CHARS_PER_TOKEN

# Hard cap on tool rounds per turn. NOT a prompt rule.
#
# A model told "call at most one tool" will call two, the same way a model
# told "ask at most one question" asks three -- which is why ask.py enforces
# its cap server-side too. Here the cap is also an admission-control
# constraint rather than a product preference: see point 2 above. Raising it
# requires raising generations_per_turn in cdk/stack.py, and that is
# designed to fail the synth.
MAX_TOOL_ROUNDS = 1


def schemas(include_file: bool, include_search: bool = True) -> List[dict]:
    """The tool declarations sent to the engine.

    `include_file` exists because the document tool is the expensive one to
    declare -- it carries a content parameter whose description has to
    explain the format -- and because a model that can see it will reach for
    it. Today artifacts.wants_file() decides that with a regex BEFORE the
    model is told the protocol exists. Declaring the tool only on turns that
    could plausibly want it keeps that gate while moving the final decision
    to the model, which is the actual point of the change.

    `include_search` closes two separate holes, both of which cost a whole
    extra generation to produce nothing:

      * NO PROVIDER. make_search_provider() returns NoopSearch when
        SEARCH_PROVIDER is off or the API key is missing, and run_tool then
        answers "No results." Declaring a tool that cannot work invites the
        model to spend the second generation -- the two-generations-per-turn
        cost this module's header calls the feature's real price -- to be
        told nothing came back.

      * THE USER SAID NO. req.web_search=False is an explicit instruction
        from the UI toggle. It used to gate only the side-call router, so
        with NATIVE_TOOLS=on the tool was still declared and the model could
        still reach a third party with it. An ignored opt-out is worse than
        a missing feature, and worse still on a path that leaves the
        platform.

    Both are decided by the caller, which is the only place that knows
    either fact.
    """
    tools = []
    if include_search:
        tools.append(
        {
            "type": "function",
            "function": {
                "name": "web_search",
                "description": (
                    "Search the web for current information. Use only when "
                    "the answer depends on facts you do not have, or that "
                    "may have changed. Do not use it for definitions, "
                    "reasoning, or anything already in the conversation."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": (
                                "A short keyword query, not a sentence. "
                                "Under twelve words."
                            ),
                        }
                    },
                    "required": ["query"],
                },
            },
        })
    if include_file:
        tools.append({
            "type": "function",
            "function": {
                "name": "generate_file",
                "description": (
                    "Produce a downloadable document. Use ONLY when the user "
                    "asked for a file, a document, a report or a "
                    "spreadsheet. Never offer one unprompted."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filename": {
                            "type": "string",
                            "description": "With extension, e.g. plan.docx",
                        },
                        "content": {
                            "type": "string",
                            "description": "The document body, in markdown.",
                        },
                    },
                    "required": ["filename", "content"],
                },
            },
        })
    return tools


# WHAT THE READER IS TOLD WHILE A TOOL RUNS.
#
# The router path announces its search before running it; the native path had
# no equivalent, so a model-initiated search was a silent pause -- thinking
# dots, then sources appearing with nothing to explain the gap. The gap is the
# WHOLE round trip: a search plus a second generation pass.
#
# A dict rather than an `if name == "web_search"` at the call site, because
# the useful property is that adding a tool here forces a decision about what
# the reader sees while it runs. A tool absent from this map announces
# nothing, which is right for one that returns instantly -- generate_file
# retrieves nothing and is already announced from the fence in the answer
# stream -- but it should be an omission someone chose.
#
# Values must be stages the SPA understands; see lib/stream.ts, which maps
# anything it does not recognise to null rather than showing a raw string.
STAGE_FOR_TOOL = {
    "web_search": "searching",
}


def schema_tokens(declared: Optional[List[dict]]) -> int:
    """Rough token cost of the tool declarations themselves.

    The schemas are serialised into the request alongside the prompt and are
    charged against the same context window, but they do NOT pass through
    main.prompt_reserve() -- that measures AGENT_PROMPT, and these live in
    payload["tools"]. Left unsubtracted they are a silent overdraft on the
    trim: ~115 tokens for web_search, ~233 with generate_file.

    Estimated from the serialised JSON for the same reason everything else
    here is -- the gateway has no tokenizer, and the engine's own template
    for tools is not knowable from this side. It is deliberately an
    OVER-estimate: json.dumps keeps the structural punctuation a template
    would drop, and spending a few tokens of headroom is the cheap error.
    """
    if not declared:
        return 0
    return len(json.dumps(declared)) // CHARS_PER_TOKEN


def collect(chunks: List[dict]) -> List[dict]:
    """Assemble streamed `delta.tool_calls` fragments into whole calls.

    Tool calls arrive the same way content does -- a piece at a time, with
    the arguments string split across chunks at arbitrary points. They are
    keyed by `index` rather than by order of arrival, because two calls in
    one response interleave.

    Returns [{"id", "name", "arguments"}] with arguments still a STRING.
    Parsing is separate so that a malformed argument blob is a dispatch
    failure rather than a stream failure.
    """
    byindex = {}
    for chunk in chunks:
        for call in chunk.get("tool_calls") or []:
            slot = byindex.setdefault(
                call.get("index", 0), {"id": "", "name": "", "arguments": ""})
            if call.get("id"):
                slot["id"] = call["id"]
            fn = call.get("function") or {}
            if fn.get("name"):
                slot["name"] = fn["name"]
            if fn.get("arguments"):
                slot["arguments"] += fn["arguments"]
    return [byindex[k] for k in sorted(byindex)]


def arguments_of(call: dict) -> Optional[dict]:
    """A call's arguments as a dict, or None if the model wrote nonsense.

    None is not an error to report to the user. A tool call that cannot be
    parsed is a tool that does not run; the model still has to answer, and
    an answer without the tool is worse rather than broken -- the same rule
    the search path already follows when a search fails.
    """
    try:
        parsed = json.loads(call.get("arguments") or "{}")
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def screen(calls: List[dict], scan_outbound: Callable[[str], Optional[str]]):
    """Split calls into (safe, blocked) by scanning their ARGUMENTS.

    THE NON-NEGOTIABLE STEP, and the reason this module cannot be wired in
    without it: `scan_outbound` is a required argument, not a module-level
    import, so there is no configuration in which this is skipped.

    Every string in every argument is scanned, at any depth, and the RAW
    argument blob is scanned too. Both passes are needed and neither is
    redundant:

      * The raw blob catches anything the parsed walk could structurally
        miss -- a secret in a KEY rather than a value, and a secret inside
        arguments that fail to parse at all.
      * The parsed walk catches what the raw blob cannot: JSON escaping can
        split a literal, so "BLUE\\u0046ALCON42" is invisible in the raw
        text and plain in the decoded value.

    This used to iterate `args.values()` and test `isinstance(value, str)`,
    which is top-level only. Harmless against today's two flat schemas, and
    silently open the moment a schema gains a nested parameter -- while the
    docstring claimed the coverage it did not have.

    A tool argument is model output heading somewhere other than the user's
    screen, and the scanner that watches the answer stream has never seen it.

    Blocked calls are dropped, not raised: the turn continues without that
    tool. Refusing the whole request would turn a contained leak attempt
    into a denial of service any user could trigger on themselves.
    """
    def walk(value) -> Optional[str]:
        """Depth-first over anything json.loads can produce."""
        if isinstance(value, str):
            return scan_outbound(value)
        if isinstance(value, dict):
            for key, inner in value.items():
                reason = scan_outbound(key) if isinstance(key, str) else None
                if reason:
                    return reason
                reason = walk(inner)
                if reason:
                    return reason
            return None
        if isinstance(value, (list, tuple)):
            for inner in value:
                reason = walk(inner)
                if reason:
                    return reason
        return None

    safe, blocked = [], []
    for call in calls:
        # Raw first, so it runs even when the blob does not parse.
        raw = call.get("arguments")
        reason = scan_outbound(raw) if isinstance(raw, str) else None

        args = arguments_of(call)
        if args is None:
            blocked.append((call, reason or "unparseable arguments"))
            continue
        if not reason:
            reason = walk(args)
        if reason:
            blocked.append((call, reason))
        else:
            safe.append(call)
    return safe, blocked


def result_message(call: dict, content: str) -> dict:
    """The `tool` role message carrying a result back to the engine."""
    return {
        "role": "tool",
        "tool_call_id": call.get("id") or call.get("name", ""),
        "content": content,
    }


def assistant_message(calls: List[dict]) -> dict:
    """The assistant turn that MADE the calls, replayed into the next pass.

    The engine needs its own tool_calls echoed back before the tool results,
    or the conversation has answers to questions nobody asked. Content is
    empty rather than absent: some templates render a missing content field
    as the string "None".
    """
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": c.get("id") or c.get("name", ""), "type": "function",
             "function": {"name": c.get("name", ""),
                          "arguments": c.get("arguments") or "{}"}}
            for c in calls
        ],
    }
