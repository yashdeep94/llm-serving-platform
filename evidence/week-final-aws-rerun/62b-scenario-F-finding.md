# Scenario F: the load test cannot see what thinking mode did

**Analysis, not a capture.** Measurements: `59-`, `60-`, `61-`, `62-`.
Baseline for comparison: `21-smoke-test.txt` and `26-artillery-containment.txt`.

## What the load test said

`load-test-containment.yml` at `enable_thinking=true`, 174 arrivals over 240 s:

| | baseline (26) | thinking on (61) |
|---|---|---|
| 200s | 174 | 174 |
| 429s | 0 | 0 |
| failures | 0 | 0 |
| median | 3,678 ms | 3,984.7 ms |
| p95 | 3,984.7 ms | 3,984.7 ms |
| max | -- | 4,091 ms |

About +8% on the median and nothing else moved. On these numbers alone the
change is a non-event.

## What single requests said

Same question as the smoke test -- "In one sentence, what is a token bucket?":

| | baseline (21) | thinking on (59, 62) |
|---|---|---|
| TTFT | **48.2 ms** | **6,345.5 ms** |
| output_tokens | 37 | 321-378 |
| total_ms | 723.7 | 4,829-7,402 |
| `thinking_tokens` | 0 | **0** |

TTFT regressed **132x**. Output tokens for the same one-sentence answer rose
about **9x**. Across the budget sweep in `60-`:

| max_tokens | output | thinking | answer |
|---|---|---|---|
| default | 256 | 0 | `<EMPTY>` on one run, `"A token bucket is a"` on another |
| 256 | 229 | 0 | complete |
| 512 | 269 | 0 | complete |
| 1024 | 237 | 0 | complete |
| 2048 | 352 | 0 | complete |

At the default budget the reasoning block consumes the allowance and what
reaches the user is a fragment, or nothing at all.

## Why the load test missed it

`load-test-containment.yml` sends `max_tokens: 200` -- *below* the budget at
which answers were observed to truncate. The test asserts status code and
latency. Both were green for all 174 requests. Neither says anything about
whether an answer arrived.

So the load test would have certified this configuration. The 8% it did
measure is the GPU absorbing extra decode at 0.725 req/s, which it has the
headroom to do; the thing that actually broke is invisible to every assertion
the test makes.

**Not established:** whether all 174 of those answers were in fact truncated.
The engine was redeployed for Scenario A before that could be measured, and
the usage lake records token counts, not answer text. What is established is
that 200 is inside the regime where truncation was directly observed.

## The instrument that reads zero

`thinking_tokens` is **0 on both paths** -- streaming and non-streaming --
while the cost is 6.3 seconds of invisible decode per request.

It is not the parser. `entrypoint.sh:24` defaults `REASONING_PARSER` to
`qwen3` and `:69` passes it, and the evidence that it works is in the answers
themselves: no `<think>` tags reach the client, and the text arrives with the
leading `\n\n` left behind by a stripped block.

It is also not obviously the gateway's code. `main.py:1177` reads
`delta.get("reasoning_content")` inside the stream loop and increments on it,
which is the right field and the right place. But `ttft_ms` came back as
6,345 ms, and that branch sets `ttft_ms` on the *first* thinking token -- so
if any reasoning delta had arrived, TTFT would have been a few milliseconds.
No reasoning delta arrived. vLLM is consuming the block server-side and
streaming only the answer.

Which component should emit it is not resolved here and should not be guessed
at. What is certain is the operational consequence: **the one instrument
Scenario F tells you to watch reads zero while the system spends ten times
the tokens per request**, and the dashboard's own "Output tokens/s per
request" panel is the only place the cost is visible at all.

## Why this one is worth presenting

Scenario F is framed as a capacity lesson -- more slot-seconds per request.
That is real, but it is the smaller half. The larger half is that a
configuration change destroyed the product's defining characteristic, a
46 ms time to first token, and **every automated check stayed green**: status
codes, latency percentiles, error counts, failure counts, and the counter
built specifically to measure this.
