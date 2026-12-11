# Research — What the Real Systems Do, and What Is Just Folklore

The ask was to beat them, which first requires knowing what they actually do. **Very little is
published.** Most of what circulates is conference-talk fragments, blog posts and engineer
anecdotes — so this file **labels every claim with how well it is sourced**, and nothing marked
*folklore* goes in a report without re-verification.

> **Discipline for the report:** every number we quote gets a citation or gets cut. A wrong number
> stated confidently is worse than no number — and a TA who knows the real figure will ask.

---

## 1. Confidence key

| Label | Meaning |
|---|---|
| **[paper]** | peer-reviewed or arXiv primary source |
| **[docs]** | official project/vendor documentation |
| **[talk]** | engineer talk or official engineering blog — credible, specifics may drift |
| **[folklore]** | repeated online with no traceable primary source — **do not cite** |

---

## 2. The serving layer — this part is well sourced

| Claim | Source |
|---|---|
| PagedAttention: fixed-size KV blocks, non-contiguous, per-sequence block table | **[paper]** the vLLM / PagedAttention paper |
| Continuous batching: the batch is rebuilt each decode iteration | **[paper]/[docs]** consistent across vLLM docs and the inference-serving literature |
| Preemption when blocks are exhausted, with recompute or swap-to-CPU | **[docs]** vLLM |
| Prefill is compute-bound, decode is memory-bandwidth-bound | **[paper]** multiple |
| Chunked prefill as the interference mitigation | **[docs]** vLLM, SGLang |
| Disaggregated prefill/decode | **[docs]** vLLM, SGLang, NVIDIA Dynamo, llm-d |
| RadixAttention — prefix reuse across requests via a radix tree | **[paper]** SGLang |
| **KV block size (16 / 32 tokens)** | **[folklore-ish]** — commonly repeated; it is a *configurable* parameter, so quote the default only after checking the version's docs |
| **Spill to least-loaded above ~85% utilisation** | **[talk]** at best — treat the *mechanism* as real and the *number* as an example, not a constant |

**This is the strongest material we have**, and it is the part most teams will not have. Lead with it.

---

## 3. The application layer — thinner, and more contested

**OpenAI's ChatGPT storage.** Public talks have described a document-oriented store (Azure Cosmos
DB) with conversations partitioned per user, and a per-partition throughput ceiling that forces
design around it. **[talk]** — the architectural *shape* (conversation as a document, partitioned by
user, with a hard per-partition RU limit) is the useful part; **specific RU/s figures are version-
and configuration-dependent and should not be quoted as a fact about their system.**

**The "one Postgres instance with ~50 read replicas" story.** **[folklore]** — widely repeated,
usually traced to a conference talk summary rather than a primary source. The *idea* it carries
(a single writer scaled by many readers, with replica lag as the resulting problem) is a good
discussion point and connects directly to week 6's note 28, but **do not present it as a fact about
any named company.** Present it as a design option we evaluated.

**What is genuinely observable** — and therefore safe to cite, because anyone can reproduce it:

| Observation | How to verify it yourself |
|---|---|
| responses stream over SSE, token by token | browser devtools, network tab, event-stream response |
| a conversation is a tree — edit and regenerate produce `< 1/2 >` branch selectors | use the product |
| titles appear **after** the first response completes, asynchronously | watch the sidebar |
| reloading mid-generation can rejoin an in-progress response | lid-close test |
| share links are long opaque URLs that work logged out | use the feature |

**Observed behaviour is better evidence than a secondhand number**, and it is unarguable. Build the
"what the real systems do" section of the report out of reproducible observations plus the
well-sourced serving research, and leave the folklore out.

---

## 4. Resumable streaming

The `Last-Event-ID` mechanism is **[docs]** — part of the HTML spec's server-sent events section:
the browser's `EventSource` automatically sends the last received event id on reconnect, and the
server is expected to resume from it. A standard, not an invention.

> ⚠ **But it solves a narrower problem than this file originally implied.** The last-event-id
> belongs to the `EventSource` **object**, and is sent only on *that object's* automatic
> reconnect. **A page reload destroys the object and the replacement sends no header.** So
> `Last-Event-ID` handles a dropped connection and **not** a reload. See the correction in
> `../07_the-hard-parts.md` §2 and the stream-id design in `state-and-storage.md` §4.

What is *our* design decision, not the standard's: keeping the generation running server-side while
no client is attached, and holding recent chunks in a short-TTL durable channel so the replay is
possible at all.

---

## 5. Where we can plausibly beat them, and where we cannot

**Cannot:** scale, model quality, latency at the frontier, breadth of features. Saying so plainly
at the start of the report buys credibility for everything after it.

**Can — because these are design choices, not resource advantages:**

1. **Explicit, stated admission control.** Real products degrade opaquely under load ("high demand,
   please try later"). A system that **tells the user their queue position and estimated wait** is a
   better design, and it is the midterm's waiting room applied with a straight face.
2. **A named, measured routing policy.** "Prefix-affine, spilling above a configured utilisation
   threshold, and here is the TTFT curve either side of it" is more than most teams will produce.
3. **Logs that cannot contain conversations, by construction** (`../06_security.md` §2) rather than by policy.
4. **Honest metrics.** Publishing **TTFT and queue wait** instead of p99 end-to-end, and explaining
   why p99 total latency is meaningless when duration is a function of output length.
5. **Resumable generation as a guarantee**, not a best-effort behaviour.

> **The strongest claim available to us is not "faster" — it is "our degradation is specified."**
> Everything above is a statement about behaviour under load, which is the course's actual subject.
