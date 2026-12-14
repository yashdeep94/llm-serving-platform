# Scenario A: the admission arithmetic does not know how many slots there are

**Analysis, not a capture.** Measurements: `64-`, `65-`, `66-`, `67-`.
Baseline for comparison: `26-` (containment, 8 slots) and `39-` (collapse).

## What happened

`max_num_seqs=1`, everything else at the defaults. The **containment** load
test -- the one sized to sit comfortably inside capacity -- produced:

| | 8 slots (capture 26) | 1 slot (capture 65) |
|---|---|---|
| 200 | 174 | **97** |
| 429 | 0 | 42 |
| **504** | 0 | **35** |
| 2xx median | 3,678 ms | **60,495 ms** |
| 2xx max | ~4,100 ms | **63,760 ms** |

One request in five timed out, at the rate that is supposed to be safe.

## Who issued them

| metric, 23:15-23:26 | count |
|---|---|
| `HTTPCode_ELB_504_Count` | **none** |
| `HTTPCode_Target_5XX_Count` | 12 + 9 + 12 = **33** |

The gateway, not the ALB. `INFERENCE_READ_TIMEOUT_S` was back at its default
60 s and the ALB idle timeout at 120 s, so the shorter timeout fired first and
the client got the gateway's error with the gateway's reason -- which is
exactly what `DEFAULTS` claims and exactly what did NOT happen in Scenario C.
Same system, opposite outcome, and the only thing that differed was which of
the two timeouts was shorter.

## Why requests waited that long

Per request at 200 output tokens: 200 / 54 tok/s = **3.7 s** of decode.

`max_inflight` = `max_num_seqs` + `queue_depth_max` = 1 + 30 = **31**. The
gateway admits 31 concurrently and hands them all to vLLM, which runs
`max_num_seqs` of them and queues the rest. So the last admitted request waits

    (max_inflight / max_num_seqs) x per_request_time

| slots | max_inflight | predicted worst wait | measured |
|---|---|---|---|
| 8 | 38 | 38/8 x 3.7 = **17.6 s** | 18.56 s (capture 39 max) |
| 1 | 31 | 31/1 x 3.7 = **115 s** | 63.8 s, truncated by the 60 s timeout |

The 8-slot row is the check that the formula is right: it predicts 17.6 s and
run 39 measured 18.56 s, a 5% error.

## The defect

The synth guard at `stack.py:721` computed, for this configuration:

    max_inflight      = 31
    effective drain   = 0.83 req/s
    worst queued wait = 37s
    + generation      = 47s
    alb_idle_timeout  = 120s        -> PASSES

It passed. The system then served 504s.

Two things are wrong, and they are independent:

**1. `max_sustainable_rps` does not track `max_num_seqs`.** It is a
hand-entered constant. Changing the slot count by 8x leaves it untouched, so
the drain rate in the assertion is 3x the real one and the computed wait is a
third of the truth. Every quantity in that assertion is derived from context
except the one that matters most.

**2. The guard checks the wrong ceiling.** It compares the queued wait against
`alb_idle_timeout_s` (120 s). But `inference_read_timeout_s` (60 s) is shorter,
and it is the one that fires -- as the Target 5XX count proves. A queued
request is dispatched to vLLM and then waits there with no bytes flowing, so
the gateway's read timeout is the real deadline, not the ALB's.

## The invariant it should assert

    (max_num_seqs + queue_depth_max) / max_num_seqs x generation_time_s
        < inference_read_timeout_s

At the shipped defaults: 38/8 x 9.6 = **45.6 s** against 60 s -- passes, with
the slack it should have. At `max_num_seqs=1`: 31/1 x 9.6 = **297 s** against
60 s -- fails loudly, naming the number, before anything is deployed.

This is the same shape as the Scenario C fix: the existing assertions are well
formed and compare quantities that are adjacent to the real constraint rather
than the constraint itself.

## Why this one is worth presenting

Scenario A is framed as a capacity demonstration -- fewer slots, longer waits,
flat per-request throughput. All of that is true and visible. But the result
that matters is that **a single context override silently invalidated the
admission arithmetic**, the build-time assertion written specifically to catch
that class of drift waved it through, and the first evidence of a problem was
35 users receiving a 504 at a load level documented as safe.

The guard's own comment says it was made an assertion because "prose does not
fail a build". The assertion did not fail the build either.

---

## Addendum: mild overload is worse than gross overload

The collapse run at the same single slot (capture `67-`):

| | arrivals | 200 | 429 | 504 | 504 share |
|---|---|---|---|---|---|
| containment, 0.725 req/s | 174 | 97 | 42 | **35** | **20%** |
| collapse, 4.5 req/s | 270 | 39 | 220 | **11** | **4%** |

The heavier overload produced proportionally **five times fewer** timeouts.

At 4.5 req/s the admission queue fills within seconds and the shed gate starts
refusing at 39 ms, so the great majority of requests are never admitted and
therefore never wait. At 0.725 req/s arrivals trickle in just fast enough to
keep being admitted into a queue that drains at 0.27 req/s -- and nearly every
one of them then waits past the 60 s read timeout.

So the dangerous regime is **mild** overload, not gross overload. A system
sized for its worst case will survive the worst case and fail at 2.8x, which
is the load it is most likely to actually meet.

This is an argument about `queue_depth_max` rather than about admission. A
queue is only useful if it drains faster than its occupants' patience. At
8 slots, 30 deep drains in 17.6 s and is worth having; at 1 slot it drains in
115 s and every slot in it is a 504 waiting to happen. The depth should be
derived from the drain rate, not fixed:

    queue_depth_max <= max_num_seqs x (inference_read_timeout_s / generation_time_s) - max_num_seqs

At the defaults that permits 8 x (60 / 9.6) - 8 = **42**, so the shipped 30 is
comfortably inside. At one slot it permits 1 x 6.25 - 1 = **5**, against the
30 that was deployed.

Refusing cost **39.1 ms** against **44,194 ms** to serve: 1,130x cheaper.
