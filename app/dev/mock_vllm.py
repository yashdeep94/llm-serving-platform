"""A local stand-in for vLLM. Development only -- never deployed.

WHY THIS EXISTS
---------------
The real inference tier cannot run on this laptop, and not for a fixable
reason: `vllm/vllm-openai` is an x86-64 CUDA image, and this is an arm64 Mac
with no NVIDIA GPU. There is no emulation path -- Rosetta does not provide a
GPU. So local development either stops at the gateway, or it runs against
something that behaves like vLLM at the protocol level.

This is that something. It is deliberately NOT a dumb stub:

  * it STREAMS at a configurable tokens/sec, so time-to-first-token and
    tok/s are real measurements rather than zeroes
  * it QUEUES beyond --max-num-seqs, so the gateway's admission control has
    genuine backpressure to push against instead of an upstream that always
    says yes instantly
  * it serves /metrics in vLLM's Prometheus format with LIVE numbers, so the
    poller, the CloudWatch mapping and /debug/slots are exercised for real
  * it honours `model`, `stream_options.include_usage` and
    `chat_template_kwargs.enable_thinking` -- the three things the gateway had
    to change when moving off llama.cpp

What it cannot do is produce real model output. Responses are canned markdown
chosen deterministically from the prompt. For building and testing the UI that
is an advantage, not a limitation: streaming, markdown rendering, code blocks,
the Stop button and the token meter all need a predictable stream more than
they need a clever one.

    python3 -m venv .venv && . .venv/bin/activate
    pip install fastapi "uvicorn[standard]"
    python mock_vllm.py            # serves on :8080

Knobs (environment): MOCK_TOKENS_PER_SEC, MAX_NUM_SEQS, MOCK_TTFT_MS,
MOCK_PORT, MOCK_FAIL_RATE.
"""
import asyncio
import hashlib
import json
import os
import random
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

TOKENS_PER_SEC = float(os.environ.get("MOCK_TOKENS_PER_SEC", "21"))
MAX_NUM_SEQS = int(os.environ.get("MAX_NUM_SEQS", "32"))
TTFT_MS = float(os.environ.get("MOCK_TTFT_MS", "400"))
PORT = int(os.environ.get("MOCK_PORT", "8080"))
SERVED_MODEL = os.environ.get("SERVED_MODEL_NAME", "qwen3-14b-awq")
FAIL_RATE = float(os.environ.get("MOCK_FAIL_RATE", "0"))

app = FastAPI(title="mock-vllm")

# Real backpressure. The semaphore is the whole point: without it the gateway's
# admission control is never tested, because an upstream that answers instantly
# can never build a queue.
slots = asyncio.Semaphore(MAX_NUM_SEQS)
state = {"running": 0, "waiting": 0, "preemptions": 0, "generated": 0}

REPLIES = [
    """Here's how that works.

The key idea is **backpressure**: a queue that cannot grow without bound.

```python
async with semaphore:
    await do_work()
```

Three things follow from it:

1. Latency stays bounded, because the queue does.
2. Failures become *chosen* rather than imposed.
3. The system degrades predictably under load.

Would you like me to go deeper on any of these?""",
    """Short answer: it depends on where the bottleneck actually is.

| Layer | Typical limit |
|---|---|
| Gateway | connections |
| Inference | KV cache |
| Network | bandwidth |

In practice the KV cache binds first. Once it's full, new sequences wait no
matter how much CPU is idle, which is why *memory* is the capacity story and
not FLOPs.""",
    """Let me work through it.

A token bucket charges **tokens**, not requests — one request can cost fifty
tokens or five thousand, so counting requests prices the wrong thing.

```
tokens = min(burst, tokens + elapsed * rate)
if tokens >= want: tokens -= want   # allow
else:              retry_after = (want - tokens) / rate
```

The refill is computed lazily on read, so there's no timer and no background
job — just arithmetic against a stored timestamp.""",
    """That's a classic distributed-systems trap.

If a worker dies between `INCR` and `DECR`, the counter never comes back down
and capacity disappears permanently. It looks exactly like degrading hardware,
which is what makes it so hard to diagnose.

The fix is to make the reservation **expire on its own**: store leases scored
by expiry time and sweep the stale ones on every acquire. Correctness then
doesn't depend on anyone remembering to clean up.""",
]

THINKING = ("The user is asking about system behaviour under load. I should "
            "identify the binding constraint first, then explain what follows "
            "from it, and keep the answer concrete.")


# Replies reached by keyword rather than by hash.
#
# The hashed replies cover ordinary prose, which is most of the UI. Two
# surfaces they can never reach are the diagram renderer and the artifact
# pipeline, because neither fires unless the answer contains the exact shape
# that triggers it -- a ```mermaid fence, or a ```file name="..." block. A
# canned answer that happens to contain neither leaves both untestable on a
# laptop, which is where they are hardest to get right: the diagram is lazily
# loaded, and the file panel has five preview kinds and a layout that changes
# at the large breakpoint.
#
# So: say "diagram" and get a diagram, ask for files and get files.
DIAGRAM_REPLY = """Here is the request path, end to end.

```mermaid
flowchart TD
    A[Browser] -->|POST /v1/agent| B[Gateway]
    B --> C{Pipeline}
    C -->|output budget| D[Reject 400]
    C -->|rate limit| E[Reject 429]
    C -->|admission| F[Reject 503]
    C -->|admitted| G[vLLM]
    G -->|SSE| A
    F -.->|lease expires| C
```

The five stages run in **cost order** -- the cheapest check that can reject a
request runs first, so a request that was never going to be served spends as
little as possible before finding out.

Note that the lease at the bottom expires on its own. Nothing has to remember
to release it, which is what makes the capacity number self-healing."""

FILE_REPLY = """I have put together three files for you.

The headline number is that the KV cache binds before compute does, so the
capacity story is about memory, not FLOPs.

```file name="capacity-review.docx"
# Capacity Review

## Summary

The **KV cache** is the binding constraint. Compute sits idle while new
sequences wait for cache blocks, which is why adding GPU does nothing for
throughput once the cache is full.

## Measurements

| Concurrency | p50 latency | Tokens/sec |
|---|---|---|
| 1 | 180 ms | 35.3 |
| 8 | 410 ms | 142.0 |
| 32 | 2140 ms | 148.6 |

## Recommendation

1. Cap `--max-num-seqs` at the point throughput stops rising.
2. Shed beyond that, with a retry hint, rather than queueing.
3. Alarm on KV cache usage, not on CPU.
```

```file name="measurements.csv"
concurrency,p50_ms,p95_ms,tokens_per_sec,kv_cache_pct
1,180,240,35.3,4
2,195,280,68.1,9
4,230,390,121.4,18
8,410,720,142.0,37
16,980,1600,147.2,71
32,2140,3900,148.6,96
```

```file name="throughput.svg"
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 180" width="320" height="180">
  <rect width="320" height="180" fill="#fbfaf7"/>
  <polyline points="20,160 60,120 100,80 140,55 180,45 260,42" fill="none" stroke="#1a2238" stroke-width="2"/>
  <line x1="20" y1="160" x2="300" y2="160" stroke="#8a92a3"/>
  <line x1="20" y1="20" x2="20" y2="160" stroke="#8a92a3"/>
  <text x="160" y="176" font-family="serif" font-size="11" text-anchor="middle" fill="#4a5160">concurrency</text>
</svg>
```

The curve flattens hard after 16. Ask me to change any of these and I will
regenerate the file."""


ASK_REPLY = """I can take that in a few directions, and the choice changes the
answer rather than just its wording.

```ask
{"question": "Which would be most useful?",
 "options": ["A short summary", "A step-by-step walkthrough", "Just the trade-offs"],
 "allow_text": true}
```"""


def pick(prompt: str) -> str:
    low = prompt.lower()
    # Same reasoning as the two below: a clarifying question is only
    # reachable when the model chooses to ask one, so on a laptop it is
    # unreachable. The chips, the free-text field, the locked state after an
    # answer and the second turn it starts are all untestable without a
    # prompt that reliably produces one.
    if "clarify" in low or "ambiguous" in low or "ask me" in low:
        return ASK_REPLY
    if "diagram" in low or "mermaid" in low or "flowchart" in low:
        return DIAGRAM_REPLY
    if "file" in low or "document" in low or "report" in low or "spreadsheet" in low:
        return FILE_REPLY
    h = int(hashlib.sha256(prompt.encode("utf-8")).hexdigest(), 16)
    return REPLIES[h % len(REPLIES)]


def tokenize(text: str):
    """Whitespace chunks, which is close enough to a BPE stream for UI work."""
    out, buf = [], ""
    for ch in text:
        buf += ch
        if ch in " \n":
            out.append(buf)
            buf = ""
    if buf:
        out.append(buf)
    return out


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/v1/models")
async def models():
    return {"object": "list",
            "data": [{"id": SERVED_MODEL, "object": "model", "owned_by": "mock"}]}


@app.get("/metrics")
async def metrics():
    """vLLM's Prometheus surface, with the series the gateway actually reads.
    Labelled, because vLLM labels them and the gateway's regex has to cope."""
    lbl = '{model_name="%s"}' % SERVED_MODEL
    cache = min(state["running"] / max(MAX_NUM_SEQS, 1), 1.0) * 0.8
    return PlainTextResponse(
        "# HELP vllm:num_requests_running Number of requests in model execution batches.\n"
        "# TYPE vllm:num_requests_running gauge\n"
        "vllm:num_requests_running%s %d\n"
        "# HELP vllm:num_requests_waiting Number of requests waiting to be processed.\n"
        "# TYPE vllm:num_requests_waiting gauge\n"
        "vllm:num_requests_waiting%s %d\n"
        "# TYPE vllm:gpu_cache_usage_perc gauge\n"
        "vllm:gpu_cache_usage_perc%s %.4f\n"
        "# TYPE vllm:num_preemptions_total counter\n"
        "vllm:num_preemptions_total%s %d\n"
        "# TYPE vllm:generation_tokens_total counter\n"
        "vllm:generation_tokens_total%s %d\n"
        % (lbl, state["running"], lbl, state["waiting"], lbl, cache,
           lbl, state["preemptions"], lbl, state["generated"]))


@app.post("/v1/chat/completions")
async def completions(request: Request):
    body = await request.json()

    # vLLM routes on `model` and 404s a mismatch. The gateway did not send this
    # field until the move off llama.cpp, so checking it here is what stops
    # that regression coming back unnoticed.
    if body.get("model") and body["model"] != SERVED_MODEL:
        return JSONResponse(
            {"error": {"message": "The model `%s` does not exist." % body["model"],
                       "type": "NotFoundError", "code": 404}},
            status_code=404)

    if FAIL_RATE and random.random() < FAIL_RATE:
        return JSONResponse({"error": {"message": "simulated upstream failure"}},
                            status_code=500)

    messages = body.get("messages") or []
    prompt = next((m.get("content", "") for m in reversed(messages)
                   if m.get("role") == "user"), "")
    max_tokens = int(body.get("max_tokens") or 256)
    want_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    thinking = bool((body.get("chat_template_kwargs") or {}).get("enable_thinking"))
    stream = bool(body.get("stream"))

    # NATIVE TOOL CALLING, mocked.
    #
    # Real vLLM emits tool calls only when started with
    # --enable-auto-tool-choice and a --tool-call-parser, and the right
    # parser name for this model is not settled (see native_tools.py). None
    # of that is answerable without a GPU, so the only way to exercise the
    # dispatch loop, the argument scanner, the round cap and the shed path
    # on a laptop is to emit the wire format here.
    #
    # Deliberately FRAGMENTED across chunks, with the arguments string split
    # mid-JSON, because that is what the real thing does and reassembling it
    # is the part most likely to be written wrong.
    tool_fragments = None
    if body.get("tools") and ("search" in prompt.lower()
                              or "look up" in prompt.lower()
                              or "latest" in prompt.lower()):
        names = {f.get("function", {}).get("name") for f in body["tools"]}
        if "web_search" in names:
            tool_fragments = [
                {"index": 0, "id": "call_mock1", "type": "function",
                 "function": {"name": "web_search", "arguments": ""}},
                {"index": 0, "function": {"arguments": '{"qu'}},
                {"index": 0, "function": {"arguments": 'ery": "'}},
                {"index": 0, "function": {"arguments": tokenize(prompt)[0].strip() or "news"}},
                {"index": 0, "function": {"arguments": '"}'}},
            ]

    # A second request in the same turn arrives with role=tool messages in
    # it. That is the answer pass, and it must NOT call another tool -- the
    # gateway strips the schemas for exactly this reason, and emitting one
    # anyway is how we check that it really did.
    is_answer_pass = any(m.get("role") == "tool" for m in messages)
    if is_answer_pass:
        tool_fragments = None

    pieces = tokenize(pick(prompt))[:max_tokens]
    think_pieces = tokenize(THINKING) if thinking else []

    async def produce():
        """Yields (field, text). `field` is the delta key, which is how vLLM
        separates reasoning from the answer once a reasoning parser is on."""
        state["waiting"] += 1
        async with slots:
            state["waiting"] -= 1
            state["running"] += 1
            try:
                await asyncio.sleep(TTFT_MS / 1000.0)
                delay = 1.0 / TOKENS_PER_SEC
                for p in think_pieces:
                    yield ("reasoning_content", p)
                    state["generated"] += 1
                    await asyncio.sleep(delay)
                for p in pieces:
                    yield ("content", p)
                    state["generated"] += 1
                    await asyncio.sleep(delay)
            finally:
                state["running"] -= 1

    n_out = len(pieces) + len(think_pieces)

    if not stream:
        text = []
        async for field, p in produce():
            if field == "content":
                text.append(p)
        return {
            "id": "mock", "object": "chat.completion", "model": SERVED_MODEL,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "".join(text)}}],
            "usage": {"prompt_tokens": len(tokenize(prompt)),
                      "completion_tokens": n_out,
                      "total_tokens": len(tokenize(prompt)) + n_out},
        }

    async def sse():
        base = {"id": "mock", "object": "chat.completion.chunk",
                "model": SERVED_MODEL}
        try:
            if tool_fragments:
                for frag in tool_fragments:
                    yield "data: " + json.dumps(
                        dict(base, choices=[{"index": 0,
                                             "delta": {"tool_calls": [frag]}}])) + "\n\n"
                yield "data: " + json.dumps(
                    dict(base, choices=[{"index": 0, "delta": {},
                                         "finish_reason": "tool_calls"}])) + "\n\n"
                if want_usage:
                    yield "data: " + json.dumps(
                        dict(base, choices=[],
                             usage={"prompt_tokens": len(tokenize(prompt)),
                                    "completion_tokens": len(tool_fragments),
                                    "total_tokens": len(tokenize(prompt))
                                    + len(tool_fragments)})) + "\n\n"
                yield "data: [DONE]\n\n"
                return
            async for field, p in produce():
                yield "data: " + json.dumps(
                    dict(base, choices=[{"index": 0, "delta": {field: p}}])) + "\n\n"
            yield "data: " + json.dumps(
                dict(base, choices=[{"index": 0, "delta": {},
                                     "finish_reason": "stop"}])) + "\n\n"
            if want_usage:
                # vLLM's final usage-only chunk carries an EMPTY choices list.
                # The gateway must read usage before it checks choices, or the
                # exact token count is silently lost.
                yield "data: " + json.dumps(
                    dict(base, choices=[],
                         usage={"prompt_tokens": len(tokenize(prompt)),
                                "completion_tokens": n_out,
                                "total_tokens": len(tokenize(prompt)) + n_out})) + "\n\n"
            yield "data: [DONE]\n\n"
        except asyncio.CancelledError:
            # The client hung up mid-stream. Real vLLM aborts the sequence and
            # frees its KV blocks; we just stop. The gateway's lease release is
            # what matters here, and this is the path that exercises it.
            raise

    return StreamingResponse(sse(), media_type="text/event-stream")


if __name__ == "__main__":
    import uvicorn
    print(json.dumps({"component": "mock-vllm", "event": "starting",
                      "model": SERVED_MODEL, "max_num_seqs": MAX_NUM_SEQS,
                      "tokens_per_sec": TOKENS_PER_SEC, "ttft_ms": TTFT_MS,
                      "port": PORT}), flush=True)
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning")
