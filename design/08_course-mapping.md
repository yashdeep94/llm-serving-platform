# 08 — Course Material → System Component

The professor said he grades "all the stuff that we learnt." This table is the evidence that the
design is built out of the course rather than decorated with it.

**Two rules were applied when filling it in:**
1. **A pattern is listed only where it does real work.** Naming patterns that are not load-bearing
   is the thing that reads as padding.
2. **Where the course's answer is the wrong answer here, that is recorded too** — the rejections are
   more informative than the uses.

> ### ⚠️ Read this before using the table, 2026-12-12
>
> **This file maps the design space, not the shipped system.** It was written
> while the architecture was still being chosen, and several rows describe
> components that were designed, costed, and then deliberately not built —
> Mediator, Observer/Command as a `message.completed` fan-out, Saga, the
> transactional outbox, DLQ, the repository Proxy, Postgres and OpenSearch
> are **not in the code**. `build_context` is a string concatenator, not a
> Mediator; admission is a lease, not a Command.
>
> The **Factory** row below is wrong in the same way and was not covered by
> the original banner: there is no per-backend model-client construction.
> There is one `httpx.AsyncClient` and one `INFERENCE_URL`. The real GoF
> Factory Method in the shipped code is `SafetyFilter.new_scan()`, which this
> table does not mention at all; the `make_*` helpers are parameterized
> factory *functions*, not Factory Method. See `ARCHITECTURE.md`, which
> distinguishes the two and explains why.
>
> `ARCHITECTURE.md` is the accurate record of what exists. Where the two
> disagree, `ARCHITECTURE.md` wins.
>
> The gap is not an embarrassment and should not be papered over: *"I costed
> it against this workload and did not build it"* is a stronger answer than a
> pattern wedged in to fill a row. But it has to be said **before** someone
> asks to be shown the Saga, which is why this banner is here rather than a
> quiet edit.

---

## Where each week lands

| Week | Material | Where it is used | Note |
|---|---|---|---|
| **1** | CDK / IaC | the whole deployment | notes 2 |
| **1** | **Strategy** | **context-window policy** — truncate / window / summarise / retrieve, swappable per tier | 3, and `07_the-hard-parts` §3 |
| **1** | Factory | model-client construction per backend (local runtime vs hosted) | 4 |
| **1** | Singleton | the connection pool, the model client — and the week-2 warning about accidental ones | 6 |
| **2** | CAP / PACELC | conversations strongly consistent; titles, usage analytics and search eventually consistent, each justified | 7, `archive/03_architecture-style` §4 |
| **2** | Mediator | the context assembler coordinating history + system prompt + retrieval | 8 |
| **3** | monolith, pools, caching | the chat service — one deploy unit, one pool, cache-aside on materialised branch paths | 11-13 |
| **3** | connection-pool ceilings | pool sizing against worker count; the per-worker ceiling is still the real limit | 12 |
| **4** | microservices, bounded contexts | the split, and **where it stops** — both shapes were built and load-tested against each other, so the argument is a table of numbers rather than a preference | `app/experiments/README.md`, 14-16 |
| **4** | blast radius / Bulkhead | inference saturation must not stop reading old conversations — **and document rendering must not slow chat**: sharing a process cost chat +123% p50 and 28 shed requests, extracting it gave back 37% of the p99 | `app/experiments/README.md` Results 4-5 |
| **4** | **Remote Proxy** | `RemoteBuilder` / `RemoteLimiter` duck-type the local object, so monolith and microservice differ by one environment variable — which is the only reason measuring both was affordable | `remote_builder.py`, `remote_limits.py` |
| **4** | distributed tracing | one `X-Amzn-Trace-Id` through `contextvars`, same root and distinct spans in both services — the cost of a split that is usually left out of the comparison | `tracing.py` |
| **5** | **Observer / Command** | `message.completed` fan-out; **the inference queue is Command** — a request packaged to execute later | 18-20, `07_the-hard-parts` §5 |
| **5** | transactional outbox | message write + event publish in one transaction | 22 |
| **5** | DLQ, idempotency, poison pill | every async consumer, **with payloads replaced by references** (`06_security` §2) | 23 |
| **6** | **Proxy** | **protection proxy at the repository boundary** — cannot construct an unscoped query | 24, `06_security` §3 |
| **6** | polyglot persistence | Postgres (messages) · Redis (stream channel, limiter state, affinity) · OpenSearch (conversation search) · object store (attachments) | 25 |
| **6** | atomic writes | **synchronous quota decrement**, because an eventually consistent quota is exploitable | 26, `07_the-hard-parts` §5 |
| **6** | cache-aside, TTL traps | materialised branch paths, prompt-template cache | 27 |
| **6** | replica lag / read-your-writes | a user must always see their own message immediately → their own reads go to the writer | 28 |
| **6** | **capacity planning, Little's Law** | **the core of the inference tier** — concurrency = arrival rate × service time, in block-seconds | 29, `research/serving-mechanics` |
| **7** | HTTP headers | `Cache-Control: no-store` on streams, `Referrer-Policy: no-referrer` on share pages | 35 |
| **7** | CDN | static frontend assets only — **the chat API is explicitly not cacheable**, and saying why is the point | 36 |
| **7** | cache keys | the share-token-in-the-key problem, where too little in the key fails *silently* | 37, `07_the-hard-parts` §4 |
| **7** | Interceptor / Chain of Responsibility | the request pipeline: auth → quota → rate limit → moderation → admission | 39 |
| **8** | immutable log, derived views | **the message table is append-only; the rendered thread is derived** | 42, `07_the-hard-parts` §1 |
| **8** | event time vs processing time | usage metering and analytics windows | 48 |
| **9** | inverted index, BM25 | search across a user's conversations — and **why a database filter cannot do it** | 43-45 |
| **9** | facets | filter by date, model, project | 45 |
| **9** | recommendation / cold start | suggested prompts for a new user — **the honest cold-start discussion** | 46 |
| **midterm** | **waiting room / admission control** | **the queue in front of inference, with position and estimated wait** | 50-54, `07_the-hard-parts` §5 |
| **10** | **rate limiting** | **token bucket on tokens, not requests** — `burst + rate × T` is the contract a chat product wants | 55-56, `06_security` §6 |
| **10** | OAuth / OIDC / JWT | login, PKCE, `alg` allow-list, scopes per tier | 57-58 |
| **10** | what the gate really did on AWS | the measured behaviour behind the gate design | 61 |
| **11** | **Saga** | **upgrade/billing flow** — charge, provision, update quota; compensations on failure | 59-60 |
| **11** | design alternatives discussion | the format `archive/04_design-axes` is written in | 62 |

---

## Deliberate rejections — where the course's answer is wrong here

These are the entries worth defending out loud, because each shows judgement rather than recall.

| Technique | Why it is rejected here |
|---|---|
| **stateless services behind a dumb balancer** | broken on purpose by prefix-affine routing, **with a measured threshold and a documented degradation** to least-loaded (`research/serving-mechanics` §5, `archive/04_design-axes` §3) |
| **self-contained JWTs for share links** | **cannot be revoked**; share tokens must be revocable rows (`07_the-hard-parts` §4) |
| **p99 end-to-end latency as the SLO** | meaningless when duration is a function of output length — **TTFT and queue wait** instead |
| **CDN *caching* of the API** | ↻ CloudFront *does* front `/v1/*`, `/debug/*` and `/health` (`stack.py:1883-1891`) — for TLS and so the SPA and API share an origin. It is configured `CachingDisabled`, because responses are per-user, streamed and never repeated; caching them would be a privacy bug, not an optimisation. The rejection was of the caching, not the CDN |
| **full microservices** | the context assembler is on the TTFT path; fanning it out pays the tax exactly where the user feels it (`archive/03_architecture-style` §1) |
| **logging request bodies on error** | the request body is the user's private conversation (`06_security` §2) |
| **eventually consistent quota** | exploitable during the lag window; quota is decremented synchronously (`07_the-hard-parts` §5) |

> **Each rejection names the course principle, the reason it does not hold here, and what replaces
> it.** That is the shape of answer the Build → Break → Defend format has rewarded all semester.
