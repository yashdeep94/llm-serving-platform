# 04 — Decisions: Model, Engine, GPU

**2026-12-09.** The TA confirmed the **model** is our choice. The **engine** was not addressed —
question drafted in §6. Costs for everything here live in `02_cost-model.md`.

> **Updated 2026-12-09 (later), after seven research agents read primary sources.** Three claims in
> this file were wrong or weakly sourced and are corrected in place below. The full working-out now
> lives in `research/inference-engines.md`, `research/concurrency-and-batching.md` and
> `research/model-and-quantization.md`. **The decisions themselves all survive.**

---

## 1. The fact that decides most of this

> **The TAs tailor the Artillery load to our reported `/metrics`.** The professor: *"We will need
> your performance numbers (/metrics) in order to tailor our Artillery load test."*

**The load scales with whatever capacity we report.** Picking a tiny model to inflate tokens/sec
buys nothing — they push harder until we saturate. **The grade is behaviour at saturation, not
absolute throughput.**

That kills the temptation to game it and reframes the choice: pick what makes the system
**operationally safe and demonstrably well-behaved**.

---

## 2. Model — CPU decode is slower than people expect

Reference point, CPU-only (i7-8559U, DDR4, Q4_K_M): **Qwen3.5-4B at 5.6 tok/s**, **9B at 3.1
tok/s**. Fargate's 4 vCPU is plausibly in that ballpark.

Estimates, **4 slots sharing 4 vCPUs** — adding slots makes each request slower:

| Model | 1 slot | 4 slots busy | 200-token answer, saturated |
|---|---|---|---|
| **~1B** | ~20/s | ~5.0/s | **40 s** |
| **~2B** | ~11/s | ~2.8/s | **73 s** |
| ~4B | 5.6/s | ~1.4/s | 143 s |
| ~8B | 3.0/s | ~0.8/s | 267 s |

**Extrapolations from one data point. Run `llama-bench -m model.gguf -p 512 -n 128 -r 5` on each
candidate before trusting any of them.**

> ### ❌ Correction — the "4 slots busy" column was derived from a wrong mechanism
> It assumed aggregate tokens/sec is fixed on CPU, so four slots each get a quarter. **Measured
> data says aggregate *rises* sub-linearly with batch size** (1 → 4 slots bought 2.28x on a 24-core
> box), so the per-user figures above are **pessimistic by roughly 1.75x** at four slots. The
> corrected model and table are in `research/concurrency-and-batching.md` §3–4 and
> `11_combinations.md` §6. The *direction* — more slots, slower per user — is unchanged.
>
> ### ⚠️ And a second correction: **Qwen3.5-2B is a hybrid linear-attention model**
> Only **6 of its 24 layers** have a context-growing KV cache (`full_attention_interval: 4`,
> verified in `src/models/qwen35.cpp`). Its KV cost is **12 MiB per 1k tokens — 9.3x less than a
> dense 2B** — but it carries a **fixed 19.27 MiB per sequence** of recurrent state that
> `--cache-type-k/-v` **cannot** touch. This rewrites the memory arithmetic for every design;
> see `research/model-and-quantization.md` §1.

### The timeout math is the real constraint

A **non-streaming** request must finish inside `alb_idle_timeout_s` (default **60 s**):

| Model | safe `max_tokens` |
|---|---|
| ~1B | **300** |
| ~2B | **165** |
| ~4B | 84 |
| ~8B | 45 |

> **At 4B, a non-streaming request capped above ~84 tokens will 504 under load.** The argument
> against going bigger is operational, not about answer quality.

**Streaming is much safer** — each token resets the idle clock, so only **TTFT** and inter-token
gaps must beat the timeout. Hence *"stream from llama-server, always"*, and a genuinely good
slide: **the streaming decision is a timeout-survival decision, not a UX decision.**

### Why not go as small as possible

A 270M or 500M model would post huge tokens/sec. Three reasons not to:

1. **The load adapts** (§1) — it wins nothing.
2. **It designs away our own thesis.** Admission control, the queue, the token budget all exist
   *because generation is slow and a slot is expensive*. Make requests 1-second cheap and there is
   nothing to admit and nothing to queue — the system looks like over-engineering. **The
   interesting design needs the pressure.**
3. **Peer vote is 50%.** Visible nonsense in the live demo costs us there, even though the brief
   says accuracy does not count for the TA grade.

### Decision

> **Stay at 1B–2B. Benchmark Qwen3.5-2B against a ~1B (Llama-3.2-1B, Qwen3-0.6B/1.7B) with
> `llama-bench` and pick on measured tokens/sec and load time — not MMLU.**

Default to **Qwen3.5-2B Q4_K_M**, the class model, unless a ~1B shows materially better margin:

- it sits where **165 safe tokens** is a usable answer and the timeout still has margin
- **zero grading risk** — the stack was built and tested around it
- the comparison is itself a slide: *we measured three models and chose on tokens/sec and cold
  start, because the brief says accuracy does not matter*

**Quantization is the cheaper lever — but not in the direction we assumed.**

> ### ❌ Correction: Q3_K_S is **not** faster on CPU
> An earlier version of this line said *"Q3_K_S is faster and smaller."* It is smaller. It is
> **not faster**: `ggml_repack_get_optimal_repack_type` on master has **no repack path for Q3_K**
> (nor IQ4_XS), so both fall off llama.cpp's accelerated integer-GEMM kernels — a measured **3.0x
> prefill penalty** for IQ4_XS vs Q4_0 on ARM. Q3_K_S is also *worse quality than IQ3_XS despite
> using more bits* (3.64 vs 3.49 bpw). And on this model specifically, the **tied 248,320-token
> embedding is forced to Q6_K regardless** (397.85 MiB, identical in every file), so Q3_K_S cuts
> the body 28% but the whole file only 18%.
>
> **Stay on Q4_K_M. Q5_K_M is the cheap upgrade if memory allows.**
> Full working: `research/model-and-quantization.md` §3.

Re-quantizing is not re-architecting, and the professor explicitly allows self-quantizing.

---

## 3. Engine and GPU are one decision, not two

- **CPU → llama.cpp.** ⚠️ *An earlier version cited "~2.9x faster than vLLM's CPU backend" with
  weak sourcing.* The defensible version: on an arm64 box, **llama.cpp Q8_0 ran 70.9 tok/s against
  vLLM BF16's 9.9** at concurrency 1 — but that is not an apples-to-apples quantization comparison.
  **The disqualifying fact is not speed: vLLM's CPU docs list no quantization format as supported
  on ARM at all.** No 4-bit path, so the comparison never gets fair. `research/inference-engines.md` §2.
- **GPU → vLLM/SGLang.** PagedAttention and continuous batching only pay off on a GPU.

**And eight other engines were checked, not assumed away.** Intel archived *both* its CPU LLM
stacks in 2026 (IPEX-LLM in January, with a security warning; xFasterTransformer in September).
ONNX Runtime GenAI has **zero server files in its tree**. bitnet.cpp only runs ternary-*trained*
models. **OpenVINO Model Server is the one live contender** — and it loses on three stated grounds,
the first of them measured. The full elimination is `research/inference-engines.md`, and **the
elimination is the slide**: nine engines, one survivor, every rejection a fact rather than a
preference.

So the real choice is **CPU + llama.cpp** vs **GPU + vLLM**. **GPU is ~3.2x the hourly cost**
(`02_cost-model.md` §3) — and ~44x cheaper per token (§4 there). Both are true; see
`03_the-unit-argument.md`.

## 4. Three reasons the GPU path is a weaker *submission* despite being a faster system

**(a) Fargate has no GPU.** GPU means **ECS on EC2** or **EKS** — capacity providers, GPU AMIs,
drivers, longer deploys, real risk of `InsufficientInstanceCapacity` on g5/g6. **The largest
possible deviation from the `stack.py` being graded for class commonalities.**

**(b) The load adapts** (§1). A faster system just gets pushed harder. **We are graded at
saturation either way**, so raw speed buys less than it looks.

**(c) It inverts the course's own lesson.** The professor's framing is `slots = arrival_rate ×
seconds_per_request` — *"the connection pool from Week 3 in a new form."* Move to vLLM and the
constraint becomes **KV blocks and continuous batching**, and the Week 3/4 pool analogy the whole
capstone rests on stops applying. We would be answering a question nobody asked.

## 5. Decision — take both, cheaply

> **Deploy CPU + llama.cpp as the graded system. Then, if time allows, spin up a g6.xlarge with
> vLLM for fifteen minutes purely to capture benchmark numbers for one slide, and destroy it.**

**~$0.22**, and it buys the production-engineering credit with none of the risk:

- the graded artifact stays recognisably the class stack
- the Defend slide carries **our own measured numbers**, not quoted blog figures
- it answers the obvious Q&A — *"why not vLLM?"* — with a measurement rather than an opinion
- it is **exactly what the professor asked for**: *"if you chose to use a GPU... your tokens/sec
  will be higher, you will have a stronger system, but you will pay more. so please present
  those."* He asked for the numbers, not necessarily the deployment.

**Only after the three must-haves in `05_what-to-build.md` are built and deployed.** Bonus slide,
not a dependency.

## 6. What to ask the TA

Short and casual — and note the answer **probably does not change the plan**, since llama.cpp wins
on CPU regardless. Ask mainly to rule out a hidden requirement.

```
One more - is the inference engine our choice too, or should we stay on
llama.cpp? Thinking of staying on CPU with llama.cpp and just benchmarking
vLLM on a GPU instance for comparison in the presentation.
```

Phrasing it as *"here's our plan, confirming it's fine"* gets a cleaner answer than an open
question, and signals we have thought about it.

---

## Sources

[Qwen3.5-4B/9B CPU figures and llama-bench methodology](https://blog.victorbona.dev/compendium/cpu-llm-inference/benchmarks-and-baselines) ·
[Reading llama.cpp pp512/tg128](https://metarix.io/llama-cpp-benchmarks-explained) ·
[Arm CPU 4-bit kernels, Llama-3.2-1B](https://arxiv.org/pdf/2501.00032) ·
[Small language models under 10B, Nov 2026](https://gpuwerk.com/blog/best-small-language-models/)
