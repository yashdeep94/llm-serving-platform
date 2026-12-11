# Research — Concurrency: how many simultaneous users, and how to get more

**The question this file exists to answer:** *how many people can use the chat at once, what sets
that number, and which levers actually raise it?* Researched 2026-12-09 from llama.cpp `master`
source, Arm's own kernel paper, and the few credible CPU batch sweeps that exist.

> **The one-sentence answer:** on 4 vCPU the ceiling is **compute, not memory, and not slots** —
> memory supports roughly a hundred concurrent sessions and the CPU supports single digits. So the
> levers that matter are the ones that reduce *work per answer*, not the ones that add capacity.

---

## 1. What llama-server actually does with `--parallel N`

**SOURCE**, `tools/server/server-context.cpp`, `update_slots()`. One iteration:

1. `batch.clear()`
2. append **one sampled token per generating slot**
3. then, if `cont_batching` (**on by default**), walk slots in id order appending pending prompt
   tokens while `batch.size() < n_batch`
4. **one `llama_decode()` over the whole mixed batch** — internally split into `n_ubatch` ubatches
5. sample, emit, repeat

So this is genuine Orca-style continuous batching plus Sarathi-style chunked prefill. Decode tokens
and prefill chunks **ride in the same forward pass**.

> ### ❌ Correction to an earlier version of `../11_combinations.md` §6
>
> That section assumed **aggregate tokens/sec on CPU is fixed, and `--parallel` only partitions
> it** — so adding slots was treated as a pure anti-lever. **That is wrong.** The measured data
> below shows aggregate throughput *rises* with batch size, sub-linearly, until a compute roofline.
> Going 1 → 4 slots on a 24-core box bought **2.28x aggregate** while costing 43% of per-user rate.
>
> The corrected statement: **adding slots trades per-user rate for aggregate throughput at a
> sub-linear but real exchange rate, until the roofline.** Where that roofline sits on 4 vCPU is
> §3, and it is low.
>
> The *conclusion* of §6 survives intact — real capacity still comes from raising aggregate tok/s,
> cutting tokens per answer, or not generating at all. Only the mechanism was mis-stated.

**Three mechanics worth knowing, all source-verified:**

- **A client disconnect frees the slot, within ~1 s.** The SSE loop's `should_stop` is wired to
  `req.is_connection_closed`; the response reader's RAII destructor posts a
  `SERVER_TASK_TYPE_CANCEL` **to the front of the queue**, whose handler calls `slot.release()`.
  Aborted requests do **not** leak slots. *(Operational caveat: llama-server only learns of the
  disconnect if the socket actually closes — an ALB may hold the upstream open. Worth a 5-minute
  Artillery test with a short client timeout plus `GET /slots`; it would make a strong Break demo.)*
- **`--threads` and `--parallel` are independent.** There is one `llama_context` and one shared
  thread pool. Do **not** divide threads by slots.
- **Slot selection is prefix-aware.** `-sps, --slot-prompt-similarity` (default 0.10) routes a new
  request to the idle slot sharing the longest common prefix, and a **global** host-RAM prompt cache
  (`-cram`) lets a warm system prompt survive slot churn. Free TTFT win, no concurrency downside.

---

## 2. The measured curve — aggregate up, per-user down

**MEASURED.** `llama-batched-bench`, Phi-4-mini-instruct Q4_K_M (3.8B), **Intel Core Ultra 9 285K,
24 threads**, `-ngl 0 -b 2048 -ub 512 -fa on -kvu`, 128-token prompt, 128 generated.
([llama.cpp Discussion #18030](https://github.com/ggml-org/llama.cpp/discussions/18030))
The per-user column is our division of their measured aggregate.

| B (concurrent) | aggregate tok/s | **per-user tok/s** | speedup vs B=1 |
|---|---|---|---|
| 1 | 25.67 | **25.67** | 1.00x |
| 2 | 33.32 | **16.66** | 1.30x |
| 4 | 58.60 | **14.65** | 2.28x |
| 8 | 86.32 | 10.79 | 3.36x |
| 16 | 118.52 | 7.41 | 4.62x |
| 32 | 147.73 | 4.62 | **5.75x** |
| 64 | 148.38 | 2.32 | 5.78x |
| 128 | 148.03 | 1.16 | 5.77x |
| 256 | 144.52 | 0.56 | 5.63x |

Two things to read off it:

1. **The plateau is hard.** Past B≈32 on 24 cores, aggregate stops moving. At 256-token outputs
   instead of 128 it actually *declines* past the knee (B=128: 134.35 vs 148.03) because attention
   over a growing KV cache costs more. **Over-provisioning slots is not free even in aggregate.**
2. **There is no free region.** Per-user rate falls from the very first added slot — 25.67 → 16.66
   at just B=2.

**MEASURED**, the Graviton equivalent, from Arm's own kernel paper
([arXiv:2501.00032](https://arxiv.org/pdf/2501.00032), 64 cores, "batch size = number of users"),
LLaMA-3.2 3B with the optimized kernels that are **now llama.cpp's default repack path**:

| Batch | Graviton3 decode | Graviton4 decode | G4 per-user |
|---|---|---|---|
| 1 | 87.7 | 115.5 | 115.5 |
| 4 | 270.6 | 323.8 | 81.0 |
| 8 | 371.4 | 436.7 | 54.6 |
| 16 | 535.4 | 568.7 | 35.5 |
| 32 | **585.0** | **642.0** | 20.1 |

Note **prefill saturates early and stays flat** (G4: 1210 at b1 → ~1720 plateau) while decode keeps
scaling to b32. **Batching buys decode throughput, not prefill throughput.**

---

## 3. Why 4 vCPU will not see those numbers — the roofline argument

**DERIVED, arithmetic shown.** Batching amortises weight reads only until you hit the compute
ceiling. The batch at which that happens is:

```
B* ≈ (machine FLOP/s ÷ machine bytes/s) ÷ (FLOP per byte of weight at B=1)
```

For a 4-bit K-quant each weight is ≈0.6 bytes and a GEMV does 2 FLOP per weight, so arithmetic
intensity at B=1 is ≈ **3.3 FLOP/byte**.

| Machine | balance (FLOP/byte) | **B\*** | observed knee |
|---|---|---|---|
| Intel 285K, 24 cores | ~1500 GFLOP/s ÷ ~80 GB/s ≈ **19** | ≈6 | **16–32 — a 3–5x miss** |
| **4 vCPU slice** | ~96 GFLOP/s ÷ ~15 GB/s ≈ **6.4** | **≈2** | **unmeasured** |

> ### ⚠ Two honesty flags on this estimate, both found in review
> **(a) The per-core FLOP inputs are inconsistent.** 1500 ÷ 24 = 62.5 GFLOP/core for the Intel
> box, but 96 ÷ 4 = 24 GFLOP/core for the Fargate slice — a **2.6x** difference with no
> justification given. At a consistent per-core rate the 4-vCPU balance is ~16.7 and `B*` ≈ 5,
> not 2.
> **(b) The model's one validation row fails, and the original version of this table scored it as
> a pass ("✓ same order").** Predicted ≈6, observed 16–32 is a **3–5x miss**. Applying the same
> error factor to the 4-vCPU row gives `B*` ≈ 6–10.
>
> **So the honest claim is wider than "2–4x": the roofline on 4 vCPU is somewhere between B≈2 and
> B≈10, and this estimate cannot narrow it.** That matters — it is the difference between
> `--parallel 2` and `--parallel 8` being the right answer. **One `llama-batched-bench` sweep
> (§8) replaces the whole model with a measured curve.** Until then, treat the direction as solid
> and the magnitude as unknown.

> **Expect 2–4x aggregate headroom on 4 vCPU, not the 5.8x seen on 24 cores, and nothing like the
> 15–20x a GPU shows. Aggregate gains are sub-linear everywhere on CPU; superlinear is not a thing
> here.** The reason is that CPUs have a far lower FLOP/byte machine balance than GPUs, so batch-1
> GEMV is already close to the compute roofline.

**Corroborating measurement** that the decode knee is *very* early on small CPUs
([Arm llama-roofline learning path](https://learn.arm.com/learning-paths/cross-platform/llm-decode-roofline/threads-and-size/),
Raspberry Pi 5, 4x Cortex-A76, qwen2 1B Q4_0):

| threads | prefill pp512 | **decode tg128** |
|---|---|---|
| 1 | 93.49 | 32.42 |
| 2 | 173.68 | **33.84** ← knee |
| 3 | 233.22 | 29.37 |
| 4 | 289.92 | **27.28** (19.4% *slower* than 2) |

Prefill scales 3.10x to 4 threads; decode peaks at 2. **This is why `-t 2 -tb 4` is a defensible
starting point on 4 vCPU** — with the caveat that the knee was measured at batch 1 and moves right
once several slots decode together. **Sweep `-t ∈ {2,3,4}` at your target concurrency, not at 1.**

---

## 4. How many simultaneous users, then

**DERIVED.** Little's Law on *sessions*, not requests. A user reads the answer before asking again:

```
users_supported = slots × (generation_time + think_time) / generation_time
```

With a 200-token answer, 50 s of think/read time, and the measured curve shape from §2 applied at
the §3 roofline (1 → 4 slots buys ~1.75x aggregate on 4 vCPU, not 2.28x):

| `--parallel` | aggregate | **per-user tok/s** | gen time | **users supported** | above 5 tok/s reading speed? |
|---|---|---|---|---|---|
| 1 | 11 tok/s | **11.0** | 18.2 s | 3.8 | ✅ 2.2x |
| **2** | 14.3 | **7.2** | 28.0 s | **5.6** | ✅ 1.4x |
| 4 | 19.3 | **4.8** | 41.6 s | 8.8 | ❌ just under |
| 8 | 22.0 | 2.8 | 72.7 s | 13.5 | ❌ half |

Two readings, and the second is the interesting one:

- **`--parallel 2` is the point where per-user rate still beats reading speed.** Beyond it,
  streaming visibly lags the reader.
- **But `--parallel 4` supports more than twice the sessions.** Which to pick is a *stated policy
  choice between fairness and capacity*, not a tuning detail — and the right answer depends on what
  the Artillery test measures. **We should state the policy and show both numbers.**

**The 11 tok/s single-slot anchor is an estimate, not a measurement** — see
`model-and-quantization.md` §2 for where it comes from and how wide the band is. **Replace it with
`llama-bench` output before the number goes on a slide.**

---

## 5. Which levers actually work — and which invert under load

This is the table most worth putting in the report, because three rows point the opposite way to
the common advice.

| Technique | Single stream | **Under concurrency** |
|---|---|---|
| **Output token budget** | hurts (truncated answers) | **helps ~linearly** — halving output ≈ doubles request throughput |
| **ARM repack / i8mm path** | +4% | **+72.6% at batch 32** ← biggest free win |
| **Weight quantization (4-bit)** | **2.72x** vs FP16 | **1.57x at batch 32** — the payoff *shrinks* with users |
| More slots (`-np`) | no effect | helps aggregate to B\*≈2–4, hurts per-user from B=2, hurts aggregate past the knee |
| Large `-b` (2048 default) | **helps** — fastest prefill | **hurts badly** — one chunk stalls every other stream |
| Small `-b`/`-ub` (256) | hurts prefill | **helps** — bounded head-of-line stall |
| `-t` = all 4 cores | hurts decode, helps prefill 3.1x | depends — sweep at target concurrency |
| `--poll 50` (default spin) | helps slightly | **hurts under a CPU quota** — spinning burns quota decode needs |
| Context shift ON | helps (infinite chat) | **hurts** — unbounded slot occupancy |
| Prefix caching (`-sps`, `-cram`) | helps | **helps** — free, no downside |
| KV quantization (`-ctk`/`-ctv`) | hurts TTFT | **hurts more** — see `model-and-quantization.md` §4 |
| SSE streaming | **helps** perceived latency | negligible CPU cost (~0.02% of a core at our rates) |
| `ignore_eos: true` | — | **catastrophic** — removes the main natural slot-release path |

### The two rows that invert, explained

**Weight quantization helps *less* under concurrency.** MEASURED, Arm paper, LLaMA-3 8B on
Graviton3 token generation: FP16 16.9 → Q4_0 46.0 at batch 1 = **2.72x**; FP16 106.4 → Q4_0 166.8
at batch 32 = **1.57x**. Single-stream decode is a GEMV, pure bandwidth — 4-bit weights are 4x
fewer bytes. Batched decode is a GEMM: each weight is loaded once and reused across sequences, so
bandwidth stops binding and the win erodes.

> **Flag this in the report: quantizing harder is a single-stream optimization whose payoff shrinks
> as you add users — exactly the opposite direction from "more simultaneous users".**

**Kernel layout helps *more*.** Same paper, LLaMA-3.2 3B, Q4_0 → repacked, token generation:
batch 1 **+4.0%**, batch 8 **+38%**, batch 32 **+72.6%**; prefill ~2.8–3.0x at every batch size.
And it is **free** — automatic on a plain Q4_0/Q4_K_M GGUF, *provided* the build has the ISA
features compiled in (§5 of `inference-engines.md`) and the quant type has a repack path.

### Chunked prefill: `-b` is the head-of-line knob

A prompt longer than `-b` is split across iterations, and other slots' decode tokens ride in the
same batch — so prefill does **not** postpone decode to a later iteration. But `llama_decode()` is
synchronous: during a prefill chunk, every other user's inter-token gap equals that chunk's
compute time.

**DERIVED:** `stall per chunk = n_batch ÷ prefill_rate`.

| `-b` | at 100 tok/s prefill | at 250 tok/s |
|---|---|---|
| 2048 (default) | **20.5 s** | 8.2 s |
| 512 | 5.1 s | 2.0 s |
| 256 | **2.6 s** | 1.0 s |
| 128 | 1.3 s | 0.5 s |

Cost of lowering it: `n_ubatch = min(n_batch, n_ubatch)`, so dropping `-b` below 512 silently drops
`-ub` too and makes prefill itself slower. **For a chat UI graded on TTFT fairness under load,
`-b 256 -ub 256` is the right trade** — and it is exactly the Sarathi-Serve token-budget argument
([arXiv:2403.02310](https://arxiv.org/abs/2403.02310), OSDI '24).

**Prefill/decode disaggregation is not available to us.** DistServe-style P/D works by putting the
phases on *different* accelerators. On one box with one pool of 4 vCPUs, splitting means loading
weights twice or sharing them and still contending for the same cores and the same bandwidth — the
contention you are trying to remove *is* the resource. **Chunked prefill via `-b` is the single-box
substitute, and saying so is the correct systems-design answer.**

---

## 6. Saturation — the part we are graded on

> **SOURCE: llama-server has no backpressure. Requests queue indefinitely.** When all slots are
> busy, `update_slots()` calls `queue_tasks.defer(task)`. The deferred deque is **unbounded**.
> There is **no 429, no queue cap, and no shed**. The only 503 in the server is `"Loading model"`.
> Under an Artillery ramp, TTFT grows without limit while the server reports healthy.

*(This resolves the open question flagged earlier: the "server busy 503" circulating online is
Ollama's behaviour, not llama.cpp's.)*

Order is strict FCFS (`defer()` is `push_back`). There is **no user-facing priority field**, **no
preemption**, and **no slot eviction** — a 2000-token generation holds its slot for its full
duration.

**The three primitives llama-server gives us to build on:**

1. **`GET /slots?fail_on_no_slot=1` returns HTTP 503 when no slot is free.** Purpose-built
   admission-control signal.
2. **`--metrics`** (disabled by default — **turn it on**) exposes `llamacpp:requests_deferred`,
   `llamacpp:n_busy_slots_per_decode`, `llamacpp:requests_processing`,
   `llamacpp:predicted_tokens_seconds`. **`requests_deferred` is literally the saturation metric**
   and `n_busy_slots_per_decode` is the proof that continuous batching is live. Two graphs that
   turn *"it got slow"* into *"here is the mechanism"*.
3. **`id_slot`** on a request pins it to a slot — useful for session affinity, dangerous for
   fairness.

### What the gateway must own — this is where the design earns its marks

| Gateway responsibility | Why llama-server can't |
|---|---|
| **Bounded queue + 429 with `Retry-After`** | its deque is unbounded and it never rejects |
| **Concurrency limit at `n_parallel`** | so *our* queue holds the backlog, where we can instrument and reorder it |
| **Shortest-prompt-first + aging** | FCFS only; we know prompt length at admission, which approximates SJF on the prefill component |
| **Per-request `n_predict` cap by class** | ⚠️ see below — the server flag is no longer a cap |
| **Reserved slot for short prompts** | so a flood of long prompts can't occupy every slot |

> ### ⚠️ `--n-predict` is a default, not a cap, on current builds
> **SOURCE**, `server-context.cpp:2092`:
> `slot.n_predict_max = task.params.n_predict != -1 ? task.params.n_predict : params_base.n_predict;`
> with the comment *"the per-request limit takes priority over the global one"*.
> A client can override `--n-predict 256` with `"max_tokens": 4096` and the server obeys.
> **This changed** — at tag `b6000` the server clamped and warned; the clamp is gone by `b7000`.
> **Check the pinned build, and enforce the cap in the gateway regardless.**

Also useful and underused: **`t_max_predict_ms`** per request — a wall-clock cap on generation,
bounding slot occupancy in *time* rather than tokens. Caveat from the docs: it triggers only *"if a
new-line character has already been generated"*, so it will not cut off a model that never emits
`\n`. Don't rely on it alone.

### Why the output budget is the strongest lever

**DERIVED.** Slot occupancy ≈ `TTFT + n_predict / r`. By Little's Law, request throughput =
`n_parallel / mean_service_time`. At r = 5 tok/s, TTFT = 1 s:

| `n_predict` | occupancy | req/s at 4 slots |
|---|---|---|
| 512 | 103.4 s | 0.039 |
| 256 | 52.2 s | **0.077** |
| 128 | 26.6 s | **0.150** |

Halving output gives **1.98x** the request throughput, because decode dominates completely.

**State it honestly:** capping output is the one lever that is **pure win under concurrency and
pure loss single-stream**. It is a quality/capacity trade, not a free optimization. The honest
mitigation is to prompt for brevity *as well as* cap, so the cap rarely fires — and
`stop_type` tells you how often it does. **If `"limit"` dominates over `"eos"` in the logs, we are
truncating users, and that belongs in the report.**

---

## 7. Speculative decoding — do not enable it

The single cleanest number in all of this research, and it is a negative result.

**MEASURED on an L4 (Lambda GPU day-one article), Gemma 4 E2B, median tok/s with vs without a
drafter:**

| Concurrent | No drafter | With drafter | **Ratio** |
|---|---|---|---|
| 1 | 126.8–133.4 | 212.8–224.3 | **1.63x** |
| 4 | 306.7–497.3 | 723.2 | 1.47x |
| 16 | 1,640.9–1,738.9 | 1,510.5 | **0.88x** |
| 48 | 3,441.8–3,614.4 | 2,249.1 | **0.63x** |

Converging evidence: EAGLE v2 goes net-negative from **batch 24** (arXiv:2503.01840 Table 3);
arXiv:2601.11580 finds a 0.6B draft on an 8B target already costs ~47% of step time at batch 1 —
and **for a 2B target there is no draft small enough**; SPEED-Bench measured n-gram at **0.29x** on
one model at batch 32.

The one counterexample (Red Hat, gpt-oss-120b MoE on H200, gains persisting to 200 concurrent)
**resolves by architecture, not by dismissal**: a 120B *sparse MoE* on a 141 GB GPU stays
bandwidth-bound even at batch 200. A dense 2B on 4 vCPU is the opposite extreme.

> **Speculative decoding trades exactly the resource we lack (compute) for exactly the one we have
> in surplus (per-user token rate). It is a low-concurrency optimization and our goal is high
> concurrency.** Mention it on a slide as a *considered and rejected* option with the measured
> curve — that is worth more than silently omitting it.

**One accuracy point:** vLLM's old explicit warning (*"not yet optimized and does not usually yield
inter-token latency reductions"*) existed in v0.10.2 docs and has been **removed** from current
docs, replaced by a graded low-/high-QPS table. **Do not claim current vLLM docs say SD is harmful
at high concurrency — they don't. The measured L4 result does.**

---

## 8. The experiment that would make this section original

Nobody has published the 4-vCPU curve. It is one command inside the task we are already building:

```
llama-batched-bench -m qwen3.5-2b-q4_k_m.gguf -ngl 0 \
  -t 4 -tb 4 -c <total> -b 2048 -ub 512 -fa on -kvu \
  -npp 128,512 -ntg 128,256 -npl 1,2,3,4,6,8,12,16
```

Repeat with `-t 2`, and with `-b 256 -ub 256`. **Three graphs, all first-party:** the
aggregate-vs-per-user curve, the roofline knee for our actual box, and `-b` sensitivity. Then
`llama-server` + Artillery for TTFT distributions, scraping `/metrics` for `requests_deferred` and
`n_busy_slots_per_decode` as evidence batching is live.

---

## Sources

llama.cpp `master` read directly 2026-12-09: `tools/server/server-context.cpp`,
`server-queue.{h,cpp}`, `server-slot-sched.h`, `server-http.cpp`, `src/llama-context.cpp`,
`ggml/src/ggml-cpu/ggml-cpu.c`, `common/{common,arg}.cpp`, `vendor/cpp-httplib/CMakeLists.txt`.
[Discussion #18030 — CPU batched-bench sweep](https://github.com/ggml-org/llama.cpp/discussions/18030) ·
[Arm llama-roofline learning path](https://learn.arm.com/learning-paths/cross-platform/llm-decode-roofline/threads-and-size/) ·
[Gope et al., Arm Inc., arXiv:2501.00032](https://arxiv.org/pdf/2501.00032) ·
[Sarathi-Serve, arXiv:2403.02310](https://arxiv.org/abs/2403.02310) ·
[DistServe, arXiv:2401.09670](https://arxiv.org/abs/2401.09670) ·
[EAGLE-3, arXiv:2503.01840](https://arxiv.org/abs/2503.01840) ·
Orca (Yu et al., OSDI '22) for iteration-level batching.
