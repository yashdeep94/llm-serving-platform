# Research — How LLM Serving Actually Works

> ## ⚠ CORRECTION, THEN UN-CORRECTION — read before the rest of this file
>
> Written assuming **vLLM / SGLang**. On 2026-12-09 that was marked wrong, because the design at
> the time was **llama.cpp `llama-server` on CPU**. On 2026-12-11 the design moved to a **GPU and
> vLLM**, which is what shipped — so **the body of this file is correct for the deployed system
> again**, and the correction below no longer applies to it.
>
> The table is kept because llama.cpp is still what runs **locally** (`CONTRIBUTING.md` §B), and
> the two runtimes genuinely differ. Read it as the contrast between local and deployed, not as a
> correction to the body:
>
> | This file says — and vLLM does | llama.cpp (local only) does instead |
> |---|---|
> | a request occupies **KV blocks**, not a slot | **one request holds one slot for its whole generation** — `--parallel N` sets the slot count |
> | PagedAttention, non-contiguous blocks, preemption | `--ctx-size` is **split evenly across slots**; no paging, no preemption |
> | prefix-affine routing, 85% spill threshold | **one inference task** — nothing to route between |
>
> The course's governing formula is the plain pool rule:
> `slots_needed = arrival_rate x seconds_per_request`, with one twist — **busy slots share the same
> vCPUs, so adding slots makes each request slower.**
>
> **What below is still true and still useful:** prefill is compute-bound and decode is
> memory-bound; a long prompt stalls others; the scarce resource is physical and fixed; TTFT beats
> p99 total latency. Keep it as background and for the "what the big providers do" slide — see
> `../01_the-brief.md` for what actually applies.


**This is the file that reshaped the design, and the thing most of the class will get wrong.**

The naive model — *"N worker slots, each held for a few seconds by one request"* — is wrong for any
modern serving stack. It leads to a design that queues requests against a slot count, which is the
wrong unit.

---

## 1. Continuous batching

Modern servers (vLLM, SGLang) do **not** run a fixed batch to completion. The scheduler rebuilds the
active batch **every decode iteration**:

- a finished request frees its memory **mid-flight**, it does not wait for its batch-mates
- new requests are admitted at the **next token step**
- before admitting, the scheduler asks: **are enough blocks free?**

So a request does not occupy a *slot*. It occupies **memory**, for as long as it is generating.

## 2. PagedAttention — why memory is the unit

Each sequence's KV cache is split into **fixed-size blocks** that may live in non-contiguous GPU
memory, with a per-sequence **block table** mapping logical token positions to physical blocks.
(Block size is commonly cited as 16 or 32 tokens — **verify against vLLM's docs before quoting it**.)

Without paging, the server would have to reserve **worst-case length** for every admitted request.
Paging is what lets the scheduler pack many concurrent sequences into the same VRAM.

> **The design consequence:** the scarce resource is **GPU memory measured in KV blocks**, not
> requests in flight. Little's Law still applies; the unit is block-seconds.

## 3. Preemption is normal, not an error

When memory runs out, a **running** request can be preempted: its blocks are freed back to the pool
and its status reverted to waiting (some stacks swap the blocks to CPU RAM instead).

This is a first-class behaviour of the scheduler, and it is the thing to instrument. A request that
has started streaming can be paused by the server itself — which the client must survive, and which
is another argument for `../07_the-hard-parts.md`'s durable stream channel.

## 4. Prefill and decode are different workloads

| | **Prefill** — process the prompt | **Decode** — generate tokens |
|---|---|---|
| bound by | **compute** | **memory bandwidth** |
| shape | one big parallel pass | many tiny sequential steps |

**Mixing them hurts.** A long prefill batched into ongoing decode iterations **stalls every
generation in flight** — one user pasting a long document pauses everyone else's streaming.

Two mitigations, and they are a real architectural fork:

| | **Chunked prefill** | **Disaggregated prefill/decode (P/D)** |
|---|---|---|
| what | split the prefill, interleave it with decodes | separate pools; ship the KV cache over the network |
| removes interference | partly | **entirely** |
| cost | still shares the GPU | network transfer of KV state, more moving parts |
| availability | vLLM and SGLang document it | vLLM/SGLang document P/D; NVIDIA Dynamo and llm-d are built for it |

## 5. Prefix caching breaks statelessness — on purpose

**The most interesting finding.**

A cache hit means skipping prefill and computing only the suffix. But **the prefix cache lives in
that node's GPU HBM, not in a shared store.** So:

> **To get a cache hit, the same conversation must route to the same prefill node.** The load
> balancer becomes session-affine.

Every week of this course pushed toward stateless services behind a dumb balancer. Here we would
deliberately break that, for a measured reason — and with a documented escape hatch:

> one reported approach spills to the **least-loaded node above roughly 85% utilisation**, accepting
> a cold prefill, because that lowers **mean TTFT**.

A principle correctly violated, with the threshold stated and the trade measured. That is exactly
the shape of argument the course rewards.

SGLang's **RadixAttention** stores reusable KV objects in a radix tree, which allows prefix reuse
*across* requests — relevant because a chat conversation is a growing prefix by construction, which
makes this workload unusually cache-friendly.

## 6. What follows for our design

1. **Admission control asks about memory, not slots.**
2. **The queue is mandatory under a local model**, because the ceiling cannot be raised during a
   spike.
3. **Routing is prefix-affine with a utilisation spill threshold** — a stated, measurable policy.
4. **p99 total latency is meaningless.** Duration is a function of output length. Measure
   **time-to-first-token** and **queue wait**, and say why in the report.
5. **A chat conversation is a growing prefix**, so prefix-cache hit rate should be high and is worth
   measuring as a headline number.

## 7. Caveats on these sources

Several of the above come from blogs and vendor-adjacent guides rather than primary docs. The core
mechanism (continuous batching + paged KV + preemption) is consistent across the original
PagedAttention paper and a 2026 survey. **Specific figures — block size, the 85% spill threshold,
hit-rate rules of thumb — are leads, not facts.** Check vLLM/SGLang docs before any of them goes in
a report. The same discipline is applied to the
application layer.
