# Research — The inference engine axis

**What this file answers:** *which serving engine, and does a different one unlock more
simultaneous users?* Researched 2026-12-09 by seven parallel agents reading primary sources —
engine source trees, official docs, vendor papers, GitHub APIs. Every claim below carries a label:

- **SOURCE** — read from the project's own source code or an official pricing/API feed
- **MEASURED** — a published benchmark with hardware and settings stated
- **VENDOR** — the vendor's own marketing or docs, no independent check
- **COMMUNITY** — forum/blog, methodology unverified
- **DERIVED** — our arithmetic, inputs shown

> **The headline, stated up front:** on 4 vCPU the engine choice is **not** the lever. The engine
> changes aggregate throughput by tens of percent. The three things that change it by multiples are
> **the hardware ISA path** (i8mm/MMLA present or not, ~2x), **output token budget** (linear), and
> **CPU vs GPU** (~40x per token). We kept llama.cpp *for the CPU design*, and spend the slide on the other three. ⚠️ The project then moved to a GPU on 2026-12-11 and ships **vLLM** — the fourth factor above is the one that decided it.

---

## 1. The CPU field — who is actually alive in December 2026

| Engine | Maintained? | OpenAI-compatible server | Continuous batching | CPU standing | Verdict |
|---|---|---|---|---|---|
| **llama.cpp `llama-server`** | **Yes, intensely.** Release `b13101` 2026-12-09, 138,451 stars (SOURCE, GitHub API) | **Yes** — chat/completions, responses, embeddings; SSE | **Yes, `-cb` is on by default** | hand-written CPU kernels, ARM runtime repack, optional AMX | **The baseline, and it holds** |
| **OpenVINO Model Server** | **Yes.** v2026.5.1 released 2026-12-09, ~monthly cadence (SOURCE, GitHub API) | Yes — `/v1/chat/completions`, `/v1/completions`, `/v1/responses`, SSE | **Yes** — paged attention + dynamic split-fuse + prefix caching + eviction | genuine vLLM-class scheduler, Intel-first, auto-detects container CPU limits | **The only real contender** |
| **vLLM CPU** | Yes, v0.35.0 | Yes | Yes | ARM wheels since v0.11.2; **docs list no quantization format as supported on ARM** — FP32/FP16/BF16 only | **Ruled out — no 4-bit CPU path** |
| **ONNX Runtime GenAI** | Yes, v0.20.0 (2026-11-14), 230 commits / 47 authors in 90 days | **No. Zero server files in the tree.** | "Continuous decoding", but paged attention is **CUDA + WebGPU only** | first-class *library* (default pip wheel is CPU), second-class *server* | Ruled out — we'd be writing the HTTP layer |
| **IPEX-LLM** | **ARCHIVED 2026-01-28.** README: *"This project has been identified as having known security issues."* Last stable v2.2.0, 2025-04-07 | only by wrapping vLLM 0.6.6 | inherited | was always Arc/iGPU-first | **Dead** |
| **xFasterTransformer** | **ARCHIVED 2026-09-21.** Last release v2.1.2, 2025-06-17 | only via vLLM's entrypoint | no | the most Xeon-native option there was (*"requires AMX and AVX512"*) | **Dead** |
| **bitnet.cpp** | Semi — last push 2026-07-27, **zero tagged releases**, 42.8k stars | server script exists, no documented API | no | ternary 1.58-bit kernels | **Only runs ternary-*trained* models.** Can't convert ours |
| **T-MAC** | Marginal — last release 2025-05-27 | no, it's a kernel library used *through* llama.cpp | no | LUT-based mixed-precision GEMM | Not a serving stack |
| **llamafile** | Yes, v0.10.7 (2026-12-04) | inherits llama.cpp's | inherits | — | Single-file portability is worthless inside a Docker image |
| **PowerInfer** | Moved to `Tiiny-AI/PowerInfer`, Releases empty | no | no | GPU-offload research project | No |

### The finding worth a slide

> **Intel archived *both* of its CPU LLM stacks in 2026** — IPEX-LLM in January, xFasterTransformer
> in September — and consolidated everything on OpenVINO. That is the strategic reason OVMS is the
> only Intel-branded option left worth evaluating, and it is a one-line observation that shows you
> read the ecosystem rather than a comparison table.

---

## 2. The one verified CPU head-to-head: vLLM vs llama.cpp on ARM

**MEASURED**, [jacar.es](https://jacar.es/en/vllm-cpu-arm64-vs-llama-cpp-benchmark/), tested
2026-09-28. Linux arm64 VM **on Apple silicon** (18 cores, 47 GB, no GPU; bf16 + i8mm + sme, **no
SVE**). **Not a Graviton instance.** Qwen3-1.7B. vLLM 0.30.0 BF16 vs llama.cpp b11146 Q8_0,
256 output tokens each.

| Concurrency | vLLM aggregate | llama.cpp aggregate | vLLM per-request | llama.cpp per-request |
|---|---|---|---|---|
| 1 | 9.9 tok/s | **70.9** | 10.1 | **72.7** |
| 4 | 35.1 | **187.9** | 9.3 | **50.9** |
| 8 | 68.3 | **236.9** | 9.6 | **32.4** |

TTFT (short prompt): llama.cpp 0.11 / 0.39 / 0.78 s vs vLLM 0.53 / 1.93 / 3.74 s.
Long prompt (2,034 tok): 6.6 s vs 14.2 s. Idle memory 7.0 vs 11.4 GiB. Image 1.2 vs 5.19 GB.

> ### ❌ Correction to an earlier version of `../04_decisions.md`
> That file said *"CPU → llama.cpp. Measured ~2.9x faster than vLLM's CPU backend on matched
> hardware."* **The ratio is right in direction but the sourcing was weak and the number is not
> ours.** The defensible statement is the one above, with its caveat attached: this is **BF16 vLLM
> against Q8_0 llama.cpp**, which is not an apples-to-apples quantization comparison. What it
> really shows is that **vLLM CPU on ARM has no competitive quantized path at all** — which is the
> disqualifying fact, not the speed ratio.

---

## 3. OpenVINO Model Server — the contender, examined properly

OVMS is the one engine that could plausibly beat llama.cpp on Intel CPU, because it has a real
scheduler rather than a slot pool. What it ships (all SOURCE, from the repo's own docs on `main`):

- **Continuous batching with paged attention**, via OpenVINO GenAI. `dynamic_split_fuse` defaults
  **true** (DeepSpeed-FastGen style). `max_num_batched_tokens` default 256, `max_num_seqs` 256.
- **Prefix caching**, with a default discrepancy worth noting: graph-level `enable_prefix_caching`
  defaults **false**, CLI `--enable_prefix_caching` documents **true**. Per-request hit reporting in
  `usage.prompt_tokens_details.cached_tokens`.
- **Speculative decoding** with EAGLE3 / DFlash / MTP / Fast-Draft **auto-detected from model
  artifacts** (`--draft_eagle3_mode` is deprecated for exactly that reason).
- **Quantization** via NNCF/optimum-intel: `--weight-format int8` default, int4 available, AWQ +
  scale estimation + data-aware mixed precision all reachable through
  `--extra_quantization_params`. `--kv_cache_precision u8`.
- **New in 2026.5.1: preview GGUF frontend.** You can point OVMS at a GGUF — which makes a genuine
  same-weights A/B against llama-server possible for the first time.
- **It auto-detects container CPU limits.** Verbatim: *"OpenVINO Model Server automatically detects
  the number of CPU cores allocated to a container or Kubernetes pod."* llama.cpp does **not**
  (§5). On Fargate this is a real operational advantage.

### The sentence from Intel's own tuning guide that undercuts our premise

> **SOURCE**, OVMS `docs/performance_tuning.md`: *"On Xeon CPU, use FP16 at high concurrency and
> INT4 at low concurrency as starting points to benchmark, not universal rules."*

Mechanism: AMX natively supports INT8 and BF16 only, so INT4 weights must be upconverted before
reaching the tile units. At high concurrency you are compute-bound and want AMX's native types; at
low concurrency you are bandwidth-bound and want the smaller weights. **Our 8 GiB budget forces
4-bit regardless — so we should present that as a constraint, not as an optimization.**

### Published OVMS-on-Xeon data, and why it doesn't settle anything

- Intel's only throughput dataset is a white paper measured **2024-08-03 on OpenVINO 2024.3**, 7–8B
  models at **INT8**, on **dual-socket 56-core Xeons**, with **no competing stack in the
  comparison**. Representative row: Llama-3-8B at request rate 2 → 707 tok/s aggregate, TPOT 234 ms
  (= 4.3 tok/s per user). At `request-rate inf` its own example shows **mean TTFT 171,999 ms** —
  a three-minute-deep queue, a good cautionary datapoint about what saturation throughput hides.
- **Intel's 2026 public GenAI benchmark page has no Xeon rows at all** — only Core Ultra client
  parts, all at batch size 1. That absence is itself reportable.
- Best 2026 sizing datapoint (MEASURED, Lenovo Press LP2350, 2026-01-12): **Xeon 6787P, 86 cores**,
  OpenVINO INT8, **3B model → 44 concurrent users** inside P90 TTFT ≤ 10 s and P90 TPOT ≤ 130 ms.
  Naively ÷21 for 4 vCPU → **~2 concurrent users** at that SLA. Present as an order-of-magnitude
  ceiling, not a prediction — the baseline there is unoptimized HF FP16, not llama.cpp.

### Verdict on OVMS

**Not for this project, and the reason is honest rather than dismissive.** Three things decide it:

1. **The scheduler sophistication doesn't buy what it buys on a 56-core socket.** On 4 vCPU with a
   2B model we are memory-bandwidth-bound on decode, where paged attention and split-fuse have
   little to work with.
2. **It deletes the course's own vocabulary.** `--parallel N` *is* the Week 3 connection pool. Paged
   attention is not. See `../01_the-brief.md`.
3. **No published head-to-head exists** (§6), so adopting it would be a bet, not a decision.

**But it is the strongest "what we rejected and why" slide in the deck**, because the rejection is
quantified rather than asserted.

---

## 4. The GPU field — if we ever take the GPU path

| | **vLLM** | **SGLang** | **TensorRT-LLM** |
|---|---|---|---|
| Latest stable | **v0.35.0** (2026-12-08) | **v1.0.0** (2026-12-04) | **v1.3.0** (2026-11-20) |
| L4 named supported? | **Yes, explicitly** in the hardware list | only incidentally, in a FlashInfer troubleshooting note | **No** — Ada SKUs listed are L20, L40/L40S |
| sm_89 quantization | AWQ, GPTQ, Marlin, INT8 W8A8, **FP8 W8A8**, bitsandbytes, GGUF | per-tensor FP8 fine; **blockwise FP8 GEMM table excludes sm_89** → Triton fallback | Ada listed on the *stale* matrix, absent from the current one |
| Engine build step | none | none | **none since v1.3.0** — `trtllm-build` removed entirely |

**Correction to a premise we had been carrying:** the **L4 does have FP8 tensor cores** —
NVIDIA's own spec sheet lists *"FP8 Tensor Core: 485 teraFLOPS"* (with sparsity; ~242.5 dense),
24 GB, **300 GB/s**, 72 W. The accurate narrow caveat is that Ada lacks Hopper's TMA/wgmma async
path, so SM90-targeted *blockwise* FP8 kernels fall back — exactly what SGLang's backend table shows.

**The TensorRT-LLM objection is obsolete.** Verbatim from NVIDIA's docs: *"There is no separate
checkpoint-conversion or engine-build step... HuggingFace checkpoints load directly."* It is now
`trtllm-serve <hf_model>`. The remaining risk on L4 is validation coverage, not operability.

**No trustworthy vLLM-vs-SGLang head-to-head exists for a 1–3B model on L4-class hardware.** The one
controlled L4 comparison (arXiv:2611.05991, Llama-3.1-8B, vLLM 0.6.3 vs SGLang 0.4.1) found
SGLang's apparent **64x median-TTFT advantage was mostly a chunked-prefill default**, not an
architecture difference: matching that one setting removed **78% of the capacity gap**. The authors
note vLLM's V1 engine enables chunked prefill by default, removing the confound. **Cite the
methodological finding, never the 64x.**

---

## 5. llama.cpp as it actually is today — flags and defaults that have changed

Read from `master` on 2026-12-09. Several widely-repeated settings are now wrong.

| What people still say | What master actually does |
|---|---|
| `--parallel` defaults to 1 | **defaults to `-1` = auto → 4 slots, and auto also forces `kv_unified = true`** |
| `--ctx-size` is divided across slots | **only with `--no-kv-unified`.** Under unified KV one sequence may use the whole context — new failure mode: several long requests exhaust the shared pool |
| pass `-cb` to enable continuous batching | **it is on by default** |
| use `--mlock` / `--no-mmap` | **both removed**, replaced by `-lm, --load-mode {auto\|none\|mmap\|mlock\|mmap+mlock\|dio}` |
| tune `--defrag-thold` | **gone entirely** — zero matches in `common/arg.cpp` |
| `--keep` protects tokens on overflow | near-inert: **`--context-shift` now defaults to disabled**, so overflow returns `ERROR_TYPE_EXCEED_CONTEXT_SIZE` instead of silently dropping |
| download a `Q4_0_4_4` ARM GGUF | **those file types were removed** (PR #10446, Dec 2024). A plain Q4_0 or Q4_K_M is **repacked in memory at load time** |

**Three traps specific to running it in a container:**

1. **llama.cpp has no cgroup awareness.** `common_cpu_get_num_physical_cores()` reads
   `/sys/devices/system/cpu/*/topology/thread_siblings`; grep for `cgroup`, `quota`, `cpu.max`
   returns **nothing**. Under a CPU *quota* it detects the **host's** core count and massively
   oversubscribes. **Always pass `-t` and `-tb` explicitly.** Same for `--threads-http`, which
   defaults off `hardware_concurrency()`.
2. **ARM feature selection is compile-time, not runtime.** `ggml_cpu_has_dotprod()` etc. are plain
   `#if defined(__ARM_FEATURE_*)` — there is **no HWCAP detection**. A self-built arm64 image
   compiled for baseline `armv8-a` gets **no dotprod and no i8mm kernels on any Graviton**. The
   official `.devops/cpu.Dockerfile` builds with `-DGGML_CPU_ALL_VARIANTS=ON -DGGML_BACKEND_DL=ON`
   and dispatches at runtime, so **use `ghcr.io/ggml-org/llama.cpp:server` at a pinned tag.**
3. **`-cram, --cache-ram` defaults to 8192 MiB.** On an 8 GiB task, set it explicitly (e.g. 512).

**AMX on x86 is compiled out by default** — `GGML_AMX_TILE`, `GGML_AMX_INT8`, `GGML_AMX_BF16` are
all `OFF` in `ggml/CMakeLists.txt`. And there is a lovely detail: `mmq.cpp:2435` dispatches
`M == 1` (single-stream decode) to the **AVX-512-VNNI** path, not AMX tiles. So **the AMX question
and the concurrency question are the same question** — AMX only engages once continuous batching
gives you ≥2 concurrently-decoding sequences.

---

## 6. What nobody has measured — and why that is an opportunity

These are genuine gaps in the public literature, verified by seven agents independently failing to
find them. Each is a short experiment that turns a citation into our own data.

| Gap | The experiment |
|---|---|
| `llama-server --parallel N` throughput on **any** Graviton | `llama-batched-bench` sweep, `-npl 1,2,4,8,16` |
| llama.cpp vs OVMS on **the same GGUF** at 4 vCPU (now possible via OVMS's GGUF preview) | both containers, same prompts, Artillery |
| Measured tok/s for **any** sub-3B model at 4 vCPU on Fargate | `llama-bench -p 512 -n 128 -t 2,4 -r 3` |
| Which **Graviton generation** ECS Fargate ARM64 runs | `cat /proc/cpuinfo` in a task, read the CPU part field: `0xd0c`=N1 (Graviton2), `0xd40`=V1 (G3), `0xd4f`=V2 (G4) |
| Whether AVX-512 / AMX are visible inside a Fargate task | `grep -oE 'avx512[a-z0-9_]*\|amx_[a-z0-9]+' /proc/cpuinfo`, several launches |
| CPU cost of quantized KV cache | `llama-bench -ctk f16,q8_0,q4_0 -ctv f16,q8_0,q4_0 -d 0,1024,4096` |

**The Fargate-generation probe is the highest value per minute of the lot** — see
`model-and-quantization.md` §5 for why it is worth up to 2x.

---

## 7. Decision

> **Keep llama.cpp `llama-server`.** Not by default — by elimination. vLLM CPU has no quantized ARM
> path. ONNX Runtime GenAI has no server. Intel's two CPU stacks are archived. bitnet.cpp needs a
> model we cannot produce. OVMS is the one live alternative and it loses on three stated grounds
> (§3), the first of which is measured.
>
> **The slide is the elimination, not the choice.** Nine engines, one survivor, each rejection with
> a reason that is a fact rather than a preference.

---

## Sources

Engine source trees read directly on 2026-12-09: llama.cpp `master` (`tools/server/*`,
`src/llama-context.cpp`, `ggml/src/ggml-cpu/*`), onnxruntime-genai `main` @ `fb3e24e5`,
OVMS `main` docs. GitHub REST API for maintenance facts.
[vLLM CPU install](https://docs.vllm.ai/en/stable/getting_started/installation/cpu/) ·
[OVMS LLM reference](https://github.com/openvinotoolkit/model_server/blob/main/docs/llm/reference.md) ·
[OVMS performance tuning](https://github.com/openvinotoolkit/model_server/blob/main/docs/performance_tuning.md) ·
[IPEX-LLM archive notice](https://github.com/intel/ipex-llm) ·
[jacar.es ARM vLLM-vs-llama.cpp](https://jacar.es/en/vllm-cpu-arm64-vs-llama-cpp-benchmark/) ·
[Lenovo LP2350, Xeon 6787P + OpenVINO](https://lenovopress.lenovo.com/lp2350-accelerating-multimodal-rag-with-intel-xeon-and-openvino) ·
[arXiv:2611.05991, vLLM vs SGLang on L4](https://arxiv.org/abs/2611.05991) ·
[TensorRT-LLM backend removal](https://nvidia.github.io/TensorRT-LLM/latest/legacy/tensorrt-backend-removal.html) ·
[NVIDIA L4 spec](https://www.nvidia.com/en-us/data-center/l4/)
