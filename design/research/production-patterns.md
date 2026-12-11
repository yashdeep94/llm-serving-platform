# Research — Production Architectures

> **Research note.** Superseded as a *list of designs* by `../00_design-catalogue.md`
> (one D1–D25 scheme, with diagrams). Kept for the reasoning and the sources.


**2026-12-09.** The earlier design files optimised a **30-minute graded demo**. This file asks the different
and harder question: *if this were a competitive product, what would we build?*

**It reaches a different answer, and the reason is a single number.**

> Every figure here is from third-party sources or computed from assumptions that are stated
> inline. **Nothing below is measured by us. Measure before it reaches a slide.**

---

> **Trimmed 2026-12-09.** The P1-P6 design list and its recommendation moved to
> `../00_design-catalogue.md` (P1→D1/D2, P2→D10, P3→D11, P4→D12, P5→D9). What is left is the
> research those designs were built from.


## 1. The number that changes everything: cost per token, not cost per hour

I had been costing **per hour**, which flatters CPU. The production unit is **cost per million
output tokens**.

Assumptions — *both need measuring, the GPU one especially*:
- CPU: Fargate 4 vCPU / 8 GiB, $0.1975/hr, 2B Q4, **~11.2 tok/s aggregate** across 4 shared slots
- GPU: g6.xlarge (L4), $0.8048/hr, 2B on vLLM with continuous batching, **~2,000 tok/s aggregate**

| | tok/s | **$ / 1M output tokens** |
|---|---|---|
| CPU, Fargate 4 vCPU, llama.cpp | ~11 | **$4.90** |
| GPU, g6.xlarge L4, vLLM | ~2,000 | **$0.11** |

> ### **GPU is roughly 44x cheaper per token**, despite costing 4x more per hour.

**Correction to an easy mis-reading (including my own first pass):** utilisation **cancels** in
that ratio. GPU is 44x cheaper per token at *every* utilisation — 1%, 10% or 100%. So the reason
CPU wins at low load is **not** per-token economics. It is **granularity**: the smallest GPU you
can buy is too big, and an idle GPU wastes $0.80/hr against an idle CPU task's $0.20/hr. See
`../03_the-unit-argument.md`.

**Break-even is around 45 sustained output tokens/second:**

| Sustained load | CPU (scale by adding tasks) | GPU | Winner |
|---|---|---|---|
| 11 tok/s | 1 task, $0.198/hr | $0.805/hr | **CPU** |
| 25 tok/s | 3 tasks, $0.593/hr | $0.805/hr | **CPU** |
| **50 tok/s** | 5 tasks, $0.988/hr | $0.805/hr | **GPU** |
| 500 tok/s | 46 tasks, $9.09/hr | $0.805/hr | **GPU** |
| 2,000 tok/s | 182 tasks, $35.95/hr | $0.805/hr | **GPU** |

**So the honest production answer is: CPU is correct only below ~45 tok/s sustained — i.e. a
demo, an internal tool, or a scale-to-zero workload.** Above that, GPU + vLLM wins on *cost*,
which is the opposite of the intuition that GPUs are the expensive option. **This is the single
strongest slide available to us**, and it is the one that makes your "we are designing for
production" point rigorously rather than rhetorically.

---


## 2. Reference architecture: what a production LLM chat product actually contains

Synthesised from LibreChat, Open WebUI, and the LiteLLM/vLLM production patterns.

```
                      CDN / WAF
                          |
                    +-----v------+
                    |  Frontend  |  SSE client, branch UI, resume on reconnect
                    +-----+------+
                          |
                    +-----v-----------------------------+
                    | API / BFF  (FastAPI)              |
                    |  authn (OIDC) · authz · quotas    |
                    |  token bucket · admission control |
                    +--+-------------+------------+-----+
                       |             |            |
            +----------v--+   +------v------+  +--v-------------------+
            | Cache tier  |   | AI Gateway  |  | Conversation store   |
            | exact (Redis)|  | LiteLLM-like|  | Postgres: tree model |
            | semantic (kNN)| | model route |  | Redis: hot window    |
            +-------------+   | failover    |  | S3: attachments      |
                              | budgets     |  +----------------------+
                              +------+------+
                                     |
              +----------------------+----------------------+
              |                      |                      |
        +-----v------+        +------v-----+        +-------v------+
        | vLLM / GPU |        | llama.cpp  |        | Hosted API   |
        | pool       |        | CPU pool   |        | (overflow)   |
        +------------+        +------------+        +--------------+

        async tail: EventBridge/SQS -> metering, audit ledger, analytics, moderation
```

**What the real self-hosted products do, concretely:**

| | **Open WebUI** | **LibreChat** |
|---|---|---|
| shape | **single container**, RAG built in | **multi-service**: app + MongoDB + Meilisearch + pgvector RAG API |
| database | SQLite by default, Postgres via `DATABASE_URL` | MongoDB |
| search | in-app | **Meilisearch as a separate service** |
| auth | groups from OAuth claims, LDAP, **SCIM 2.0**, audit log | **OAuth2, OIDC, SAML, LDAP** |
| retention | — | **deployment-wide chat retention via a MongoDB TTL index** |
| licence | restricts rebranding above 50 users | MIT |

**The useful lesson:** both separate **the chat layer** from **the inference layer** completely, and
both treat **search over history** as its own service. Neither tries to do inference in-process.
That validates the gateway/inference split we already have.

---


## 3. Serving-tier design space

Six real options, scored for a production product rather than a demo.

| | Engine | Hardware | Scale-to-zero | Cold start | $/1M tok | Verdict |
|---|---|---|---|---|---|---|
| **S1** | llama.cpp | Fargate CPU | no | **~4 min** (model DL + load) | $4.90 | low load only |
| **S2** | vLLM | EC2/EKS GPU (g6) | no | minutes | **$0.11** | **production default** |
| **S3** | vLLM | SageMaker real-time | **inference components only** | **minutes** | — | managed, pricey |
| **S4** | any | SageMaker **async** | **yes, native** | **minutes**; requests queue while at zero | — | **batch, not chat** |
| **S5** | any | SageMaker serverless | yes | ~1-5 s claimed | — | **~6 GB cap, no GPU — out** |
| **S6** | vLLM/TRT | **Modal / RunPod / Beam** | **yes** | **~2-4 s** | varies | **the interesting one** |

### S6 — serverless GPU is the genuinely new option

Reported cold starts: **Modal ~1.8-4 s** (one benchmark: 1.8 s median, A100 40 GB, with memory
snapshots) · **RunPod ~4.2 s** median cold, with a vendor claim that *48% of cold starts complete
under 200 ms* via FlashBoot warm pools · **Beam 2-3 s**, warm starts ~50 ms · **Baseten reported
16-60 s** by a competitor, so treat that one with suspicion.

> **A 2-4 second GPU cold start changes the economics completely.** Scale-to-zero stops being a
> batch-only trick and becomes viable for interactive chat, because 2-4 s is tolerable as a *rare*
> TTFT and the steady state is zero cost.
>
> Note what makes it work: **memory snapshotting**, which one vendor reports cut cold starts ~71%.
> That is the same idea as Lambda SnapStart, applied to GPU memory.

**Caveat:** these are vendor and blog numbers, methodology varies, and **none of them is AWS.**
Using Modal/RunPod means leaving AWS, which conflicts with a CDK-graded assignment — so this is a
*production* answer and a *presentation* answer, not a submission answer.

### AWS scale-to-zero, honestly

- **SageMaker async endpoints** scale to zero natively; **requests queue while at zero** and wake-up
  is **several minutes**. Fine for batch, **wrong for chat**.
- **Real-time scale-to-zero** exists but **only with inference components** (re:Invent 2024).
- AWS's mitigations — **Fast Model Loader** for LMI containers and **Container Caching** — target
  exactly this, and are the things to read if we go down this path.
- **No AWS option matches a 2-4 second GPU cold start today.**

---


## 4. The gateway / model-routing layer

This is where "let the user choose the model" lives, and it is a real architectural tier.

**LiteLLM and vLLM are different layers and are normally combined**, not alternatives: vLLM runs
weights, LiteLLM routes. The standard production stack is **vLLM behind LiteLLM**, with LiteLLM
owning auth, budgets, multi-model routing and **failover to a cloud provider when the local
endpoint is down or overloaded**.

**That failover is the best feature idea in this whole file.** A gateway that serves locally and
spills to a hosted API under overload is a genuinely production-grade answer to the capacity
problem — and it is *exactly* the Strategy + Proxy pattern combination the course teaches.

**Alternatives:** **vLLM Production Stack** (Kubernetes) supports round-robin, **session-based,
prefix-aware, KV-aware and disaggregated-prefill routing** — this is `serving-mechanics.md`'s prefix-affinity
material, productised. Note **vLLM alone cannot multi-provider route**: one model per process.

**LiteLLM's limits, reported:** its *"primary limitation in high-concurrency production stems from
its Python execution runtime"*, and a real deployment needs ≥2 pinned replicas, managed Postgres
and Redis for shared rate-limit and routing state. Compiled-runtime gateways (e.g. Bifrost) claim
lower overhead — **vendor-reported, unverified**.

> **For us: do not adopt LiteLLM.** We are *building* the gateway — that is the assignment. But
> **its feature list is the best available specification** for what our gateway should do, and
> citing it as prior art is stronger than inventing a feature list.

---


## 5. Conversation storage — and whether you need LangGraph

### The honest answer on LangGraph: **probably not, and here is why**

LangGraph solves **multi-step agent orchestration with checkpointing and human-in-the-loop**. A
chat app needs **conversation persistence**, which is a table.

Telling detail from the LangChain forum: the recommended practice is to **write your own
application table on every turn for display history anyway**, because *the checkpointer is built
for graph state*, with a **separate `PostgresStore`** for long-term memory. And the official docs
warn that **checkpoints accumulate over long conversations**, raising latency and storage cost, so
you need a scheduled retention job.

> So with LangGraph you end up maintaining **your own messages table plus a checkpointer plus a
> store plus a retention job**. Without it you maintain **a messages table**. For a single-turn
> chat completion, LangGraph is a dependency, a latency cost and a failure mode in exchange for
> machinery you are not using.
>
> **Adopt it only if we add genuinely agentic multi-step flows** (tool calls, branching plans,
> human approval). Then its checkpointer is the right answer and week 11's **Saga** becomes real.

### The storage decision

| | **Postgres** | **DynamoDB** |
|---|---|---|
| shape | `conversations` + `messages`, FK, index `(user_id, conversation_id, created_at)` | PK = user id, SK = `conversation_id#message_ulid` |
| **branching** | **natural** — `parent_id` self-reference, recursive CTE | awkward; access patterns must be fixed up front |
| limits | — | **400 KB item cap rules out one-item-per-conversation** |
| scale | needs pooling, read replicas | per-user scale is effortless |

**Recommendation: Postgres**, because `../07_the-hard-parts.md` settled that a conversation is a
**tree** (edit and regenerate create siblings), and a parent reference plus recursive queries is
native there. The `branchy-chat` project does exactly this — stores conversations as a tree,
sends the LLM only the active branch's history.

**Plus the hybrid every source recommends:** write to **Redis (hot window) and Postgres (durable)**,
serve recent turns from Redis, and **compact older history with a background summarisation job**.
That is week 6's polyglot persistence and week 8's "log is immutable, views are derived", together.

---


## 6. Caching — and the evidence is genuinely mixed

**Exact-match cache: uncontroversial.** Hash the request, hit costs ~1 ms and zero slots. Build it.

**Semantic cache: the research disagrees with the marketing.**

| Source | Reported hit rate |
|---|---|
| GPT Semantic Cache paper (Redis) | **61.6-68.8%**, API calls cut up to 68.8% |
| Vendor guides | 40-70% — *but the same guide says* **~5-10% for natural-language chat** |
| **Measured open-source test** (GPTCache + Redis) | **30% at 0.80 similarity, 80% precision** — and it concluded **no net cost saving** |
| Practitioner rule of thumb | pays off **above ~15-20%** hit rate; lookup adds **20-50 ms** |

And 2026 research (EMNLP industry track, *"Closing the Operational Gap in Semantic Caching"*)
focuses on **verifying hits**, because a **false hit returns the wrong answer** — a correctness
bug, not a performance one.

> **Conclusion: build the exact cache, treat the semantic cache as an experiment with a measured
> false-hit rate, and do not quote the 68% figure.** Saying *"the literature claims 60-70%, a
> measured open-source replication got 30% with 80% precision and no net saving, so we measured our
> own"* is a far better slide than any number.

---


## Sources

**Self-hosted chat products:** [Open WebUI vs LibreChat](https://www.requesty.ai/blog/openwebui-vs-librechat-which-self-hosted-chatgpt-ui-is-right-for-you) ·
[LibreChat vs Open WebUI: the chat layer you run](https://stribog.com/blog/librechat-vs-open-webui-self-hosted-chat-frontend-local-models) ·
[Self-hosting both in production](https://www.spheron.network/blog/self-host-open-webui-librechat-gpu-cloud/)

**Serverless GPU:** [Modal vs RunPod vs Replicate cold starts](https://dev.to/mrzitoun/benchmarking-serverless-gpus-modal-vs-runpod-vs-replicate-cold-starts-2026-a5c) ·
[Serverless GPU benchmark](https://serverlessgpubench.com/) ·
[Scale-to-zero serverless GPU](https://www.buildmvpfast.com/blog/scale-to-zero-serverless-gpu-modal-runpod-ai-hosting-2026)

**AWS scale-to-zero:** [SageMaker scale down to zero (AWS)](https://aws.amazon.com/blogs/machine-learning/unlock-cost-savings-with-the-new-scale-down-to-zero-feature-in-amazon-sagemaker-inference) ·
[Async endpoints for cost](https://aws.amazon.com/blogs/machine-learning/optimize-deployment-cost-of-amazon-sagemaker-jumpstart-foundation-models-with-amazon-sagemaker-asynchronous-endpoints) ·
[Capacity-aware inference](https://aws.amazon.com/blogs/machine-learning/capacity-aware-inference-automatic-instance-fallback-for-sagemaker-ai-endpoints/)

**Gateways:** [LiteLLM vs Portkey vs OpenRouter](https://agentic-pulse.dev/blog/2026-10-05-litellm-vs-portkey-vs-openrouter-production-ai-gateway-benchmark-2026/) ·
[Gateways routing vLLM/Ollama](https://dev.to/kuldeep_paul/top-5-ai-gateways-for-routing-between-vllm-ollama-and-cloud-llms-2026-1i68) ·
[vLLM vs LiteLLM: layers](https://markaicode.com/vs/vllm-vs-litellm/)

**Storage:** [LangGraph persistence (docs)](https://docs.langchain.com/oss/python/langgraph/persistence) ·
[LangGraph + Postgres chat history](https://forum.langchain.com/t/langgraph-postgresql-chat-history-and-summarization-best-practice/3521) ·
[Chat history at scale on AWS](https://builder.aws.com/content/2j9daS4A39fteekgv9t1Hty11Qy/managing-chat-history-at-scale-in-generative-ai-chatbots) ·
[branchy-chat (tree storage)](https://pypi.org/project/branchy-chat/0.6.0/)

**Caching:** [GPT Semantic Cache (arXiv)](https://arxiv.org/pdf/2411.05276) ·
[Closing the Operational Gap in Semantic Caching (arXiv)](https://arxiv.org/pdf/2606.19719) ·
[Measured GPTCache replication](https://github.com/jemmie2025/llm-semantic-caching) ·
[Three-layer caching strategy](https://www.metacto.com/blogs/llm-caching-production-strategy)

**Pricing:** [g6.xlarge](https://www.devzero.io/instances/aws/g6.xlarge) · [g5.xlarge](https://ec2calc.cloud/instances/g5.xlarge)
