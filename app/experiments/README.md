# Architecture bake-off

Does this gateway want to be microservices? Should the analytics path be
event-driven? Both questions usually get settled by taste. They do not have to
be, so both shapes are built here and run against the same load.

Everything below is reproducible on a laptop with Docker. No AWS account, no
GPU.

---

## Running it

```bash
cd app

# monolith + the extracted-limiter variant, side by side
docker compose --profile micro up -d --build

# engine delays removed, so the gateway path is what you are measuring
MOCK_TTFT_MS=0 MOCK_TOKENS_PER_SEC=100000 \
ANON_REFILL_TPS=2000000 ANON_BURST_TOKENS=2000000 \
  docker compose up -d inference gateway
MOCK_TTFT_MS=0 MOCK_TOKENS_PER_SEC=100000 \
ANON_REFILL_TPS=2000000 ANON_BURST_TOKENS=2000000 \
  docker compose --profile micro up -d gateway-micro limiter

docker compose --profile micro run --rm bench
```

Knobs: `REPEATS`, `REQUESTS`, `WORKERS`, `MAX_TOKENS`. Raw runs land in
`experiments/results/`.

> At realistic engine speed each request takes ~2.4 s, so the default
> `WARMUP=20` costs about a minute per variant per repeat. Use `WARMUP=5` when
> the engine is slow.

---

## How the variants differ

One environment variable. That is the point — if the microservice build
needed its own branch of the gateway, any difference measured could be the
branch rather than the architecture.

| | monolith | microservice |
|---|---|---|
| limiter | in process | `LIMITER_URL=http://limiter:8000` |
| code | `limits.Limiter` | `remote_limits.RemoteLimiter` |
| logic | `limits.py` | **the same `limits.py`**, behind HTTP |

`services/limiter/` imports the gateway's own `limits.py` rather than
reimplementing it, so the only thing the benchmark can see is the network
round trip, the serialisation, and the new failure mode.

The limiter is deliberately the *most favourable* thing to extract: on the hot
path of every request, one dependency, small interface, and a real product
category. If the split loses here it loses everywhere else in this codebase.

---

## Result 1 — what the split costs the gateway

Engine delays removed. 3 interleaved repeats, 300 requests, 8 workers.
Medians of per-run medians.

| variant | p50 | p90 | p95 | p99 | throughput |
|---|---|---|---|---|---|
| monolith | 22.40 ms | 24.40 ms | 25.40 ms | 30.40 ms | **352.0 rps** |
| microservice | 51.70 ms | 70.00 ms | 76.60 ms | 82.20 ms | **146.0 rps** |
| | +131% | +187% | +202% | +170% | **−58.5%** |

The mechanism is arithmetic, not noise. One `/v1/chat` makes **five** calls to
the limiter service:

```
POST /charge   POST /acquire   POST /bump   POST /release   POST /refund
```

Five round trips at ~6 ms ≈ the +29 ms p50 delta.

## Result 2 — what it costs a user: nothing

Same comparison, engine at its normal 400 ms TTFT and 40 tok/s.

| variant | p50 | p95 | p99 | throughput |
|---|---|---|---|---|
| monolith | 2366.30 ms | 3132.10 ms | 3179.90 ms | 3.0 rps |
| microservice | 2370.10 ms | 3131.10 ms | 3152.40 ms | 3.0 rps |
| | +0.2% | −0.0% | −0.9% | +0.0% |

**This disproves the obvious argument against the split.** The 58% is real and
it is invisible, because throughput is bounded by the GPU — and *both* gateways
are orders of magnitude faster than that.

> ⚠️ **Corrected 2026-12-13.** This paragraph used to say "eight concurrent
> sequences at ~2.4 s each is about 3 rps", with ~117× and ~49× headroom. The
> 2.4 s was Result 2's **mock-engine** p50, not the GPU. Measured on the real
> L4: **7.3 s per request** at full load, **μ = 1.09 req/s**
> (`evidence/week-final-deploy/08-measure-throughput.txt`). The **engine** is
> roughly a third of what was claimed, so the **headroom is about three times
> larger**, not smaller: ~117× becomes ~320×, ~49× becomes ~135×. The
> conclusion is unchanged either way, because both gateways clear 1.09 req/s
> by orders of magnitude. *(Re-corrected 2026-12-14: this box used to say "the
> headroom is roughly a third of what was claimed", which inverts the
> division.)*

So "microservices are slower" is not the reason to say no here. Say that out
loud, because it is the argument most people reach for and this measurement
does not support it.

## Result 3 — what it costs when something breaks

The actual argument. `docker stop app-limiter-1`, then the identical load
with a **binding** quota (300 tps, 8000 burst):

| variant | limiter up | limiter stopped |
|---|---|---|
| monolith | `ok: 84, rate_limited: 116` | `ok: 84, rate_limited: 116` |
| microservice | `ok: 1, rate_limited: 199` | **`ok: 200`** |

With one container stopped, the microservice gateway **served all 200
requests, including the 116 that should have been refused.** Its capacity
protection was gone.

And it was silent:

* `/health` still returned `200 {"status":"ok"}` — an ALB keeps it in rotation
* `/debug/slots` still answered normally
* **zero** log lines in five minutes mentioned the limiter, a degradation, or
  an error

Failing open is the correct choice in isolation — refusing every request
because the limiter is unreachable is worse. The problem is that the split
*created a second way to reach that state*, and the system cannot tell the
difference between "nobody is over quota" and "I have stopped checking".

That is the finding. Not latency. You add a new way to silently lose your most
important safety property, in exchange for a module boundary you already had
for free.

## Result 4 — what the split BUYS

The first three results are all costs, which made them a one-sided test.
Microservices are taught for reasons, and two of those reasons are measurable
here.

### Fault isolation

Same probe, two shapes: kill one component, see what is still answering.

| | monolith (gateway killed) | microservice (limiter killed) |
|---|---|---|
| `/health` | DOWN | 200 |
| `/v1/quota` | DOWN | 200 |
| `/v1/artifacts` | DOWN | 200 |
| `/v1/chat` | DOWN | **200 — still serving** |

This is Result 3 read the other way round, and both readings are true at once.
A fatal fault anywhere in the monolith — in the limiter, the artifact builder,
the auth code — takes down chat, quota, downloads and health together, because
one process is one failure domain. In the split, the limiter died and chat
kept answering.

So Result 3 is not "the split is less reliable". It is narrower and more
useful: **the split traded a loud total failure for a silent partial one.**
Which you prefer depends entirely on whether the component that died was the
one protecting you.

### Noisy neighbours, and independent scaling

Artifact building — python-docx, a CSV writer and a zip per request — is
CPU-bound work on the same cores as chat. Chat latency measured three ways,
identical load each time:

| chat load | p50 | p95 | rps | shed |
|---|---|---|---|---|
| alone | 23.2 ms | 25.7 ms | 339.8 | 0 |
| + artifact load, **same process** | **51.7 ms** | **69.7 ms** | 161.6 | **28** |
| + artifact load, **separate process** | **24.5 ms** | **27.0 ms** | 335.5 | 13 |

In one process, document building costs chat **+123% p50, −52% throughput, and
28 rejected requests** that would otherwise have been served. Move it to its
own process and chat returns to baseline — 24.5 ms against 23.2 ms alone.

That is the advantage, measured rather than asserted, and it is the same order
of magnitude as the hop cost in Result 1. These genuinely trade off.

The 13 remaining `at_capacity` are correct and should not be "fixed": artifact
requests still use the GPU, so they still take admission leases from the
shared pool in Redis. Capacity control working **across** processes is the
entire reason that state is shared.

### What the split does not buy here

Independent deployment and independent team ownership are real, and the two
most commonly cited. Neither is collectible on this project: one deployable,
one developer. Worth naming so the list stays honest.

Separation of concerns is often offered as a third. It is not a reason to
split a *deployment*, because `limits.py` was a clean module boundary before
`services/limiter/` existed — an interface is free and the network is not. A
codebase that only gets organised when you force it apart with HTTP had a
different problem all along.

---

## Verdict: a hybrid, and the measurements chose it

Not "monolith good, microservices bad". The four results point different ways
for different components, and the rule that reconciles them is:

> **Extract what is heavy and whose failure is loud.
> Keep what is hot and whose failure is silent.**

| component | decision | why, from the numbers |
|---|---|---|
| inference | separate tier (already) | resource boundary: GPU vs CPU, different scaling axes |
| limiter | **keep in process** | 5 calls per request; its death is silent (Result 3) and costs the system its only capacity protection |
| artifact builder | **extract** — done, see Result 5 | +123% p50 on chat when shared (Result 4); its failure is loud and local — one file fails, chat is untouched |
| analytics | **extract, async** | off the hot path entirely, already fire-and-forget |

The limiter and the builder look alike — both are modules, both extractable —
and the measurements say to treat them oppositely. That is the useful finding,
and not one taste would have produced.

Revisit the limiter decision when any of these becomes true — all observable,
none matters of taste:

* the gateway's headroom over the engine drops below ~5x (it is ~320x — 352 req/s against a measured 1.09)
* two teams need to deploy parts of it on different schedules
* its failure stops being silent — a `/health` that degrades when the limiter
  is unreachable would change this calculus entirely, and costs far less than
  the split

Result 5 builds and measures the recommended half of this table.

---

## Result 5 — the hybrid, built and measured

Results 1–4 compared a monolith against a *fully* split microservice stack.
That stack was a probe, not a proposal. Result 5 measures what the verdict
actually recommends: the builder extracted, the limiter kept in process.

```bash
docker compose --profile hybrid up -d --build
```

`gateway-hybrid` is the same image as `gateway`, with one variable set:
`BUILDER_URL=http://builder:8000`. Nothing else differs, so the two are
directly comparable.

### It costs idle chat nothing

300 requests, 8 workers, engine delay removed, no files asked for:

| variant | p50 | p95 | rps |
|---|---|---|---|
| monolith | 21.6 | 23.0 | 367.9 |
| hybrid | 22.0 | 23.6 | 360.9 |

+0.4 ms. Compare the full split's **+29 ms** (Result 1). The difference is
where the hop sits: the limiter is called 5x on *every* request, the builder
0x on a request that asks for no file — which is almost all of them.

### It buys back the tail when files ARE being built

Chat load (300 requests, 8 workers) measured while a second generator asks
for documents (600 requests, 4 workers) against the same gateway. Three
interleaved repeats, medians:

| | p50 | p95 | p99 | rps |
|---|---|---|---|---|
| chat alone | 21.6 | 23.0 | — | 367.9 |
| **monolith**, builder in-process | 43.1 | 57.2 | 69.7 | 180.8 |
| **hybrid**, builder extracted | **34.4** | **41.2** | **43.6** | **226.2** |
| hybrid vs monolith | −20% | −28% | **−37%** | **+25%** |

The win grows as you move out the tail: −20% at p50, −37% at p99. That is the
shape you want, because the tail is what a user notices.

Honest about what it does not do: the hybrid does not return chat to its
21.6 ms baseline. It gets to 34.4 ms, not 22. The gateway still terminates
the SSE stream and still base64s the document bytes back from the builder.
Extraction moved the *rendering*, not the plumbing.

### The mechanism, in CPU

`docker stats` under identical artifact load, sampled three times:

| load target | gateway CPU | builder CPU |
|---|---|---|
| monolith | **135% – 143%** | 0.04% |
| hybrid | 72% (peak) | **127%** |

In the monolith, the process pegging a core and a half is the same process
serving chat. In the hybrid, the rendering moved and the chat process does
not go above 72%.

### It fails closed, and loudly

The builder stopped, same request:

| | monolith | hybrid, builder down |
|---|---|---|
| answer delivered | yes | **yes** |
| artifacts | 4 | 0 |
| request time | 6.89 s | **6.97 s** |
| log line | `artifacts_built` | **`builder_unavailable`** |

No added latency, because a stopped container refuses the connection rather
than hanging. The contrast with Result 3 is the whole argument: the limiter
died **silently** and kept serving; the builder's death produces a named log
line with a trace id attached.

Loud in the logs was not enough, though. The streaming path strips the file
fences out of the visible answer, so the first version of this shipped the
user 259 characters reading *"I have put together three files for you"* above
nothing at all. `collect_artifacts` now returns `(records, degraded)` — and
`degraded` is **not** the same as an empty list. On a builder outage the
stream emits `artifacts_degraded` carrying the unstripped source, and the user
gets the full 1,571 characters plus a line saying the files could not be
built. Failing closed is correct. Failing closed quietly is not.

### Tracing across the hop

One request, one `X-Amzn-Trace-Id`, grepped out of both services:

```
builder-1          event=built            trace=5cd9366ac6c7 span=1351fffed2e93c83
gateway-hybrid-1   event=request_complete trace=5cd9366ac6c7 span=de798b7a54f11e07
gateway-hybrid-1   event=artifacts_built  trace=5cd9366ac6c7 span=de798b7a54f11e07
```

Same root, different spans, and the response header carries
`Parent=de798b7a54f11e07` — the gateway's own span, which is what X-Ray
expects. The moment a request crosses a process boundary, "check the logs"
stops meaning anything without this.

### A fourth measurement bug

The first noisy-neighbour run showed **no degradation at all**, which was
wrong. The artifact load generator ran at the default `--max-tokens 96`;
the file-producing answer is ~400 tokens, so every reply was cut off
mid-fence, nothing parsed as a document, and `artifacts_built` appeared in
the gateway log exactly **zero** times. The load generator was measuring
chat and reporting it as artifact load.

Same lesson as the other three: check the shape before reading the
percentile. `p50 12.5 ms` for document generation should have been
unbelievable on its face.

---

## The event-driven question

Not a competitor to the above — a different axis. The request path is
synchronous because the response *is* the work; what is genuinely deferrable
is the analytics.

`ANALYTICS_MODE` selects the strategy (`services/gateway/analytics.py`):

| mode | behaviour | production analogue |
|---|---|---|
| `off` | Null Object | — |
| `log` | structured JSON to stdout | CloudWatch Logs |
| `sns` | publish to an SNS topic, never awaited | **what ships** — SNS fans out to SQS, one Fargate consumer long-polls it → S3 |

`stream` — a Redis stream read with `XREADGROUP` — was the third mode until 2026-12-14. It is **gone, not deprecated**: passing it now falls through to `log`. `design/13_final-design.md` §5 has the comparison and the reason.

```bash
ANALYTICS_MODE=sns docker compose --profile events up -d --build
# events land in S3 at usage/dt=YYYY-MM-DD/hh=HH/*.jsonl -- LocalStack locally,
# the real bucket on AWS. worker/main.py refuses to start without
# USAGE_QUEUE_URL, and raises on the first flush if LAKE_BUCKET is unset;
# the experiments/lake/ files on disk are from before that change
```

`services/worker/` long-polls SQS and **deletes only after** the batch has
landed in S3, which is what keeps it at-least-once; deleting first is the
usual way such a pipeline quietly becomes at-most-once. A batch that never
parses is redriven to a dead-letter queue after three receives rather than
retried forever — see `evidence/local-break/13-sqs-dlq.txt`. A batch goes to
S3 as one whole-object PUT, so a reader never sees a partial file.

Two rules the request path enforces, and the reason for them: emission is
scheduled, never awaited, and every error is swallowed. A dropped event costs
a row in a report; a blocked event costs a user their answer.

### Why not Kinesis Data Streams

One L4 GPU, a request measured at ~2.4 s, eight concurrent sequences — the
event ceiling is single digits per second. A Kinesis shard handles 1,000
records/s and bills for the shard whether you use it or not, so this would run
at roughly 1% utilisation at a per-shard floor of about $11/month. Ordering,
replay and multiple independent consumers are what that buys, and none of them
is needed for usage rows.

EventBridge bills per *event*, which is the wrong shape for 500-byte rows; it
is worth adding when a second consumer appears and needs routing, not before.
Firehose bills per GB and is purpose-built for buffer-and-land.

Operational metrics stay on CloudWatch regardless. p95 and shed rate have to
be alarmable in seconds; an S3 lake finds out at the next Athena query.

> Pricing above is indicative and AWS's own pages disagree on Firehose record
> rounding. Check the calculator for your region before quoting it.

---

## Notes on trusting these numbers

Three things went wrong before the table was worth printing. All three are the
kind of mistake that produces a confident, wrong answer.

1. **The two variants were not doing the same work.** The first run had the
   monolith serving 300/300 while the microservice rejected 229 — the quota
   override had reached the gateway but not the limiter container. The latency
   gap looked convincing and meant nothing. *Check outcome shape before any
   percentile.*
2. **The transport was flaky.** Run from the laptop, identical invocations
   returned either clean results or 400/400 `ConnectError`, with containers
   untouched — Docker Desktop's macOS port forwarder refusing bursts of new
   connections. The noise was larger than the effect being measured, so the
   load generator moved *inside* the network, which is also closer to how an
   ALB reaches a task.
3. **The benchmark hid its own errors.** It reported `ConnectError` with no
   message, which sent me looking at the server for a client-side problem. It
   prints the message now.

The harness interleaves A/B/A/B rather than running AAA/BBB, so a laptop that
slows down partway through damages both variants equally; repeats the whole
thing and reports medians of medians; warms up before recording; and refuses
to measure a target until `/health` answers.

---

## The serverless question

Three separate questions get bundled under "should this be serverless", and
they have three different answers.

### 1. Does serverless need API Gateway? No.

Worth knowing, because API Gateway is usually assumed and it is the component
that would rule serverless out here on its own.

| entry point | streaming | notes |
|---|---|---|
| **Lambda Function URL**, `RESPONSE_STREAM` | yes | no API Gateway, no per-request API GW charge |
| ALB → Lambda target group | no | you already run an ALB |
| API Gateway HTTP API | conditional | cheaper than REST; streaming support has changed and needs checking |
| API Gateway REST API | no | buffers the whole response; 29 s cap |

This whole product is token-by-token SSE, so anything that buffers is
disqualifying — a "streaming" chat UI that delivers the answer in one lump at
the end is a worse product than one that never claimed to stream.

### 2. Can the gateway be serverless? Probably not — on one constraint

AWS's docs state that **function URLs do not support response streaming from
within a VPC.** This gateway has to be in the VPC: that is where ElastiCache
and the GPU instance are. VPC-attached plus streaming is exactly the
combination that is said not to work, which would leave no entry point that
both reaches the state and streams the tokens.

*Verify this before it goes in a report* — it is the single fact the whole
recommendation turns on, and it is the kind of limitation AWS removes without
much noise. There are also community reports of SSE events being buffered
until ~100 KB accumulates even on Function URLs, worked around by padding with
comment lines. Anecdotal, not in the docs, and it would destroy the UX if
true.

The economics say the same thing more boringly. **Measured cold start on this
image: ~890 ms** from container create to a healthy `/health`, of which
**384 ms is importing the dependency tree** — and that import cost is paid
identically by Lambda. Against a p50 of 2366 ms that is +17% on a cold
invocation, which is survivable. What is not survivable is the billing model:
an LLM request is 2–30 seconds of *waiting on a GPU*, and Lambda bills
wall-clock. You would pay by the second to hold a socket open and do nothing,
which is the single workload Lambda is worst at.

And it saves almost nothing. The GPU instance must run always-on regardless
(see below), so a ~$36/month Fargate pair is a few percent of the bill. The
only way the arithmetic flips is scaling the GPU to zero — and then the first
request after idle waits minutes for weights to load.

### 3. Can inference be serverless? No. Hard stop.

Not a preference, a constraint: **Lambda has no GPU**, and SageMaker Serverless
Inference is CPU-only. Qwen3-14B-AWQ needs roughly 10 GB of VRAM. There is no
serverless GPU product in the account that would run this model, so the
inference tier is always-on EC2 by elimination, not by choice.

Using Bedrock instead would make the problem go away by deleting the project:
the whole point is operating a self-hosted model under capacity pressure.

### Where serverless IS right here

Two places, and one of them is the component Result 4 just told us to extract:

* **artifact building** — CPU-bound, bursty, stateless, off the hot path, and
  measured at +123% p50 on chat when it shares a process. A Lambda per
  document isolates it completely *and* scales to zero between file requests.
  The measurement and the serverless analysis independently picked the same
  component.
* **the analytics consumer** — `services/worker/`. Async, no streaming, spiky,
  stateless. ↻ **It is deployed**, as the `AnalyticsWorker` Fargate service
  — the same image compose runs locally, long-polling **SQS**. Firehose or a
  Lambda on an event bus would be the managed version and neither is in the
  stack; SNS → SQS is, because a queue is what gives a poison message somewhere
  to go. The Redis stream it replaced had fewer moving parts and no answer for
  that one case — `evidence/local-break/13-sqs-dlq.txt`.

### What it means for the TA's testing

The graded load test is Artillery against a stable endpoint, which Lambda
would satisfy. Two reasons to keep the gateway on Fargate anyway:

* **The demo is about admission control.** Lambda would add reserved
  concurrency as a *third* limiter alongside the token bucket and the
  admission leases. Three mechanisms shedding load makes it materially harder
  to show which one fired and why — and that is the thing being graded.
  (Admission control itself would still work across Lambdas; the state is
  shared in Redis. The problem is legibility, not correctness.)
* **Local reproducibility.** `docker compose up` runs the whole system on a
  laptop today. There is no faithful local Lambda, and a SAM or LocalStack
  approximation makes "works on my machine" mean less, not more.
