# Research — The model and quantization axes

Researched 2026-12-09. Model configs read from Hugging Face's raw API; quantization mechanics read
from llama.cpp `master` @ `279ba5e9` (2026-12-09); benchmark numbers labelled by provenance.

> **Headline: Qwen3.5-2B is not a plain transformer, and that changes almost every piece of
> received wisdom about KV cache, context length and quantization for this project.**

---

## 1. Qwen3.5-2B is a hybrid linear-attention model

**SOURCE**, verified two independent ways — from `Qwen/Qwen3.5-2B/config.json` and from
`src/models/qwen35.cpp:17-23` in llama.cpp:

```c
uint32_t full_attn_interval = 4;
hparams.is_recr_impl[i] = (i < hparams.n_layer()) && ((i + 1) % full_attn_interval != 0);
```

- **24 layers, `full_attention_interval: 4` → only 6 are full attention** (indices 3, 7, 11, 15,
  19, 23). The other **18 are linear/recurrent** (gated DeltaNet).
- Full-attention layers: `num_key_value_heads: 2`, **`head_dim: 256`**, 8 query heads.
- `vocab_size: 248320`, **`tie_word_embeddings: true`**, `max_position_embeddings: 262144`.
- It is **vision-capable** (`mmproj-*.gguf` ships alongside) — pass `--no-mmproj` for text-only.
- It has an **MTP head** (`mtp_num_hidden_layers: 1`) for speculative decoding.

### What follows, and all of it is load-bearing

**DERIVED.** Attention KV = `6 layers × 2 heads × 256 dim × 2 (K,V) = 6144 elements/token`:

| K/V type | bytes/token | **MiB per 1024 tokens** |
|---|---|---|
| **f16 (default)** | 12,288 | **12.00** |
| q8_0 / q8_0 | 6,528 | 6.38 |
| q4_0 / q4_0 | 3,456 | 3.38 |

For contrast, a *dense* GQA 2B (Qwen3-1.7B: 28 layers × 8 KV heads × 128) costs **112 MiB per 1k at
f16 — 9.3x more.** The architecture has already done most of the work KV quantization would do.

**But there is a floor you cannot quantize.** The 18 recurrent layers hold a **fixed-size state**,
and `src/llama-model.cpp:3440` constructs it with **`GGML_TYPE_F32` hard-coded**, not
`params.type_k`/`type_v`:

- `n_embd_s = 128 × 2048 = 262,144` f32 = 1.000 MiB/layer
- `n_embd_r = 3 × (2048 + 4096) = 18,432` f32 = 72 KiB/layer
- **Per sequence: 18 × 1.070 MiB = 19.27 MiB, fixed, regardless of context length.**

> **`--cache-type-k` / `--cache-type-v` do not touch the recurrent state.** Break-even:
> 19.27 MiB ÷ 12,288 B/token = **1,644 tokens**. Below ~1.6k context, the un-quantizable floor is
> larger than the entire f16 attention KV.

**Important consequence for the capacity story:** the hybrid architecture is **strongly favourable
for many users at moderate context**, and it is the one model where raising `max-model-len` is
comparatively cheap. Slots at 4k context cost 67 MiB each — memory supports ~95 of them in 8 GiB.
**And 4 vCPU supports single digits.** Memory is not the binding constraint; see
`concurrency-and-batching.md`.

### The parameter-count trap, worth a slide

> **Parameter count is the wrong variable for concurrency. `layers × kv_heads × head_dim` is the
> right one.** Qwen2.5-1.5B has 2 KV heads; Qwen3-1.7B has 8. At essentially the same parameter
> count, **Qwen3-1.7B costs 4x more KV cache per token** and supports roughly a quarter the
> concurrency at the same context length.
>
> Same lesson, different direction: **Gemma 4 "E2B"** means *effective* 2B — raw weights are
> **5.12B** and Q4_K_M is **3.1–3.5 GB**, ~2.7x Qwen3.5-2B. On a bandwidth-bound CPU it behaves
> far worse than the name suggests. **Read the config, not the name.**

---

## 2. Measured CPU throughput for sub-3B models

**This is the weakest-sourced section in the whole research set, and we should say so.** Two passes
reached opposite conclusions about the same source; both findings are reported.

### 2a. The disputed table

All Q4_K_M, **Intel i7-6700T (Skylake 4C/8T), DDR4-2133**, llama.cpp build `94be107a`, flags
`-c 4096 -np 1 --jinja --cache-ram 0 --reasoning-budget 0 -t 8 -ngl 0`:

| Model | Prefill tok/s | **Decode (short)** | Decode @1650 ctx | GGUF → peak RSS |
|---|---|---|---|---|
| Qwen3.5-0.8B | 229–231 | **35.2–35.9** | 30.3–32.8 | 0.58 → 0.97 GB |
| **Qwen3.5-2B** | 98.8–99.1 | **17.11–17.20** | 16.4–16.5 | **1.40 → 2.08 GB** |
| LFM3-1.7B | 95.0–95.5 | **20.21–20.39** | 19.0–19.1 | 1.10 → 1.99 GB |
| gemma-4-E2B-it | 206.9 | 13.21 | 12.1 | 3.46 → 4.43 GB |
| SmolLM3-3B | 46.8 | 12.21 | 9.9 | 1.92 → 3.65 GB |
| Llama-3.2-3B | 46.1 | 11.78 | 8.7 | 2.02 → 3.93 GB |
| granite-4.1-3b | 40.8 | 10.69 | 8.2 | 2.17 → 3.81 GB |
| Ministral-3-3B | 40.6 | 9.88 | 7.1 | 2.15 → 4.12 GB |

> **⚠️ Provenance dispute, resolved as far as we can.** One agent traced these to raw `llama-server`
> logs in the publisher's `insiderllm-bench-results` repo and verified the build hash and flags
> against them. A second agent, reading only the blog post, found its figures are
> `placeholder-*.svg`, it states no llama.cpp version or command, and one conclusion contradicts
> its own data — and recommended not citing it.
>
> **Our position:** cite it as **COMMUNITY with raw logs available**, never as a measurement of
> ours, and only as an order-of-magnitude anchor. It is consistent with the independent i7-8559U
> anchor (4B ≈ 5.6 tok/s → 2B ≈ 10–17 tok/s is the right order), which is a sanity check, not
> evidence.

**Two findings in it that are load-bearing regardless of the dispute:**

1. **Peak RSS ≈ 2× GGUF file size.** Their own pre-registered prediction failed — which is itself
   honest-measurement evidence. **Budget 2x the GGUF, not 1.2x.**
2. **Memory bandwidth is the binding constraint.** Single- vs dual-channel drops decode by
   **36.7–40.1% (median 38.5%)**; Qwen3.5-2B goes 17.11 → 10.45. This is the single most useful
   mechanism statement for the report.

### 2b. Numbers we trust more, on bigger machines

| Model / quant | Hardware | prefill | decode | Label |
|---|---|---|---|---|
| LFM2 1.2B Q4_K | Apple M4 Max, 8 threads, CPU backend | 683 | **235** | MEASURED, merged PR #16739 |
| Arcee AFM-4.5B Q4_0 | **Graviton4, 16 vCPU** | 315.8 (pp512) | **62.4** (tg128) | VENDOR, Arm learning path, full llama-bench output |
| AFM-4.5B Q4_0, batch 4 | **EC2 c8g, 32 vCPU** | — | **>280 aggregate, ~35–40/request** | MEASURED (vendor blog) |
| AFM-4.5B Q4_0, batch 4 | EC2 c7i, 16 cores/32 threads | — | **136.8 aggregate** | MEASURED (same post) |
| Virtuoso Small Q4 | r8g.8xlarge (Graviton4, 32 vCPU) | — | 44.5 | VENDOR, AWS APN blog |

**The Graviton4-vs-Intel pair is the single most useful row:** same model, quant, batch size and
software — **Graviton4 at 32 vCPU delivered ~2x the aggregate throughput of Intel c7i at 32
threads.** Exactly what the physical-core argument predicts (32 real cores vs 16 hyperthreaded).

> **AWS's Graviton runbook: Graviton executes one hardware thread per physical core; x86 runs two.
> So 4 vCPU Fargate x86 ≈ 2 physical cores; 4 vCPU Fargate Graviton = 4 physical cores.** Combined
> with the 20% price cut, this is the strongest single argument for ARM64 on this project.

### 2c. What does not exist

**No trustworthy measured tok/s for any sub-3B model on Fargate-class 4 vCPU, at any concurrency.
Every figure in §2a and most of §2b is batch size 1.** The absence of credible third-party CPU
benchmarks for sub-3B models under concurrency **is itself a finding**, and it makes our own
`llama-bench` run the project's contribution rather than a gap.

---

## 3. Weight quantization — what to pick and what to avoid

**Perplexity** (MEASURED, Arm paper Table 4, WikiText2, seqlen 512):

| Quant | bpw | LLaMA-2 7B | LLaMA-3 8B | Δ vs FP16 (8B) |
|---|---|---|---|---|
| FP16 | 16 | 5.79 | 6.23 | — |
| Q5_K_M | 5.70 | 5.83 | 6.29 | +0.06 (+1.0%) |
| **Q4_K_M** | 4.89 | 5.87 | **6.38** | **+0.15 (+2.4%)** |
| IQ4_NL | 4.65 | 5.87 | 6.45 | +0.22 |
| Q4_0 | 4.65 | 5.96 | 6.70 | +0.47 |
| Q3_K_S | 3.64 | 6.21 | **7.60** | **+1.37 (+22%)** |
| Q2_K | 3.15 | 6.68 | 8.65 | +2.42 |

**Speed on CPU** depends almost entirely on **whether the type has a runtime repack path**.
SOURCE, `ggml_repack_get_optimal_repack_type` on master:

| ✅ repacked | ❌ not repacked |
|---|---|
| **Q4_0, Q4_K, Q5_K, Q6_K, Q2_K, Q8_0, IQ4_NL**, MXFP4, Q1_0 | **IQ4_XS, Q3_K**, Q5_0, Q5_1, all IQ2/IQ3 |

Consequence, MEASURED (ikawrakow, ik_llama discussion #164, Apple M2-Max, LLaMA-3.1-8B):
**IQ4_XS prefill 37.90 tok/s vs Q4_0's 114.63 — 3.0x slower, for only 6% smaller.**

> **Decision: Q4_K_M. Never IQ4_XS, never Q3_K_S.** Q3_K_S is the worst of both worlds — slower
> (no repack path) *and* worse quality than IQ3_XS despite using *more* bits (3.64 vs 3.49).
> Q5_K_M is the cheap upgrade if memory allows; Q4_0/IQ4_NL are the alternatives if measurement
> favours them.
>
> **This corrects a line in `../04_decisions.md` §2** that called Q3_K_S "faster and smaller". It is
> smaller, and on CPU it is **not faster**.

### The tied-embeddings trap, specific to this model

**SOURCE**, `src/llama-quant.cpp:578-597`: because `tie_word_embeddings: true`,
`token_embd.weight` is treated as the output tensor and **forced to Q6_K** under Q4_0, Q3_K_S,
Q4_K_M, Q5_K_M *and* IQ4_XS alike.

**DERIVED, exact:** 248,320 × 2048 = 508,559,360 weights ÷ 256 = 1,986,560 blocks × 210 B =
**397.85 MiB, identical in every one of those files.** At 4.5 bpw it would be 272.8 MiB — the
protection costs a fixed **+125 MiB**.

| ftype | token_embd (exact) | body (est.) | total (est.) |
|---|---|---|---|
| **Q4_K_M** | 397.85 MiB (Q6_K) | ~769 MiB | **~1167 MiB** |
| Q4_0 | 397.85 MiB | ~714 MiB | ~1112 MiB |
| Q3_K_S | 397.85 MiB | ~555 MiB | ~953 MiB |
| Q5_K_M | 397.85 MiB | ~930 MiB | ~1328 MiB |

> **Dropping Q4_K_M → Q3_K_S cuts the body 28% but the whole file only 18%** — ~34% of the file is
> a fixed Q6_K block no body-quant choice touches. And that block is **508.6M MACs per generated
> token, ~28% of decode work, identical across all these quants** — which mechanically compresses
> the tok/s spread between Q4_K_M, Q4_0 and Q3_K_S relative to what published 7B tables (untied,
> small-vocab models) would lead you to expect.

---

## 4. KV cache quantization — a negative result, and that is the point

**SOURCE.** `--cache-type-k/-v` accept `f32, f16, bf16, f8_e4m3, q8_0, q4_0, q4_1, iq4_nl, q5_0,
q5_1`, default `f16`. Quantized **V requires flash attention** (`-fa auto` self-enables it,
`-fa off` hard-fails); quantized **K does not**.

**The cost nobody mentions.** `ggml/src/ggml-cpu/ops.cpp` has three CPU flash-attention paths, and
**both fast ones require f16/f32 KV**:

```c
const bool kv_is_f32_or_f16 = (k->type == GGML_TYPE_F32 || k->type == GGML_TYPE_F16);
use_split_kv_path = ... && kv_is_f32_or_f16 && ... && nek1 >= 512;   // the decode fast path
use_tiled        = ... && kv_is_f32_or_f16 && ...;                    // the prefill fast path
```

> **Any quantized KV type — and `f8_e4m3` too, since it isn't f16/f32 — disables both optimized CPU
> attention kernels and falls back to the generic per-row path.** Losing `use_tiled` hits exactly
> the phase our sub-1-second TTFT budget lives in, and it gets worse the longer the prompt.

There is also a K/V asymmetry inside the generic kernel: **K quantized is cheap** (Q is quantized
once per row and scored with the integer `vec_dot`), **V quantized is not** (`v_to_float()`
dequantizes a full V row to f32 at every attention step).

**Quality** (MEASURED, llama.cpp PR #7412, FP16 weights so KV effects are isolated):

| weights/K/V | PPL | ΔPPL |
|---|---|---|
| f16/f16/f16 | 6.232196 | — |
| f16/**q8_0**/f16 | 6.233073 | +0.0033 |
| f16/f16/**q4_0** | 6.251781 | +0.022 |
| f16/q8_0/q4_0 | 6.254110 | +0.024 |
| f16/**q4_0**/f16 | 6.420736 | **+0.191** ← 8.7x worse than the same bits on V |
| f16/q4_0/q4_0 | 6.438421 | +0.209 |

**K is far more sensitive than V.** `-ctk q8_0 -ctv q4_0` (+0.024) beats `-ctk q4_0 -ctv f16`
(+0.191) while using 36% less memory. **If you quantize at all, never go below q8_0 on K.**

> ### Decision: leave KV at f16 (the default)
> On this model KV quantization frees memory we cannot use (§1 — memory supports ~95 slots, the CPU
> supports single digits) and pays for it by disabling the CPU tiled-prefill kernel, attacking the
> TTFT target. **Report it as a negative result derived from the architecture.** A negative result
> with a mechanism is a stronger slide than a tuning win.
>
> If we ever do quantize: **`-ctk q8_0 -ctv f16`** is the one combination that avoids both the
> per-step V dequant and the FA dependency.

**Unverifiable, flag as such:** there is **no published KV-quantization perplexity data for a ~2B
model, and none at all for a hybrid linear-attention model**, where only 6 layers carry KV and each
may matter proportionally more. The PR #7412 numbers are large-model, FP16-weight numbers.

---

## 5. The Graviton generation question — the highest-value 5-minute experiment

**SOURCE: AWS has never published which Graviton generation backs Fargate ARM64.** The only
official statement is the 2021 announcement, *"AWS Fargate for Amazon ECS Powered by AWS
Graviton2"*. The 2026 32-vCPU article says only "AWS Graviton".

**Why it matters, quantified three ways:**

- **Graviton2 = Neoverse N1 = dotprod but no i8mm/MMLA.** llama.cpp would fall back from
  `q4_0_4x8_q8_0` to `q4_0_4x4_q8_0` per `repack.cpp`'s selection logic.
- Arm paper, LLaMA-3.2 3B, 64 cores, batch 1: **Graviton2 700.8 prefill / 57.1 decode vs Graviton3
  1137.2 / 87.7** → **~1.6x prefill and ~1.5x decode penalty**. At batch 32: 325.4 vs 642.0 on
  Graviton4 — **~2x**.
- ❌ ~~llama.cpp issue #27086: c6g (G2) 440.9 vs c8g (G4) 854.2 pp512 — 1.94x.~~ **Withdrawn
  2026-12-09 — this comparison is confounded, and the confound is sixteen lines below in this same
  file.** The 854.2 is the **`-fa off`** number. At *matched* settings — both with flash attention
  on, the default — it is **c8g 430.4 against c6g 440.9: no generational advantage at all, and
  possibly a small deficit.** The "1.94x Graviton penalty" is mostly the flash-attention flag.
  **The Arm-paper figures above (~1.5–1.6x) are the ones to cite**; this one is not.

There is also one COMMUNITY report that Fargate ARM64 tasks land on **different Graviton
generations between placements**, with ~35% latency swing on redeploy. Unverified, but consistent
with the lack of documentation — and it would be a genuine reproducibility risk for a graded,
load-tested capstone.

> **The experiment:** run a Fargate ARM64 task that cats `/proc/cpuinfo` and reads the **CPU part**
> field. `0xd0c` = Neoverse-N1 (Graviton2), `0xd40` = V1 (Graviton3), `0xd4f` = V2 (Graviton4).
> Five minutes, turns an unknown into a measured fact, and if it returns `0xd0c` the architecturally
> honest conclusion is **ECS on EC2 c8g, not Fargate**, for the inference tier.
>
> Do it on several launches. Log the flags at container start regardless — that is cheap evidence
> and it is exactly what a systems-design grader rewards.

**One free win worth testing in the same run:** llama.cpp issue #27086 found `-fa auto` (the
default) **costs ~2x prefill on Neoverse V-series** — c8g pp512 was 430.4 with FA on vs **854.2 with
`-fa off`**, growing to **5.2x at 8k context**. The issue was **closed stale by a bot, not fixed**,
so it is almost certainly still the default. ⚠️ But note this collides with §4: `-fa off` forbids
quantized V. Since we are keeping KV at f16, **we are free to test `-fa off`, and should.**

---

## 6. Model candidates

| Model | Params | License | Thinking default | Notes |
|---|---|---|---|---|
| **Qwen3.5-2B** | 2.27B | Apache-2.0 | **off** (template gates on `enable_thinking`) | The class model. Hybrid arch. Q4_K_M 1.19 GiB measured by HTTP `Content-Length` |
| **Qwen3.5-0.8B** | 0.87B | Apache-2.0 | off | Official `ggml-org` GGUF. **The second model for the Strategy router** |
| MiniCPM5-2B | 2.52B | Apache-2.0 | effectively **on** | `model_type: llama` → zero llama.cpp risk; needs `min_p=0.0` or it loops |
| Qwen3-1.7B | 2.03B | Apache-2.0 | — | Plain transformer → **4x the KV cost** (§1) |
| LFM3-1.7B | 1.73B | **LFM Open v1.0** | **on** | Measured speed winner, but: thinking-on, **$10M revenue licence ceiling**, needs llama.cpp ≥ b11960 |
| ~~Gemma 4 E2B~~ | **5.12B raw** | — | — | **Ruled out** — Q4_K_M is 3.1–3.5 GB (§1) |
| ~~Ministral-3-3B, Phi-4-mini~~ | 3.85B / 3.84B | — | — | Over 3B |

**Thinking mode matters enormously** — chain-of-thought multiplies generated tokens, and generated
tokens are the entire latency budget. Qwen3.5-2B's template gates on
`enable_thinking is defined and enable_thinking is true`, so it is off by default. **Belt and
braces:** `--reasoning-budget 0` and/or `--chat-template-kwargs '{"enable_thinking": false}'`. One
blog reports seeing it think anyway, most likely a divergent template in a third-party GGUF —
**pin the quant source and verify the emitted output.**

### ⚠️ Do not rank these on benchmark scores

**Vendor-reported scores are not on a common scale.** Qwen3-1.7B scores **68.2** IFEval on
Alibaba's card and **74.0** on HF's SmolLM3 card — same model. Qwen rates Qwen3.5-2B at 61.2
non-thinking; OpenBMB's table rates the same model 77.5. The HF Open LLM Leaderboard is retired
with no successor covering sub-3B; LMArena covers 1 of 9 candidates. **Any ranking table built from
vendor cards is unsafe.**

> **Since the brief says output accuracy does not count for the TA grade, argue model choice on
> tok/s, memory and load time — which is both more defensible and better supported.** Present the
> benchmark incoherence as a finding, not a gap.

### Decision

> **Qwen3.5-2B Q4_K_M stays the primary pick**, with **Qwen3.5-0.8B** as the second model behind the
> Strategy router. Benchmark both with `llama-bench` before the numbers go on a slide.

---

## Sources

llama.cpp `master` @ `279ba5e9` (2026-12-09): `src/models/qwen35.cpp`, `src/llama-quant.cpp`,
`src/llama-hparams.cpp`, `src/llama-model.cpp`, `src/llama-context.cpp`,
`ggml/src/ggml-cpu/{ops.cpp,repack.cpp}`, `ggml/src/ggml-common.h`.
[Qwen3.5-2B config.json](https://huggingface.co/Qwen/Qwen3.5-2B/raw/main/config.json) ·
[PR #7412 — quantized KV cache](https://github.com/ggml-org/llama.cpp/pull/7412) ·
[PR #10446 — online repacking](https://github.com/ggml-org/llama.cpp/pull/10446) ·
[Issue #27086 — `-fa auto` costs ~2x prefill on Neoverse](https://github.com/ggml-org/llama.cpp/issues/27086) ·
[Issue #19578 — repack + mmap doubles RAM on ARM](https://github.com/ggml-org/llama.cpp/issues/19578) ·
[Gope et al., arXiv:2501.00032](https://arxiv.org/pdf/2501.00032) ·
[ik_llama discussion #164 — CPU quant comparison](https://github.com/ikawrakow/ik_llama.cpp/discussions/164) ·
[Arm learning path — Arcee on Graviton4](https://learn.arm.com/learning-paths/servers-and-cloud-computing/arcee-foundation-model-on-aws/07_evaluating_the_quantized_models/) ·
[Julien Simon — is CPU inference viable?](https://www.julien.org/blog/arcee-posts/2025-07-09_is-running-language-models-on-cpu-really-viable/)
