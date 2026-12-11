# 11 — The Combination Space: "What If We Used X Instead of Y"

`00_design-catalogue.md` lists **25 named designs**. Those are 25 *points*. This file is the
**space they were sampled from**, so you can evaluate combinations nobody named — including the
one we should actually build.

> **Partially pending.** Four research agents are filling in the ingress, state, runtime-tuning
> and autoscaling axes. Rows marked ⏳ get replaced with sourced numbers when they report.

---

## 1. The morphological box

A complete design is **one choice from each row**. Nothing else is a design.

| # | Axis | Options |
|---|---|---|
| **A** | **Compute substrate** | A1 Fargate CPU · A2 ECS/EC2 CPU · A3 ECS/EC2 GPU · A4 Lambda CPU · A5 **Lambda GPU** · A6 SageMaker RT · A7 SageMaker Async · A8 Bedrock CMI · A9 EKS+Karpenter · A10 off-AWS serverless GPU |
| **B** | **Inference engine** | B1 llama.cpp · B2 vLLM · B3 SGLang · B4 TGI · B5 Ollama · B6 managed (no engine of ours) |
| **C** | **Model + quant** | C1 ~0.5B · C2 ~1B · C3 **2B Q4_K_M** · C4 2B Q3_K_S · C5 ~4B · C6 two models (tiering) |
| **D** | **Topology** | D1 monolith · D2 **two-tier** · D3 three-tier · D4 event-driven · D5 fully serverless |
| **E** | **Ingress** | E1 **ALB** · E2 ALB+CloudFront · E3 API Gateway REST · E4 API GW HTTP · E5 Lambda Function URL · E6 API GW WebSocket |
| **F** | **Auth / gate** | F1 none (spoofable header) · F2 API key in the gateway · F3 Cognito · F4 WAF only · F5 WAF+Cognito |
| **G** | **Admission** | G1 none · G2 **bounded queue + 429** · G3 token bucket · G4 **both** · G5 queue with position + ETA |
| **H** | **Cache** | H1 none · H2 **in-process dict** · H3 Valkey exact · H4 Valkey + semantic · H5 CloudFront edge |
| **I** | **State** | I1 **stateless** · I2 DynamoDB · I3 Aurora Serverless v2 (min 0) · I4 RDS Postgres · I5 Valkey only |
| **J** | **Async tail** | J1 none · J2 **SNS→SQS** · J3 EventBridge · J4 Kinesis |
| **K** | **UI** | K1 llama-server's own page · K2 Open WebUI · K3 **our SPA from the gateway** · K4 our SPA on S3+CloudFront |
| **L** | **Scaling signal** | L1 fixed count · L2 CPU target tracking · L3 **queue-depth custom metric** · L4 scale to zero |
| **M** | **CPU arch** | M1 x86_64 · M2 **Graviton/ARM64** |
| **N** | **Task memory** *(new 2026-12-09)* | N1 **8 GiB** · N2 12 GiB · N3 16 GiB · N4 **24 GiB** · N5 30 GiB |

> ### ⭐ Axis N was missing, and it turns out to be the cheapest axis on the board
> Fargate bills vCPU and memory **separately** and allows **8–30 GiB at 4 vCPU**. Moving
> **N1 → N4 costs +2.8¢ per demo** and changes C from a 2B to a **35B-total / 3B-active MoE**
> at ~8.6 tok/s. **No other axis buys that much for that little.** It also means **C5 (~4B) was
> never the ceiling** — it was the ceiling *at N1*. See `02_cost-model.md` §2a.
>
> ⚠️ **N interacts with exactly one other axis: C.** Everything else — topology, ingress, auth,
> admission, cache, state, UI, scaling, arch — is unchanged by it. That independence is why it
> was easy to miss and why it is cheap to adopt late.

**Raw combinations: 10 × 6 × 6 × 5 × 6 × 5 × 5 × 5 × 5 × 4 × 4 × 4 × 2 × 5 ≈ 430 million.**
That number is useless, which is the point — **the constraints do all the work.**

## 2. The constraints that prune it

Each rule below kills a large block. **Together they reduce 86 million to roughly a dozen designs
worth arguing about**, and every one of them is a slide.

| # | Rule | Kills |
|---|---|---|
| **R1** | **A1 Fargate excludes every GPU option.** AWS lists `gpu` as an invalid Fargate task-definition parameter | A1 × B2/B3 as a *GPU* story |
| **R2** | **GPU engines need a GPU.** ⚠️ *The "~2.9x slower" figure this rule used to cite was withdrawn as weakly sourced.* The rule stands on a stronger fact: **vLLM's CPU docs list no quantization format as supported on ARM at all** — there is no 4-bit path, so the comparison never gets fair (`research/inference-engines.md` §2) | A1/A2/A4 × B2/B3 |
| **R3** | **Managed substrates delete the engine axis.** A6-A8 ⇒ B6, and with it every slot, batching and pool argument the course is about | A6/A7/A8 × B1-B5 |
| **R4** | **No streaming ⇒ no chat.** A7 SageMaker Async (S3 in/out) and D4 event-driven cannot stream tokens | A7 × everything · D4 × everything |
| **R5** | ✅ **SETTLED — A5 Lambda GPU cannot stream.** AWS: *"Lambda Managed Instances currently support only Lambda Event Functions."* There is no Web Function shape on the GPU path | **A5 × E-axis is now pruned outright**, not pending |
| **R6** | **G5 queue-with-position requires G2.** You cannot report a position in a queue you do not have | G5 without G2 |
| **R7** | **H3/H4 and I3/I5 imply a network hop.** An in-process dict (H2) is the fastest cache and **wrong the moment there are two gateway tasks** | H2 × (L2/L3 with max>1) |
| **R8** | **Grading pressure: `stack.py` is read for commonalities with the class stack.** A9 EKS, D5 fully-serverless and A2/A3 EC2 all weaken that | scope, not correctness |
| **R9** | **I1 stateless kills the UI's memory.** No sidebar, no history, no regenerate | I1 × K-axis ambitions |
| **R10** | **L4 scale-to-zero is impossible on A1.** Fargate's floor is one task | A1 × L4 |

> ### The shape of the answer
> **R1 + R3 + R4 together are why this system is a CPU container that streams.** Not preference —
> three independent constraints intersecting. That is one slide and it justifies the entire design.

## 3. The swap table — "what if we used X instead of Y"

Baseline: **A1 · B1 · C3 · D2 · E1 · F1 · G4 · H3 · I1 · J2 · K3 · L1 · M2** — the plan in
`00_design-catalogue.md`.

Each row: swap one axis, hold everything else.

| Swap | Δ cost /hr | Δ performance | Δ risk | What actually breaks |
|---|---|---|---|---|
| **M2 → M1** (ARM → x86) | **+$0.044** | unknown ⏳ | **−** lower | nothing. Graviton is a one-line change and ~20% off — **but benchmark before claiming it** |
| **C3 → C2** (2B → 1B) | $0 | **~2x tok/s**, 300 safe tokens vs 165 | − | answer quality the peer vote sees |
| **C3 → C6** (add a 1B fast lane) | **$0** *(RAM only)* | **graceful downshift under load** | + one code path | nothing. **The best value swap on this table** |
| **C3 → C4** (Q4_K_M → Q3_K_S) | $0 | ❌ **smaller and slower** — *corrected* | + quality | **Do not take this swap.** Q3_K has **no repack path** on CPU, so it falls off llama.cpp's accelerated kernels; and on this model the tied embedding is forced to Q6_K regardless, so the file shrinks only 18%. `research/model-and-quantization.md` §3 |
| **H3 → H2** (Valkey → dict) | −$0.0084 | **faster** (no hop) | **+ big** | ✅ the token budget: **N tasks = N× quota per user.** No care in the Python fixes it — the state must leave the process |
| **H3 → I2** (Valkey → the DynamoDB table) | **−$6.13/mo if left alive** | +ms per hop | **− lower** | ✅ nothing. **One table does cache + budget + history + stream buffer + metering**, $0 idle, free gateway endpoint, and it is durable — ElastiCache Serverless docs say **"Durability: Not supported"** |
| **H3 → H1** (no cache) | −$0.0084 | − | − | the honest-metrics story: no hit-rate to report next to Artillery's replayed payloads |
| **I1 → I2** (add DynamoDB) | **$0.010 for the demo** | − | small | ✅ nothing. **Unlocks sidebar, history, resumable streams and metering** — the whole state tier for a cent |
| **I1 → I3** (Aurora SLv2 min 0) | storage only idle | − | **+ ~15s resume** | a 15-second stall on the first query after idle, inside a live demo |
| **E1 → E2** (+CloudFront) | ~$0 | faster static | **+ 30 s origin timeout, 3 retries, request collapsing** | ✅ *not* compression — that was wrong. **Request collapsing fans one generation to two concurrent users asking the same thing** |
| **E1 → E3** (ALB → API GW REST) | **+$3.50/M** | − | + an off-reference hop | ✅ streaming **works** with `responseTransferMode: STREAM` (15 min total / 5 min idle, Regional). **HTTP API cannot stream at all** — 30 s, non-adjustable |
| **E1 → E5** (ALB → Function URL) | − | − | **fatal** | ❌ **"Function URLs do not support response streaming within a VPC."** Also Node.js-only without the Lambda Web Adapter, and **billed in full after a client disconnects** |
| **F1 → F3** (+Cognito) | ~$0 at our scale | − | + moving parts | the spoofable `user_id`, which is our stated weakness — **fixing it costs the honest-weakness slide** |
| **G4 → G1** (drop admission) | $0 | **collapses at saturation** | **fatal** | the entire assignment. 504s instead of 429s |
| **L1 → L3** (queue-depth scaling) | $0 | ✅ **cannot help inside the test** — AWS's own benchmark puts target tracking at 386 s to provisioned, **before** our 60-240 s model load | + | nothing. But **raw queue depth is invalid for target tracking** — AWS says it must be proportional to capacity. Normalise to `busy_slots / LiveTaskCount` |
| **L1 → scheduled pre-scale** | one extra warm task | ✅ **the lever that actually works** | − | nothing. `scaleOnSchedule` raises `minCapacity` before the TA's window. **AWS calls this the right answer when capacity is needed immediately** |
| **G2 → ALB Target Optimizer** | + LCU | backpressure moves into the ALB | **+ unverified on Fargate** | `least_outstanding_requests` — the optimizer **forces round robin**, and LOR is the correct algorithm for variable-length generations |
| **A1 → A3** (Fargate → EC2 GPU) | **+$0.67** | **~180x tok/s** | **+ highest** | `stack.py` resemblance, the quota (**defaults to 0 vCPUs**), and the slot narrative |
| **A1 → A5** (Fargate → Lambda GPU) | usage-based | **GPU + scale to zero** | **❌ disqualifying** | **streaming — settled, it cannot.** Plus a 4–9 min cold start and the G-instance quota |
| **B1 → B2** (llama.cpp → vLLM) | $0 | **−− on CPU** | + | throughput, for nothing. ⚠️ *not "−2.9x" — that number was withdrawn.* On CPU/ARM vLLM has **no quantized path**, so it would run our model unquantized or not at all |
| **K3 → K4** (SPA to CloudFront) | ~$0 | faster first paint | + CORS, + SSE | one origin becomes two |
| **J2 → J1** (drop the tail) | ~$0 | − | − | the Observer/Command mapping to Week 5 |

> ### Three swaps are free and three are traps
> **Free:** `C3→C6` (second model, RAM only), `I1→I2` (DynamoDB has no floor), `M2` (already taken).
> **Traps:** `H3→H2` (correct until the second task exists), `E1→E2` (CDN eats the stream),
> `I1→I3` (15-second resume, live, on stage).

## 4. The decision tree

```mermaid
flowchart TD
  Q1{"Must it stream tokens?"} -->|no| X1["D4 · A7 · Kinesis<br/><i>not a chat product</i>"]
  Q1 -->|"yes"| Q2{"Must we control slots<br/>and batching?"}
  Q2 -->|no| X2["A6-A8 managed<br/><i>the course's subject vanishes</i>"]
  Q2 -->|yes| Q3{"GPU needed?"}
  Q3 -->|"yes"| Q4{"Graded on<br/>stack.py resemblance?"}
  Q4 -->|yes| X3["GPU as a <b>measured benchmark</b><br/>not as the deployment"]
  Q4 -->|no| X4["A3 EC2 GPU · A5 Lambda GPU<br/>A9 EKS"]
  Q3 -->|"no — under ~45 tok/s"| Q5{"Sustained load,<br/>or bursty?"}
  Q5 -->|sustained| X5["A2 EC2 CPU<br/><i>cheaper when always on</i>"]
  Q5 -->|"bursty / demo"| B["<b>A1 Fargate CPU + llama.cpp</b>"]
  B --> Q6{"More than one<br/>gateway task?"}
  Q6 -->|yes| H3["H3 shared Valkey"]
  Q6 -->|no| H2["H2 in-process dict<br/><i>until it isn't</i>"]
  style B fill:#1e3a5f,color:#fff
  style X3 fill:#5a2d5a,color:#fff
```

**Every branch that ends in a box other than the blue one is a slide**, and each is a question a
peer or a TA will actually ask.

## 5. The combinations worth naming that the catalogue does not

Derived from the box, not from the 25.

| | Combination | Why it is interesting |
|---|---|---|
| **X1** | **A1 · C6 · G5 · H2+I2 · K3 · M2** | the baseline **plus a 1B fast lane, plus one DynamoDB table doing all five state jobs**, with an in-process L1 cache in front. ⭐ **This is the answer.** Richest UI reachable, **$0 idle, no ElastiCache, no second store** |
| **X2** | baseline but **H2 in-process + L1 fixed one task** | the *cheapest correct* system. Correct **only** because there is exactly one gateway task — and that is a precise, defensible statement, not a shortcut |
| **X3** | baseline + **E5 Function URL** for the stream only | split the stream off the ALB. Interesting if ALB streaming disappoints ⏳ |
| **X4** | **A1 baseline + A5 Lambda GPU** as tier 2 | CPU floor, GPU burst, **scale to zero on the GPU tier** — the best cost shape on the whole list, blocked only by the Event-Function streaming question |
| **X5** | baseline with **C1 0.5B** and `--parallel 16` | deliberately *over*-provisioned slots to show the failure mode: aggregate tokens/sec up, **per-user speed below reading speed.** A demo of the wrong optimisation |

> **X5 is a slide, not a system** — but running it for two minutes during the talk and showing the
> per-user rate collapse while the throughput number *improves* would make the reading-speed
> argument (`09_the-ui.md` §3) undeniable.

### X6–X12 — found by the reviewer pass, 2026-12-09

A reviewer agent cross-producted the axes against D1–D25 and X1–X5 and found seven legal
combinations nobody had named. **X6, X7 and X8 are the ones that matter.**

| | Combination | Why it is interesting |
|---|---|---|
| **X6** ⭐ | **queue-in-stream admission** — A1·B1·C3·D2·E1·G2+G5·K3 | **The strongest unnamed idea in the folder.** Instead of `429 {position, eta}`, accept the POST, open the SSE stream *immediately*, emit `event: queued / data: {position, eta_s}` every second until a slot frees, then stream tokens **on the same connection**. 429 is kept only for overflow past the bounded queue — so there are **three** outcomes, not two |
| **X7** ⭐ | **in-flight coalescing (singleflight)** — H2 ∥ G4 | An exact cache has a **0% hit rate on the first concurrent burst** — and a burst of identical payloads is exactly what Artillery produces. Keep a dict of in-flight generations keyed on the normalised prompt hash; a second concurrent identical request **attaches as a subscriber** to the running generation instead of taking a slot |
| **X8** | **bulkhead on slots — express lane** — G4, partitioned pool | Split the gateway limit into two semaphores: 3 general + **1 reserved for prompts under N tokens**. ~20 lines |
| **X9** | **brevity lane instead of a second model** — C3 + output-budget Strategy | Tier on `n_predict` (96 vs 256), not on parameter count. Same Strategy router D23 would use, downshifting the *budget* rather than the *model* |
| **X10** | **split scaling policy** — L1 inference ∥ L3 gateway | The gateway **has no model to load** — it reaches RUNNING in 30–60 s. Pin inference, autoscale the gateway. A *live* autoscaling event inside the test window |
| **X11** | **the deployed control group** — G1 and G4 in one deployment | Keep the shipped `NoopRateLimiter` as a *selectable* implementation behind a header the TAs are not given. The money slide stops being two screenshots and becomes a **live A/B on stage** |
| **X12** | **co-located monolith for the stream path** — D1 topology + D3 ring | Named in order to **reject it with numbers**: deletes the internal ALB and a second 60 s idle timeout from the TTFT path, but breaks R8 (`stack.py` resemblance) |

#### Why X6 may be the most important item in this folder

> **The whole design assumes admission control produces a 429. A 429 may be tabulated as a
> *failed request* by the grading tool.** Our single best feature would then appear in the TAs'
> report as a wall of errors — and that report goes to Claude for grading.
>
> X6 makes the default path a **2xx with honest latency**: queued-then-served looks like success
> in *their* report, and is a better product besides. The 429-vs-504 chart becomes a three-way
> chart — instant reject / queued-then-served / timed-out — and the queue wait becomes a
> *measurable distribution* in `TargetResponseTime`'s tail instead of an absence.
>
> **Constraint:** bound the in-stream wait (~30 s) and fall back to 429 beyond it, **or we have
> reinvented the unbounded deque we are criticising llama.cpp for.** The SSE heartbeat
> (`research/ingress-and-streaming.md` §2) is what makes a long queued wait survive the ALB idle
> timeout.
>
> ### ⚠️ Partly refuted — verified against Artillery 2.0.34 source
> **By default Artillery scores a 429 as a success:** `vusers.completed` increments,
> `vusers.failed` stays 0, `errors.*` is empty, exit code 0. **So X6's strongest argument is
> weaker than it first looked.** It only flips to failures if the TA's scenario uses `capture`/
> `match` (strict by default) or the opt-in `expect` plugin with `statusCode: 200` (which exits
> 21). See `../05_what-to-build.md` §3c.
>
> **X6 still stands on its other merits** — it is a better product, it turns queue wait into a
> *measured distribution* in `TargetResponseTime`'s tail rather than an absence, and it makes the
> "you are #4, ~18 s" display a server-pushed fact rather than a number parsed from an error body.
> **But do not justify it to a grader on "429s look like failures." That is not true by default,
> and someone may know it.**

#### The subtlety that makes X7 a good slide

**If the first client aborts, who owns the generation?** Keep running while any subscriber
remains; cancel when the last one leaves. **That is reference counting on a slot** — the Stop
button's correctness argument, generalised. It also reuses the exact producer/subscriber machinery
`research/state-and-storage.md` §4 researched for resumable streams **and then rejected**;
repurposing a rejected mechanism for a different job is a good slide in itself.

> **Honesty requirement:** report `cache_hits`, `coalesced` and `generated` as **three separate
> counters**. Claiming a 90% effective hit rate without saying the payload set was fixed would be
> the one dishonest number in the project.

#### The reviewer's best structural observation

> **The fairness-versus-throughput trade appears at three levels, not one.** §6 states it for
> **slot count**. It is also the **queue discipline** (FCFS vs shortest-job-first) and the
> **model/budget tier**. *One principle recurring at three layers of the same system is a better
> presentation spine than twenty-five rejected designs* — and it costs nothing to say.

---

## 6. The objective: simultaneous users — and why slots are not users

**Stated goal: serve more simultaneous users.** Worth being precise about, because the obvious
lever is the wrong one.

### ❌ CORRECTION (2026-12-09) — aggregate throughput is **not** fixed

The first version of this section said *"total tokens/sec is roughly constant no matter how many
slots you open; `--parallel` does not create capacity, it partitions it."* **Measured data says
otherwise.** On a 24-core CPU, going 1 → 4 slots bought **2.28x aggregate** (25.67 → 58.60 tok/s)
while per-user rate fell to 57%. Aggregate rises **sub-linearly but really**, until a compute
roofline — then it plateaus hard, and past the knee with long outputs it actually *declines*.

**The corrected mechanism:** adding slots trades per-user rate for aggregate throughput at a
sub-linear exchange rate, until the roofline. **The roofline on 4 vCPU is low** — a
machine-balance estimate puts B\* ≈ 2, so expect **2–4x aggregate headroom, not the 5.8x seen on
24 cores.** Full derivation and the measured curves: `research/concurrency-and-batching.md` §2–3.

**The conclusion of this section survives unchanged** — real capacity still comes from the three
places below. Only the mechanism was mis-stated, and the corrected version is a *better* slide,
because "sub-linear with a roofline" is a sharper claim than "fixed".

### Users ≠ slots, because users spend most of their time reading

A user occupies a slot only while generating. Between messages they read and type. Little's Law
over the **session cycle**:

```
users_supported  =  slots × (generation_time + think_time) / generation_time
```

Take a 200-token answer ≈ 150 words. Reading at 250 wpm ≈ 36 s, plus ~15 s to type the next
message ⇒ **think_time ≈ 50 s.** Applying the corrected sub-linear curve at the 4-vCPU roofline:

| `--parallel` | aggregate | **per-user tok/s** | gen time | **users supported** | above 5 tok/s reading speed? |
|---|---|---|---|---|---|
| 1 | 11 tok/s | **11.0** | 18.2 s | **3.8** | ✅ 2.2x |
| **2** | 14.3 | **7.2** | 28.0 s | **5.6** | ✅ 1.4x |
| 4 | 19.3 | **4.8** | 41.6 s | **8.8** | ❌ just under |
| 8 | 22.0 | 2.8 | 72.7 s | **13.5** | ❌ half |

**The 11 tok/s single-slot anchor is an estimate from one data point.** Replace it with
`llama-bench` output before it goes on a slide.

> ### The result that should drive the whole design
> **More slots does support more users — by making every one of them worse.** At 8 slots the
> system "serves" 13.5 users, none of whom can read as fast as the text arrives, and a 73-second
> answer is deep into 60-second-ALB-idle-timeout territory if anything stalls.
>
> **The slot count that maximises *well-served* users is 2. The slot count that maximises
> *served* users is 4 or more.** Those are different objectives, and the reference stack ships
> with 4 without saying which it chose.
>
> **Naming that as a stated policy choice — fairness vs capacity — rather than a tuning default
> is the single most useful sentence in this folder, and the presentation should turn on it.**

### So real capacity comes from exactly three places

| | Lever | Effect on well-served users |
|---|---|---|
| **1** | **Raise aggregate tokens/sec** | ✅ **researched** — and the answer is counterintuitive. The engine is *not* the lever (`research/inference-engines.md`). The levers are the **ARM i8mm/repack path (+72.6% at batch 32, free)** and **Graviton vs x86 physical cores (~2x)**. Harder weight quantization helps *less* as users rise — 2.72x at batch 1 down to 1.57x at batch 32 |
| **2** | **Cut tokens per answer** — output budget, stop sequences, concise system prompt | a 100-token answer instead of 200 **doubles** request throughput (1.98x measured-by-arithmetic), and costs nothing to implement |
| **3** | **Do not generate at all** — exact cache, prefix cache, semantic cache | a cache hit is an answer served with **zero slot-seconds**. llama-server's prefix cache is on by default and free; measured elsewhere at **−70% TTFT** with a shared system prompt |

> ### ❌ And one lever we researched and are rejecting: speculative decoding
> Measured on an L4 with a ~2B-class model: **1.63x at 1 concurrent, 0.88x at 16, 0.63x at 48.**
> It trades the resource we lack (compute) for the one we have in surplus (per-user token rate).
> `research/concurrency-and-batching.md` §7 has the converging evidence and the one counterexample,
> which resolves by architecture rather than by dismissal.

> **Lever 2 is free and nobody uses it.** The output budget was already on the must-have list as a
> *denial-of-service* fix (`05_what-to-build.md` §2c). It is also **the cheapest concurrency
> lever we have**, and that reframing is worth a slide: *the same control defends the system and
> doubles its capacity.*

> ### ❌ This paragraph used to say adding slots "cannot help". Corrected 2026-12-09.
> It contradicted the correction box seventy lines above in this same file. **Adding slots does
> raise aggregate throughput**, sub-linearly, to a roofline. What it cannot do is make any
> individual user's answer arrive faster — it is a **redistribution lever with a real but
> sub-linear aggregate bonus**, not a no-op. The accurate one-liner: *"adding slots is what
> everyone reaches for first; it buys aggregate throughput by spending per-user latency, and past
> the roofline it buys nothing at all."*

---

## 7. What this file was waiting on — all delivered

| | From | Status |
|---|---|---|
| ALB-to-container streaming | ingress | ✅ **done** — `research/ingress-and-streaming.md` |
| task-start latency, health checks, scaling signal | scaling | ✅ **done** — `research/scaling-and-observability.md` |
| idle cost and atomicity per store | state | ✅ **done** — `research/state-and-storage.md` |
| `llama-server` flags; **does an abort free a slot?** | runtime | ✅ **done** — `research/concurrency-and-batching.md`. **Yes, within ~1 s**, verified in source |
| engine comparison for **concurrent users** | engines | ✅ **done** — `research/inference-engines.md`. **Nine engines, one survivor** |
| speculative decoding, prefix caching, KV quant | techniques | ✅ **done** — spec decoding ❌ rejected, prefix caching ✅ free win, KV quant ❌ rejected |
| model candidates and quantization on CPU | models | ✅ **done** — `research/model-and-quantization.md`. **Qwen3.5-2B is a hybrid; that changes the KV story** |

**Reviewer pass: run next.** Everything above is in. The remaining job is a critical read of the
whole folder to find combinations and contradictions none of this named.

---

## 8. Two findings from the completed agents that change the build

### ⭐ AWS shipped our admission controller as a load-balancer feature

**ALB Target Optimizer** (20 Nov 2025) runs an AWS agent as an inline proxy with
**`TARGET_CONTROL_MAX_CONCURRENCY`**, and **the ALB returns 503 immediately when no target can
take another request.** AWS's stated use case is *"compute-intensive workloads… such as complex
data processing or inference"* — that is `--parallel N`, enforced by the load balancer.

⚠ **Unverified on Fargate**, forces **round robin**, and the control port is **immutable after
creation.** Prototype before committing. **Either way it is a slide:** adopted, it is AWS-native
backpressure; rejected, we reject a named feature from three weeks before the midterm with
reasons.

### AWS's own documentation prescribes this design

`capacity-autoscaling-best-practice.html` calls llama-server's shape a **"worker-based server"**
and says: *"Request concurrency is usually the best metric… publish the number of concurrent
requests as a custom metric at a high frequency… take the total concurrency and divide it by the
number of replicas."*

> **Put that quote on a slide.** It is AWS independently arriving at the metric we chose for
> reasons the course taught.
