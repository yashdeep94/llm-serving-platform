# Embeddings and vector storage on a saturated 4-vCPU box

Researched 2026-12-09. Labels: **SOURCE** · **MEASURED** · **VENDOR** · **COMMUNITY** · **DERIVED**.

---

## Bottom line

> ### ⭐ The vector store is not on the critical path, and we can prove it.
> **MEASURED: brute-force top-10 over 5,000 x 768 float32 vectors takes 0.156 ms.** Our generation step is **three to four orders of magnitude slower**. At the scale we are testing, retrieval latency is unmeasurable noise.
>
> That single number collapses most of this decision. It means **the right choice is the one with the least operational surface, not the fastest one** — and it means *deliberately not building an index* is a defensible engineering decision rather than a corner cut.

**Pick: `bge-small-en-v1.5` Q8_0 (36.8 MB) + numpy or FAISS in-process.** Marginal cost $0.00, zero CDK constructs, nothing survives teardown.

**Three expensive traps found in the alternatives**, all from CDK defaults — see §4.

---

## 1. Embedding model — quality per byte on a box that is already saturated

All sizes MEASURED from the HuggingFace file-listing API on 2026-12-09, decimal MB. All MTEB values MEASURED from the official leaderboard backend API the same day.

| Model | Dim (MRL?) | Params | **Q8_0 GGUF** | Max seq | Licence | MTEB(eng,v2) | **Retrieval** | zero-shot % |
|---|---|---|---|---|---|---|---|---|
| ⭐ **bge-small-en-v1.5** | 384, no MRL | 33.2M | **36.8 MB** | 512 | **MIT** | 64.30 | **53.86** | **100** |
| all-MiniLM-L6-v2 | 384 | 22.6M | 25.0 MB | **256** | Apache-2.0 | 59.03 | 42.92 | 100 |
| gte-small | 384 | 33.2M | 36.8 MB | 512 | MIT | 63.22 | 50.26 | — |
| nomic-embed-text-v1.5 | 768, MRL | 136.7M | 146.1 MB | 8192 ⚠ | Apache-2.0 | 62.20 | **47.97** | 87 |
| **EmbeddingGemma-300m** | 768, MRL 512/256/128 | 307.6M | 333.6 MB | 2048 | **Gemma Terms** | **69.67** | **55.69** | 95 |
| EmbeddingGemma-2 🆕 | 768, MRL | 271.0M | 309.9 MB | 8192 | **Apache-2.0** | 67.53 | **51.33** | 95 |
| Qwen3-Embedding-0.6B | 1024, MRL | 595.8M | 639.2 MB | 32768 | Apache-2.0 | 70.47 | **61.83** ⭐ | 95 |
| harrier-oss-v1-270m 🆕 | 640 | 268M | 291.5 MB | 32768 | **MIT** | 67.72 | 53.90 | 87 |
| jina-v5-text-nano 🆕 | 768, MRL | 212M | 232.9 MB | 8192 | ⚠️ **CC-BY-NC** | **71.11** ⭐ | 58.80 | undisclosed |

### Why bge-small wins despite not having the highest score

1. **Compute, not footprint, is the binding constraint.** Embedding is prefill-only, so cost ≈ 2 × active_params FLOPs per token, competing directly with the LLM's prompt processing for the same 4 vCPUs:

   | Model | FLOPs/token | **× bge-small** |
   |---|---|---|
   | bge-small-en-v1.5 | 66 MFLOP | **1.0×** |
   | EmbeddingGemma-300m | 615 MFLOP | **9.3×** |
   | Qwen3-Embedding-0.6B | 1.19 GFLOP | **17.9×** |

   Choosing Qwen3-Embedding-0.6B over bge-small costs **~18× the CPU per ingested token** for +8.0 Retrieval points.

2. **It beats the newest Google model on English retrieval while being 8.4× smaller** — 53.86 vs EmbeddingGemma-2's 51.33.

3. 🚨 **512-token context means no KV footgun.** DERIVED from the configs: **launching `llama-server` on Qwen3-Embedding-0.6B without an explicit `--ctx-size` allocates the full 32K context and reserves ~3.5 GiB of KV** on top of 639 MB of weights. On an 8 GiB box already holding a 2B LLM, **that OOMs**. EmbeddingGemma-2's GGUF is worse — it declares `context_length = 262144`. bge-small's GGUF declares 512 → ~9 MiB. Structurally un-footgunnable. **Always pass `--ctx-size` explicitly.**

4. **zeroShotPct = 100** — the leaderboard's contamination proxy, and the highest in the table. Its 64.30 is more likely to survive contact with our real uploaded documents than harrier's 70.64 at 87.

5. **MIT, plain `bert` arch, CLS pooling correctly declared in the GGUF, first-party `ggml-org` repo, one prefix to get right.**

### ⚠️ The prefixes are correctness-critical and silent when wrong

| Model | Query side | Document side |
|---|---|---|
| **bge-small-en-v1.5** | `Represent this sentence for searching relevant passages: ` | *(none)* |
| nomic-embed-text-v1.5 | `search_query: ` | `search_document: ` |
| EmbeddingGemma | `task: search result \| query: ` | `title: none \| text: ` |
| Qwen3-Embedding / harrier | `Instruct: {task}\nQuery: {query}` | *(none)* |
| jina-v5-text-nano | **none** ✅ (task baked into merged adapter) | **none** ✅ |

> **The one thing we must not get wrong: prepend bge-small's prefix to queries ONLY, never to documents.** And chunk to ≤512 tokens — realistically ~400 with overlap. That is bge-small's genuine cost, and it forces smaller chunks than the 8K models.

### Other traps found

- ⚠️ **The harrier community GGUF carries no `pooling_type`** — you must pass `--pooling last` yourself or you get plausible-looking garbage with no error.
- ⚠️ **The gte-modernbert community GGUF was converted as plain `bert`, not `modern-bert`.** Avoid; there is no official GGUF.
- ❌ **Skip nomic-embed-text-v1.5** despite its RAG reputation: **47.97 Retrieval is below bge-small**, while being 4× larger and 4.1× more expensive per token. Its 8192 context is also not what its GGUF declares (2048).
- ❌ **Skip all-MiniLM-L6-v2**: 42.92 Retrieval is far too weak for document RAG, and 256 tokens forces painful chunking. The 11.8 MB saved buys nothing.
- ⚠️ **jina-v5-text-nano is CC-BY-NC.** Fine for a graduate capstone; disqualifying if anything downstream could ever be commercial.

### 🔑 We may not need a second process at all

**SOURCE**, `tools/server/README.md`: `llama-server` now has a **router mode** — launch with no model, point at `--models-dir`, and it spawns and forwards per-model instances, with `--models-max N`, `--models-memory-margin N` (**unloads LRU models until a new one fits**), and routing via `?model={model_id}`.

For an 8 GiB box this is the right shape: one router, the chat model resident, the embedder loaded on demand during ingestion and evicted under pressure. ⚠️ **Two caveats:** instances *inherit the router's CLI args and env*, so **do not put a global `--embeddings` on the router** — it would cripple the chat model; and router mode still spawns a real process per model, so it bounds RAM by eviction rather than sharing it.

---

## 2. ⭐ Does pgvector need an index at 1,000–5,000 rows? No — and the README says so

**SOURCE**, pgvector README, verbatim:
> *"By default, pgvector performs **exact nearest neighbor search, which provides perfect recall**."*
> *"You can add an index to use approximate nearest neighbor search, **which trades some recall for speed**. Unlike typical indexes, **you will see different results for queries after adding an approximate index**."*
> *"if the table is small, a table scan may be faster"*

On IVFFlat specifically, the README says indexes created with too few rows "can return fewer results," and the suggested fix is to **drop the index until the table has more data**.

### MEASURED — I ran the brute force

Apple Silicon arm64, Python 3.14.5, numpy 2.5.5; mean over 200 iterations of `X @ q` + `argpartition` top-10, L2-normalised float32:

| N | D | matrix | **top-10 latency** |
|---|---|---|---|
| 1,000 | 384 | 1.54 MB | **0.010 ms** |
| 5,000 | 384 | 7.68 MB | **0.029 ms** |
| **5,000** | **768** | **15.36 MB** | **0.156 ms** |
| 20,000 | 768 | 61.44 MB | 0.819 ms |

**Our worst case is 0.156 ms.** Even assuming Fargate's shared vCPUs are 10× slower, that is ~1.6 ms. 15 MB also fits entirely in cache after the first query, so the "scan" is a memory scan, not a disk scan.

⚠️ Honest caveat: this measures the *equivalent computation*, not pgvector itself — pgvector adds per-row tuple overhead on top. **No reliable published figure found** for pgvector sequential-scan latency at a few thousand rows.

> **"We deliberately did not build an index, because pgvector's exact search gives perfect recall and the README says a table scan may be faster at this size" is a stronger answer to a grader than "we added HNSW because that's what you do."**

---

## 3. Vector store options, costed

**DERIVED** marginal cost for a 30-minute demo, against the $0.0987 Fargate baseline we pay regardless:

| Option | 30-min marginal | CDK constructs | Survives `cdk destroy` cleanly? |
|---|---|---|---|
| ⭐ **FAISS / numpy in-process** | **$0.0000** | **0** | ✅ dies with the container |
| **sqlite-vec in-process** | **$0.0000** | **0** | ✅ |
| **pgvector, Postgres sidecar on the same task** | **$0.0123** | **~1** | ✅ |
| pgvector on RDS `db.t4g.micro` | $0.0096 | ~5–7 | ❌ **by default — leaves a snapshot** |
| OpenSearch managed `t3.small.search` | $0.0189 | ~5–8 | ❌ **by default — domain is RETAINED and keeps billing** |
| **AOSS NextGen** (incl. 10-min idle drain) | **$0.3200** | ~6, all **L1** | ✅ scales to zero |
| AOSS **Classic** | $0.2400 | ~6 L1 | ⚠️ **2-OCU floor persists** |

**At demo scale every option is noise — the most expensive is 32 cents. The cost question is not "what does the demo cost", it is "what is still billing on 18 December."**

### Standing cost if left running — DERIVED

| Resource | /hour | **/30-day month** |
|---|---|---|
| 🚨 **AOSS Classic 2-OCU floor** | $0.48 | **$345.60 for an empty collection** |
| AOSS NextGen, idle | $0.00 | **$0.00** |
| 🚨 **`r5.large.search`** (CDK's default!) | $0.186 | **$133.92** |
| 🚨 NAT Gateway ×2 (CDK's default) | $0.090 | **$64.80** |
| `t3.small.search` | $0.036 | $25.92 |
| `db.t4g.micro` | $0.016 | $11.52 |

---

## 4. 🚨 The three CDK defaults that will cost real money

### #1 — `opensearchservice.Domain` defaults to `removalPolicy: RETAIN` *and* `r5.large.search`

**SOURCE**, CDK API docs. **`cdk destroy` does not delete an OpenSearch domain by default** — it is orphaned out of the stack and keeps running. Combined with the capacity default of "1 r5.large.search data node", a copy-pasted `new Domain(...)` destroyed on 17 Dec is still billing **$137.13/month in January, with no CloudFormation stack left to find it from.**

**Fix:** `removalPolicy: RemovalPolicy.DESTROY` **and** explicit `capacity: { dataNodes: 1, dataNodeInstanceType: 't3.small.search' }`.

### #2 — AOSS *Classic* has a 2-OCU floor billed when idle

**SOURCE**, AWS pricing page: Classic collections bill *"at least for a minimum of 2 OCUs … for the first collection in an account"* = **$345.60/month for an empty collection you forgot about**. **NextGen** collections: *"There is no minimum OCU requirement — Indexing and Search OCUs scale to zero after 10 minutes of inactivity."* **Make absolutely sure any AOSS collection is NextGen.**

### #3 — `rds.DatabaseInstance` defaults to db.m5.large + 100 GiB + a surviving snapshot

**SOURCE**, CDK API docs: `instanceType` default **db.m5.large**, `allocatedStorage` default **100**, `removalPolicy` default **SNAPSHOT**. So a default instance is $141.44/month if left up, and `cdk destroy` leaves a **100 GiB snapshot at $9.50/month forever**. Fix: `DESTROY`, t4g.micro, 20 GiB, `backupRetention: Duration.days(0)`.

### Bonus — the AOSS permission model that produces a demo-day 403

**SOURCE**, AWS docs: *"Being granted permissions within a data access policy is **not sufficient** … An associated principal must **also** be granted `aoss:APIAccessAll` and `aoss:DashboardsAccessAll`. … If a principal doesn't have both, they will receive 403 errors."* **This two-sided gate is the #1 cause of a live 403 that looks like a network problem.** Also: CDK has **no L2 constructs for OpenSearch Serverless** — *"There are no official hand-written (L2) constructs for this service yet"* — so it is six L1 resources with manual `addDependency()` ordering.

---

## 5. ⚠️ The AWS Free Tier is not what we remember

**SOURCE**, AWS billing docs, fetched 2026-12-09:
> *"If you are new to AWS, you receive USD $100 in credits … Your free account plan ends after **six months** or when your credits are fully used — whichever occurs first."*
> *"After your free account plan expires, **your account closes automatically**, and you lose access to your resources and data."*

**SOURCE**, the OpenSearch pricing page: the string "free tier" **does not appear anywhere on it**. The 750 hrs/month t3.small.search 12-month tier is **not verifiable as still existing**. ⚠️ **No reliable figure found** on whether pre-mid-2025 accounts retain legacy benefits. **Do not build the budget on it.**

---

## 6. sqlite-vec — usable, but know the dates

**SOURCE**, README: *"`sqlite-vec` is a **pre-v1**, so expect breaking changes!"*

**SOURCE**, GitHub API 2026-12-09: last stable release **v0.1.9, 2026-03-31**; **last commit 2026-05-18** — nearly seven months ago; **257 open issues**; not archived. 8,294 stars.

> ⚠️ **Dormant.** Perfectly fine for a throwaway demo; **a weak choice to *defend* as a production answer, and a grader who checks the repo will see the same dates.** Also: the README documents **brute-force KNN only** — the IVF/DiskANN source files exist but nothing presents them as shipped. At 5,000 vectors that is what we want anyway.

Works on Fargate: the filesystem is writable and the default ephemeral volume is 20 GiB — ~1,300× what a 15 MB index needs. One caveat: SQLite needs a writable directory for its `-wal`/`-shm` files, so if `readonlyRootFilesystem: true` is ever set, mount a writable volume.

**faiss-cpu by contrast is actively maintained** — 1.16.1 released **2026-12-04**, `abi3` wheels (no compilation), 20.2 MB manylinux x86_64.

---

## 7. Hosted free tiers — and a demo-day trap

| Provider | Free tier | ⚠️ |
|---|---|---|
| **Upstash Vector** | 10K queries/day, 200M vector×dims, **us-east-1** | 🚨 **a 30-min Artillery run at >5.5 req/s sustained exceeds the daily cap** |
| Pinecone Starter | 5 indexes, 2 GB, 2M writes / 1M reads per month, **us-east-1 only** | over-limit is **blocked, not billed** |
| Qdrant Cloud | 0.5 vCPU / 1 GB / 4 GB disk, "free forever" | 🚨 **suspended after ~1 week of inactivity, deleted after ~4.** Set it up in November, present on 17 Dec → **dead endpoint** (COMMUNITY, verify directly) |

**Shared caveat:** an API key in a CDK `environment` block is plaintext in a CloudFormation template — a legitimate security ding, and it breaks the self-contained `cdk deploy` story.

---

## ⭐ Recommendation — make the comparison the deliverable

The highest-scoring move is not picking the fanciest store. It is shipping **two behind one interface** and showing the measurement:

> **A `VectorStore` protocol with `NumpyFlatStore` and `PgVectorStore` (sidecar), selected by env var, plus a slide with measured p50/p99 retrieval latency against our generation latency.**

- It is a **Strategy pattern over a port** — the exact vocabulary of this course, so a design-patterns point for free.
- **$0.0123 marginal**, leaves nothing behind.
- It licenses the sentence: *"retrieval is 0.16 ms at 5,000 × 768; generation is seconds; the vector store is not the bottleneck, so we chose the one with the least operational surface."* **That is a systems-design argument, not a tool-selection argument.**
- Add one slide on the **$345.60/month Classic-OCU floor** and the **RETAIN-by-default domain** as "costs we designed out." Teardown-correctness is systems-design content.
