# Scenario B: the defence the notebook did not know was there

**Analysis, not a capture.** Measurements: `69-`, `70-`, `71-`,
`cw-09`, `cw-09b`.

Configuration: `max_num_seqs=4`, `inference_ctx=16384`. Both overrides are
live keys (`stack.py:164` feeds `MAX_MODEL_LEN`), unlike Scenario A's original
`inference_slots`, which the runner itself documents as dead.

## The prediction

> TTFT p99 of *short* requests jumps while long prompts are processed.
> Measured: median 15.5 s -> **54.7 s (3.5x)**, p95 -> 5.5x, max -> 6.6x,
> zero failures.

## The measurement

Six unique ~2,890-token prompts, one every 10 s, injected 30 s into a
174-request containment run. Control: the identical run, same four slots, no
long prompts.

| short requests | control (71) | with long prompts (70) | change |
|---|---|---|---|
| median | 3,605.5 ms | 3,905.8 ms | **+8.3%** |
| p95 | 3,984.7 ms | 5,168 ms | **+29.7%** |
| p99 | 3,984.7 ms | 5,272.4 ms | **+32.3%** |
| max | 4,131 ms | 5,347 ms | +29.4% |
| 200s | 174 | 174 | -- |
| failures | 0 | 0 | -- |

The long prompts themselves:

| | TTFT | wall |
|---|---|---|
| long #00-#05 | 1,343-1,354 ms | 2.7-2.8 s |

Flat across all six. No drift, no queueing, no degradation as they
accumulated.

## Why it did not reproduce

**Chunked prefill**, on by default in vLLM's V1 engine. `entrypoint.sh` says
so in as many words -- it is "what stops one long prompt from stalling every
other stream". A 2,890-token prefill is split into chunks and interleaved with
other requests' decode rather than occupying the batch until it completes.

The notebook's 3.5x was measured against **llama.cpp**, where a long prefill
does monopolise the batch. The scenario is a correct description of a real
failure mode on a different engine.

The cost did not vanish, it was *bounded*: the long request pays 1,350 ms of
TTFT against a short request's ~50 ms, and its neighbours pay about a third of
their tail latency. That is the trade chunked prefill makes -- it converts an
unbounded stall for everyone into a bounded, proportional cost.

## The dashboard splits the cost in two

`cw-09` and `cw-09b` cover 23:33-23:43, the whole of capture `70`, and they
separate what the artillery summary cannot.

- **TTFT p50 never moves.** It sits at ~79 ms for the full ten minutes,
  including the two minutes the long prompts are in flight.
- **TTFT p99 spikes to ~1.3 s across 23:34-23:35**, exactly that window, and
  returns to ~79 ms after.
- **Requests queued in vLLM is zero throughout.** Slots busy 3-4 of 4.
- **Public ALB p99 peaks at ~5.3 s** over the same two minutes, against ~4.3 s
  either side. Shed and rate-limited are absent entirely.

The p99 figure is the long prompts themselves. Six long requests against 174
short ones is 3.3% of the traffic, which lands in the top percentile, and
1.3 s is their own measured TTFT (1,343-1,354 ms) to within the resolution of
the graph. So the spike is not short requests being delayed -- it is the long
requests' own first token, showing up in a percentile they are numerous
enough to own.

That sharpens the conclusion. **Head-of-line blocking at the prefill stage is
not merely bounded, it is close to nil**: a short request's time to first
token is the same whether or not a 2,890-token prefill is being chunked
alongside it. The ~30% tail cost in the artillery table is end-to-end wall
time, and since none of it appears before the first token, it is paid during
decode -- four slots' worth of decode throughput now shared with a request
that has 2,890 tokens of context to attend over on every step.

This is the distinction the scenario was written to test, and the two halves
fall on opposite sides of it. The prefill stage, which the notebook predicted
would stall, does not. The decode stage, which it did not mention, absorbs the
whole of the measured cost.

## The control matters

Capture `70` alone cannot support this conclusion, because it also halved the
batch from 8 slots to 4. Capture `71` holds the slots at 4 and removes only
the long prompts, so the difference between them is attributable.

It also shows that halving the batch cost nothing on its own: `71`'s p95 and
p99 are identical to the 8-slot baseline in capture `26`, and its median is
within 2%. At 0.725 req/s the engine is far from saturated at either setting,
which is why Scenario A's damage only appeared when the batch reached one.

## Why this one is worth presenting

The other scenarios found the system doing worse than it claimed. This one
found it doing better, for a reason that is written down in the repository and
was never tested. "We ran the professor's scenario and it did not break, and
here is the control proving why" is a stronger result than reproducing the
expected number -- provided the control exists. It did not until this run.
