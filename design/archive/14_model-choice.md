# 14 — Model Choice (TA confirmed: our call)

**2026-12-09.** The TA confirmed we may choose our own model. This file is the decision.
*(Whether the **engine** is equally open was not confirmed — `11` §4 still argues llama.cpp is
correct for CPU regardless.)*

---

## 1. The thing that decides it, and it is not benchmark scores

> **The TAs tailor the Artillery load to our reported `/metrics`.** The professor: *"We will need
> your performance numbers (/metrics) in order to tailor our Artillery load test."*

**So the load scales with whatever capacity we report.** Picking a tiny model to inflate tokens/sec
buys nothing — they simply push harder until we saturate. **The grade is behaviour at saturation,
not absolute throughput.**

That removes the temptation to game it, and it reframes the choice: pick the model that makes the
system **operationally safe and demonstrably well-behaved.**

---

## 2. CPU decode is much slower than people expect

Measured reference point, CPU-only, no GPU (i7-8559U, DDR4): **Qwen3.5-4B at 5.6 tok/s**,
**9B at 3.1 tok/s**, Q4_K_M. Fargate's 4 vCPU is plausibly in that ballpark.

Estimates, **4 slots sharing 4 vCPUs** — remember adding slots makes each request slower:

| Model | 1 slot | 4 slots busy | 200-token answer, saturated |
|---|---|---|---|
| **~1B** | ~20/s | ~5.0/s | **40 s** |
| **~2B** | ~11/s | ~2.8/s | **73 s** |
| ~4B | 5.6/s | ~1.4/s | 143 s |
| ~8B | 3.0/s | ~0.8/s | 267 s |

**These are extrapolations from one data point. Run `llama-bench -m model.gguf -p 512 -n 128 -r 5`
on each candidate before trusting any of them.**

## 3. The timeout math is the real constraint

A **non-streaming** request must complete inside `alb_idle_timeout_s` (default **60**). Safe
`max_tokens` at saturation:

| Model | safe `max_tokens` |
|---|---|
| ~1B | **300** |
| ~2B | **165** |
| ~4B | 84 |
| ~8B | 45 |

> **At 4B, a non-streaming request capped above ~84 tokens will 504 under load.** That is the
> operational argument against going bigger, and it has nothing to do with answer quality.

**Streaming is much safer** — each token resets the idle clock, so only **TTFT** and inter-token
gaps must stay under the timeout. This is why the core *"streams from llama-server, always"*, and
it is a genuinely good slide: **the streaming decision is a timeout-survival decision, not a UX
decision.**

---

## 4. Why not go as small as possible

Tempting: a 270M or 500M model would post huge tokens/sec. Three reasons not to.

1. **The load adapts** (§1), so it wins nothing.
2. **It designs away our own thesis.** The admission control, the queue, the token budget — all of
   it exists *because generation is slow and a slot is expensive*. Make requests 1-second cheap and
   there is nothing to admit, nothing to queue, and the whole system we built looks like
   over-engineering. **The interesting design needs the pressure.**
3. **Peer vote is 50%.** A model that emits visible nonsense in the live demo costs us there, even
   though the brief says accuracy does not matter for the TA grade.

---

## 5. Recommendation

> **Stay at 1B-2B. Benchmark Qwen3.5-2B against a ~1B (Llama-3.2-1B or Qwen3-0.6B/1.7B) with
> `llama-bench`, and pick on measured tokens/sec and load time — not on MMLU.**

Default to **Qwen3.5-2B Q4_K_M**, the class model, unless the benchmark shows a ~1B gives
materially better margin. Reasons:

- it sits in the band where **165 safe tokens** is a usable answer and the timeout has margin
- **zero grading risk** — it is the model the stack was built and tested around
- the comparison itself is a slide: *we measured three models and chose on tokens/sec and cold
  start, because the brief says accuracy does not matter*

**Quantization is the cheaper lever.** Q4_K_M is already a good point; Q3_K_S would be faster and
smaller still. Changing quantization is a re-quantize, not a re-architecture, and the professor
explicitly allows self-quantizing.

---

## 6. The bonus feature worth considering

**Model tiering.** Serve two models — a ~1B "fast" and the 2B "quality" — and route by plan tier
or by `max_tokens`. It is a real production pattern, it is a genuine *feature* for bonus points,
and it makes the Strategy pattern (week 1, note 3) load-bearing in the gateway.

**The cost:** two models in memory, so `inference_memory` goes up, or a second task and another
~$0.20/hr. **And it is one more thing to break live.** Build it only if the three must-haves in
`10_what-to-build.md` are finished and deployed first.

---

## Sources

[Qwen3.5-4B/9B CPU figures and llama-bench methodology](https://blog.victorbona.dev/compendium/cpu-llm-inference/benchmarks-and-baselines) ·
[Reading llama.cpp pp512/tg128](https://metarix.io/llama-cpp-benchmarks-explained) ·
[Arm CPU 4-bit kernels, Llama-3.2-1B](https://arxiv.org/pdf/2501.00032) ·
[Small language models under 10B, Nov 2026](https://gpuwerk.com/blog/best-small-language-models/)
