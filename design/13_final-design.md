# 13 — The Final Design

**Decided 2026-12-11.** Presentation: **Thursday 17 December**.
Supersedes the open questions in `04_decisions.md` §3 and the CPU framing in `research/model-survey.md`.

> Diagrams are Mermaid — open in a markdown preview.

---

## 1. The decision, in one table

| Axis | Choice | The deciding reason |
|---|---|---|
| **Substrate** | **ECS on EC2, `g6.xlarge`** (1× NVIDIA L4, 24 GB) | Cheapest card with **native FP8** (Ada sm_89). Fargate has no GPU. |
| **Engine** | **vLLM v0.35.0** | The only engine whose hardware list **explicitly names L4**. Serves `/v1/chat/completions` natively — which our gateway already calls. |
| **Model** | **Qwen3-14B-AWQ (4-bit)** | **Measured best on this exact card + engine.** Dense GQA, so no exposure to vLLM's hybrid-model bugs. |
| **Topology** | **Synchronous two-tier + event tail** | Artillery grades a **synchronous** HTTP response. Async on the request path measures enqueue latency. |
| **Gateway** | **Fargate, FastAPI**, min 2 tasks | Cheap, already built, keeps the graded request contract intact. |
| **Shared state** | **ElastiCache for Redis** — limiter + admission counters. *(`cache_engine` defaults to `redis`, and compose runs Redis too — one engine end to end)* | **Required for correctness** once the gateway scales past one task (§4) |
| **Admission threshold** | **38 in flight** = batch 8 + queue 30 — derived so `wait + generation < 120 s`, and asserted at synth | Converts the ALB's **504** into our **429**. The thesis as arithmetic (§4) |
| **Anonymous limit** | **300 tok/s refill, **10,000** burst** | ↻ **Not 3× — this row was wrong.** The bucket charges prefill *and* decode, so the graded run demands ≥500 tok/s against a 300 tok/s refill (**0.55×**). It passes only because shed requests refund, leaving ~12% headroom. Capacity still binds before the limiter, but barely — the arithmetic is re-derived in §11.2a |
| **Network** | Private subnets, NAT, **+ free S3 Gateway Endpoint** | The endpoint removes ~$0.82/cold-start in NAT data charges (§13) |
| **Scaling** | **One policy, on the gateway only** — CPU 60%, 2→4 tasks. The inference tier has **no scaling policy at all** (ASG `min 0 / max 1 / desired 1`, managed scaling off) | That asymmetry *is* the thesis: the tier that matters cannot scale, so admission control is what protects it (§4) |
| **Inference HA** | ⛔ **single instance by decision** — ASG spans 2 AZs *(free)*, `desired = 1` | 2× g6.xlarge doubles the largest line item to protect a 30-min demo (§11.4) |
| **Purchase** | **On-Demand, not Spot** | g6e Spot carries a **>20% interruption rate**. |
| **TLS** | **CloudFront managed certificate on `*.cloudfront.net`** — no domain, no ACM request, no Route 53. The ALB stays plain `:80` and is what Artillery hits | Route 53 + ACM was the assumed implementation and needed a domain there isn't one of. **A blanket 301 would turn Artillery's POST into a GET → 405**, which is why the load test stays off the CDN (§11.1, §17) |
| **Identity** | **A verified `sub`** — *anonymous gets an IP bucket, authenticated gets a user bucket*. Cognito was the assumed implementation; **what deployed is the dev verifier** (HS256, accounts in DynamoDB) behind the same `TokenVerifier` interface | 🔴 **Auth on `/v1/chat` would break the TA's Artillery run.** The two-tier bucket is both production-correct and gradeable (§11). The bucketing argument is unchanged by which verifier runs — see the note under §11.5 |
| **Conversations** | **`localStorage` anonymous · DynamoDB when signed in** | the real product behaviour, and it keeps the anonymous path working (§11) |
| **Accounts** | **DynamoDB**, `pk = USER#<email>` — *not the cache* | The cache is a two-node replication group with **no snapshots**, so it survives a node failure but not a teardown. An account is the one thing a user expects to outlive the demo (§11) |
| **UI** | **Vite + React + shadcn/ui**. ↻ **Ships from S3 via CloudFront** since 12-12; the gateway still carries it as a fallback. **No chat framework** | The SSE contract is **fixed by the professor**; every chat SDK expects its own protocol (§9, §11.1) |
| **Agentic layer** | ✅ **SHIPPED**, behind a **separate `/v1/agent`** endpoint (`main.py:2731`) | Tool calling costs **~30% of sustainable arrival rate**, which is why it is a second endpoint and the graded path stays pure (§10) |

**Cost: ~$0.95/hr all-in ≈ 48¢ for a 30-minute demo.**

---

## 2. Architecture

```mermaid
flowchart TB
    subgraph BR["<b>Browser</b>"]
        direction TB
        SPA["<b>Product UI</b> /<br/>streaming · Stop · regenerate<br/>markdown + code copy · sessions<br/>token-budget meter<br/>queue position when waiting"]
        OPS["<b>Ops panel</b> /ops<br/>SlotsBusy · RequestsQueued<br/>tok/s · TTFT<br/><i>demo surface, not the user's</i>"]
        LS[("<b>localStorage</b><br/>multiple chat sessions<br/><i>free — the API is stateless</i>")]
        SPA <--> LS
    end
    AR["<b>Artillery</b> / curl<br/>stream:false<br/><i>hits the ALB directly — see §11.1</i>"]
    CF["<b>CloudFront</b> d11ixc…cloudfront.net<br/>default → S3 SPA (OAC, cached)<br/>/v1/* · /debug/* · /health → ALB<br/><i>CachingDisabled · AllViewerExceptHost</i><br/><i>origin read timeout 120 s · compression off for SSE</i>"]
    SB[("<b>S3</b> · SPA bundle<br/>origin access control")]

    subgraph VPC["VPC — 2 AZs (forced: ALB needs 2), 1 NAT"]
        direction TB
        ALB["<b>Public ALB</b> · idle timeout 120 s<br/>━━━━━━━━━━━━━<br/><b>:80 HTTP — one listener, one default action</b><br/>  → gateway :8000<br/><i>no :443, no listener rules, no 301</i><br/><i>TLS terminates at CloudFront instead</i><br/><i>Artillery POSTs here directly, unredirected</i>"]

        subgraph GWT["<b>Gateway tier</b> · Fargate · min 2, max 4"]
            GW["FastAPI :8000<br/><b>the chain, in order — see §3</b><br/>① output budget — max_tokens cap<br/>② input budget — 413 before any spend<br/>③ token bucket, per identity<br/>④ safety filter<br/>⑤ admission lease, bounded<br/><i>cheapest refusal first; the lease is last<br/>so nothing holds capacity it may not use</i><br/>───────────────<br/>+ EMF metrics · serves the SPA as a fallback<br/><i>the SPA now ships via CloudFront (§11.1)</i>"]
        end

        RD[("<b>ElastiCache for Redis</b> — replication group<br/>primary + 1 replica · Multi-AZ · auto-failover<br/>limiter + admission state<br/><i>mandatory once gateway > 1</i><br/><i>same engine locally — compose runs Redis</i>")]
        DDB[("<b>DynamoDB</b><br/>accounts · conversations · artifact index<br/>USER# / CHAT# / OWNER# in one table<br/><i>dev verifier deployed; Cognito not provisioned</i>")]
        IALB["<b>Internal ALB</b><br/>:8080 → inference, health-gated<br/>until the model has loaded<br/>:8090 → builder (Lambda target)"]

        subgraph INF["<b>Inference tier</b> · ECS on EC2 · g6.xlarge → g5.xlarge → g6e.xlarge · <b>pinned at 1</b> — no autoscaling, quota-bound"]
            direction TB
            MF["<b>ModelFetcher</b> init container<br/>ContainerDependency: SUCCESS"]
            VOL[("task volume /models")]
            VL["<b>vLLM v0.35.0</b> :8080<br/>Qwen3-14B-AWQ · 4-bit<br/>continuous batching · PagedAttention"]
            MF -->|writes| VOL
            VOL -->|reads| VL
        end

        subgraph BLD["<b>Document service</b> · <b>AWS Lambda</b> · one invocation per request"]
            BD["<b>Builder function</b><br/>OUT: docx · xlsx · pptx · pdf · csv · svg<br/>IN: parses uploads — docx · xlsx · pptx · pdf<br/><i>stateless · CPU-heavy · no Redis · no credentials</i><br/>cold 657 ms · warm 11–30 ms<br/><b>build fails OPEN · parse fails CLOSED</b>"]
        end

        WK["<b>Analytics worker</b><br/>SQS long poll · 20 s<br/><i>at-least-once · deletes after flush</i>"]

        VPE(["<b>S3 Gateway Endpoint</b><br/><i>free</i> — carries the model<br/>and most ECR layers"])
    end

    S3[("<b>S3 model bucket</b><br/>OUTSIDE the stack")]
    LAKE[("<b>S3 usage lake</b><br/>dt=… / hh=…<br/><i>its own bucket — artifacts expire,<br/>usage history is kept</i>")]
    CW["CloudWatch<br/>EMF metrics · dashboard<br/><i>no alarms — nothing is on call</i><br/>ns INFO7375/LLM"]

    SPA -->|"SSE · abort on Stop"| CF
    OPS -->|"/debug/* with Authorization"| CF
    CF -->|"cache miss"| SB
    CF -->|"/v1/* · /debug/* · /health"| ALB
    AR --> ALB
    ALB --> GW --> IALB --> VL
    GW -.->|"static files — FALLBACK only,<br/>the image still carries the SPA"| SPA
    GW -.->|"/debug/metrics"| OPS
    GW <--> RD
    GW <--> DDB
    COG["<b>Identity</b> · verify JWT<br/><i>anonymous → IP bucket</i><br/><i>authed → user bucket</i><br/><b>dev verifier deployed</b><br/>CognitoVerifier written, no pool"] -.->|verify JWT| GW
    S3 -.-> VPE -.-> MF
    GW -->|"POST /build · /extract<br/>via internal ALB :8090<br/>X-Amzn-Trace-Id forwarded"| IALB
    IALB --> BD
    BD -->|"built bytes · extracted text"| GW
    GW -.->|"SNS Publish<br/><i>fire and forget, never awaited</i>"| BUS(["<b>SNS topic</b> → <b>SQS</b><br/>14-day retention<br/><b>DLQ after 3 receives</b>"])
    BUS -.->|"long poll"| WK
    WK -.->|"hour-partitioned JSONL"| LAKE
    GW --> CW
    GW -.->|scrape /metrics| VL
    CW -.->|"CPU 60% target tracking<br/>the only scaling policy — 2→4"| GWT

    style GW fill:#1e3a5f,color:#fff
    style VL fill:#2d4a22,color:#fff
    style RD fill:#4a3728,color:#fff
    style VPE fill:#1e3a2a,color:#fff
    style SPA fill:#4a2d5f,color:#fff
    style LS fill:#3a2a4a,color:#fff
    style CF fill:#1e3a5f,color:#fff
    style SB fill:#1e3a2a,color:#fff
    style OPS fill:#4a3728,color:#fff
    style DDB fill:#4a3728,color:#fff
    style COG fill:#1e3a5f,color:#fff
    style BD fill:#1e3a5f,color:#fff
    style WK fill:#4a3728,color:#fff
```

**Three tiers on the request path, and the third is conditional.** The gateway
and the engine are on every request. The builder is on a request only when the
user asked for a file, which is why extracting it cost idle chat **+0.4 ms**
while extracting the limiter — called five times on *every* request — cost
**+29 ms**. Same kind of hop, two orders of magnitude apart in what it is
worth, and the difference is call frequency, not network.

Everything that need not be synchronous goes out the side — **and serverless
is correct for that tail.**

> **The SPA ships from S3 via CloudFront**, with `/v1/*` on the same distribution, so there is still one origin and no CORS. The gateway also retains a copy as a fallback (§9, §11.1). There is no CDN in
> the stream path. **Artillery hits the API, not the static files**, so the UI steals no CPU under
> test. Multiple chat sessions live in `localStorage` and cost the backend nothing, because the API
> is stateless by design.

> 🔴 **The Stop arrow is load-bearing.** The abort must propagate browser → gateway → vLLM, or a
> stopped generation keeps holding capacity (§9).

---

## 2b. The knobs — every value that changes behaviour

Set with `-c name=value` on `cdk deploy`. Defaults are in `DEFAULTS` at the top of
`app/cdk/stack.py`; the first four are the only ones that change the *shape* of the system
rather than a number in it.

**Capacity — these four produce the admission threshold**

| Knob | Default | What it does |
|---|---|---|
| `max_num_seqs` | **8** | vLLM's batch. The real concurrency ceiling of the one L4 |
| `queue_depth_max` | **30** | How deep a queue may form behind that batch |
| `max_sustainable_rps` | **0.83** | **Predicted** service rate (`max_num_seqs` 8 ÷ `generation_time_s` 9.6), used by the synth assertion below. Measured μ is **1.09** — see §6; the knob is left at the prediction deliberately, because a capacity guard wants the conservative figure |
| `generation_time_s` · `generations_per_turn` | **9.6** · **1** | The other two inputs to the same assertion |

> `max_inflight = max_num_seqs + queue_depth_max = 38`, and the worst queued wait is
> `38 / 0.83 = 45.8 s`. **`cdk synth` refuses to build on three separate checks**, because the
> ALB is *not* the tightest bound and treating it as the only one is how a stack can pass its
> own assertion and still 504:
>
> | Check | At the defaults | Headroom |
> |---|---|---|
> | queued wait **+ generation** < `alb_idle_timeout_s` | 55.4 s < 120 s | 2.2× |
> | queued wait < `inference_read_timeout_s` — **the binding one** | 45.8 s < 60 s | **1.31×** |
> | `inference_read_timeout_s` < `alb_idle_timeout_s` | 60 s < 120 s | — |
>
> The middle check binds because the gateway always asks the engine for `stream: True`, whatever
> the client asked for — so the read timeout bounds the wait for the *first* chunk, and that wait
> *is* the queued time. Set `generations_per_turn=2` for native tool calling and the wait becomes
> 91.6 s: the ALB check still **passes** at 110.8 < 120 while the binding check fails by 31 s.
> That is the guard working (`stack.py:693-718`, `750-759`).

**Timeouts — each bounds a different silence**

| Knob | Default | Bounds |
|---|---|---|
| `alb_idle_timeout_s` | **120 s** | ALB → client. Both ALBs |
| `inference_read_timeout_s` | **60 s** | Gateway → engine, **per read**, so it is the gap between tokens, not the total. A 130 s answer is fine |
| *(derived)* lease TTL | **90 s** | `read_timeout + 30`, renewed from the token loop every TTL/3 |
| `health_grace_s` · `gateway_health_grace_s` | **900 s** · **60 s** | Model load is minutes; the gateway starts in seconds |
| `dereg_delay_s` | **30 s** | Draining before a target is removed |

**Budgets and limits**

| Knob | Default | Where it bites |
|---|---|---|
| `MAX_OUTPUT_TOKENS` *(gateway env)* | **2048** | Clamps `max_tokens` — pipeline stage ① |
| `MAX_INPUT_TOKENS` *(gateway env)* | **4096** | Rejects an oversized prompt with 413 — stage ② |
| `inference_ctx` | **8192** | vLLM `--max-model-len`; must hold prompt **and** output |
| `anon_refill_tps` · `anon_burst_tokens` | **300** · **10,000** | Anonymous bucket, charged in tokens |
| `user_refill_tps` · `user_burst_tokens` | **1000** · **20,000** | Signed-in bucket, keyed on a verified `sub` |

**Mode switches — each selects a Strategy, none is a feature flag**

| Knob | Default | Choices |
|---|---|---|
| `safety_mode` | **input** | `off` · `input` · `input_output` |
| `auth_mode` | **dev** | `off` (Noop) · `dev` (HS256) · `cognito` — *`cognito` fails synth; no pool is built* |
| `ops_admins` | *(empty)* | Lowercased emails that may open `/ops`. Empty means nobody |
| `enable_thinking` | **false** | Qwen3 reasoning tokens |

**Counts and hardware**

| Knob | Default | Note |
|---|---|---|
| `gateway_count` · `gateway_max_count` | **2** · **4** | The only autoscaling in the stack: CPU 60% |
| `inference_count` | **1** | ASG is `min 0 / max 1`; **deliberately cannot scale** (§4) |
| `worker_count` | **1** | More would split one stream between consumers for no gain |
| `inference_instance_type` | **g6.xlarge** | Falls back to `g5.xlarge`, `g6e.xlarge` on capacity error |
| `cache_node_type` · `cache_replicas` | **cache.t4g.micro** · **1** | Two nodes, automatic failover, **no snapshots** |
| `artifact_retention_days` | **30** | Drives the S3 lifecycle **and** the DynamoDB TTL — one number, two systems |

> **Three knobs are marked `SUPERSEDED` in the file and read by nothing**: `inference_slots`,
> `inference_threads`, `inference_cpu` and the CPU-era sizing around them. They are kept with
> the reason written beside them, because the llama.cpp design they came from is what §6
> compares against.

---

## 3. The request pipeline — Chain of Responsibility (Week 7)

```mermaid
sequenceDiagram
    participant C as Client
    participant G as Gateway
    participant R as Redis
    participant V as vLLM
    participant E as SNS → SQS → worker

    C->>G: POST /v1/chat
    Note over G: ① clamp max_tokens to the output budget
    Note over G: ② input budget — reject an oversized prompt
    G->>R: ③ token bucket — tokens, not requests
    alt over budget
        G-->>C: 429 + Retry-After
    end
    Note over G: ④ safety filter — input
    G->>R: ⑤ admission lease, scored by expiry
    alt no capacity
        G-->>C: 429 — shed, do not queue unbounded
    end
    G->>V: POST /v1/chat/completions (stream=true ALWAYS)
    V-->>G: token deltas
    Note over G: safety filter — output, as text accumulates
    loop every lease_ttl / 3 while generating
        G->>R: renew the lease
    end
    alt client asked stream:true
        G-->>C: SSE delta … done
    else client asked stream:false
        G-->>C: single buffered JSON
    end
    G->>R: release the lease, refund unused tokens
    G->>E: SNS Publish — fire and forget, never awaited
```

> **The upstream call is always streamed**, even for buffered clients. That is what makes TTFT
> observable for Artillery's `stream: false` runs. Inherited from the class stack — keep it.

> **⚠️ This diagram used to draw a different order**, and the order it drew was the one the
> implementation rejected: bucket first, then admission, then the output budget. The test suite
> caught why. With the bucket ahead of the output clamp, a single request with
> `max_tokens=99999` reserved — and drained — a caller's entire budget before anything had
> capped it, locking them out on one request. The clamp has to run first so the bucket is
> charged a number the system would actually honour.
>
> **The one exception to cheapest-first is deliberate.** Input safety (④) is a scan over the
> prompt and is more expensive than the bucket read ahead of it, yet it sits behind the bucket
> on purpose: the bucket bounds how much work every stage behind it can be asked to do. The
> cost of that choice is equally plain — probing the safety filter is free to a prober until
> their bucket empties.

> **Why the lease is renewed rather than given a longer TTL.** The TTL doubles as the mechanism
> that reclaims capacity from a gateway that *crashed*, so a TTL long enough for the slowest
> honest answer (205 s measured) would mean minutes of phantom occupancy after every crash. A
> heartbeat at a third of the TTL keeps the short reclaim window and still lets a long answer
> finish. A renewal is `ZADD … XX GT`: a swept lease is never resurrected, because coming back
> would put the set over `max_inflight`.

---

## 4. ⭐ Scaling — the two tiers, and why the gap is the point

```mermaid
flowchart LR
    SP["60-second<br/>collapse test"]
    SP --> G["<b>Gateway</b><br/>small image, not measured<br/>nothing to load<br/><b>~45 s to healthy</b>"]
    SP --> I["<b>Inference</b><br/>9 GB CUDA image<br/>9 GB model into VRAM<br/><b>~5-8 min to healthy</b>"]
    G --> GA["✅ arrives in time"]
    I --> IA["❌ <b>never arrives in time</b><br/>= Break Scenario E"]
    IA --> AC["<b>∴ admission control<br/>is what protects you</b>"]
    style GA fill:#1e3a2a,color:#fff
    style IA fill:#3a1e1e,color:#fff
    style AC fill:#1e3a5f,color:#fff
```

| | Gateway | Inference |
|---|---|---|
| Image | small — *not measured; the 307 MB once quoted here is llama.cpp's image (`services/inference/Dockerfile:7`), not the gateway's* | ~9 GB CUDA |
| Must load | nothing | 9 GB model into VRAM |
| **Time to healthy** | **~45 s** | **~5–8 min** |
| Scaling signal | **CPU 60%**, target tracking, 2→4 | **none — no policy exists** |
| Cost per unit | $0.03/hr | $0.80/hr |
| Elastic inside a 60 s spike? | **yes** | **no** |

> ### The thesis
> **The gateway's job is to protect the thing that cannot scale.**
> Admission control handles the next ten seconds. Autoscaling handles the next ten minutes.

This is the professor's own framing made concrete: *"the inference tier is the expensive, slow,
stateful-in-memory dependency, which is exactly the role RDS played earlier."* You cannot autoscale
out of a stateful tier with a 9 GB warm-up.

### Gateway policy

| | |
|---|---|
| Signal | **CPU utilisation, target 60%** (`scale_on_cpu_utilization`) |
| Type | target tracking |
| Bounds | **min 2**, max **4** (`gateway_count` / `gateway_max_count`) |
| Cooldown | out 60 s, in 300 s |

> ⚠️ **What ships is CPU, and this table used to claim otherwise.** The argument below is still
> the right one — `RequestCountPerTarget` is the honest signal, because the gateway's cost is
> dominated by requests it *sheds*, and a shed request costs three Redis round trips and almost no
> CPU. The deployed policy is `scale_on_cpu_utilization(target_utilization_percent=60)`
> (`app/cdk/stack.py`). Expect to be asked which one is in the stack; the answer is CPU.

**CPU will not fire under this workload** — §14 measures the gateway under 1% of a core, there is no
TLS in the gateway (the public listener is plain HTTP on :80), and SSE fan-out is ~166 events/s.
`min 2` is the SPOF fix and is what actually carries the load test.

**No policy of any kind can fire inside the 60 s collapse run.** Target tracking needs three
breaching 1-minute datapoints before the alarm goes off — roughly 3 minutes — and a Fargate task
then needs 40–90 s to start plus ALB health checks before it serves. Earliest a new task is in
service is ~6–7 minutes. That is not a defect; it is the division of labour stated below.

### Inference policy

| | |
|---|---|
| Signal | **none — there is no inference scaling policy** |
| Type | — |
| Bounds | ASG `min 0 / max 1 / desired 1`; ECS service `desired_count 1` |
| Wiring | capacity-provider managed scaling is **off** (`enable_managed_scaling=False`) |

> ⚠️ **The inference tier does not autoscale, by constraint and by choice.** Quota L-DB2E81BA was
> granted at **8 vCPUs** and one `g6.xlarge` spends 4, so a second instance is affordable only by
> giving up the headroom for a replacement. `max == desired` is deliberate: at max 1 the ASG
> terminates before it launches, so it never holds two instances at once. Managed scaling is off
> because termination protection deadlocks `cdk destroy`. **Feature #5 should read "autoscaling,
> gateway tier" and Break Scenario E cannot run as written** — it needs `max_capacity` ≥ 2.
>
> The step-scaling policy this table used to describe (`RequestsQueued` ← `vllm:num_requests_waiting`,
> queue > 10 for 1 min → +1, min 1 / max 2, scale-in after 10 min at zero) was the design intent and
> is the right policy for a tier with quota to grow into. It is **not in `app/cdk/stack.py`**, and
> presenting it as deployed would not survive a TA reading the stack.

> **Not GPU utilisation.** It reads ~100% whether one request is running or forty, so it says
> nothing about whether anyone is *waiting*. Explaining why we rejected it is worth as much as the
> policy itself.

### 🎯 Sizing admission control — derived from the ALB timeout

`alb_idle_timeout_s` is **120 s** — raised from 60, see below — and for `stream:false` the
gateway sends **zero bytes** until generation finishes. So anything queued longer than that is
killed by the ALB as a **504** — in the **baseline** config, not just Scenario C.

> ### The constraint
> ```
> queued_wait + generation_time  <  alb_idle_timeout
> ```
> ```
> queue_depth_max = (alb_idle_timeout − generation_time − margin) × max_sustainable_rate
> ```

**Worked with the §8 numbers** *(re-derive after measuring — these are placeholders)*:

| | |
|---|---|
| generation at full load | 200 tok ÷ (166 ÷ 8) ≈ **9.6 s** |
| max sustainable rate | 166 ÷ 200 ≈ **0.83 req/s** |
| in flight at the cap | `max_num_seqs` 8 + `queue_depth_max` 30 = **38** |
| worst queued wait | 38 ÷ 0.83 ≈ **46 s** |
| worst total | 46 + 9.6 ≈ **56 s**, against a 120 s timeout |

**Beyond 38 in flight → 429 + `Retry-After`.**

> ### ✅ MEASURED 2026-12-13 — μ is **1.09 req/s**, not the 0.83 this section predicts
>
> The table above says *"re-derive after measuring — these are placeholders"*, and that has now
> happened. **Every `0.83` in sections 5 through 9 is a prediction and is left standing as one**, so
> the design reasoning stays readable; this box is the correction they should be read against.
>
> | | predicted | measured on AWS | effect |
> |---|---|---|---|
> | max sustainable rate μ | 0.83 req/s | **1.09 req/s** | 31% more capacity than designed for |
> | worst queued wait, 38 ÷ μ | 45.8 s | **34.9 s** | 11 s of headroom that was not counted on |
> | worst total, + 9.6 s generation | 55.4 s | **44.5 s** | still well inside the 120 s timeout |
>
> **The conclusions do not move, and that is the point of having predicted first.** The collapse
> test offers 2.5 req/s, which overruns 1.09 by 2.3× just as it overran 0.83 by 3.0× — λ > μ either
> way, so the test still collapses and admission control still has to catch it. Containment runs
> below μ on both numbers. **A prediction that was 24% low and changed no decision is a prediction
> that was good enough**, and saying so is more honest than quietly rewriting it to match.
>
> What the run actually produced is in §8: 113 × 200 and 37 × 429 against a theoretical 84 s
> worst case, with observed p99 of **30,040 ms** — because shedding 37 requests is precisely what
> stops the queue from reaching the depth the arithmetic feared.

> ### ⚠️ The version of this table that shipped did not hold, and the load test showed it
>
> Two mistakes, and they compounded.
>
> **The formula counted the queue but not the batch.** `queue_depth_max` is not the number of
> requests waiting — the gateway computes `max_inflight = MAX_NUM_SEQS + QUEUE_DEPTH_MAX`, so the
> last admitted request waits behind *both*. The old row divided 30 by 0.83 and got 36 s; the real
> wait was always `(seqs + queue) ÷ rate`.
>
> **Neither number was actually set on the deployed stack.** The CDK passed no `MAX_NUM_SEQS` and
> no `QUEUE_DEPTH_MAX`, so the gateway used its own defaults — 32 and 30 — and admitted **62** in
> flight. Meanwhile the engine's `--max-num-seqs` came from `entrypoint.sh`'s default of 32, not
> from `inference_slots`, because the CDK was still passing `LLAMA_PARALLEL` to a container that
> has run vLLM since the engine swap and reads no `LLAMA_*` variable at all.
>
> So the shipped arithmetic was: **62 ÷ 0.83 = 75 s of queue, plus 9.6 s of generation = 84 s,
> against a 60 s idle timeout.** A 24-second overrun. The deepest admitted requests were killed by
> the ALB as **504s** — the exact failure admission control exists to convert into a 429. The load
> test was recording timeouts where the design claimed shedding.
>
> **The fix is that the rule is no longer prose.** `app/cdk/stack.py` refuses to synthesize if
> `(max_num_seqs + queue_depth_max) ÷ max_sustainable_rps + generation_time_s` is not comfortably
> under `alb_idle_timeout_s`, and names the slack when it fails. The old configuration is now
> rejected with its own numbers. One `max_num_seqs` knob feeds both the engine and the gateway,
> so the batch size the GPU runs and the batch size admission believes in cannot drift apart
> again.

> ### ❓ "You raised the ALB idle timeout — isn't that just hiding the 504s?" — expect this question
> **It would be, on its own.** This section used to answer the opposite question and argue for
> keeping 60 s. The honest answer now is better, because the reason for raising it is not the
> 504s:
>
> 1. **The timeout was equal to `inference_read_timeout_s`.** Both were 60. Two timers on the same
>    deadline race, and when the ALB won, the client got a 504 the gateway never logged and never
>    counted — a failure invisible to our own metrics. Ours has to fire first so a timeout is our
>    error, with our reason attached. That alone required them to differ.
> 2. **The queue is still bounded, and now actually at the number we claim.** Raising the timeout
>    without touching admission *would* be an unbounded queue with a longer fuse. Admission still
>    sheds at 38 in flight; what changed is that 38 is now enforced on the deployed stack instead
>    of 62, and the relationship between the two is a build-time assertion rather than a sentence
>    in this document.
> 3. **120 s is margin, not permission.** The worst admitted request takes ~56 s. The headroom
>    exists so that a slower-than-measured GPU degrades into *our* 429s rather than the ALB's
>    504s — the whole thesis of this section.
>
> **Break Scenario C still works**: `alb_idle_timeout_s` is a `-c` knob and the scenario sets it
> to 15 explicitly, so the baseline value does not interfere with it.
>    **The 60 s ceiling is what forces the admission threshold to exist**, and the threshold is the
>    graded feature.
>
> **The answer to give:** *"The timeout isn't the bug — the unbounded queue is. We found the
> baseline admitting 62 requests in front of a 60-second timeout, which is 84 seconds of work on
> a 60-second connection, so the deepest ones died as 504s instead of being shed as 429s. We set
> admission so every accepted request finishes inside the timeout, gave the timeout enough margin
> to sit clear of our own, and made the arithmetic a build-time assertion so it can't drift back."*
>
> **This escape hatch has been taken.** It said: *if measured generation is far slower than 9.6 s,
> raise to 120, not 180, keep it a `-c` override, and still drop to 15 for Scenario C.* 120 is now
> the baseline — for the reasons above rather than for slow generation — and Scenario C still
> overrides to 15.
> *(A known alternative — trickling legal leading whitespace before the JSON body to reset the idle
> timer — works, but it is the same keepalive hack flagged as a smell in §5. Admission first.)*

> ### ✅ The math holds at the recalibrated collapse rate
> Arrivals **2.5 req/s** (§8) against **0.83 req/s** capacity → queue grows ~1.67 req/s. Admission
> caps **in flight** at **38** — `max_num_seqs` 8 **plus** `queue_depth_max` 30, because the last
> admitted request waits behind the batch as well as the queue. Everything beyond that is shed
> immediately. The deepest admitted request waits 38 ÷ 0.83 ≈ **45.8 s**, then generates ~9.6 s
> ≈ **55.4 s — inside the 120 s ALB budget.**

> ### ⚠️ 120 s is not the tightest bound — know this before the Q&A
> The gateway's own `inference_read_timeout_s` is **60 s**, and the gateway always requests
> `stream: True` from the engine, so that timeout bounds the gap before the **first** chunk — which
> is precisely the 45.8 s queued wait computed above. The real margin is 45.8 s against **60 s**
> (1.31×), not against 120 s (2.2×), and a breach surfaces as a gateway-generated **504**.
>
> **This bound is now enforced at synth, not just documented.** `app/cdk/stack.py:693-718` is a
> second assertion that compares the queued wait to `inference_read_timeout_s` directly, alongside
> the ALB one at `:600`. At `generations_per_turn=2` the wait becomes 91.6 s, which clears the ALB
> check at 110.8 s < 120 s but fails the read-timeout check at 91.6 s ≥ 60 s — so `cdk synth`
> refuses, naming the three ways out. The cap at one tool round is enforced by the build.

> ### Why this is the whole thesis in one number
> **A 504 is the load balancer giving up on you. A 429 is your system deciding.** Little's Law says
> how deep the queue can get before the timeout elapses; we set the threshold there, so the failure
> mode is **one we chose.** That is admission control earning its place, stated as arithmetic
> rather than as a principle.

### 🔴 What autoscaling makes mandatory

The moment the gateway runs more than one task, **two features silently break unless their state is
shared**:

| Local state | What happens at N tasks |
|---|---|
| token bucket in-process | **N × the intended rate limit** |
| admission counter in-process | **N × over-admission** |

So **Redis/Redis is required for correctness**, not a nice-to-have. And the professor's sharper
version applies: *"if a gateway task dies mid-request, a plain INCR/DECR counter never decrements
and capacity slowly disappears."* **Use a TTL or a lease, not a bare INCR/DECR** — and that leaked
counter is a Break scenario of our own.

---

## 5. Why this topology and not the alternatives

```mermaid
flowchart TD
    Q["Topology for the request path"]
    Q --> A["<b>Event-driven / SQS</b>"]
    Q --> B["<b>All-serverless / Lambda</b>"]
    Q --> C["<b>Full microservices</b>"]
    Q --> D["<b>Synchronous two-tier</b>"]

    A --> A1["❌ Artillery would measure<br/><b>enqueue latency</b> — meaningless.<br/>UI becomes spinner + wall of text."]
    B --> B1["❌ <b>Solves nothing.</b> Gateway is<br/>under 1% of a core at $0.03/hr.<br/>Scale-to-zero cannot apply —<br/>the GPU is 85% of the bill."]
    C --> C1["❌ Every hop is TTFT.<br/>On GPU, TTFT is ~200-400 ms,<br/>so hops cost proportionally <b>more</b><br/>than they did on CPU."]
    D --> D1["✅ Matches the graded contract,<br/>streams, already built,<br/>and lets the tiers scale apart."]

    style D fill:#2d4a22,color:#fff
    style D1 fill:#1e3a2a,color:#fff
    style A1 fill:#3a1e1e,color:#fff
    style B1 fill:#3a1e1e,color:#fff
    style C1 fill:#3a1e1e,color:#fff
```

**Moving to GPU is an argument for *fewer* hops, not more.** On CPU a 25.8 s generation made a 5 ms
hop invisible; on an L4 it is a measurable share of the number users judge.

### The async tail: SNS → SQS, with a dead-letter queue

The box above rejects event-driven **for the request path**. Off the request path it is exactly
right, and the tail is event-driven: the gateway publishes to an **SNS topic**, SNS fans out to an
**SQS queue**, and a Fargate worker long-polls the queue and writes hour-partitioned JSONL to S3.

**This replaced a Redis stream with a consumer group on 2026-12-14.** The stream was a reasonable
trade while the cache was the only durable-ish thing in the stack — it is the one Redis structure with
acknowledgement, parallel consumers and replay, which are the three properties the managed services
are bought for. It was wrong here for three reasons that are specific rather than architectural
taste, and each one is why a particular SQS feature exists:

| | The Redis stream | SNS → SQS |
|---|---|---|
| **Durability** | the replication group has **no snapshots** (`stack.py:358`) — a teardown or a double-node loss took the backlog with it | persists independently of anything this project deploys |
| **Retention** | capped at `MAXLEN ≈ 100,000`, and it dropped the **oldest** entries first — precisely the history a lake exists to keep | **14 days** (`usage_retention_days`) |
| **Poison message** | a row that could never be parsed had nowhere to go: ack it and lose it, or retry it forever | after `maxReceiveCount = 3` SQS **redrives it to a dead-letter queue**, where it is still readable and no longer blocks the queue behind it |

**Why a topic in front of the queue, rather than publishing to the queue directly.** One extra
resource buys the Observer seam: a second subscriber — billing, a Firehose, an alerting Lambda — is
a *subscription*, not a change to the gateway and not a redeploy of the request path. Publishing
straight to a queue hard-wires one producer to one consumer.

**What did not change, and is the part that matters.** The delivery contract is identical.
`XREADGROUP`/`XACK` became receive/delete: a message is invisible to other consumers while this
worker holds it, and becomes visible again if the worker dies before deleting it. The worker still
deletes **only after the S3 write returns** (`services/worker/main.py`), because acking before the
write is the single most common way an at-least-once pipeline quietly becomes at-most-once.

The producer is still fire-and-forget and still at-**most**-once from its own side: `emit`
schedules the publish and returns, so the request path pays a task creation and nothing else. boto3
is synchronous, so the publish goes through `asyncio.to_thread` for the same reason
`artifact_store.py` does — a blocking SDK call on the event loop stalls every other response in the
process, which the bake-off measured at **+123% p50**.

> **What this is not: a transactional outbox.** The outbox exists to stop a dual write — an event
> that must be consistent with a database write in the same transaction. Usage metering has no such
> requirement: if an event is lost because the process died between the response and the publish, a
> row is missing from a report and nobody is owed anything. Building an outbox here would be
> complexity with no failure to point at. **Where that reverses:** the moment this data is billing
> or audit, the publish has to move inside the request's transaction and the request has to fail
> when it cannot publish. That is the line, and it is why the outbox is named here and not built.

### ⚠️ Read the two red boxes narrowly, 2026-12-13 — both were later done anyway

The diagram rejects *"full microservices"* and *"all-serverless"*, and by the end of the project the
document service was **extracted into its own service** and **put on Lambda**. The rejections above
were not reversed; they were about something else, and the distinction is the whole argument.

| the box rejects | what was actually built | why both are true |
|---|---|---|
| a hop on **every** request | a hop on the **minority** of turns that ask for a file | measured: extracting the builder cost idle chat **0.4 ms**. Extracting the limiter, which runs 5× on *every* request, cost **+131% p50** and was kept in-process |
| the **request path** on Lambda | the **document service** on Lambda | the gateway is busy continuously and is under 1% of a core — scale-to-zero has nothing to give it. The builder does ~22 ms of work on a minority of turns, so always-on billing was paying 720 hours a month for about 20 seconds of work |

So the rule the project actually followed is not *"microservices good"* or *"serverless good"*:

> **Extract what is heavy and whose failure is loud; keep what is hot and whose failure is silent.
> Then bill what is idle by the request, and what is busy by the hour.**

Both halves were decided by measurement rather than by taste; the two correction boxes below
have the numbers, and `app/experiments/README.md` has the runs.

### ⚠️ Correction, 2026-12-11 — the Lambda rejection was argued wrongly

An earlier version said *"Lambda cannot stream."* **That is wrong**, and the catalogue's D24 note is
partly stale. The accurate position:

| Claim | Status |
|---|---|
| Lambda supports response streaming / SSE | **✅ Yes.** All commercial regions since **April 2026**, payloads to 200 MB |
| **API Gateway REST APIs can stream** | **✅ Yes — new, April 2026.** Our notes predated it |
| Python native streaming | ❌ **Node.js managed runtimes only.** Python needs a custom runtime or the **Lambda Web Adapter** |
| Function URL streaming **inside a VPC** | ❌ Still unsupported — **but** `InvokeWithResponseStream` via a Lambda interface endpoint is a documented workaround |
| **ALB + Lambda `RESPONSE_STREAM`** | ⚠️ **Unresolved** — sources actively conflict |
| Disconnected clients billed for full duration | ⚠️ **Re-verify** — from our own research, not re-checked since April 2026 |

> ### 🔴 The capstone-specific blocker: API Gateway's 29-second idle ceiling
> Our gateway **buffers** for non-streaming clients, and **Artillery runs `stream: false`** — so API
> Gateway would see **zero bytes** for the whole generation. A clean 200-token answer (~12 s) is
> fine. But the **collapse test exists to make requests queue**, and Artillery's own timeout is
> **180 s** precisely because requests are expected to take that long. Those requests would die at
> 29 s on an **infrastructure timeout** instead of the graceful degradation we are meant to show.
>
> **And we would lose a Break scenario.** `alb_idle_timeout_s` is a `-c` knob and **Scenario C is
> literally about tuning it.** API Gateway hard-codes a worse version with no lever.

> **There is a workaround** — send the buffered JSON in chunked transfer encoding so bytes trickle
> and the idle timer never fires. It works. But writing a keepalive hack to defeat a timeout we
> adopted voluntarily, to replace a component costing 3¢/hr, is the tell that the benefit is not
> there.

> ### The real reason to reject Lambda for the gateway
> **It solves nothing** (§14). Scale-to-zero cannot help while the **GPU is ~85% of the bill and
> cannot scale to zero during a demo**. That is a stronger Defend answer than a capability claim,
> because it survives someone in the room knowing Lambda streams fine.
>
> **We do use serverless — on the event tail**, which is where it fits.

### ⚠️ Correction, 2026-12-12 — the microservices rejection was argued wrongly too

The box above says *"Every hop is TTFT."* **That is not what happened when it
was measured.** The two shapes were built side by side in Docker and
load-tested against each other rather than argued about; `app/experiments/README.md`
has the full run. Two things came back, and only one of them supports the
original claim.

**The hop is real at the gateway's own speed.** Engine delay removed, so the
only thing left to measure is the gateway path:

| | p50 | p95 | p99 | rps |
|---|---|---|---|---|
| two-tier | 22.4 | 25.4 | 30.4 | 352.0 |
| full microservices | 51.7 | 76.6 | 82.2 | 146.0 |
| | +131% | +202% | +170% | **−58.5%** |

**But it does not reach the user.** The same comparison with realistic engine
timing (400 ms TTFT, 40 tok/s):

| | p50 | p95 | p99 | rps |
|---|---|---|---|---|
| two-tier | 2366.3 | 3132.1 | 3179.9 | 3.0 |
| full microservices | 2370.1 | 3131.1 | 3152.4 | 3.0 |
| | +0.2% | −0.0% | −0.9% | +0.0% |

**+0.2% at p50.** A 29 ms hop is invisible behind a 2.4-second generation, and
the gateway has ~117x headroom over the 3 rps this mock-engine run assumed —
~320x against the 1.09 req/s later measured on the L4. So *"every
hop is TTFT"* overstates it: the hop is paid in headroom we are not using.
**The honest rejection is not latency — it is what breaks.**

**What actually decided it.** The limiter was extracted and then killed:

| | limiter in process | limiter extracted and stopped |
|---|---|---|
| two-tier | `ok:84, rate_limited:116` | `ok:84, rate_limited:116` |
| microservices | `ok:1, rate_limited:199` | **`ok:200` — every request admitted** |

`/health` returned `200 {"status":"ok"}` throughout, `/debug/slots` looked
normal, and **not one log line in five minutes mentioned the limiter**. The
split did not make the system fail; it made it fail *silently*, and it removed
the only protection the GPU has. On a Build → Break → Defend project that is
the worst possible failure mode.

**And microservices do buy real things** — the original box gave them none,
which was one-sided. Measured:

* **Fault isolation.** Kill the monolith: `/health`, `/v1/quota`, `/v1/artifacts`
  all `ConnectError`. Kill one service in the split: everything else answers
  `200`, including `/v1/chat`.
* **Blast radius.** Document rendering sharing a process with chat cost chat
  **+123% p50 and 28 shed requests**. Moved out, chat stayed at baseline.

### What this changes in the design

Not "two-tier wins". The rule the measurements produced is:

> **Extract what is heavy and whose failure is loud.
> Keep what is hot and whose failure is silent.**

| component | decision | the number behind it |
|---|---|---|
| inference | separate tier *(unchanged)* | GPU vs CPU |
| rate limiter | **stays in the gateway** | 5 calls/request; dies silent; costs the GPU its only protection |
| artifact builder | **extracted** *(built, 2026-12-12)* | −37% p99 on chat under document load; fails loud and local |
| analytics | **extracted, async** | never on the request path |

The limiter and the builder are the same kind of thing — a Python module with
a clean interface — and the measurements said to treat them oppositely. That
is the finding, and it is the one to lead with under questioning, because no
amount of taste would have produced it.

---

## 6. The hardware comparison

| | $/hr | VRAM | Bandwidth | **Native FP8** | Verdict |
|---|---|---|---|---|---|
| ⭐ **g6.xlarge** — L4, Ada | **$0.8048** | 24 GB | 300 GB/s | **✅ sm_89** | **chosen** |
| g5.xlarge — A10G, Ampere | $1.0060 | 22.35 GB | 600 GB/s | **❌ sm_86** | the trap |
| g6e.xlarge — L40S, Ada | $1.8610 | 44.7 GB | ~864 GB/s* | ✅ | upgrade if KV-bound |
| g7e.2xlarge — RTX PRO 6000 Blackwell | ~$3.36 | 96 GB | 1,597 GB/s | ✅ | 96 GB for a 14B — reject slide |

### 🪤 The A10G trap — worth a slide of its own

Twice the L4's bandwidth, and decode is bandwidth-bound, so it reads like a 2× win for 25% more
money. It is not: **Ampere has no FP8 tensor cores.** vLLM falls back to weight-only W8A16 Marlin —
saves memory, **not compute** — and there is a reported case of vLLM returning *wrong outputs* for
an FP8 checkpoint on A10G that works correctly on an L4.

```
L4   @ FP8 :  9 GB read/step ÷ 300 GB/s  →  ~33 tok/s  ·  ~15 GB left for KV
A10G @ FP16: 18 GB read/step ÷ 600 GB/s  →  ~33 tok/s  ·   ~4 GB left for KV
```

**Identical single-stream speed. The L4 is 20% cheaper with ~4× the KV headroom** — and KV headroom
is what converts into concurrent users. The bandwidth advantage is exactly cancelled by reading
twice the bytes.

> ### ⚠️ Then why does the stack fall back to `g5.xlarge` first?
>
> Because it does: `inference_instance_fallbacks = "g5.xlarge,g6e.xlarge"`
> (`app/cdk/stack.py:85`). If a TA notices the design calls this instance a trap and the code
> reaches for it first, that is a fair question, and it has an answer.
>
> **The trap is FP8-specific.** It is about a checkpoint format this project does not ship.
> What shipped is **Qwen3-14B-AWQ — W4A16**, and Ampere runs AWQ fine through Marlin. The
> arithmetic above also inverts at 4-bit: ~9 GB read per step on either card, so A10G's
> 600 GB/s is a real advantage rather than a cancelled one, and the only genuine losses are
> **$0.20/hr more** and **1.65 GB less** VRAM for KV.
>
> So the fallback order is deliberate: `g5.xlarge` is a worse deal, not a broken one, and
> capacity for `g6.xlarge` in `us-east-1` is the thing most likely to fail on demo day. A
> slightly more expensive GPU beats no GPU. **If the model were ever switched to an FP8
> checkpoint, `g5.xlarge` would have to come out of that list** — that is the condition to
> remember, and it is the real content of this section.

---

## 7. The model comparison

Benchmarked on a **single 24 GB L4 under vLLM** — our exact hardware and engine:

| Model | single stream | **8 concurrent** |
|---|---|---|
| Qwen3-8B **BF16** | 16.5 tok/s | 113.6 tok/s |
| ⭐ **Qwen3-14B AWQ (4-bit)** | — | **166.2 tok/s** |

> ### **A 14B at 4-bit beats an 8B at 16-bit by 46% — bigger model *and* faster.**
> Smaller weights leave more VRAM for KV cache, more KV cache means more sequences batch, and
> batching is where GPU throughput comes from. **At fixed VRAM, go bigger and more quantized.**

```mermaid
flowchart LR
    M["24 GB L4 · vLLM"]
    M --> Q35["Qwen3.5 family<br/>2B · 9B · 27B"]
    M --> Q3["<b>Qwen3-14B-AWQ</b>"]
    M --> G4["Gemma-4-26B-A4B"]
    M --> Q27["Qwen3.5-27B FP8"]

    Q35 --> X1["❌ <b>hybrid Gated DeltaNet</b><br/>vLLM #37121: ~7x KV cache<br/>memory over-estimation<br/>#50709: crashes on v0.25+<br/>needs explicit max-num-seqs"]
    Q3 --> OK["✅ dense GQA, pre-hybrid<br/><b>measured best on L4</b>"]
    G4 --> X2["⚠️ MoE, 5:1 sliding-window:global<br/>sliding window IS supported<br/>but NVFP4 ckpt is Blackwell-only<br/><b>runner-up</b>"]
    Q27 --> X3["❌ ~27 GB of weights<br/>does not fit 24 GB"]

    style Q3 fill:#2d4a22,color:#fff
    style OK fill:#1e3a2a,color:#fff
```

🔴 **The whole Qwen3.5+ line is hybrid Gated DeltaNet, and vLLM handles it badly.** Issue #37121
measured Qwen3.5-4B-AWQ allocating **7.57 GiB against ~1 GiB actually used — 13.7% utilization**,
profiling 61.8k tokens against 8.4k real. Still cited as root cause in #55196 and #45238. A 7×
over-allocation destroys concurrency — **the exact metric this capstone is graded on**. The
architecture that made Qwen3.5 brilliant on CPU is what breaks it here.

> **The story survives intact.** The professor's line is *"Skip 9B on CPU. It will be too slow for
> useful load tests."* A **14B** is even more emphatically impossible on CPU.

---

## 8. The numbers to present

| | Class stack (his measurement) | This design | |
|---|---|---|---|
| Model | Qwen3.5-2B Q4_K_M | **Qwen3-14B AWQ** | **7× params** |
| Engine | llama.cpp, 4 slots | **vLLM, continuous batching** | |
| Aggregate tok/s | 31 | **~166** (L4 benchmark, §7) | ~5.4× |
| Max sustainable rate | 0.155 req/s | **~0.8 req/s** | ~5.4× |
| $/hr all-in | $0.35 | **~$0.95** | 2.7× |
| **$ per 1M output tokens** | **$3.14** | **~$1.59** | **~2× cheaper** |

> ### ✅ MEASURED 2026-12-13 — these are the numbers to actually present
>
> The column above is the **prediction**, and its 166 tok/s is the third-party L4 benchmark from
> §7 — someone else's run, on vLLM 0.34.0, flagged as unverified in §19. It is left standing as a
> prediction for the same reason §4's placeholders are. **Present the measured column.**
>
> | | predicted | measured on AWS | effect |
> |---|---|---|---|
> | Aggregate tok/s @ 8-way | ~166 | **217.6** | 31% faster than the borrowed benchmark |
> | Single-slot tok/s | — | **29.2** | |
> | Seconds per request, median | — | **7.3 s** | |
> | Max sustainable rate | ~0.8 req/s | **1.09 req/s** | |
> | **$ per 1M output tokens** | ~$1.59 | **~$1.21** | **~2.6× cheaper than the class stack** |
>
> Source: `evidence/week-final-deploy/08-measure-throughput.txt`. The ~2× claim below becomes
> ~2.6×, and it is still the conservative number — it survives a TA pointing Artillery at the ALB.

> ⚠️ **Do not quote the catalogue's old "44× cheaper per token."** That rested on ~2,000 tok/s,
> which an L4 does not deliver. The honest figure is ~2× — a smaller claim that survives a TA
> pointing Artillery at the ALB and getting a real number.

**Re-measure all of these on the deployment actually presented.** The TA needs `duration`,
`arrivalCount` and `arrivalRate` for both YAMLs derived from *our* numbers.

### 🔴 The load test *as given* will NOT stress this design — which is why ours replaces it

> **"Shipped" below means the professor's original**, not what is in this repo.
> `app/load-test/load-test.yml` already carries the supplied numbers — `duration 60`,
> `arrivalCount 150` — and `load-test-containment.yml` carries `240 / 96`. Both headers also
> record the measured re-derivation (μ = 1.09 req/s) and the actual results. Nothing here is
> an outstanding task.

The original ships at **30 arrivals / 60 s = 0.5 req/s**, sized to be ~3× the **CPU** stack's
0.155 req/s. **Our capacity is ~0.83 req/s** *(predicted; measured at 1.09 — the gap only widens
the point)* — so the shipped collapse test runs *below* our
capacity and **collapses nothing.** The TA would watch a system that never degrades and learn
nothing about our admission control.

> **This is precisely why they ask us for the numbers.** We must hand them harder ones.

| | Shipped | **What we supply** | |
|---|---|---|---|
| **Collapse** (≈3× capacity) | `duration 60`, `arrivalCount 30` → 0.5/s | **`duration 60`, `arrivalCount 150`** | **2.5 req/s** |
| **Containment** (≈50% capacity) | `duration 240`, `arrivalCount 12` → 0.05/s | **`duration 240`, `arrivalCount 96`** | **0.4 req/s** |
| **Anonymous rate limit** | — | **300 tok/s refill, **10,000** burst** | §11.2a |

> ✅ **RESOLVED 2026-12-13.** This used to read *"derived from the unmeasured 0.83 req/s — the
> method survives, the numbers will not."* μ has since been measured at **1.09 req/s**, and the
> numbers survived too:
>
> | | rate | against measured μ = 1.09 | ran as |
> |---|---|---|---|
> | Collapse, `duration 60` / `arrivalCount 150` | 2.5 req/s | **2.3× capacity** — still λ > μ | 113 × 200, **37 × 429**, p99 30,040 ms |
> | Containment, `duration 240` / `arrivalCount 96` | 0.4 req/s | **37% of capacity** — still λ < μ | 96 × 200, **zero 429**, p99 7,117 ms |
>
> Both tests were sized for a μ that was 24% low and both still land where they were meant to,
> because 3× and 50% are coarse targets by design. The collapse run was verified three ways that
> agree on the same 37: Artillery's `http.codes.429`, the gateway's `admission_rejected` log lines,
> and the CloudWatch `Shed` metric. §8 summarises it; the raw capture is
> `evidence/week-final-deploy/15-artillery-collapse-rerun.txt`.
>
> ✅ **Both YAML headers carry the correction.** Each derives μ = 0.83 from `max_num_seqs` and
> `generation_time_s`, then re-derives against the measured **1.09**
> (`load-test.yml:22-26`, `load-test-containment.yml:18-29`). An earlier version of this box
> said they did not; that was wrong.

---

## 9. ⭐ The UI — compulsory, and half the grade

**Peer vote is 50%.** This is the only part of the project that no architecture decision can win
for you. Full reasoning in `09_the-ui.md`; this is what we are building.

### How it is served — Option D, later amended

**Our own SPA, served as static files by the FastAPI gateway.** `$0`, no new infrastructure.

> **Amended in §11.1.** Option D was right about the *interface* — one origin, no CORS — and wrong
> to achieve it by **COPYing the SPA into the gateway image**. That fused two unrelated
> responsibilities: serving bytes that are identical for every viewer, and admitting requests to a
> GPU. The cost showed up as a full backend image build plus an ECS rollout for a CSS change, and
> as an interface that died whenever the gateway did. The SPA now ships from S3 through
> CloudFront with `/v1/*` on the same distribution, which **keeps** the one-origin property and
> drops the coupling. The gateway still carries a copy as a fallback.

| | Why not |
|---|---|
| llama-server's built-in page | talks **straight to the engine**, bypassing our gateway — no admission control, no limiter, no metrics. **Keep it as the debug/fallback page**; that it bypasses everything is itself the argument for the gateway |
| Open WebUI / LibreChat | becomes the thing being demoed instead of our design, and **none of our features exist in it** — no queue position, no slot meter, no token budget |
| SPA on S3 + CloudFront | ⚠️ **This row is what shipped.** It was rejected here for two reasons that turned out to be wrong: the origin timeout is 1–120 s, not 30 s capped (§11.1), and there is no CORS problem because CloudFront fronts *both* the SPA and `/v1/*` — still one origin from the browser's point of view. |

> ⚠️ **Do not put `GZipMiddleware` on the SSE route.** Compression needs a `Content-Length` that
> chunked SSE does not have. The risk is our own origin, not the CDN.

### Why not CloudFront — reconfirmed 2026-12-11, then ⚠️ **reversed on 2026-12-12**. See §11.1

| | |
|---|---|
| **CORS is the real cost** | SPA on `*.cloudfront.net` calling the ALB is a cross-origin POST, so **every chat request pays a preflight round trip before the first token.** SSE + CORS is also a known source of subtle breakage |
| **Or put CloudFront in front of the API too** | one origin again — but the token stream now crosses CloudFront, inheriting its **30 s origin response timeout** and **request collapsing** (needs the `CachingDisabled` policy). *A distribution that mangles SSE five minutes before the demo is exactly the failure the professor warned about* |
| **The usual reason does not apply** | offloading static assets saves app-server CPU — but §14 measures the gateway at **under 1% of a core.** There is nothing to offload |
| **Distributions propagate slowly** | config changes take minutes to go live. In the last six days that is friction on every tweak |

**The one scenario where it could bite:** peers opening the app on their phones *while* the TA runs
Artillery — ~30 people pulling a ~400 KB bundle from the same tasks serving the load test.

> ⭐ **Proposed mitigation — overtaken by events, and never implemented.** The idea was to set
> `Cache-Control: public, max-age=31536000, immutable` on Vite's **content-hashed** asset
> filenames so each peer downloads once. `BucketDeployment` (`app/cdk/stack.py:1924`) passes no
> `cache_control`, so **that header is not set on anything**. It stopped mattering on 12-12:
> the SPA now ships from S3 through CloudFront (§11.1), so peers pull the bundle from the edge
> and never touch the gateway tasks Artillery is hammering. The scenario above is the
> pre-CloudFront one. Setting the header would still save a little origin traffic — it is in
> `15_backlog.md`, not in the stack.

> 🛑 **Do not say the Defend answer below out loud — it describes the stack we did not build.**
> The honest version is: *"We rejected CloudFront on a timeout number we had wrong, found the
> real limit was 120 s, and deployed it — which is also how the SPA got HTTPS without buying a
> domain. The ALB stays plain HTTP and is what Artillery hits, deliberately."*

**The original Defend answer, kept as the record of the reversal:** *"One origin, no CORS preflight on the stream path, nothing extra to deploy.
CloudFront is the production answer and it is on the roadmap — but at demo scale it buys edge
caching we do not need, and adds a 30-second origin timeout and request collapsing into the one
path we cannot afford to have buffered."*

### 🔑 Multiple chats are FREE — the stateless API already gives them to you

`09_the-ui.md` files "conversation sidebar" under *real features with real cost → Postgres*.
**For the session list specifically, that is too pessimistic.**

The class API is **stateless by design** — the client already sends the whole conversation on every
request. So *N* conversations is just *N* arrays in `localStorage` with a switcher. **Zero backend,
zero cost, works offline, survives reload.**

| | Needs | Buys |
|---|---|---|
| ⭐ **Sessions in `localStorage`** | **nothing** | multiple chats, rename, delete, switch |
| + DynamoDB sync | a table, and `user_id` to mean something | cross-device, survives cache clear |

**Build localStorage first and ship it.** Add DynamoDB only if Tuesday goes well — it is the Week 6
repository pattern and a genuine bonus feature, but it needs identity to mean anything, and
`user_id` is an unauthenticated free-text field (the professor's own *"Spoofable User IDs"*
section). That spoofability is a good thing to **discuss**, not to depend on.

**Title the conversation from the first 40 characters of the prompt.** A model-generated title
**costs a slot** — on a GPU that is cheaper than it was on CPU, but it is still capacity spent on
decoration while someone waits. That trade is itself a good slide.

### 🔴 Two surfaces, not one — corrected 2026-12-11

An earlier draft put the slot meter in the user's UI. **That was wrong.** ChatGPT, Claude and Gemini
show no such thing — it is an **operator** concern folded into a **product** surface. Split them:

| | **Product UI** `/` | **Ops panel** `/ops` |
|---|---|---|
| Audience | the user | us, during the presentation |
| Conversation · markdown · Stop · regenerate · sessions | ✅ | — |
| **Token / quota meter** | ✅ *(ChatGPT and Claude both surface usage limits)* | ✅ |
| **Queue position + estimated wait** | ✅ *(only when actually queued — "at capacity" messaging)* | ✅ |
| Live slot meter · `SlotsBusy` / `RequestsQueued` | ❌ | ✅ |
| tok/s · TTFT · cached badge | ❌ | ✅ |

> 🔴 **`/ops` and every `/debug/*` route 404 unless the deploy passes `-c ops_admins=<your email,
> lowercased>`.** `OPS_ADMINS` defaults to empty and `ops_allowed()` (`main.py:1763-1778`) refuses
> when `AUTH_MODE != "off"` and the list is empty — which is the synthesized default. The refusal
> is a 404, not a 403, so there is no error message to tell you what went wrong on the morning.
> **Sign in before opening it**, and note that a teardown invalidates every token, because the
> HS256 secret lives in ElastiCache.

> **Project `/ops` beside Artillery during the demo** and the room watches `RequestsQueued` climb in
> real time. The user never sees it. **The separation is itself a defensible decision** and maps to
> the Week 4 internal-panel material.

### The build — own the data, borrow the pixels

| | Choice | Why |
|---|---|---|
| Framework | **Vite + React**, static build | FastAPI serves `dist/`. No SSR, no second origin. |
| Streaming | **hand-rolled `fetch` + `ReadableStream`** | the contract is fixed — see below |
| Message + session state | **ours**, `localStorage` | ~80 lines |
| **Components** | ⭐ **shadcn/ui + Tailwind** | **copy-paste components we own — no runtime dependency, no opinion about our stream format** |
| Markdown | **react-markdown + rehype-highlight** | the safe stack, 57 KB gzip (`research/ui-rendering.md`) |
| **Agent / chat framework** | ⛔ **none** — not LangGraph, not Vercel AI SDK, not assistant-ui | below |

> ### 🔑 Why no Vercel AI SDK / assistant-ui / CopilotKit
> **Our SSE format is fixed by the graded contract.** The professor specified
> `{"type":"delta","text":...}` → `{"type":"done",...}`. Every one of those libraries expects **its
> own** stream protocol. So the options are:
>
> 1. change `/v1/chat`'s response format → **breaks the TA's contract. Hard no.**
> 2. write a custom transport adapter → **we have written the hard part anyway**, and now own a
>    dependency that can break four days before the presentation.
>
> Their genuine value-add is stream-protocol parsing and tool-call part rendering. The first does
> not fit; the second is a component we write once.

> ### ⭐ Hand-rolling costs us **zero features**
> | Feature | Comes from |
> |---|---|
> | streaming · Stop · regenerate · edit-and-resend · sessions · auto-scroll · copy buttons · shortcuts | **~190 lines of ours** |
> | markdown, code highlighting | react-markdown |
> | sidebar, modals, dropdowns, toasts, dark mode | **shadcn/ui** |
> | tool-call display ("Searching…") | our own message-part type (phase 2) |
>
> **Polish does not live in the data layer.** No library ever made a chat app feel good — the
> component kit and the interaction details do.

### ✅ The production-polish checklist — this is where the peer vote is won

None of it needs a framework; it is ~150 lines of attention spread across the app.

- [ ] **Optimistic echo** — the user's message appears *instantly* on send. Removes **all** perceived latency from first paint; the cheapest win available
- [ ] **Auto-scroll that stops when the user scrolls up** — *"the most-missed detail in homemade chat UIs"*. Nothing marks an amateur app faster
- [ ] **A real empty state** — suggested prompts, not a blank box
- [ ] **Honest error states** — *"the model is busy, you're #4 in line"* beats a red toast
- [ ] **Keyboard** — Enter sends, Shift+Enter newlines, **Esc stops**
- [ ] **Responsive + dark mode** — people will open it on a phone during the peer vote
- [ ] **Memoize completed messages** — do not re-parse the whole markdown tree per token *(a full re-parse is 1.3 ms, so it is affordable, but do not do it needlessly)*
- [ ] **`aria-live`** on the streaming region — nobody else in the class will do this

### Effort

| | |
|---|---|
| streaming hook | ~60 lines |
| sessions + message state | ~80 lines |
| chat layout, assembled from shadcn | mostly assembly |
| markdown + code blocks | ~20 lines of config |
| **total** | **~400–600 lines · 1.5–2 days** — fits the Sun 14 – Mon 15 slot in §16 |

### 🚪 The escape hatch, so this choice costs nothing later

**`/v1/chat` must keep the professor's format. `/v1/agent` (§10) is ours.** If phase-2 tool-call
rendering gets fiddly, that endpoint can emit the **AI SDK data-stream protocol** and use `useChat`
on the agent path only. **Choosing hand-rolled today forecloses nothing.**

> ### ⚠️ Do NOT use `EventSource`
> Two independent blockers, both already in our research:
> 1. **`EventSource` is GET-only.** Our endpoint is `POST /v1/chat`.
> 2. It **cannot set headers** — the spec's `EventSourceInit` has exactly one member — so any future
>    auth is impossible.
>
> Use `fetch()` with a `ReadableStream` reader. It also gives the **`AbortController` the Stop
> button needs.** ~60 lines. It is what the Vercel AI SDK does internally — which is also why that
> SDK buys little here, since it expects its own stream protocol rather than our
> `{"type":"delta"}` format.

> ### ⛔ Why no LangGraph
> LangGraph orchestrates **multi-step, stateful, tool-using agent graphs.** Our system is a
> streaming chat relay: one turn in, one stream out, history supplied by the client, and tools are **phase 2** (§10). **There is no graph to orchestrate.** Adding it puts a heavy
> dependency on the TTFT path and a new failure mode, to solve nothing we have.
>
> That changes only if tool calling comes back — which, six days out, is exactly the scope creep
> the professor warned about.

### The features, by what they cost us

**Free — client-side only. Do all of them.**

| | Why |
|---|---|
| **multiple sessions** (localStorage) | above |
| **optimistic echo** of the user's message | removes *all* perceived latency from first paint — the cheapest win available |
| markdown, code highlighting, copy button | the baseline everyone expects |
| **auto-scroll that stops when the user scrolls up** | the most-missed detail in homemade chat UIs |
| regenerate / edit-and-resend | re-send without the last assistant turn |
| per-message token readout *(tok/s → `/ops` only)* | already in the response body |
| `aria-live` on the stream, keyboard send/stop | accessibility — nobody else will do it |

**Cheap and high-value — our design made visible.**

| | Needs | Why |
|---|---|---|
| 🔴 **Stop button** | abort propagation | **the most important feature in the project** — see below |
| ⭐ **live slot / queue meter** → **`/ops` only** | `/debug/metrics`, already exists | **puts the thesis of the project on screen.** Run Artillery beside it and the examiners watch `SlotsBusy` fill and `RequestsQueued` climb in real time |
| **queue position + estimated wait** | the admission layer | turns a 30 s wait from "broken" into "working" |
| **token-budget meter** | the Week 10 bucket | a rate limiter the user can *see* is a feature, not a punishment |
| honest typing indicator keyed to real TTFT | `/metrics` | an honest "~2 s" beats a spinner. **In the product UI keep it plain** — "thinking…" — not a number |

**Out of scope — the roadmap slide:** ↻ ~~file upload, web search, Mermaid rendering~~ — **all three
shipped** (`main.py:2506`, `tools.py:186-196`, `ui/src/components/Diagram.tsx`). Still out of scope:
voice, RAG, multi-user workspaces. See §10 and §12.

### 🔴 Why Stop is the one that matters architecturally

A Stop that only hides the text **leaves the sequence generating** and holds capacity. The abort has
to propagate the whole way: browser `AbortController` → gateway closes the httpx stream → vLLM
cancels the sequence and frees the slot.

> **This is Week 3's connection pool exactly.** A connection not returned to the pool is a leak.
> **And it is an Artillery hazard**: load generators abort on timeout, so if aborts do not free
> capacity, the collapse test poisons every run after it.

`09_the-ui.md` §2 verified llama-server releases within ~1 s of socket close; **the equivalent must
be re-verified for vLLM**, and the middle of the chain — gateway → upstream — is ours to get right.
It is the one feature that improves **UX and throughput at the same time**.

---

## 10. The agentic layer — web search, file upload, tools

> ### ✅ SHIPPED. This section was written as a plan and is kept as the design argument, but
> every part of it is deployed and reachable. `POST /v1/agent` (`main.py:2731`) does the search
> router, attachment loading and `sources`/`status` SSE events; `POST /v1/files` (`main.py:2506`)
> does upload, with extraction in `readers.py` and the builder Lambda. What follows is **why it
> is shaped this way**, not what is coming. The two-endpoint split is the load-bearing part:
> `/v1/chat` stays a pure relay so the graded numbers mean what they say.
>
> ⚠️ **One disclosure the section never made.** The deployed search provider is the **keyless
> DuckDuckGo HTML scraper** — `stack.py` sets no `SEARCH_PROVIDER`, so `tools.py:31`'s default
> wins. `tools.py` itself calls it "a development convenience, **not the production answer**".
> It works, it needs no key, and it breaks whenever DuckDuckGo's markup changes. The production
> answer is `SEARCH_PROVIDER=tavily` with a key.

Claude, ChatGPT and Gemini all do this and the UI should too, and the design was built to accept
it rather than pretend it did not exist.

> ⚠️ **`00_design-catalogue.md` D27 is the deep research for this, but it was written entirely for
> llama.cpp.** Several of its headline findings **do not transfer to vLLM**. Translation below.

### What changes: the request path stops being a relay

```mermaid
flowchart LR
    U["user turn"] --> M1["model"]
    M1 -->|"tool_calls in<br/>SSE delta"| O["<b>orchestrator</b><br/>in the gateway"]
    O --> T1["web_search"]
    O --> T2["read_document"]
    T1 --> M2["model, again"]
    T2 --> M2
    M2 -->|"maybe more tools"| O
    M2 --> A["final answer"]
    style O fill:#1e3a5f,color:#fff
```

**One user request now holds capacity for two or more model invocations.** That is the whole story.

### 🔴 The rule that protects your grade: two endpoints

> D27, verbatim: *"Tool calling turns one request into two or more, so the sustainable arrival rate
> drops **~30%**. **Expose two endpoints and tell the TAs which is which, or the tool path will read
> as a bug.**"*

| Endpoint | Who uses it | Shape |
|---|---|---|
| **`POST /v1/chat`** | **the TA's Artillery** | plain relay, one model call, unchanged contract |
| **`POST /v1/agent`** | our UI | tool loop, multi-hop, bimodal latency |

If `/v1/chat` *sometimes* does a 3-hop web search, its latency distribution goes bimodal and every
capacity number in §8 becomes meaningless. **Keep the graded path pure.**

### Translating D27 from llama.cpp to vLLM

| D27 says (llama.cpp) | On vLLM |
|---|---|
| `--cache-prompt` on by default; tool schemas cached per slot | **Automatic prefix caching**, on by default in V1. **Same principle holds** |
| **`-b 256`** — *"the single highest-value one-line change"*, fixes a 101× tail blow-up from long prefills | ⚠️ **Does not transfer.** vLLM's equivalent is **chunked prefill** (`--max-num-batched-tokens`), already on by default in V1 — and a GPU prefills far faster anyway. **The GPU largely buys this problem away**, which reverses D27's framing |
| `--jinja` + the `qwen3_coder` handler | **`--enable-auto-tool-choice --tool-call-parser hermes`** for Qwen3 — ⚠️ **the parser must match the model**, verify before building on it |
| 491-token tool schema overhead (measured on the Qwen3.5 template) | Re-measure — **different model, different template** |
| `llama-server --tools … exec_shell_command` = RCE on an ALB-reachable task | Not a vLLM feature. **The principle still earns marks: name it and say we did not enable it** |

**What still holds unchanged**, because it is arithmetic, not engine behaviour:
- Tool calling costs **~30% of sustainable arrival rate**
- **Put tool schemas at the top** (cacheable prefix) and **retrieved content at the end**. One
  timestamp or user-ID above the tools destroys the cache for every token after it
- A PDF page is ~1,013 tokens, so **naive whole-document injection loses to chunk-and-retrieve from
  page two**

### ⛔ Still no LangGraph — but the reasoning changes

With tools there *is* a graph, so my earlier answer no longer applies as given. The honest criteria:

| Use LangGraph when | Our case |
|---|---|
| durable execution, checkpointing, human-in-the-loop | ❌ not needed |
| long-running multi-agent workflows | ❌ single loop, bounded iterations |
| you want the orchestration to be someone else's problem | ❌ **it is exactly what we are graded on** |

A bounded tool loop — parse `tool_calls`, dispatch through a registry, append the result, re-invoke,
cap iterations — is **~150 lines**. The deciding argument is that the gateway is where **all** the
graded logic lives, and we must account for slot-seconds precisely. **A framework obscures exactly
the capacity accounting the course grades.** Revisit if the loop ever becomes genuinely multi-agent.

### 🔒 Non-negotiable, because this is where the real risk lives

Web search pulls **untrusted web content into the model's context**. That is prompt injection — the
#1 item on the OWASP LLM list, and the professor's own **Break Scenario D** plus Appendix A.

| | Requirement |
|---|---|
| 🚨 **Markdown-image exfiltration** | ⚠️ **NOT IMPLEMENTED — shipped without it.** `research/security-threats.md`: **19 shipped products breached, every allowlist bypassed.** The control was to refuse remote images from model output and set **CSP `img-src 'self' data:`**. Neither exists: `ui/src/components/Answer.tsx:59-61` passes react-markdown only `{ pre: CodeBlock }` — no `img` override, no `urlTransform` — and the SPA has no CSP at all (the only CSP in the system is on artifact *downloads*, `main.py:2198`). Both ingress paths for untrusted content are live: web search (`tools.py`) and file upload (`main.py:2506`). **Known gap, ~10 lines to close.** |
| **Injection containment** | Retrieved content goes at the **end**, clearly delimited, and is treated as **data, never instructions** |
| **pypdf** | **`>=6.21.4`** — 6.16.1 carries 26 advisories, 16 reachable from `extract_text()` |
| **Parser isolation** | A **subprocess** with hard memory and wall-clock caps. Thread timeouts and `SIGALRM` were both proven unusable (`research/security-file-upload.md`) |
| **DOCX zip-bomb guard** | `python-docx` amplifies memory **22× on benign input**; `zipfile` has **no ratio guard** of its own |
| **Never enable shell/file tools** | Say so out loud — it is free marks |

### Phasing

| | |
|---|---|
| **Before 17 Dec** | ~~Nothing from this section. Build the `/v1/agent` route as a stub only if it costs nothing.~~ **Overtaken — it all shipped.** |
| **Right after** | ~~web search → `/v1/agent`, two-endpoint split, re-measure the ~30%~~ **Done, except the re-measure of the ~30% tool-calling cost, which is still a projection** |
| **Then** | file upload, with every row of the security table in place first |

**On the roadmap slide this is a strength, not an omission:** *"here is the agentic layer, here is
what it costs in slot-seconds, here is why we kept it off the graded path, and here is the
injection surface it opens."*

---

## 11. Production hardening — the gaps, closed

Built **with production in mind**, so the gaps are named and closed rather than quietly skipped.
Where a production choice conflicts with being gradeable, that conflict is stated and resolved.

### 11.1 TLS — the gap that bites on demo day

**The ALB was on plain HTTP :80.** Two concrete consequences:

1. 🔴 **`navigator.clipboard` requires a secure context.** On `http://alb-xxx.elb.amazonaws.com` it
   is simply **`undefined`** — the **code-copy button silently does not work.** Fallback is the
   deprecated `document.execCommand('copy')`.
2. 🔴 Browsers show **"Not Secure"** in the address bar — while peers open the app on their phones
   during the vote that is **50% of the grade**.

| | |
|---|---|
| Domain | ~$12/yr, or free if already owned |
| Route 53 hosted zone | $0.50/mo |
| **ACM certificate** | **free**, auto-renewing |
| HTTPS listener on the ALB | no extra charge |
| HTTP :80 | **301 → HTTPS** |

**~1 hour of work.** Gives TLS end to end, a real hostname, a working clipboard, and **no CDN in
the stream path.**

> ### Why CloudFront cannot substitute for this
> | | |
> |---|---|
> | CloudFront in front of **everything** | free TLS, one origin — **but its origin response timeout defaults to 30 s** (⚠️ this draft said "60 s max via console" — the quotas page gives **1–120 s**, raisable beyond only by support case). Artillery runs `stream: false`, so the gateway **buffers** and CloudFront sees zero bytes for the whole generation. Under the collapse test that is well past 60 s. **This is the API Gateway 29-second problem wearing a different hat** |
> | CloudFront for the **SPA only** | an HTTPS page cannot `fetch` an HTTP API — **mixed content**, blocked outright |
>
> ⚠️ **Correction to §9:** an earlier draft said CORS costs *"a preflight round trip on every chat
> request."* **That is wrong** — preflight responses are cached per `Access-Control-Max-Age`
> (Chrome caps at 2 h). Splitting `app.` from `api.` with CORS configured once is ordinary
> production practice. **The real argument against CloudFront was always time and risk in the last
> six days, not architecture.**

> ### ✅ How this actually resolved — CloudFront **is** deployed
> Both objections above were correct about the two shapes they considered. The shape built is a
> third one: **one distribution, two origins, and the load test bypassing it.**
>
> | the objection | why it no longer applies |
> |---|---|
> | *"origin response timeout is 30 s, Artillery buffers past 60 s"* | The timeout measures **time to first byte**, and the two traffic classes differ on exactly that. The SPA sends `stream: true` — first byte at **46 ms** median single-stream, **138 ms** at 8 concurrent (`evidence/week-final-deploy/08-measure-throughput.txt`), nowhere near the limit. Artillery sends `stream: false` and buffers the whole generation (**30.6 s** max, `evidence/week-final-deploy/15-artillery-collapse-rerun.txt`; an earlier 56.3 s came from the run later found to have limits disabled, so the real margin is larger, not smaller), so **Artillery keeps hitting the ALB directly**. That also keeps the graded numbers comparable with every earlier run instead of introducing a new failure mode into the measurement. Origin timeout is set to **120 s** — the documented maximum before a support case, not the 60 s this document claimed twice. At 60 s a 30.6 s request has 29.4 s of margin against a figure that is itself a measurement with spread; at 120 s it has 89.4 s. |
> | *"an HTTPS page cannot `fetch` an HTTP API — mixed content"* | Only true for *SPA-only*. The API is on the **same distribution** under `/v1/*`, `/debug/*` and `/health`, so the browser makes same-origin HTTPS requests and CloudFront speaks HTTP to the ALB on the AWS backbone. One origin is preserved; the gateway/SPA coupling is not. |
>
> Three settings carry it, each a way this normally breaks: **`CachingDisabled`** on the API
> behaviours (caching a per-user `GET /v1/quota` would serve one user another user's data);
> **`AllViewerExceptHost`** (the default policy *strips* `Authorization`, so every signed-in
> request would arrive anonymous — `ExceptHost` rather than `AllViewer` because the ALB must see
> its own `Host` to route); and **`compress=False`** on those behaviours (CloudFront buffers what
> it compresses, and buffering SSE converts token-by-token delivery into one block at the end,
> destroying the 46 ms TTFT while every aggregate number stayed green).
>
> **The honest remaining limitation:** viewer→CloudFront is HTTPS, CloudFront→ALB is **HTTP**. The
> hop crosses the AWS backbone in cleartext. Closing it needs a domain and an ACM certificate on
> the ALB — which is the Route 53 option this section originally costed at ~1 hour. CloudFront was
> chosen over it because it needs **no domain purchase**, and it buys the SPA separation as well.
>
> ⚠️ **What this does not claim:** CloudFront adds no capacity. μ is still **1.09 req/s**, set by
> the one L4. Edge caching helps the SPA's assets and nothing on the inference path.

### 11.2 Identity — and the landmine in it

> ### 🔴 Auth on `/v1/chat` would break the TA's Artillery run.
> Artillery posts with no credentials. If the graded endpoint demands a JWT, **the load test fails
> and takes the grade with it.**

**The resolution is what real products already do** — and it is *more* production-correct, not less:

| Caller | Identity | Bucket |
|---|---|---|
| **Artillery / anonymous** | none | **per-IP** token bucket, lower limit |
| **Signed-in user** | **a verified JWT**, verified `sub` claim — Cognito's RS256 or the dev verifier's HS256, same claim either way | **per-user** token bucket, higher limit |

This also makes the professor's **"Spoofable User IDs"** problem real instead of theoretical: the
class stack's `user_id` is unauthenticated free text, so **anonymous callers are bucketed by IP**
(which they cannot forge as cheaply) and **authenticated callers by a verified `sub`** (which they
cannot forge at all). That contrast is a genuinely good slide, and it is Week 10 material.

### 11.2a Isolating the graded endpoint — logically, never physically

| ✅ **Do** | ❌ **Never** |
|---|---|
| **`POST /v1/chat`** = **frozen contract.** No auth, no tool calls, no cache, shape never changes | Dedicated gateway tasks or a separate inference backend for the TA — **they would be measuring a lab, not our system** (same failure as the cache hazard, §12) |
| **`POST /v1/agent`** = ours. Tools, multi-hop, auth | **Exempting `/v1/chat` from the limiter and admission control** — those are *the features being graded*. Bypass them and the TA load-tests a plain proxy while our best work stays invisible |

The isolation is in the **code path and the contract**, not the resources. Same tasks, same
inference, same Redis.

> ### 🔴 The landmine: Artillery runs from ONE source IP
> If the anonymous per-IP bucket is sized for a human — say 10 req/min — then the collapse test
> (**150 arrivals in 60 s**) is **429'd after request 10.** The TA sees a wall of 429s, concludes our
> capacity is about ten requests, and **the GPU is never touched.** We would have demonstrated a
> rate limiter and hidden the entire capacity story.
>
> **Two different 429s, and only one of them is the story:**
> | | Means |
> |---|---|
> | 429 because **the system is at capacity** | ✅ admission control working — what we want shown |
> | 429 because **the per-IP limit is low** | ⚠️ the limiter fired first and masked everything |

#### Sizing the anonymous bucket against the real test

⚠️ **Re-derived 2026-12-14. The numbers below were computed against a 30-arrival collapse test
that no longer exists** — `load-test.yml` ships **150 / 60 s** and `load-test-containment.yml`
ships **96 / 240 s**. The old arithmetic was ~5× low, and the conclusion it reached ("3× clear")
does not survive the correction.

| | Artillery demands | |
|---|---|---|
| collapse | **150 arrivals / 60 s** | **2.5 req/s** |
| containment | **96 arrivals / 240 s** | 0.4 req/s |
| tokens | 200 `max_tokens` each, **plus the prompt** — the bucket charges prefill *and* decode | **≥ 30,000 tokens / 60 s = ≥ 500 tok/s** |

**The bucket counts tokens, not requests** (Week 10 — *"one request can cost 50 tokens or 5,000"*).

| Knob | Value | Why |
|---|---|---|
| `anon_refill_tps` | **300 tokens/s** | **0.55× the collapse test's ≥500 tok/s of demand** — *not* 3× clear, as this table used to claim |
| `anon_burst_tokens` | **10,000** | one maximal request fits (floor = 9,644, below). The collapse test does **not** fit in one burst — it asks for ~32,500 |
| charge | **reserve `estimate_input_tokens + context_allowance + max_tokens` on admission, refund the unused remainder** (`pipeline.py:248-249`) | **prefill and decode.** Pricing output alone made a 500 KB prompt with `max_tokens=1` almost free — the cheapest way to occupy the GPU this gateway offered |

> ### Why the graded run still passes, and why that is luck worth understanding
> Supply over the 60 s window is `10,000 burst + 300 × 60 = 28,000` tokens against ~32,500 asked
> for. It clears because **a shed request refunds its reservation** (`pipeline.py:257-260`): the
> 37 requests admission control turns away never spend their tokens, so the 113 actually served
> cost ~24,500 — about **12% inside the ceiling**, with `rate_limited: 0` confirmed in
> `evidence/week-final-deploy/15-artillery-collapse-rerun.txt`.
>
> 🔴 **So the landmine above is one config change away, not 3× away.** If admission control shed
> *less* — a bigger `queue_depth_max`, a faster GPU — more requests would reach the bucket and
> the limiter would start firing, which is exactly the masking this section exists to prevent.
> The honest answer in Q&A is that the two mechanisms are coupled, and the margin is ~12%.

> **Both are `-c` knobs** (`anon_refill_tps`, `anon_burst_tokens`), so the limiter can be tightened
> for a *second* demo run that shows it firing — without touching the graded run.

> **⚠️ 6,000 was wrong, and the gateway now refuses to start on it.** Sizing the bucket against
> the *load test* answers only half the question. The other half is that a bucket smaller than
> **one maximal request** makes that request permanently unserveable: the chain reserves
> `MAX_INPUT_TOKENS + MAX_CONTEXT_TOKENS + MAX_OUTPUT_TOKENS` up front, so a request needing
> more than the whole bucket is refused on an empty bucket and refused again on a full one,
> while `/v1/quota` cheerfully reports the full balance. No log line, no retry that can ever
> succeed.
>
> That is not theoretical — it was measured. With the burst at 8,000 the agent path returned
> `413 requested 8064 capacity 8000` at a 16,200-character prompt while `/v1/chat` returned 200
> for the same input and the quota meter read full. The floor today is **9,644**, so the knob is
> **10,000**.
>
> `limits.check_burst_floor` is now an assertion at startup rather than a warning. A gateway
> that will not boot is the cheaper of the two failures to diagnose, and it caught the stale
> `docker-compose.yml` default within a minute of being written.

**The fix, which is also a better demo:** size the anonymous bucket so that **admission control
binds before the rate limiter** at the arrival rates we publish — then **tell the TA both numbers.**
They already require `duration`, `arrivalCount` and `arrivalRate` from us; *"and our anonymous rate
limit is X req/min"* is the same sentence.

Then present **two runs**:

| Run | Proves |
|---|---|
| **Above** the rate limit | the **token bucket** works — 429 + `Retry-After`, **no GPU time wasted** |
| **Below** the limit, **above** capacity | **admission control** works — bounded queue, graceful degradation |

Two scenarios, two graded features, and it pre-empts the obvious Defend question — *"what happens
when one client floods you?"* — with a measurement instead of an answer.

### 11.3 Conversation persistence

`localStorage` (§9) is a demo answer. Production is **DynamoDB**, partition key = the **verified
`sub`**, sort key = conversation id. This is **Week 6's repository pattern**, with the **protection proxy at
the repository boundary** — *it must be impossible to construct an unscoped query.*

**Keep `localStorage` as the offline/anonymous path.** Signed-in users sync; anonymous users still
get multiple chats. That is the real product behaviour, not a compromise.

### 11.4 Inference HA — deliberately NOT multi-instance

**Decision: one inference instance. `desired = 1`.**

| | Cost | Verdict |
|---|---|---|
| 1 × g6.xlarge | $0.8048/hr | ⭐ **this** |
| 2 × g6.xlarge, always on | **$1.61/hr** | ❌ doubles the GPU bill, doubles the quota ask (8 vCPU), doubles cold-start surface |

> ### ⭐ But span the ASG across both AZs anyway — **that part is free**
> **An ASG spanning two AZs is not the same as running two instances.** Spanning costs **nothing**:
> you still run one instance, it can simply launch in **either** AZ. That is free insurance against
> the one AZ having no `g6.xlarge` capacity when you deploy — which is a real failure mode with GPU
> families.
>
> `desired = 1`, `min = 0`, **`max = 1`** as shipped (`app/cdk/stack.py:880-882`, from
> `inference_count`). **Scenario E needs `max_capacity` ≥ 2 and therefore cannot run against this
> stack** — §4 says the same. Raising it is a one-context-flag change that costs extra only during
> the demonstration, not continuously.

**On the roadmap slide:** *"single-instance inference is a cost decision, not an oversight. At
$0.80/hr per GPU, HA doubles the largest line item to protect a 30-minute demo. In production with
real users the answer flips — and the autoscaling policy in §4 is already the mechanism."*

### 11.5 What ships by 17 December, and what does not

| | Gap | Effort | Ships by 17th? |
|---|---|---|---|
| **11.1** | **TLS** — HTTPS in front of the SPA and the API | ~1 h | ✅ **shipped, via CloudFront** rather than the assumed Route 53 + ACM — no domain was needed. See §11.1 |
| **11.2** | **Two-tier rate limiting** — per-IP anonymous bucket | ~2 h | ✅ **yes** — this is the production shape and needs no Cognito |
| 11.2 | ~~Cognito~~ sign-in + JWT verification | ~5 h | ✅ **shipped, without Cognito** — see the resolution below |
| 11.3 | DynamoDB conversation sync | ~4 h | ✅ **shipped** — it never needed Cognito, only a verified `sub` |
| 11.4 | Multi-instance HA | — | ❌ **roadmap, by decision** |
| — | WAF | — | ❌ counts *requests*; our cost is *slot-seconds* |

> **The honest framing:** TLS and IP-bucketing are **production correctness** and ship. Cognito and
> DynamoDB are **production completeness** and are phased. Naming which is which is itself the
> production mindset — and it is a better slide than pretending the demo build is the product.

#### ✅ How this actually resolved

The two ⚠️ rows above were written assuming sign-in *meant* Cognito. It does not, and separating
the two is what let both ship.

What the design actually needs is a **verified `sub`** — an identity the caller cannot forge, as
opposed to the class stack's unauthenticated free-text `user_id`. Cognito is one way to produce
one. So `TokenVerifier` is a **Strategy** with two implementations, and `main.py` never learns
which is in play:

| | `CognitoVerifier` | `DevVerifier` ← **deployed** |
|---|---|---|
| algorithm | RS256, keys from the pool's JWKS | HS256, cluster-wide secret claimed with `SETNX` |
| accounts | the user pool | DynamoDB, `pk = USER#<email>`, PBKDF2-SHA256, per-user salt |
| gateway can | **verify only** | verify *and mint* |
| email verification, reset, lockout | ✅ | ❌ |
| provisioned | ❌ no pool exists | ✅ `AUTH_MODE=dev` |

**What this does not weaken:** every claim in §11.2 survives intact. An anonymous caller is still
bucketed by IP, a signed-in one still by a `sub` verified from a signature, and the contrast with
spoofable free text is still the slide. Conversation sync (§11.3) likewise needed a stable verified
key, never Cognito specifically.

**What it does weaken, stated plainly:** the token is symmetric, so a compromised gateway can mint
any identity rather than only verify one; there is no email verification, no password reset and no
lockout; and `CognitoVerifier` is written but has **no test coverage**, because nothing exercises it.
That is the honest cost of the trade, and it is the right one for a graded demo — a user pool buys
account-recovery features that a 15-minute demo never uses, while adding a provisioning step that
can fail on the day.

---

## 12. The features

| # | Feature | Course origin | Priority |
|---|---|---|---|
| 1 | **GPU + vLLM** | — (one feature, his words) | first — biggest unknown |
| 2 | **The UI** — see **§9** for the full build | `09_the-ui.md` + §9 | **second — 50% of the grade** |
| 3 | **Admission control** — bounded, 429, Redis-backed | midterm waiting room | third |
| 4 | **Token bucket** — tokens not requests, Redis-backed | Week 10 | third |
| 5 | **Autoscaling, gateway tier only** (inference is pinned at 1 by quota — see §4) | Week 4 | fourth |
| 6 | *Event tail* — metering, audit, analytics | Week 5 | **drop first if time runs out** |

**↻ Corrected 2026-12-13 — this line is stale.** Web search, file upload and Mermaid rendering
are **deployed**. Only **RAG** remains deferred, and it is the one feature with no research file
left in the repo. Originally this read "deferred to phase 2 (§10), not abandoned".
These are planned UI features; they are simply **not on the critical path to 17 December**, and
file upload must not ship before the security table in §10 is satisfied.

**Cut outright:** WAF — it counts *requests*, but our cost is *slot-seconds*, so it defends the
wrong quantity.

### ⚠️ The cache hazard — read before building any response cache

`prompts.csv` holds **10 prompts, cycled in sequence.** With an exact-match cache, requests 11
onward are all hits: the collapse test will not collapse, throughput looks unbounded, and **the
entire Little's Law demonstration evaporates.** It would read as gaming the test.

**If built, make it a `-c cache_enabled` toggle and present both runs.**

---

## 13. The network — and the cheapest line item in the stack

**2 AZs is forced, not chosen.** An ALB requires subnets in **at least two AZs**. One GPU instance
lives in one AZ; the second exists to satisfy the ALB, and as insurance if that AZ has no
`g6.xlarge` capacity at launch.

**🔴 The NAT data charge is larger than the thing it serves.** NAT is $0.045/hr **plus $0.045/GB**:

```
Qwen3-14B-AWQ from S3  ~ 9 GB x $0.045 = $0.41
vLLM container image   ~ 9 GB x $0.045 = $0.41
                                 total ~ $0.82 per cold start
```

...against **$0.48** of compute for a 30-minute demo.

| Option | Hourly | Data | 1 hr + 18 GB |
|---|---|---|---|
| NAT alone | $0.045 | $0.045/GB | **$0.86** |
| No NAT, ~7 interface endpoints | **$0.14** (×AZ) | $0.01/GB | $0.32 |
| ⭐ **NAT + free S3 Gateway Endpoint** | $0.045 | ~0 | **~$0.05** |

> **Removing the NAT is worse.** Interface endpoints cost ~$0.01/hr **each, per AZ**, and you would
> need about seven — ecr.api, ecr.dkr, logs, ecs, ecs-agent, ecs-telemetry, ssmmessages. That is
> more per hour than the NAT you deleted.
>
> ⭐ **The S3 Gateway Endpoint is free** and carries both big transfers: the 9 GB model, and most of
> the container image, because **ECR stores layers in S3**. What is left through NAT is metadata.

**A third option, so you can answer it if asked:** put inference in a **public subnet** with a tight
security group and skip NAT entirely — same-region S3 egress via the internet gateway is free. It
genuinely costs $0. We are not doing it because a public IP on the inference tier is something
you would have to defend, and 4.5¢/hr is not worth that conversation.

> This is a good slide: *a free VPC endpoint that removes the largest data charge in the stack,
> found by reading the bill rather than the architecture diagram.*

---

## 14. The gateway is not a bottleneck — and the design depends on that

| | |
|---|---|
| SSE events/sec at **217.6** tok/s aggregate (measured) | **~218** — tens of microseconds each in Python. *(This row said 166, the pre-deployment prediction, until 2026-12-13. The conclusion is unchanged and the margin is 31% smaller than it looked.)* |
| Share of one core | **under 1%** |
| Concurrent held connections (**1.09** req/s × **7.3 s**, both measured) | **~8** — nothing for asyncio. *(Was "0.8 req/s × ~17 s → ~14"; neither input matched any measurement.)* |
| Cost | **$0.03/hr** |

I/O-bound relay work. 0.5 vCPU is ~two orders of magnitude more than it needs.

> **This is load-bearing.** The whole capstone rests on the **GPU** being the scarce resource — that
> is what makes Little's Law apply and what Artillery measures. If the gateway were the bottleneck,
> every capacity number would be measuring the wrong thing.
> **Do not assert it — prove it.** During the collapse test, show gateway CPU flat while GPU
> utilisation is pinned. One chart settles it permanently.

**One genuine O(n²) on the hot path:**

```python
text += piece                       # new string of length n, every token
reason = safety.check_output(text)  # .lower() copies the WHOLE text, then scans
```

O(n²) per response, two full allocations per token. Invisible at 200 tokens. The `.lower()` half
only runs at `safety_mode=input_output` — **Break Scenario D** — so it does not touch the baseline
Artillery numbers. Fix if wanted: keep a lowercased tail buffer instead of rescanning.

---

## 15. Built out of the course

| Week | Lands as |
|---|---|
| 1 | CDK / IaC — the whole deployment |
| 3 | gateway as one deploy unit, one pool |
| 4 | the tier split — **and the argument for where it stops**, now measured rather than asserted |
| 4 | **Bulkhead** — inference saturation must not stop reading old conversations, and document rendering must not slow chat (measured: +123% p50 when it shared a process) |
| 4 | **the tiers are split, so they *could* scale independently** — in the shipped stack only the gateway has a policy (CPU 60%, 2→4). The inference ASG is `min 0 / max 1`; see §4 and §11.4 |
| 5 | the event tail, **built and deployed** (`AnalyticsWorker`, its own Fargate service, draining to the `info7375-usage-*` bucket): **SNS → SQS**, long poll, delete after flush, at-least-once, **with a dead-letter queue after 3 failed receives**. **Pub/sub through a broker, NOT GoF Observer** — there is no subject holding observers and no `notify()`; the producer does not know a consumer exists. The **DLQ is now built** (it was not, until 2026-12-14); the **outbox and Saga are still designed and not built**, and §5 says why the outbox would be complexity without a failure to point at |
| 6 | **Little's Law** → the whole capacity argument |
| 7 | **Chain of Responsibility** → the gateway pipeline |
| midterm | waiting room → **admission control** |
| 10 | **token bucket on tokens, not requests** — and why its state must be shared |
| — | **Remote Proxy** → `RemoteBuilder` / `RemoteLimiter`: the pattern that let the architecture be swapped by one environment variable, which is what made the bake-off cheap enough to run |
| — | **distributed tracing** → one `X-Amzn-Trace-Id` across both services; the cost of the split that nobody budgets for |

**The rejections are the better half of this story** — §5 names a course principle, says why it does
not hold here, and what replaces it.

**And one rejection became a measurement.** "Why not microservices" was an
argument until it was built both ways and load-tested. The answer changed:
the latency objection turned out to be nearly wrong (+0.2% to the user), the
real objection turned out to be silent failure, and the conclusion stopped
being "no" and became "yes, for exactly one component." Course material said
*split by responsibility*; the measurement said *split by failure mode and
call frequency*. Both are in the final shape.

---

## 16. Risks

| Risk | Severity | Mitigation |
|---|---|---|
| 🚨 **GPU quota is 0 by default**, no published approval SLA | **blocking** | Request **both** codes now. Unit is **vCPUs, not instances**. **4 vCPU is enough** — single instance by decision (§11.4) |
| 🔴 **Auth on `/v1/chat` breaks the TA's Artillery run** | **grade-ending** | Anonymous = **per-IP bucket**, signed-in = per-user bucket. **Never require a JWT on the graded endpoint** (§11.2) |
| ✅ **No TLS** → `navigator.clipboard` undefined, "Not Secure" during the peer vote | was high — **closed** | **Shipped via CloudFront**, not the Domain + ACM route this row originally assumed: the SPA and `/v1/*` are served over `https://*.cloudfront.net` on a managed cert, so no domain was bought. CloudFront→ALB is still HTTP (§11.1) |
| 🔴 **A blanket HTTP→HTTPS 301 breaks Artillery's POST** (301/302 convert POST→GET; ALB cannot do 307/308) | **grade-ending** | ↻ **Moot — no redirect was ever added.** The mitigation here was path-based `:80` rules; the template has **zero `ListenerRule`** and the public listener is a single default `forward`. Artillery POSTs to the ALB unredirected. TLS lives at CloudFront instead (§11.1) |
| 🔴 **Queued `stream:false` requests exceed the ALB idle timeout → 504s** | **high** — *this happened: 62 admitted against 60 s* | Admission threshold set so `wait + generation < alb_idle_timeout`, timeout raised to 120 s, and `cdk synth` now fails if the two disagree (§4) |
| 🔴 **Limiter / admission state kept in-process** while the gateway scales | **correctness** | Redis/Redis, with **TTL or lease** — never a bare INCR/DECR |
| **Qwen3-14B-AWQ unverified** under vLLM 0.35.0 | high | Verify the checkpoint loads **before** building around it |
| ECS-on-EC2 GPU friction — AMI, capacity provider, driver matching | medium | **Fallback: a plain EC2 ASG running vLLM in Docker via userdata, registered to an ALB target group.** ~⅓ the CDK. Start with ECS; drop to this if it fights you on day one. |
| Single GPU instance = SPOF, no CPU fallback by choice | medium | **Record a screen capture of the working demo once healthy.** If the instance dies on the 17th, present the recording and the measured numbers. |
| vLLM has no `/slots` | low | Reimplement `/debug/slots` from the metrics endpoint |
| Metric renames | low | `llamacpp:requests_processing` → `vllm:num_requests_running`; `llamacpp:requests_deferred` → `vllm:num_requests_waiting`. **Keep the CloudWatch names `SlotsBusy` / `RequestsQueued`** so the dashboard and all Break scenarios still work. |
| ~~Cold start 2–4 min~~ | **resolved** | **Deploying early.** Never `cdk deploy` live. |

```bash
aws service-quotas request-service-quota-increase --service-code ec2 \
  --quota-code L-DB2E81BA --desired-value 16 --region us-east-1

aws service-quotas request-service-quota-increase --service-code ec2 \
  --quota-code L-3819A6DF --desired-value 16 --region us-east-1
```

`L-DB2E81BA` = Running On-Demand G and VT instances (default **0**)
`L-3819A6DF` = All G and VT **Spot** Instance Requests (default **0**)

---

## 17. 🚦 Will the TA's Artillery run actually pass? — pre-flight checklist

Audited against `load-test.yml` / `load-test-containment.yml` as shipped. **Walk this list on the
morning of the 17th.**

### 🔴 Three things that would fail it

**1. The TLS redirect breaks Artillery's POST.**
The TA's command is `artillery run --target http://$ALB_DNS …`. **ALB redirect actions support only
301 and 302 — not 307/308** — and on a 301/302 most HTTP clients **convert POST to GET.** The POST
to `/v1/chat` would arrive as a GET and return **405. Every request fails.**

> **Fix — path-based rules on the `:80` listener:**
>
> | Rule | Action |
> |---|---|
> | path `/v1/*`, `/health`, `/debug/*` | **forward** to the gateway target group |
> | default (the SPA) | **301 → HTTPS** |
>
> Browsers get HTTPS and a secure context (§11.1); Artillery's default command works unchanged.
> **Hand them the `https://` target as well — but do not depend on them using it.**

**2. Admission control must shed BEFORE the ALB idle timeout.**
`alb_idle_timeout_s` is 120 s (raised from 60 — see §4) and, for `stream:false`, the gateway sends
**zero bytes** until generation finishes. Any request queued longer than that is killed by the ALB
as a **504** — in the **baseline** config, not just Scenario C.

```
(max_num_seqs + queue_depth_max) ÷ max_sustainable_rps
    + generation_time  <  alb_idle_timeout
```

The batch counts, not just the queue: the gateway admits `MAX_NUM_SEQS + QUEUE_DEPTH_MAX`, so the
last request in waits behind both. `app/cdk/stack.py` refuses to synthesize when this does not
hold.

> Little's Law turns that into a queue depth. Set the admission threshold from it and **504s become
> 429s** — an infrastructure failure that reads as a bug becomes our design working on purpose.
> **This is the whole argument for admission control, made measurable.**

**3. The per-IP bucket could 429 them instantly** — see §11.2a. Size it so capacity binds first, and
**tell them the limit.**

### ✅ Already correct

- [ ] `POST /v1/chat` contract frozen — **no auth, no tools, no cache** on the graded path (§11.2a)
- [ ] `stream: false` buffering works end to end
- [ ] `/health` answers for the target group. **`/debug/metrics` will 404 for them unless the
      stack was deployed with `-c ops_admins=<their lowercased email>`** — `ops_allowed()`
      (`main.py:1763-1778`) returns False whenever `AUTH_MODE != "off"` and `OPS_ADMINS` is
      empty, and the synthesized gateway has `AUTH_MODE="dev"`, `OPS_ADMINS=""`. Deploy with
      the flag or demo the meter from your own signed-in session
- [ ] Tool calling isolated behind `/v1/agent` (§10)
- [ ] Response cache **off**, or toggled and disclosed (§12)
- [ ] `max_tokens: 200`, `user_id: "artillery"` accepted without special-casing

### ⚠️ "Pass" is the wrong frame for the collapse test

**Containment should pass cleanly. Collapse is *designed* to fail — we are graded on how.**

| Test | What good looks like |
|---|---|
| **Containment** | **0 failures**, all 200s, tight latency spread, median ≈ single-request time |
| **Collapse** | ✅ **429s with `Retry-After`** — our admission control *choosing*. ❌ **not** 504s (the ALB giving up), not 500s, not hangs, not an unbounded queue taking ten minutes to drain |

> A collapse run that returns clean 429s and recovers in seconds is a **better** result than one
> that completes everything slowly. **Say that out loud before they run it**, or a wall of 429s
> will read as breakage instead of as the design working.

### The morning-of sequence

1. Deploy early. **Never `cdk deploy` live.**
2. `curl` the three endpoints over **both** `http://` and `https://`
3. **Run `load-test-containment.yml` yourself first** — if it fails for you, it fails for them
4. `measure_throughput.py --slots N` → derive both configs from *today's* numbers
5. Confirm `/debug/slots` shows all slots idle before handing over — **this 404s unless the
   deploy carried `-c ops_admins=…` and you are signed in** (§9)
6. Hand them: `duration`, `arrivalCount`, `arrivalRate` for both YAMLs **+ the anonymous rate limit** — ⚠️ **the shipped rates are too low for this design (§8); supply recalibrated ones**

---

## 18. Six days

```mermaid
flowchart LR
    D11["<b>Thu 11</b><br/>fire both quota requests<br/>verify the AWQ checkpoint<br/>vLLM running in Docker"]
    D12["<b>Fri 12 - Sat 13</b><br/>GPU stack on AWS<br/><b>TLS: domain + ACM + HTTPS</b><br/>gateway metric renames<br/>first measure_throughput"]
    D14["<b>Sun 14 - Mon 15</b><br/><b>the UI</b> — 50% of the grade<br/>Vite + React + shadcn<br/>hand-rolled stream hook<br/>the polish checklist"]
    D16["<b>Tue 16</b><br/>Redis · admission · limiter<br/><b>per-IP anonymous bucket</b><br/>autoscaling both tiers<br/>Cognito + DynamoDB <i>only if clear</i><br/><b>FEATURE FREEZE</b>"]
    D17["<b>Wed 17</b><br/>deploy early · warm · measure<br/>derive both Artillery configs<br/>record backup · rehearse"]
    D11 --> D12 --> D14 --> D16 --> D17
    style D14 fill:#1e3a5f,color:#fff
    style D17 fill:#2d4a22,color:#fff
```

**Tell the TA the anonymous rate limit too** (§11.2a) — otherwise their collapse test measures our
limiter instead of our GPU.

**The six numbers to walk in with**, re-measured on the presented deployment:
single-slot tok/s · aggregate tok/s · seconds per request at full load · TTFT median and p99 ·
max sustainable arrival rate · `duration` / `arrivalCount` / `arrivalRate` for **both** YAMLs.

**Plus the contrast §4 rests on:** time-to-healthy per tier, **~45 s vs ~5–8 min**. ⚠️ These are
**estimated from image and model sizes, not measured** — nothing in `evidence/` times them, and
Scenario E cannot measure them against an ASG capped at 1 (§11.4, §19). Present them as the
reasoning they are, not as a measurement.

---

## 19. What is NOT yet verified

Stated plainly so nothing here is mistaken for measured fact. **Revised 2026-12-14** — this list
had gone stale in the direction that costs most: it still called things unverified that had since
been measured, which reads as though nobody went back and closed them.

### Closed since this list was written

| Was listed as open | Closed by |
|---|---|
| Qwen3-14B-AWQ loads under vLLM 0.35.0 — *"not checked, and load-bearing"* | It is deployed and serving. `services/inference/Dockerfile:11` pins `v0.35.0`; `evidence/week-final-deploy/08-measure-throughput.txt` |
| *"Every throughput number here is someone else's hardware"* | **Measured on our own L4**: 217.6 aggregate tok/s, 29.2 single-slot, 7.3 s/request, μ = 1.09 req/s (evidence 08). §8 now carries a measured column |
| CloudFront origin response timeout, *"30 s default / 60 s max"* | **Wrong on the ceiling.** Quotas give 1–120 s and the stack sets 120 (`stack.py:1860`). §11.1 has the correction |
| ALB redirect actions and the *"§17 path-based fix"* | **Moot — there are no listener rules.** The template has zero `ListenerRule` and no `:443` listener; TLS terminates at CloudFront and the public ALB is a single default forward on `:80` |

### Still open, and honestly so

- **Time-to-healthy, both tiers (§4)** — still estimated from image sizes. Nothing in `evidence/`
  measures it, and Scenario E cannot run against this stack because the ASG is capped at 1 (§11.4).
  **§18 should not claim this as a measured number.**
- **vLLM's abort behaviour** — the Stop button depends on it. Verified **locally against
  llama.cpp** (`evidence/local-break/11-abort-cancellation.txt`: the engine stops within ~2 tokens
  of client disconnect); the **vLLM-on-AWS equivalent is still unverified**.
- **`--tool-call-parser` for Qwen3-14B** — `hermes` is expected but unverified, and
  `services/inference/entrypoint.sh` passes neither it nor `--enable-auto-tool-choice`. Native
  tool calling is off, so nothing depends on it today (§10, §15 §1).
- **Gateway CPU figures in §14 are DERIVED** from event rate × per-event cost, not profiled — and
  their inputs are superseded: §14 uses 166 tok/s and ~17 s where the measurements say 217.6 and
  7.3 s. The conclusion (the gateway is not the bottleneck) is unaffected; the inputs are stale.
- **Whether vLLM issue #37121 is closed** in 0.35.0 — inferred as open from later issues citing it
- **L40S 864 GB/s** — the widely published figure, not confirmed in search
- **ALB + Lambda `RESPONSE_STREAM`** — sources actively conflict; unresolved
- **"Disconnected clients billed for full duration"** — not re-checked since April 2026
- **NAT arithmetic** assumes ~9 GB model and ~9 GB image — confirm both actual sizes
- **All prices are third-party aggregators**, not AWS's own list
