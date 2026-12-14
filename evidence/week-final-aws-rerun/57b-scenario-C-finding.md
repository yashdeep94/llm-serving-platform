# Scenario C: the guard is well-formed and checks the wrong quantity

**This file is analysis, not a capture.** The measurements it reads are in
`56-scenario-C-run.txt` and `57-scenario-C-run-at-the-output-cap.txt`; the two
refusals are in `51-` and `52-`.

## What the stack refuses

Scenario C as the notebook specifies it -- `-c alb_idle_timeout_s=15`, nothing
else -- cannot be deployed. Two synth-time assertions reject it:

1. `stack.py:721` -- admission would let a request wait 46 s in front of a 15 s
   connection, so the deepest admitted requests become 504s instead of 429s.
2. the read-timeout guard -- `inference_read_timeout_s (60) must be less than
   alb_idle_timeout_s (15), or the ALB kills the connection first and the
   gateway never sees the failure it caused`.

The first is satisfied by dropping `queue_depth_max` to 0 and passing the
measured drain rate; the second by lowering `inference_read_timeout_s` to 12.
Deployed configuration: ALB idle 15 s, gateway read timeout 12 s, queue 0.

## What happened

| request | max_tokens | result |
|---|---|---|
| non-streaming | 512 | 200 after 9.9 s |
| streaming | 512 | 200, first byte 0.1 s, total 9.7 s |
| non-streaming | 2048 | **504 after 15.1 s, `Server: awselb/2.0`** |
| streaming | 2048 | 200, first byte 0.2 s, **total 40.5 s** |

At 512 tokens nothing trips: the A10G finishes in under 10 s, inside both
timeouts. The notebook's sizing was written for a slower engine.

At the output cap the scenario appears, and the streaming row is the control
that makes it readable -- the same prompt, the same 2048 tokens, 40.5 s on the
wire, and it **succeeds**. An idle timeout measures the gap between bytes, not
the duration of the response.

## The finding

The gateway's own 12 s timeout did **not** fire first, although the guard's
invariant (12 < 15) held. `DEFAULTS` claims it would:

> fire first, always, so a timeout is OUR error with OUR reason attached

What the client got instead was the ALB's HTML error page, `Server: awselb/2.0`,
with no reason in it.

The cause is in `main.py:1119`:

    timeout = httpx.Timeout(connect=2.0, read=INFERENCE_READ_TIMEOUT_S, ...)

httpx's `read` bounds the gap **between chunks**, not the whole response. The
gateway consumes vLLM's stream internally even for a non-streaming client, so
chunks arrive about every 18 ms at 54 tok/s and the read timeout never trips.
Meanwhile the client's own connection is silent for the full 38 s of decode,
and the ALB cuts it at 15 s.

So the assertion compares an **upstream inter-chunk timeout** against a
**downstream inter-byte timeout**. Neither one bounds total non-streaming
response time, which is the quantity that decides whether the ALB wins.

## Scope, honestly

The shipped configuration is **not** exposed. Worst non-streaming case is
19.4 s queued (38 / 1.96) + 38 s decode = about 57 s, against the shipped
120 s ALB idle timeout.

The defect is in the guard, and it is a false negative: it accepts
`alb_idle_timeout_s=45` with `inference_read_timeout_s=40`, because 40 < 45,
and that configuration serves ALB 504s at 57 s. The quantity it should
compare is

    worst_queued_wait + max_output_tokens / single_slot_tok_s  <  alb_idle_timeout_s

which is the same shape as the admission guard above it, with generation time
derived from the output cap rather than from a 200-token assumption.

## Why this one is worth presenting

The Break phase is supposed to find the configuration that breaks the system.
Here the system refused two of them at synth time and was right to, and the
third -- the one it accepted -- broke anyway, in the exact manner the refused
ones were meant to prevent. The assertion that was added to stop prose from
drifting had itself drifted from what it was asserting about.
