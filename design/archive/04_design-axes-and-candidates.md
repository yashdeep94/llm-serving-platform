# 04 — The Real Design Axes, and Three Candidate Designs

`03` settled the *shape*. This file is about the decisions that remain, and it uses the **midterm
format**: state the axes, build complete candidate designs, compare them on named criteria, choose
one and say what the choice costs.

---

## 1. The five axes that actually matter

The "monolith vs microservices" question is a decoy. These five are where a chat platform is won
or lost.

| # | Axis | The options |
|---|---|---|
| **1** | **Inference topology** | one shared pool · per-tier pools · disaggregated prefill/decode (`02` §4) |
| **2** | **Routing policy** | least-loaded · round-robin · **prefix-affine with a spill threshold** (`02` §5) |
| **3** | **Conversation model** | append-only list · **DAG with a leaf pointer** · list + snapshots (`05` §1) |
| **4** | **Stream ownership** | HTTP connection owns the generation · **generation outlives the connection** (`05` §2) |
| **5** | **Context assembly** | send everything until it overflows · truncate oldest · **pluggable policy** (`05` §3) |

Axes 3, 4 and 5 are settled already and the same in all three candidates — they are the *features*,
and no sane variant of this system gets them wrong. The candidates differ on **1 and 2**, plus the
queue discipline, because those are where the trade is real.

---

## 2. Design A — Single pool, least-loaded routing

One inference pool. One FIFO queue. Route each request to whichever worker has the most free KV
blocks.

| Pros | Cons |
|---|---|
| **simplest thing that works**, and the honest baseline | **destroys prefix cache hit rate** — turn 2 of a conversation lands on a different node than turn 1, so every turn re-prefills the whole history |
| no affinity state anywhere; any worker can take any request | a free user's long paste delays a paying user's one-line question (**FIFO is unfair under mixed load**) |
| trivially correct, nothing to debug | a single long prefill stalls every decode on that node (`02` §4) |
| no cold-start penalty, ever | |

**The killer:** in a chat workload the prompt *is* the whole prior conversation. By turn 10, prefill
dominates. Least-loaded routing means paying that prefill every single turn.

---

## 3. Design B — Prefix-affine routing, tiered queues, chunked prefill

One pool, but routing is affine on conversation id, with a utilisation escape hatch. Separate
queues per plan tier served by weighted fair queuing. Chunked prefill turned on.

| Pros | Cons |
|---|---|
| **prefix cache hits on nearly every follow-up turn** — turn N re-uses turn N-1's KV blocks | **introduces session affinity**, which contradicts the stateless-service principle the whole course taught |
| the spill rule is a measurable, tunable policy (~85% utilisation → least-loaded, accept a cold prefill) | affinity state must live somewhere, and must survive a worker dying |
| tiered queues fix A's fairness problem without starving anyone | a hot conversation can concentrate load on one node |
| chunked prefill stops one long paste from stalling everyone's stream | more moving parts than A — more to get wrong, more to explain |

**The affinity objection is the interesting one**, and the answer is not to dodge it: affinity here
is a **cache-locality optimisation, not state ownership.** Any worker can still serve any request
correctly; affinity only changes how fast. If the affinity map is lost entirely, the system degrades
to Design A — slower, never wrong. **That is the sentence to have ready for the TA.**

---

## 4. Design C — Disaggregated prefill/decode

Separate prefill pool and decode pool. The prefill pool is prefix-affine; KV state ships to a decode
worker over the network.

| Pros | Cons |
|---|---|
| **total elimination of prefill/decode interference** (`02` §4) | **KV cache transfer over the network**, which is a lot of bytes on the TTFT path |
| each pool scales on its own axis — long-prompt-heavy load adds prefill nodes only | needs a runtime that supports it (vLLM/SGLang/Dynamo/llm-d) and hardware we probably will not have |
| the most sophisticated answer, and genuinely what large providers move toward | **far more failure modes**: a decode worker dying mid-transfer, partial KV state, two pools to keep in step |
| | over-engineered for class scale — hard to defend as *appropriate* rather than impressive |

---

## 5. Comparison on named criteria

| Criterion | **A** | **B** | **C** |
|---|---|---|---|
| time-to-first-token, turn 10 | poor (full re-prefill) | **good** (cache hit) | **best** (no interference either) |
| throughput under mixed load | poor | good | best |
| fairness across tiers | none | **good** | good |
| operational complexity | **lowest** | moderate | high |
| failure modes to defend | few | moderate | many |
| course principles honoured | all | **one deliberately broken, with a measured reason** | one broken, plus distributed-state problems |
| feasible to actually build and break for this class | yes | **yes** | probably not |

---

## 6. The choice: **Design B**

> **Prefix-affine routing with a utilisation spill threshold, tiered queues with weighted fair
> queuing, chunked prefill enabled.**

Three reasons, in order:

1. **It optimises the thing the workload actually is.** A chat conversation is a monotonically
   growing prefix. A design that ignores that is leaving the single largest available win unclaimed.
2. **Its one violated principle is violated on purpose, with a number attached.** "We break
   statelessness above the cache, and spill to least-loaded above ~85% utilisation because that
   lowers mean TTFT" is a stronger answer than "we followed the rules."
3. **It is buildable and breakable**, which the Build → Break → Defend format requires. C is a
   design we can *discuss* as the next step, and saying so is better than pretending C is in scope.

### What choosing B costs us, stated up front

- An affinity map to maintain, and a rebalance story when a worker dies.
- A hot conversation can concentrate load; the spill threshold is the mitigation, and it should be
  one of the break scenarios.
- Tiered queues need a starvation guard — a low-tier request must have a bounded maximum wait, not
  merely a lower weight.

### The break scenarios that fall out of this choice

| Scenario | What it should show |
|---|---|
| kill a worker holding a hot conversation's prefix | TTFT spike on exactly the affected conversations, correctness unaffected |
| drive utilisation past the spill threshold | the routing policy visibly changing, and mean TTFT improving because of it |
| submit a very long prompt during heavy decode | with chunked prefill off, everyone's stream stalls; with it on, it does not |
| flood the free tier | paid-tier queue wait stays flat, free tier degrades — and nothing starves |
| drop the client connection mid-generation, reconnect | the stream resumes from the last sequence number (`05` §2) |
