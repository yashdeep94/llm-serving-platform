# 05 — What To Build, What To Skip

The core works. **Our grade comes from the ring around it and from the presentation.** This file is
scoped against the professor's own warning not to over-build.

---

## 1. The two gaps the reference README names itself

> *"What the core does NOT do: limit how many requests it accepts, or limit how many tokens one
> request may ask for."*

That sentence is the assignment. **Both gaps are exactly what Artillery will expose**, and the
`RateLimiter` class is already stubbed as a `NoopRateLimiter` with a comment saying designing it is
our job. Build these two properly and the objective half of the grade largely takes care of itself.

### Why it matters for the live load test

At the arrival rates below against 4 slots, an ungated system does this:

```
requests arrive -> all admitted -> llama-server queues them
                -> queued requests wait past alb_idle_timeout_s (60)
                -> ALB cuts the connection -> 504s, no answer, slot still burning CPU
```

**A 504 is the worst possible outcome**: the client got nothing, and we paid for the compute anyway.
The fix is not more capacity, it is **refusing early and saying so**.

> **The line for the presentation:** *"Under overload we return 429 in single-digit milliseconds
> with a Retry-After, instead of a 504 after sixty seconds. Same capacity, honest failure."*

---

## 2. Must-have — build these four first

### (a) Token-bucket limiter, on **tokens**, per user

Week 10, note 55. The contract is `burst + rate × T`, which is what a chat product wants.

- the unit is **tokens, not requests** — one request can be 50 or 5,000
- charge `prompt_tokens + max_tokens` **on admission** (reserve), reconcile to actual on completion
- `429` + `Retry-After` when the bucket is empty, never a silent hang

**The known weakness to raise before a TA does:** `user_id` comes from the request body and is
**spoofable** — the notebook has a whole section on this. Mitigate with a second limiter keyed on
source IP, and say out loud that real auth (week 10 Cognito/JWT) is the proper fix.

### (b) Admission control — a **bounded** queue, not an unbounded one

The midterm waiting room (notes 50-54), reused honestly.

- compute `slots_busy` from the existing `/metrics` poller — the data is already there
- admit while `queued < max_queue_depth`; beyond it, **reject immediately**
- `max_queue_depth` derived from Little's Law, not guessed:
  **`(depth ÷ slots) × seconds_per_request` must stay under `alb_idle_timeout_s`**
  ❌ *Corrected 2026-12-09 — the divisor was missing. Without it the rule yields
  `max_queue_depth = 1` at any realistic service time, which contradicts the
  "you are 3rd, about 18 seconds" example five lines below.* At 4 slots and ~28 s service,
  a 60 s budget gives **`depth ≤ 8`**.
- return **queue position and estimated wait** in the 429 body

That last point is the differentiator. Real products say "high demand, try later". Ours says
"you are 3rd, about 18 seconds" — and we can show the arithmetic that produced the number.

### (c) Output budget — cap `max_tokens`

One line of validation, and it closes the cheapest denial-of-service there is: a single request
asking for 100,000 tokens occupies a slot for minutes.

- clamp `max_tokens` to a spec'd ceiling, and reject prompts over a token ceiling
- make both **SPEC values in `stack.py`**, overridable with `-c`, like every other knob

### (d) The UI — **compulsory, and it is also the demo**

Our own single-page app, **served as static files by the FastAPI gateway**: one origin, no CORS,
no CDN in the stream path, no second thing to deploy. Full reasoning and the rejected
alternatives — llama-server's built-in page, Open WebUI, S3+CloudFront — are in `09_the-ui.md`.

**Build in this order. Everything in the first group is client-side and costs the backend nothing.**

1. streaming transcript · **optimistic echo** of the user's message · markdown + code highlight +
   copy · auto-scroll that stops when the user scrolls up · `aria-live` and keyboard send/stop
2. **Stop button** — ✅ *the abort path is now verified in llama.cpp's source: the slot is
   released within ~1 s.* What remains to test is **whether an ALB in the middle delays the
   disconnect** (`09_the-ui.md` §2) — narrower, and a good Break demo
3. **queue position and estimated wait** — this is (b) made visible
4. **live slot meter** and a **cached** badge, both straight off `/metrics`

> **Why this is worth the time even under the professor's don't-over-build warning:** items 3 and 4
> put the thesis of the project on screen while the TAs' load test is running. Rejections become
> *visible and explained* instead of looking like failures. **It is the same work as the slides,
> done once.**

Three numbers from `09_the-ui.md` §3 that should shape the UI and the capacity target:

- **English reads at ~5 tokens/sec.** Faster than that is invisible; slower is the user waiting.
- Our 2B at **4 busy slots is ~4.8 tok/s — marginally below reading speed** *(corrected from 2.8;
  see `09_the-ui.md` §3)*. At 1-2 slots it is comfortably
  above. **So the target is "keep admitted users above reading speed", not "maximise aggregate
  throughput"** — which is the real argument for the queue.
- TTFT ~1 s is the limit of held attention, and a **stall near the end of an answer hurts more
  than a slow start** (peak-end effect).

---

## 3. Also do — cheap, and explicitly requested

**A real `/metrics` endpoint.** The professor said: *"We will need your performance numbers
(/metrics) in order to tailor our Artillery load test."* Expose at minimum:

```
slots_total, slots_busy, queue_depth, tokens_per_second_single,
tokens_per_second_under_load, ttft_p50, ttft_p99, admitted, rejected_429, upstream_errors
```

**Run `scripts/measure_throughput.py` and write the numbers down.** Single-slot vs full-load
tokens/s is the measurement that makes Little's Law concrete, and we need those figures both for
the TAs and for the slides.

**Keep `stack.py` recognisably the class stack.** It is read by Claude for *"commonalities with the
stacks we designed in class."* So: extend it, do not rewrite it. Keep the `SPEC:` comment
convention, the `DEFAULTS` dict, the `ctx()` override pattern, `SERVICE_DIRS`, the init-container
dependency, both ALBs, the EMF namespace. **Add our knobs to `DEFAULTS` in the same style.**

---

## 3b. Seven concrete fixes the research turned up — all cheap, all real

These are not design choices — they are **bugs, omissions or unknowns in the current configuration**.
Sources in `research/ingress-and-streaming.md`, `research/scaling-and-observability.md` and
`research/state-and-storage.md`.

| # | Fix | Why it is not optional |
|---|---|---|
| **1** | **`/ready` that returns 503 until the model is loaded**, and point the target group at it | AWS: *"The load balancer starts routing traffic… as soon as the target passes the **first** initial health check, **irrespective of the configured threshold**."* **One passing check sends live traffic.** Raising `healthyThresholdCount` does nothing at startup — only an honest endpoint helps |
| **2** | **SSE heartbeat (`: ping`) every ~15 s** from the moment the request is accepted | The ALB idle timeout resets on every byte, so a streaming generation is safe — **but the silent gap before the first token is not.** ⚠ HTTP/2 PING frames **do not** reset it; it must be application-level bytes |
| **3** | **No `GZipMiddleware` on the SSE route**; use `StreamingResponse` and set `X-Accel-Buffering: no` | **This, not the ALB and not CloudFront, is what actually breaks SSE in practice.** Our own middleware will happily buffer the whole stream |
| **4** | **`healthCheckGracePeriodSeconds` 240 → 300**, container `startPeriod: 300` | 240 is cutting it fine against a 240 s worst-case model load, and a kill-loop during the demo is unrecoverable. 300 costs nothing. ⚠ `startPeriod` **maxes at 300** — above that only the grace period covers you |
| **5** | **`scaleOnSchedule` to raise `minCapacity` before the TA's window** | Reactive autoscaling **cannot** respond inside a 15-minute test: AWS's own benchmark is 386 s to provisioned, **before** our 60-240 s model load. AWS explicitly recommends scheduled scaling *"when capacity is needed immediately"* |
| **6** | ✅ ~~Ten minutes with `curl`~~ — **answered from source, no test needed.** llama-server **queues unboundedly and forever**: `queue_tasks.defer()` onto an uncapped `std::deque`, no 429, no shed, the only 503 being `"Loading model"` | **The admission queue at the gateway is therefore the only backpressure in the system.** Replace this test with the one that *is* still open: does an **ALB** delay disconnect propagation? (`09_the-ui.md` §2) |
| **7** | **Publish a `0` for every custom metric at startup** | A brand-new CloudWatch metric takes **up to 2 minutes to be readable and 15 to appear in `list-metrics`**. Without this the TA's first graphs are empty |

### And the chart that proves the whole thesis

A **429 comes from our gateway**, so it lands in `HTTPCode_Target_4XX_Count`. A **504 comes from
the ALB**, so it lands in `HTTPCode_ELB_504_Count`. **Two different namespaced counters on one
graph:**

| | graceful 429 | saturated 504 |
|---|---|---|
| `HTTPCode_Target_4XX_Count` | **rises** | flat |
| `HTTPCode_ELB_504_Count` | **flat at 0** | **rises** |
| `TargetResponseTime` | low and flat | climbs to the timeout and pins |

> **That needs no narration.** Build it as a CDK `Dashboard` with **`periodOverride: INHERIT`**
> (the default silently re-periods graphs and throws away your 10-second resolution) and a pinned
> `start`/`end` window, so the evidence screenshots are reproducible.
>
> ⚠ **Two metrics to keep off the slide:** `SurgeQueueLength` **does not exist on ALB** (Classic
> only), and `RejectedConnectionCount` is the **ALB's** connection ceiling, not ours — it will be
> flat zero and presenting it as our rejection metric is the classic misread.

---

## 3c. The reviewer pass — 2026-12-09, ranked by value per hour

A reviewer agent read the whole folder looking for what is missing. **These are its findings, not
yet adopted** — the final shape waits on the TA/professor confirmations (`00_design-catalogue.md`
§open questions). But the top three are close to free and should go in regardless.

### ⚠️ The zero-hour warning that outranks every feature

> ### ✅ VERIFIED against Artillery 2.0.34 source — **a 429 is scored as a SUCCESS by default**
>
> The reviewer's warning was **overstated for the default case, and real for two specific
> configs.** Read from `engine_http.ts` and `runner.ts` on `main`:
>
> - `requestParams.throwHttpErrors = false` — the HTTP engine explicitly disables throw-on-non-2xx.
> - A VU is marked failed **only if the scenario callback receives an error**; the status code is
>   never consulted. So a 429 increments **`vusers.completed`**, leaves **`vusers.failed` at 0**,
>   records `http.codes.429` and `http.response_time.4xx`, emits nothing under `errors.*`, and
>   **the process exits 0.**
> - **`Retry-After` is ignored entirely** — `requestParams.retry = { limit: 0 }` is hard-coded,
>   overriding Got's default, which *would* have honoured it. Artillery neither waits nor retries.
>
> **The two ways it flips to a wall of failures, both of which depend on the TA's scenario:**
>
> | Config | What happens |
> |---|---|
> | `capture` / `match` on the response body — **strict by default** | a 429 body lacking the captured field → `vusers.failed` **and** `errors.Failed capture or match` |
> | `expect` plugin with `statusCode: 200` (opt-in, but bundled) | `plugins.expect.failed.statusCode` increments and **the run exits 21** — an undocumented exit code, source-only |
>
> **So the mitigations below are still worth doing — but as insurance against the grader's config,
> not against a certainty.** And there is now a better one than all of them:
>
> 🎯 **Ship the TAs a `load-test.yml` whose `expect` lists `statusCode: [200, 429]`.** That makes
> the designed behaviour read as intentional *in their own tooling*, and it is the single cheapest
> risk reduction available. `break_scenarios.py` and `load-test*.yml` are already listed as
> missing in `01_the-brief.md` — this is the reason to write them.
>
> Three further mitigations, all cheap:
>
> 1. **Lead the presentation with it** — *"a 429 with `Retry-After` is our designed success case,
>    and here is the metric that proves it"* — **before** the test runs, not after.
> 2. **Prefer X6 (queue-in-stream)** as the default path (`11_combinations.md` §5).
>    Queued-then-served is a 2xx with honest latency: success in *their* report, and a better
>    product.
> 3. **Hand the TAs the `/metrics` series** that separates `rejected_429` from `upstream_errors`
>    from `timeouts`, so the three cannot be collapsed into one number.

### The cheap wins, in order

| # | Item | Time | Why |
|---|---|---|---|
| 1 | **Liveness check at dequeue** — `await request.is_disconnected()` the moment a slot frees | 30 min | **The cheapest real throughput win available.** Under a load test with client timeouts, never admitting a request whose client already gave up is pure recovered capacity. The Stop-button argument applied to the queue |
| 2 | **Size the httpx pool to `n_parallel`** — `httpx.Limits(max_connections=n_parallel, ...)`, one long-lived client | 15 min | Smaller than the concurrency limit = a second **invisible** queue inside our own process; much larger = the pool stops being a control. And it is **Week 3's connection pool appearing literally inside the system that is a metaphor for it** |
| 3 | **Raise the gateway to 1 vCPU, and graph its CPU** | 15 min, +$0.02/hr | ⚠️ **Unexamined risk:** the gateway is specced at **0.5 vCPU**. Python doing SSE fan-out + per-token relay + metrics at 0.5 vCPU can become the bottleneck — and the symptom (rising TTFT) is **indistinguishable from inference saturation.** Put `CpuUtilized` for *both* services on the dashboard |
| 4 | **Disable send while that tab has a generation in flight** | 10 min | One line. Stops one user holding two slots — directly raises users-per-slot in the Little's-Law model the whole project is about |
| 5 | **Computed `Retry-After`** = `queue_depth × mean_service_time`, from live metrics | 20 min | Turns a retry herd into smooth re-arrival. The queue arithmetic shown to the client instead of described on a slide |
| 6 | **Slot-count drift detector** — publish our in-flight count *and* llama-server's `requests_deferred`; alarm on divergence | 30 min | `requests_deferred > 0` means **our queue is not authoritative** and work has leaked into llama.cpp's unbounded deque. **That line pinned at zero for the whole run is stronger proof the design works than showing 429s** |
| 7 | **Pre-warmed suggestion chips** — 4–5 prompts whose answers are cached during warm-up | 45 min | Every first impression is instant, the cache badge appears honestly on screen, and it is a UI feature that **changes the capacity math** rather than just looking nice |
| 8 | **Shortest-job-first + aging** in the admission queue — `heapq` on `prompt_tokens + max_tokens` | 1–2 h | The sharpest answer to *"why does the gateway own admission when llama.cpp already queues?"* — **because llama.cpp's deque is strict FCFS with no priority field and no preemption, and ours can be reordered.** In pattern terms this is what makes a queued request a **Command** object rather than a blocked coroutine ⚠️ *caveat to present: SJF makes the displayed queue position non-monotonic — a user can be overtaken* |
| 9 | **Cost-per-answer meter** — slot-seconds per answer → dollars, under each response and in `/metrics` | 1 h | Nobody else in the class will have it, and it makes `03_the-unit-argument.md` **visible rather than asserted**. State the assumption on the slide (amortised task cost ÷ slots = marginal cost only when all slots are busy) — stating it is what makes it rigorous rather than cute |
| 10 | **Bulkhead / express lane (X8)** | 1 h | Repairs a **hollow entry** in `08_course-mapping.md`: Bulkhead currently maps to a feature that was cut. Second graphable claim: under a flood of long prompts, short-prompt TTFT stays flat |
| 11 | **Live "what the load test is doing" strip** in our UI — 60 s rolling sparkline of admitted/queued/rejected over SSE | 2 h | **The room watches the grading happen on our own screen.** Also the **Observer** pattern with the browser as observer — which lets the event tail be cut without losing the mapping |
| 12 | **In-flight coalescing (X7)** | 3–4 h | Biggest raw capacity effect against the *actual* grading workload. **Also the only item here with real implementation risk** — cut this before cutting 1–11 |

### Patterns the infrastructure already demonstrates, for free

- **ECS deployment circuit breaker** is a Circuit Breaker you *configure* rather than implement.
  ⚠️ Trap already researched: rollback needs a prior COMPLETED deployment — **do one known-good
  deploy well before the 17th.**
- **The init container with `ContainerDependencyCondition.SUCCESS`** is dependency injection at
  the infrastructure level — the model is *injected* into the task, not baked into the image,
  which is why swapping models is a config change.
- **The internal ALB is a Proxy**; **the gateway is a protection Proxy implementing the same
  OpenAI-compatible interface as the thing it protects.** That interface identity is *why* X11's
  bypass is a one-line change — the pattern explains the demo.
- **`least_outstanding_requests` is a Strategy selected by configuration**, and LOR is the correct
  one for variable-length generations — which is also the reason to reject ALB Target Optimizer,
  since it forces round robin.
- **`NoopRateLimiter` in the reference stack is the Null Object pattern.** Naming it, and naming
  X11's bypass as "selecting the null implementation", ties the control group to the course's
  actual subject.
- **ECS task scale-in protection wrapped around slot occupancy** (`ProtectionEnabled=true` while
  generating) — in the research, not in the build plan. Cheap, and the best Defend answer there is.

### Operational items nobody had named

- ⚠️ **The ALB DNS name changes on every destroy/deploy.** If anything is pre-shared with the TAs,
  a morning-of redeploy breaks it. Share the URL at demo time, or spend $0.50 on a hosted zone.
- **`enableExecuteCommand` on the services.** Free insurance: a shell into the running task at
  10:55 on the 17th beats guessing.
- **A spend alarm** — the one guard against a forgotten `cdk destroy`.
- **Graviton is the *lower*-risk choice if developing on Apple silicon** — local Docker is natively
  arm64, so the image tested is the image deployed. Pair with the 5-minute `/proc/cpuinfo` CPU-part
  probe (`research/model-and-quantization.md` §5): `0xd0c` would mean no i8mm and roughly **half**
  the throughput — a fact to have **before** publishing a `/metrics` number the test is tailored to.

### The lever nobody treated as a lever

> **The reported `/metrics` define the test.** The professor said the TAs tailor the Artillery load
> to our numbers. **Report an envelope, not a number:** single-slot tok/s, 4-slot aggregate, the
> derived sustainable arrival rate, and **the arrival rate at which we intend to begin rejecting** —
> plus cached and uncached throughput as separate figures so the cache cannot be accused of
> inflating the headline. *A system tested at the point it documented will behave as documented.*

---

## 3d. What the reviewer would cut — ⚠️ recommendations, not yet adopted

| Cut | Reason |
|---|---|
| **The g6.xlarge + vLLM GPU benchmark run** | Highest cost per unit of value in the plan. The $0.22 is irrelevant; the cost is the **G-instance quota (defaults to 0 vCPUs, approval time unknown, eight days left)** plus GPU AMI, drivers, a different model format and a vLLM container. Replace with `llama-bench` on CPU plus **clearly-cited** published L4 figures. The slide survives intact, and *"we did not run it because the quota approval was a deadline risk we chose not to take"* is itself a competent engineering answer |
| **D23's second model, as deployed infrastructure** | Two `llama-server` processes **share the same 4 vCPUs and the same memory bandwidth** — the 0.8B lane only hits ~35 tok/s when the 2B lane is *idle*, which is not the condition the downshift exists for. **X9's brevity lane** delivers the measured 1.98x with no second download, no second process and no thread-split nobody has sized. *(Reviewer's reasoning, not a measurement — if we keep D23, `llama-bench` both lanes running simultaneously first.)* |
| **The SNS→SQS event tail and its consumer Lambdas** | Several hours of CDK and three more things to break, for an Observer/Command mapping that item 11 above demonstrates **visibly, on stage**, in two hours. Keep one EMF log line as the ledger. **↻ Revisited — the tail shipped, without SNS or SQS.** The cheap half of this call was right and the conclusion was not: a Redis stream with a consumer group gives at-least-once, replay and parallel consumers for one `XADD` on the producer and one small Fargate task on the other end — no new managed service, no Lambdas. `AnalyticsWorker` drains it to a partitioned S3 lake. SNS→SQS remains unbuilt, and is now a swap of one component rather than a feature that does not exist. **↻ Revisited again (2026-12-14) — it is SNS→SQS after all, and the swap cost what it was claimed to cost.** The stream was right about price and wrong about one failure: a row the worker can never parse has only two endings on a stream — ack it and lose it, or retry it forever — and `MAXLEN` shed the *oldest* events, which is the history a lake exists to keep. SQS redrives a poison message to a dead-letter queue after three receives and holds 14 days. `SnsSink` replaced the producer, receive/delete replaced `XREADGROUP`/`XACK`, and still no Lambdas |
| **WAF** | Its rate-based rule evaluates over a **five-minute window** — it cannot act inside a fifteen-minute test, and it cannot see *tokens*, the unit we rate-limit on. **Cut it and name the window as the reason;** that rejection scores better than the component would |
| **The shared state tier**, if the gateway stays at one task | With `desiredCount: 1`, an in-process dict is **correct** — X2's argument, stated as a deliberate choice. Removes a service, a VPC endpoint and an IAM policy from `stack.py`. *(It comes back if X10 is built, and that dependency is the slide.)* |
| **ALB Target Optimizer** | Unverified on Fargate, control port immutable after creation, and it **forces round robin** — costing `least_outstanding_requests`. A strong rejection slide and a terrible thing to find broken on the 16th |
| **Breadth in the presentation itself** | Twenty-five designs cannot be presented in twelve minutes. The folder's own best line — **the rejections cluster into three causes, not twenty-five** — is one slide; the three-property table (zero / GPU / stream, pick two) is the second. Everything else is Q&A ammunition |

---

## 3e. The adversarial review — 2026-12-09. ⚠️ Read this before building anything

A second reviewer agent read the folder hostilely and found twelve substantive problems. Its
findings were **independently verified before being recorded here** — the greps and the arithmetic
were re-checked, not taken on trust. The errors below are corrected in place throughout the folder.
**What remains here are the decisions nobody has made.**

### ⚠️ #1 — The capacity number is the single most dangerous thing in the project

The folder said **"4 slots, 5-30 s each, so ~0.3-2 req/s"**. Two errors stacked:

1. **The arithmetic is wrong on its own terms.** `slots ÷ seconds_per_request` = 4/30 = **0.13**
   to 4/5 = **0.80**. Never 2.
2. **The 5-30 s premise was optimistic.** On the corrected per-user rate, a slot is held for
   `TTFT + n_predict ÷ rate`:

| slots | per-user | 128-token answer | 256-token answer |
|---|---|---|---|
| 2 | 7.2 tok/s | 18.8 s → **0.106 req/s** | 36.6 s → **0.055 req/s** |
| 4 | 4.8 tok/s | 27.7 s → **0.144 req/s** | 54.3 s → **0.074 req/s** |

> **The real sustainable arrival rate is ~0.05–0.15 req/s. One request every 7 to 20 seconds.
> The folder's headline was 13–40x too high.**

**Why this is the worst possible error to make here:** `04_decisions.md` §1 established that
**the TAs tailor the Artillery load to the numbers we report.** Report ~2 req/s and they build a
test at ~20x our capacity: the demo is a wall of rejections with no usable latency curve. Report
0.05 and the test is trivial and proves nothing.

> ### 🔴 DECISION OWED — what goes in `/metrics`
> **Report an envelope, not a number**, and report it in the units the test is built from:
> - single-slot tokens/sec (measured, `llama-bench`)
> - 4-slot aggregate tokens/sec (measured, `llama-batched-bench`)
> - **the derived sustainable arrival rate at our chosen output cap**
> - **the arrival rate at which we intend to begin rejecting** ← this is the one that shapes the test
> - **cached and uncached throughput as separate figures**, so the cache cannot be accused of
>   inflating the headline
>
> None of these exist yet. All come from one `llama-bench` run.

### ⚠️ #2 — Three of our four headline features break on a single-source load generator

**Nobody had considered what Artillery actually is: one IP, probably one user id, probably one
payload.** Each of these is defensible with a config decision — but no such decision exists.

| Feature | What happens | Decision owed |
|---|---|---|
| **WAF per-IP rate rule** | ⚠️ **Blocks the graded load test wholesale, before the ALB.** The TAs' result would be a wall of 403s and **zero evidence of anything we built** | Exempt the source, or **cut WAF** (which §3d already recommends, for a different reason) |
| **Second limiter keyed on source IP** | Same failure, one layer down | Key it on something else, or drop it |
| **Per-user token bucket** (`user_id` from the body) | Artillery sends one id or none → the whole test drains **one** bucket → everything after the first burst is 429 regardless of actual load | Key on `user_id` **falling back to a per-connection id**, so a single-id flood still spreads |
| **Exact cache** | If the scenario replays a fixed prompt, the cache serves **~100% of the run with zero slot-seconds**. Reported throughput becomes a measurement of a Python dict, and the admission controller — the actual assignment — **never fires once** | Report `cache_hits` / `coalesced` / `generated` as three counters, **and** offer the TAs a cache-bypass header. Both, not either |

The folder noticed the cache hazard twice and resolved it neither time.

### ⚠️ #3 — The health check as currently specified kills the task mid-demo

Two files give incompatible advice and nothing reconciles them:

- `10_cold-start.md` §6 and this file's §5 schedule **a `/health` that does a 1-token generation**.
- `research/scaling-and-observability.md` specifies `interval 10`, `timeout 5`,
  `unhealthyThresholdCount 5`.

> **A generation-based probe at `timeout 5` cannot pass when all slots are busy** — which is the
> *defined state* during the Artillery run — because llama-server has no rejection path and the
> probe simply **queues** behind the load. Five failures × 10 s = the target deregisters **~50 s
> into saturation**. ALB has no healthy targets → every client gets 503 → ECS restarts the task →
> 60–240 s model reload. **Mid-demo, unrecoverable.**
>
> **Fix: a flag-based `/ready` that reflects "model loaded" and nothing else.** Never put work on
> the health path that contends for the resource under test. That sentence is also a good slide.

### 🔴 #4 — The one knob the whole capstone is about has no decided value

After 5,000 lines, **no file states what `inference_slots` will be set to.** The corrected
numbers made this genuinely harder, not easier: at 4 slots per-user is 4.8 tok/s against a 5 tok/s
reading-speed floor — *marginal*, where the old (wrong) 2.8 made "cap at 2" obvious.

**Decide and state the policy**, because the policy *is* the argument:
- **`--parallel 2`** optimises *well-served* users — every user beats reading speed.
- **`--parallel 4`** optimises *served* users — ~60% more sessions, all slightly under.

Either is defensible. **Shipping the default without saying which you chose is not.**

### 🔴 #5 — Three files each nominate a *different* system as "the answer"

In a folder whose stated purpose is to have exactly one:

| Says | Which system | Includes |
|---|---|---|
| `00_design-catalogue.md`, `README.md`, this file §4b | **D3 + D23** | …and **Redis/Redis**, per D3's own definition |
| `11_combinations.md` §5 | **X1** — *"⭐ This is the answer"* | DynamoDB, **"$0 idle, no ElastiCache, no second store"** |
| this file §4 | neither | **deletes conversation storage from scope** — *"no sidebar, no history, no regenerate"* |

And `02_cost-model.md`'s Finding 7 agrees with X1 against D3. **These cannot all ship.**

> **Recommended resolution, for Yash to confirm:** **D3 + X9**, with **in-process state at
> `desiredCount: 1`** — no ElastiCache, no DynamoDB. That is X2's argument stated as a deliberate
> choice rather than a shortcut (*"correct **only** because there is exactly one gateway task"* —
> which is a precise, defensible sentence and a better slide than a store nobody needs). The
> store comes back **only** if X10's gateway autoscaling is built, and that dependency is itself
> the slide. Whichever way it goes, **pick one and make all three files say it.**

### ♻️ #6 — Two scheduled tests are already answered; reclaim the time

| On the schedule as "to test" | Already answered, from source |
|---|---|
| *"the single highest-risk unknown in the project"* — does an abort free the slot? | ✅ **Yes, within ~1 s.** `SERVER_TASK_TYPE_CANCEL` is posted to the **front** of the queue by the response reader's RAII destructor. `research/concurrency-and-batching.md` §1. **The residual risk is the ALB in the middle, not llama.cpp** — that is the part worth 10 minutes |
| *"Ten minutes with `curl`: what does llama-server do when every slot is busy?"* | ✅ **It queues, unboundedly, forever.** No 429, no cap, no shed. The "server busy 503" circulating online is **Ollama's**. `research/concurrency-and-batching.md` §6 |

### Other verified errors, now corrected in place

- **The "utilisation cancels" claim in `03_the-unit-argument.md` is a sleight of hand.** See the
  correction box in that file — it compares each platform **at its own utilisation**, not at the
  same workload, and it contradicts `02_cost-model.md`'s own ~45 tok/s break-even.
- **Stale `2.8 / 5.6 tok/s` figures** survived in four files after the correction landed in two.
  Fixed.
- **`Q3_K_S is faster`** survived in `10_cold-start.md` and `11_combinations.md` after being
  retracted in `04_decisions.md`. Fixed.
- **The `~2.9x slower than vLLM` figure** was still load-bearing in pruning **rule R2**. Fixed —
  R2 now rests on the stronger fact (no quantized ARM path at all).
- **`11_combinations.md` contradicted its own correction box seventy lines later** (*"adding slots
  … the one move that cannot help"*). Fixed.
- **The queue-depth sizing rule is missing its divisor** — `depth × service_time` should be
  `(depth ÷ slots) × service_time`. As written it yields `max_queue_depth = 1`, which contradicts
  the "you are 3rd, ~18 seconds" example four lines below it.
- **The admission signal is specified two ways**, and the `/metrics`-poller version is **racy** —
  it admits on data up to one poll interval stale, which is exactly wrong under a ramp. Use the
  `asyncio.Semaphore` sized to `--parallel N`.

### The reviewer's closing line, which is the right one

> **There are ~5,200 lines of design research and zero lines of code.** The checkpoint in two days
> needs three working stages. **Every stale number above is downstream of the single `llama-bench`
> run that has not happened.** The professor's own warning — *"the more features you add, the more
> chances something goes wrong"* — applies to the design folder as much as to the system.

---

## 3f. ✅ Three of the open items just closed — and the mode changed

**2026-12-09, later the same day.**

### The mode

**Exploration, not selection, until the professor or TA confirms requirements.** The research is
deliberately broader than the build will be: the point is that when requirements land, building
starts the same day with the design already costed. **This does not change the warning above.**
Five thousand lines of research and zero lines of code is still the risk, and the checkpoint is
still in two days. **Research breadth and build scope are separate decisions and must stay so.**

### Closed by the cold-start research pass (`research/cold-start-fargate.md`)

| Was open | Now |
|---|---|
| **#3 — "the health check kills the task mid-demo"** | ✅ **Confirmed and sharpened.** The correction already made here was right. Two sourced additions: **`HealthyThresholdCount` does not apply at initial registration** — one passing check routes traffic, so raising the threshold buys nothing on startup. And **CDK silently defaults `healthCheckGracePeriod` to 60 s** when an ALB is attached, which is *shorter than our 45–85 s cold start* → kill-and-replace loop. Both fixed in `10_cold-start.md` |
| **"startPeriod 300 is thin against a 240 s model load"** | ✅ **The 240 s was never sourced. Withdrawn.** Model read is ~2–10 s; total cold start 45–85 s. The setting stays, the panic does not |
| **"measure the three model-load paths"** (item 4 of the old to-do) | ✅ **Mostly answered without measuring.** EFS costs **$0.0384 per task start** vs **$0.000032** for S3 ranged GETs — ~1,200×, and Bursting mode is a trap. S3 is fastest to first token; baking in is simplest; the difference is ~10 s on a deploy we watch once. **One instrumented launch would still settle the last three gaps** — and it is now a 5-minute job, not a research project |

### 🚨 The one new action item, and it outranks most of §3c

**Raise the ALB idle timeout before the graded run.** The 60 s default will turn long CPU
generations into **504s that get read as instability in the load test**. `research/scaling-and-observability.md`
already prescribes `idle_timeout 120` — but that **silently doubles the budget the entire
`safe max_tokens` table in `04_decisions.md` §2 derives from.** Pick one, re-derive the table, and
say on the slide that the value was changed deliberately. **Leaving these two inconsistent is how
a demo produces numbers nobody can explain.**

---

## 3g. ✅ All four tracks landed — 2026-12-09, same day. What actually changes the build.

### 🔧 Four one-line changes, ~1 hour total, that outrank most of §3c

| # | Change | Why | Where |
|---|---|---|---|
| 1 | **`-b 256`** (logical batch; **not** `-ub`) | llama.cpp mixes prefill and decode in the *same* forward pass. At the default `-b 2048` **one 2-page upload takes every other user's inter-token gap from 0.21 s to ~20.9 s — 101×.** `-b 256` → 2.8 s | `research/file-upload-and-features.md` §2 |
| 2 | **Set `--n-predict`** | Defaults to **`-1` = infinity.** One request with a huge `max_tokens` holds a slot indefinitely, **costs nothing to send, and WAF cannot see it** | `research/security-threats.md` §4 |
| 3 | **Lower `-to`** from its **3600 s** default | This is what lets a slowloris hold a slot for an hour | same |
| 4 | **`--no-slots`** behind the ALB | `--slots` is **enabled by default** and leaks live slot occupancy — exactly the feedback an attacker wants. Scrape it internally instead | same |

> **The sentence that justifies the whole gateway:** llama-server's README documents **no rate
> limiting and no per-client concurrency cap** beyond `--parallel`. Say it that way on the slide.

### 🔧 Two ~30-minute changes with disproportionate grading value

- **Do not auto-render remote images.** Click-to-load placeholder showing the destination hostname,
  plus `Content-Security-Policy: img-src 'self' data:` as a backstop. **19 shipped products were
  breached through this exact channel and every vendor's allowlist was then bypassed.** This is the
  best single slide available to the project.
- **Starve the task role.** On Fargate **no network control** — not security groups, not NACLs, not
  Network Firewall, not iptables — stops a process reading its own task-role credentials at
  `169.254.170.2`. AWS documents verbatim that *"security groups do not filter traffic destined to
  and from … Amazon ECS task metadata endpoints."* **IAM is the only control.**

### ✅ What the tracks closed

| Was open | Now |
|---|---|
| **T1 — does a 1/8 L4 get 1/8 of the bandwidth?** | ❌ **No — it gets 100% while scheduled, 0% while not.** But **AWS does not publish which vGPU scheduler they use**: best-effort → ~73 tok/s, fixed-share → **~9 tok/s, below our CPU baseline at 1.5× the price**. An **8× spread on an undocumented setting**, plus **CUDA profiling is disabled on vGPU**. **Recommendation: no g6f.** And its cost table was wrong by 25% — it compared against the x86 rate |
| **T3 — can we run something bigger than 2B?** | ✅ **Yes, and not via a GPU.** **MoE + RAM.** 8→24 GiB costs **+2.8¢/demo** and buys a 35B-total/3B-active model at ~8.6 tok/s vs the 2B's 11. llama.cpp's CPU MoE is a true sparse gather — **8.3× measured** at equal footprint, and it keeps the ARM repack fast path |
| **T2 — upload naive or RAG?** | ✅ **Neither crosses over — a slot holds 1.1 pages.** A PDF page is **1,013 tokens (measured, 3 real papers)**. **Cut full RAG** (12–16 h, looks identical on screen to a one-page cap) |
| **T2 — tool calling with streaming?** | ✅ **Works.** The May-2025 "it doesn't" claim is obsolete. Tool block costs **491 tokens (measured)** but is **cacheable** — so trimming schemas is the wrong fix; **not putting a timestamp above them** is the right one |
| **T4 — what is the security posture?** | ✅ **Bound the blast radius; never claim prevention.** 12 published defences with near-zero reported attack success were taken **above 90% under adaptive attack** — and an adapting classmate is exactly this threat model |

### ⚠️ Two things this creates rather than closes

1. **Tool calling drops the sustainable arrival rate ~30%** (≈59 s/turn vs 41.6 s). **Expose two
   endpoints and tell the TAs which is which**, or the tool path reads as a bug in the load test.
2. **Artillery's `config.http.timeout` defaults to 10 s**, and its HTTP engine documents **no SSE
   handling** — so a plain `post` step measures **total generation latency, not TTFT.** Raise the
   timeout, and **say explicitly which one you measured.** Silently conflating them costs marks.

### 🔧 Twenty-five minutes of dependency pins that remove more risk than everything else combined

| Pin | From | To | Why |
|---|---|---|---|
| **`pypdf`** | 6.16.1 | **6.21.4** (or 7.3.1) | **26 published advisories, 16 reachable from plain `extract_text()`**, including hard infinite loops |
| **`lxml`** | *(unpinned)* | **6.2.1** | `python-docx`'s floor is `lxml>=3.1.0` and **resolution will not do it for you.** 6.2.0 is **not** sufficient |
| **`Pillow`** | *(optional extra)* | **omit entirely** | It is an *optional* extra of pypdf, guarded by try/except; **text extraction never needs it.** Dropping it removes **214 advisories** from the tree at zero functional cost |

> **All of the pypdf exposure is availability-only** — every CVSS v4 vector is `VC:N/VI:N/VA:H`.
> There is no confidentiality or integrity path. **That is the argument for spending the hardening
> budget on resource bounds and liveness rather than on sandboxing against code execution** — and
> it is a much better slide than a CVE list.

### 🚨 Four "defences" in this space that do not work — all measured

1. **`try/except` around the parser.** It converts a raised exception into a 500 and does **nothing**
   about CPU burn, memory growth, or an infinite loop. `except Exception` **never fires** on the
   infinite-loop CVEs, because they never raise — they just never return.
2. **A thread + `concurrent.futures` timeout.** Python cannot kill a thread. The timeout stops *you
   waiting*; the worker keeps a core pegged. **One bad PDF per worker, permanently.**
3. **`SIGALRM`.** `signal.signal()` raises `ValueError: signal only works in main thread of the main
   interpreter` — which is exactly where FastAPI runs sync endpoints. And a Python signal handler
   **cannot interrupt an in-flight C call**: measured, lxml finished a 0.18 s parse despite a 0.05 s
   alarm, the exception surfacing only at 0.25 s.
4. **Starlette's `max_part_size`.** Read from source: it applies **only to non-file fields.**
   **File parts have no size check at all.**

> ✅ **A `multiprocessing` (spawn) child with `resource.setrlimit` + `join(timeout)` + `kill()` is the
> only mechanism that actually bounds this.** ~40 lines, three independent bounds. Use **spawn, not
> fork** — forking a process holding the model copies its address-space accounting into the child's
> `RLIMIT_AS`. ⚠️ **Fargate has no swap** (`maxSwap`/`swappiness` are invalid), so a memory spike is
> a **hard kill, not a slowdown** — which is exactly why `RLIMIT_AS` (fails with `MemoryError`) beats
> relying on the cgroup limit.

### ⚠️ And one measured surprise about DOCX

**`python-docx` amplifies memory ~22× on *benign* input and reads every part eagerly.** An
instrumented 37 KB DOCX pulled **828 KB across 18 parts** — including `word/media/image1.png` and
`docProps/thumbnail.jpeg` — to reach the **2,372 bytes** of `word/document.xml` actually wanted.
Every read is an uncapped `ZipFile.read()`. **Cap decompressed bytes, not upload size.**
CPython's `zipfile` has **no compression-ratio guard** — its one bomb check is for *overlapped
entries* — and `ZipInfo.file_size` comes straight from the attacker-controlled central directory.

### 🚨 The three numbers to measure before any of this goes on a slide

1. **Prefill tok/s on the actual Fargate task.** Every wall-clock figure in the upload analysis
   scales linearly off a **COMMUNITY** 99 tok/s anchor measured on an Intel i7. It is not ours.
2. **MoE prefill on 4 ARM vCPU.** Sparse gather helps decode, **not** prefill. **No figure exists
   for a 30B-A3B on this hardware** — this is the one number that can kill the bigger-model plan.
3. **`llama-bench` on ARM** for whichever model is chosen — it converts the entire derived
   throughput table to measured, and it is a 5-minute job.

---

## 4. Deliberately skip — and say in the presentation that we skipped them

Naming a cut with a reason scores better than a half-built feature that breaks live.

| Skipped | Why |
|---|---|
| conversation storage / the DAG (`07_the-hard-parts`) | the API is **stateless by design**, like the real Messages API. **UI cost:** no sidebar, no history, no regenerate — say so, and name Postgres as the fix |
| generated conversation titles | **a title costs a slot.** First 40 chars of the prompt instead — a good two-line slide on its own |
| resumable streams on reload | needs a Redis stream buffer; D3 has the Redis, but it is one more thing to break. **Roadmap slide**, with the Vercel `resumable-stream` pattern named |
| Open WebUI / LibreChat | it would become the thing being demoed instead of our design, and it cannot show queue position or slot state (`09_the-ui.md` §4) |
| prefix-affine routing, P/D disaggregation (`research/serving-mechanics`, `archive/04_design-axes`) | **one inference task**; there is nothing to route between |
| GPU on Fargate | CPU is explicitly fine; GPU costs more for a 15-minute demo |
| multi-task autoscaling | model load time (`health_grace_s` = 240) makes scale-out useless inside a 15-minute window — **and that is itself a great slide** |
| full Cognito/JWT auth | too much for 8 days; name it as the correct fix for the spoofable `user_id` |
| the three-way architecture split (`archive/03_architecture-style`) | over-engineered for a given core |

---

## 4b. Submit = present — what that changes

**What gets deployed is what gets presented.** There is no "safe submission plus impressive
slides" split. One system: **D3 + D23** (the class stack, plus the limiter / queue / budget, plus
the cache and event tail, plus our SPA, plus **a second smaller model behind a Strategy router**).

`00_design-catalogue.md` has the full reasoning. The two consequences here:

1. **D23 is now in scope** — a ~1B model alongside the 2B, and a router that downshifts under
   load to keep users above reading speed. **No new AWS service** — but ❌ *not* "no new failure mode" (§3d): a second
   model file and a Strategy in the gateway. Build it at step 5 below, after everything else works.
2. **The GPU run stays** — it is *measured evidence about* the submitted system, not a second
   system, so it does not violate submit = present. ⚠ **But the EC2 quota `Running On-Demand G
   and VT instances` defaults to 0 vCPUs — request the increase now or the run cannot happen.**

## 5. Plan to 17 December

| When | What |
|---|---|
| **Today-Wed** | All three stages from the notebook: native `llama-server` → docker-compose → `cdk deploy`. **Get this working before touching any feature.** Record single-slot tokens/s. |
| **Thu 11 Dec** | Checkpoint met. Watch the Artillery demo in class — the load shape he shows is the load we will be tested with. Grab `load-test.yml` if it is released. |
| **Fri-Sat** | Build (a) limiter, (b) admission control, (c) output budget. Local docker first, then deploy. **Test the abort path early** — four generations, kill four clients, `/metrics` must show 0 busy slots. |
| **Sat-Sun** | Build (d) the UI against the local docker stack. Group 1 features first; stop if group 3 is not finished. **Fix the `/health` check to require the model loaded**, not just the port open (`10_cold-start.md` §6). |
| **Sun** | Run `measure_throughput.py` and the break scenarios. **Capture the dashboard screenshots now** — the CloudWatch graphs are the best evidence we will have, and they are free to collect while testing. |
| **Sun-Mon** | **(stretch) D23**: second model + Strategy router + model picker in the UI. **Only if steps 1-4 are deployed and healthy.** |
| **Mon-Tue** | Slides. Rehearse to **12 minutes with a timer**. |
| **Wed 16** | Full dress rehearsal: `cdk deploy` from scratch, confirm healthy, smoke test, `cdk destroy`. **Time the deploy** so we know when to start on Thursday. |
| **Thu 17** | Deploy early, confirm healthy **before** arriving. Present. Then `cdk destroy`. |

---

## 6. The presentation is half the grade

Peers vote. 12 minutes. Suggested shape:

1. **The problem in one slide** — 4 slots, ~28-54 s each, so **~0.07-0.15 req/s**. Little's Law, one formula. *(Corrected 2026-12-09 — it used to say 0.3-2 req/s, which was both arithmetically wrong and built on retracted tok/s figures. See §3e.)*
2. **The architecture diagram** — the given core, with *our* additions highlighted.
3. **The three things we added**, one slide each, each with a number.
   **Demo them live in our own UI** — queue position and the slot meter turn an abstract claim into
   something the room can watch happen.
4. **The money slide: before and after.** Same Artillery load, ungated vs gated. 504s and timeouts
   on the left; 429s with Retry-After and a flat TTFT on the right. **A CloudWatch screenshot of
   both beats any amount of talking.**
5. **What we deliberately did not build, and why.**
6. **The UX number nobody else will have** — English reads at ~5 tok/s, so capacity planning is a
   UX decision, not a throughput one (`09_the-ui.md` §3).
7. **The honest weakness** — spoofable `user_id`, and what would fix it.

**Rehearse against a timer.** Twelve minutes is shorter than it sounds, and being cut off mid-demo
in front of the people voting on you is the avoidable disaster here.
