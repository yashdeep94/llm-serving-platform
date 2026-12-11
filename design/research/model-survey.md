# Bigger than 2B — model survey, December 2026

Researched 2026-12-09. Labels: **SOURCE** = doc/config/code read directly · **MEASURED** = benchmark with harness or hardware stated · **VENDOR** = claim with no method (model-card tables default here) · **COMMUNITY** · **DERIVED** = arithmetic, formula shown.

---

## ⭐ Bottom line — yes, we can run a much bigger model, and the lever is RAM, not money

> ### **A 35B MoE runs at ~8.6 tok/s on 4 vCPU — against our 2B's 11 — and the extra memory costs 2.8 cents per demo.**

The thing standing between us and a far better model was never cost or CPU. It was an **8 GiB memory ceiling we chose ourselves.** Fargate allows **8–30 GiB at 4 vCPU**, memory is billed separately and cheaply, and MoE sparse activation means a 35B model reads only ~3B of weights per token.

| 4 vCPU, ARM64 | $/hr | **$/30-min demo** | vs 8 GiB | What it unlocks |
|---|---|---|---|---|
| **8 GiB** *(current)* | $0.1580 | **$0.0790** | — | Qwen3.5-2B at 11 tok/s, or **Qwen3.5-4B at 5.3** |
| 12 GiB | $0.1722 | $0.0861 | +$0.007/demo | **MiniCPM5-15B-A2.5B at ~10 tok/s** |
| 16 GiB | $0.1864 | $0.0932 | +$0.014/demo | same, with headroom |
| **24 GiB** | **$0.2149** | **$0.1074** | **+$0.028/demo** | ⭐ **Qwen3.5-35B-A3B at ~8.6 tok/s** |
| 30 GiB | $0.2362 | $0.1181 | +$0.039/demo | ceiling |

⚠️ **The tok/s column is DERIVED, not measured** — see §5 for the method and its assumptions. **One `llama-bench` run converts the whole table to MEASURED.**

### Four more things that change the plan

1. **The field moved past Qwen3.5 while we were designing.** Lineage: Qwen3.5 (Feb) → **Qwen3.6** (Apr) → **Qwen3.8** (Aug) → **Qwen4-35B-A3B (4–8 Dec 2026 — days ago)**. And **Gemma 4 exists and is Apache-2.0**. Both families are first-class in llama.cpp (`src/llama-arch.cpp` registers `qwen35`, `qwen35moe`, `qwen4exp`, `gemma4`).
2. 🚨 **Thinking is ON by default in Qwen3.5, with a recommended output length of 32,768 tokens.** At 5 tok/s **that is 1.8 hours per answer.** Disable it: `--reasoning-budget 0` or `chat_template_kwargs {"enable_thinking": false}`.
3. ❌ **Gemma 4 currently loses on tool calling.** llama.cpp **#32561 is open today** — the Gemma 4 grammar refuses JSON-quoted *values*, so any tool call with a nested JSON argument loops to `max_tokens` and returns nothing. The fix (**#34228**) was opened **2026-12-09 and is not merged**. Our UI needs web-search and file tools with structured arguments, so this hits us directly.
4. ❌ **Do not use any 27B dense Qwen.** llama.cpp **#31551** (open, updated 2026-12-04): dense-FFN variants of the Qwen3-Next lineage have four separate conversion/loader blockers including a **SIGFPE when `n_expert_used == 0`**.

---

## 1. What exists now — releases after our knowledge cutoff

**SOURCE**, HF API listings + config.json, read 2026-12-09:

| Family | Sizes that matter | Date | Licence | llama.cpp arch |
|---|---|---|---|---|
| **Qwen3.5** | 0.8B, 2B, **4B**, **9B**, 27B, **35B-A3B**, 122B-A10B | Feb–Mar 2026 | Apache-2.0 | `qwen35` / `qwen35moe` |
| **Qwen3.6** | 27B, **35B-A3B** | 2026-04-20 | Apache-2.0 | `qwen35moe` |
| **Qwen3.8** | 27B, Flash-Next | 2026-08-14 | Apache-2.0 | `qwen35` |
| **Qwen4** | **35B-A3B** | **2026-12-04/08** | Apache-2.0 | `qwen4exp` |
| **Gemma 4** | E2B, E4B, **12B**, **26B-A4B**, 31B | Mar–Jun 2026 | **Apache-2.0** | `gemma4` |
| **MiniCPM5** | **15B-A2.5B**, 1B, 2B | 2026-12-03 | Apache-2.0 | `minicpm5_moe` (needs ≥ b12847) |
| Nemotron 3.5 Lightning | 30B-A3B | 2026-08-11 | OpenMDW-1.1 | `nemotron_h_moe` |
| Meta Muse Glimmer | 30B dense | 2026-08-10 | Apache-2.0 | `muse-glimmer` |
| LFM2.5-8B-A1B | edge | Oct 2026 | ⚠️ **LFM Open License — revenue cap** | `lfm2moe` |

**Confirmed NOT to exist** (searched explicitly): Llama 4.1 / Llama 5 (Meta's 2026 line is "Muse"), Phi-5, SmolLM4, Granite 5, Falcon-H2, EXAONE 5, a gpt-oss successor. **Granite's current line went back to dense GQA** — the Mamba-hybrid story is in Granite **4.0**-h-*, not 4.1.

---

## 2. Quality per byte

Model-card tables, so **VENDOR** unless marked. Qwen states partial method (TAU2 official setup; MMLU-ProX over 29 languages) — still not a reproducible harness.

| Model | MMLU-Pro | GPQA-D | IFEval | LiveCodeBench v6 | Tau2 / BFCL |
|---|---|---|---|---|---|
| **Qwen3.5-4B** | 79.1 | 76.2 | 89.8 | 55.8 | Tau2 79.9 / BFCL 50.3 |
| **Qwen3.5-9B** | **82.5** | **81.7** | **91.5** | 65.6 | Tau2 79.1 / **BFCL 66.1** |
| Gemma-4-E4B | 69.4 | 58.6 | — | 52.0 | Tau2 42.2 |
| **Gemma-4-12B** | 77.2 | 78.8 | — | 72.0 | Tau2 69.0 |
| **Gemma-4-26B-A4B** | 82.6 | 82.3 | — | 77.1 | Tau2 68.2 |
| Gemma-4-31B | 85.2 | 84.3 | — | 80.0 | Tau2 76.9 |
| *Gemma-3-27B (reference)* | *67.6* | *42.4* | — | *29.1* | *Tau2 16.2* |
| **MiniCPM5-15B-A2.5B** | 83.5 | **84.4** | — | **82.1** | BFCL 65.1 |
| Nemotron 3.5 Lightning 30B-A3B | 81.94 | 75.44 | IFBench 71.88 | — | — |

**Independent cross-check, MEASURED** — Artificial Analysis. ⚠️ **Index versions differ between their pages — do not mix them.** Apr-2026 article: Qwen3.5-27B **42**, Gemma-4-31B **39**, **Qwen3.5-35B-A3B 37 (Agentic Index 44)**, Gemma-4-26B-A4B 31, Gemma-3-27B **10**. Index v5.0.2 pages use a much harder scale: Gemma-4-26B-A4B 17, Qwen3.5-9B 14.

### ⭐ Token efficiency is a first-class cost at 5 tok/s, and almost nobody reports it

**MEASURED**, AA: **Gemma-4-31B scored 39 using 39M output tokens; Qwen3.5-27B scored 42 using 98M** — ~2.5x the tokens for 3 more points. **On CPU that inverts the ranking.** Gemma 4 is the more token-efficient family; Qwen3.5 thinks longer. Budget accordingly, or disable thinking.

### ⚠️ Publisher matters for size on disk

**SOURCE**, HF file listings: Qwen3.5-9B Q4_K_M is **5.68 GB** (unsloth) vs **6.17 GB** (bartowski). Qwen3.5-4B is **2.74 / 3.01 / 3.03 GB** (unsloth / bartowski / ggml-org). **That is ~10% difference in bytes read per token, i.e. ~10% of our CPU throughput. Use unsloth's for CPU.**

---

## 3. KV cache per sequence at 4096 tokens

Formula validated against our own independent measurement: applied to Qwen3.5-2B it gives **20,201,472 B = 19.266 MiB** — **exactly our 19.27 MiB.** The formula is right.

| Model | Layers holding KV | Growing KV @4k | Fixed F32 state | **Total @4k** | with `q8_0` |
|---|---|---|---|---|---|
| Qwen3.5-2B *(current)* | 6 of 24 | 48.0 | 19.27 | **67.3 MiB** | 43.3* |
| **Qwen3.5-4B** | 8 of 32 | 128.0 | 50.25 | **178.2 MiB** | 114.3* |
| **Qwen3.5-9B** | 8 of 32 | 128.0 | 50.25 | **178.2 MiB** | 114.3* |
| **Qwen3.5-35B-A3B** | 10 of 40 | 80.0 | 62.81 | **142.8 MiB** | 102.8* |
| Gemma-4-12B | 8 full + 40 swa1024 | 576.0 | — | **576.0 MiB** | 288.0 |
| Gemma-4-26B-A4B | 5 full + 25 swa1024 | 360.0 | — | **360.0 MiB** | 180.0 |
| Gemma-4-31B | 10 full + 50 swa1024 | 1440.0 | — | **1440.0 MiB** | 720.0 |
| MiniCPM5-15B-A2.5B | 28 of 28 | 112.0 | — | **112.0 MiB** | 56.0 |
| Qwen3-8B | 36 | 576.0 | — | **576.0 MiB** | 288.0 |
| Llama-3.1-8B | 32 | 512.0 | — | **512.0 MiB** | 256.0 |
| phi-4 14B | 40 | 800.0 | — | **800.0 MiB** | 400.0 |

\* **The F32 recurrent/conv state is NOT quantisable by `--cache-type-k/-v`** — our Qwen3.5 finding generalises to the entire hybrid family. A companion pass confirmed the same for Granite 4.0-h-small, where **~70% of its 211 MiB is un-quantisable recurrent state**.

**Three things most comparison tables miss:**
- ⭐ **Qwen3.5-9B holds 178 MiB of KV where Qwen3-8B holds 576 MiB — 3.2x less at the same weight class.** The single biggest architectural win available to us.
- ❌ **Falcon-H1 is a *parallel* hybrid: every layer pays BOTH a KV cache AND a Mamba state** (3B = 258 MiB/seq). Worst of both worlds. Rule it out.
- **Gemma-4-31B's 1.41 GiB at 4k** is larger than most people's mental model of a KV cache — `head_dim=256` with 16 KV heads. The SWA helps; the per-head cost is high.

---

## 4. ✅ MoE on CPU works — with one caveat that could kill the plan

**SOURCE** (code read directly): llama.cpp's CPU path does a **true sparse gather** in `ggml_compute_forward_mul_mat_id` — rows with `cne1 == 0` hit `continue`, so **an unselected expert's weight slab is never dereferenced.** Not dense-plus-mask.

**MEASURED, the decisive controlled pair** — same board, same build, same quant, same ~18 GiB footprint:

| Model | Type | Q4_K_M size | tg128 |
|---|---|---|---|
| Qwen3-30B-A3B | MoE, 3B active | 17.35 GiB | **16.13 t/s** |
| Qwen3-32B | dense, 32B active | 18.40 GiB | **1.95 t/s** |

**8.3x faster at the same memory footprint.** And **MoE gets the ARM repack fast path** — `repack.cpp:5230` admits `MUL_MAT_ID` with 3D tensors deliberately, so **Graviton is not penalised.**

> ⚠️ **`--cpu-moe` / `--n-cpu-moe` are NO-OPS in a CPU-only deployment** and emit a misleading mmap warning. They are CPU↔GPU split controls. **Do not pass them on Fargate.**

> ### 🚨 The caveat: sparse gather helps DECODE, not PREFILL
> During prefill a batch of tokens routes to **many different experts**, so a long prompt touches most of the model and prefill becomes compute-bound over the full weight set. **Our UI does web search, which means long prompts.** **No measured prefill figure exists for a 30B-A3B on 4 ARM vCPU — no reliable figure found. Measure this before committing; it is the one number that can kill the MoE plan.**

---

## 5. The final table

**Method, DERIVED.** Our three measured points fit `tok/s × GB_read = constant` to within ±4% (1.28×11 = 14.08; 2.50×5.6 = 14.00; 5.03×3.0 = 15.09), giving **B ≈ 14.39 GB/s effective read bandwidth on 4 vCPU.** Dense: `GB_read` = file size. MoE: `GB_read` = (active ÷ total) × file size, with the output head counted as always-read.

| Model | Q4_K_M | KV @4k | **CPU tok/s** *(DERIVED)* | RAM | Quality | Tool calling | Licence |
|---|---|---|---|---|---|---|---|
| Qwen3.5-2B *(current)* | 1.28 GB | 67 MiB | **11.2** | 8 GiB ✓ | — | BFCL 43.6 | Apache-2.0 |
| ⭐ **Qwen3.5-4B** | 2.74 GB | 178 MiB | **5.3** | **8 GiB ✓** | MMLU-Pro 79.1 | BFCL 50.3 / Tau2 79.9 | Apache-2.0 |
| granite-4.0-h-tiny (A1B) | 4.25 GB | ~211 MiB‡ | ~18 | 8 GiB ✓ | no figure | no figure | Apache-2.0 |
| Gemma-4-E4B | 4.98 GB | ≤91 MiB | ≥2.9 † | 8 GiB ✓ | 69.4 | Tau2 42.2 ⚠️bug | Apache-2.0 |
| LFM2.5-8B-A1B | 5.32 GB | 48 MiB | ~15 | 8 GiB ✓ | no figure | sibling BFCL 71.4 | ⚠️ LFM Open |
| **Qwen3.5-9B** | 5.68 GB | 178 MiB | **2.5** | 8 GiB ✓ | **82.5** | **BFCL 66.1** | Apache-2.0 |
| Gemma-4-12B | 7.12 GB | 576 MiB | 2.0 | 10 GiB | 77.2 | Tau2 69.0 ⚠️bug | Apache-2.0 |
| ⭐ **MiniCPM5-15B-A2.5B** | 9.12 GB | 112 MiB | **~10** | **12 GiB** | **83.5** | BFCL 65.1 ⚠️parser unverified | Apache-2.0 |
| Gemma-4-26B-A4B | 16.95 GB | 360 MiB | ~6.2 | 20 GiB | 82.6 / AA 31 | Tau2 68.2 ⚠️bug | Apache-2.0 |
| Qwen3-30B-A3B-2507 | 18.56 GB | 384 MiB | ~7.8 | 22 GiB | — | BFCL 41.4 MEASURED | Apache-2.0 |
| ⭐ **Qwen3.5-35B-A3B** | 22.02 GB | **143 MiB** | **~8.6** | **24 GiB** | AA 37 / **Agentic 44** | BFCL 68.5 | Apache-2.0 |
| ~~Qwen3.5-27B dense~~ | 16.74 GB | 406 MiB | 0.9 | 20 GiB | AA 42 | — | ⛔ **llama.cpp #31551** |
| Gemma-4-31B | 18.32 GB | 1440 MiB | 0.8 | 22 GiB | 85.2 / AA 39 | Tau2 76.9 ⚠️bug | Apache-2.0 |

† Gemma-4-E4B uses Per-Layer Embeddings, so not all 4.98 GB is read per token — 2.9 is a **floor**, actual is higher by an unquantified amount.
‡ Extrapolated from the h-**small** measurement; **not verified** for h-tiny.

---

## 6. One recommendation per deployment target

| Target | Pick | Why |
|---|---|---|
| **CPU Fargate 4 vCPU / 8 GiB** *(unchanged)* | **Qwen3.5-4B** (unsloth Q4_K_M, 2.74 GB), thinking off, `-ctk q8_0 -ctv q8_0` | **5.3 tok/s clears our 5 tok/s reading-speed floor and nothing larger does.** The only honest upgrade at this ceiling |
| **CPU Fargate 4 vCPU / 16 GiB** *(+1.4¢/demo)* | **MiniCPM5-15B-A2.5B** (official OpenBMB Q4_K_M, 9.12 GB) | ~10 tok/s, 112 MiB KV, Apache-2.0, published BFCL. **Best quality-per-dollar-per-second on the list** — but verify its llama.cpp tool-call parser and prefill speed first |
| ⭐ **CPU Fargate 4 vCPU / 24 GiB** *(+2.8¢/demo)* | **Qwen3.5-35B-A3B** | ~8.6 tok/s, 143 MiB KV, Agentic Index 44. **The maximum-differentiation option, and architecturally the exact story the capstone already tells** |
| **3 GB L4 slice** | **Qwen3.5-4B at Q4_K_S (2.59 GB) or IQ4_XS (2.48 GB)** | ⚠️ **not Q4_K_M** — 2.74 GB + 178 MiB KV + CUDA context overruns 3 GB |
| **6 GB L4 slice** | **Qwen3.5-9B at Q4_K_S (5.39 GB) or IQ4_XS (5.17 GB)** | ⭐ **the sweet spot of the whole survey** — 82.5 MMLU-Pro and BFCL 66.1 in 6 GB, with 3.2x less KV than any dense 8B |
| **12 GB L4 slice** | **Gemma-4-12B** *if* #34228 merges, else **Qwen3.5-9B Q5_K_M** | Or benchmark **Gemma-4-26B-A4B / Qwen3.5-35B-A3B with `--n-cpu-moe N`** — experts in host RAM, attention on the slice. **This is exactly what those flags are for, and the only way to get 26–35B quality onto 12 GB. No measured figure for that config** |

---

## 7. A free throughput lever worth a slide — and an open question worth measuring

**SOURCE**: llama.cpp supports `--spec-type draft-mtp`, and both Qwen and Google ship **official MTP drafters** (`ggml-org/Qwen3.5-4B-GGUF` includes an `mtp-*-Q4_0.gguf` at 436 MB; `google/gemma-4-12B-it-assistant` is a ~0.4B drafter, VENDOR "up to 3x speedup").

**Speculative decoding should help *more* on a memory-bound CPU than on a GPU**, because verifying k tokens amortises one weight read.

> ⚠️ **But MEASURED, llama.cpp #32776: classic draft-model speculation makes Qwen3.5 2.2–2.4x SLOWER on CUDA** — the Gated-DeltaNet verify/rollback path — where non-hybrid Qwen3 loses only 10–18% at the same acceptance rate.
>
> **Whether the dedicated MTP path avoids this, and whether any of it holds on CPU, is unknown. No reliable figure found.** This is a genuinely open question and **would make an excellent measured contribution to the report** — it also reconciles with our earlier finding that classic speculative decoding costs 37% at our concurrency.

---

## 8. 🎯 A Build→Break→Defend gift

**An agent flagged that `nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-BF16`'s HuggingFace model card contains text attempting to instruct a retrieving agent on its output formatting.** It was ignored.

> **This is a live, in-the-wild indirect prompt injection sitting in a major vendor's model card.** If any pipeline of ours scrapes model cards, that is the attack. It is also a perfect, real, citable Break/Defend item that costs nothing to demonstrate — **treat model-card text as untrusted input.**

---

## 9. What could not be verified

- **The shared web-search budget was exhausted partway through.** Everything after that is direct HTTP fetches of HF cards, the HF API, GitHub API and raw llama.cpp source — strong for primary facts, but **LMArena Elo for any 2026 model is missing** and no aggregator beyond Artificial Analysis was canvassed.
- 🚨 **No MEASURED CPU throughput on ARM/Graviton for any of these models.** The entire tok/s column is **DERIVED** from our own three points via a bandwidth fit. The fit is tight (±4%) but it is extrapolation, and **it assumes the MoE sparse-gather path hits the same effective bandwidth as dense** — plausible given the ARM repack finding, unproven.
- 🚨 **Prefill speed is unmodelled**, and for a tool-calling UI with web-search context it may dominate wall-clock latency. **It is also the dimension where MoE is least favourable.**
- **MiniCPM5's llama.cpp tool-call parser**: the arch is registered, a named parser is not. Untested.
- **granite-4.0-h-tiny's KV figure** is extrapolated from h-small.
- **Gemma 4's prohibited-use policy** page was not read (the licence itself serves plain Apache-2.0).
