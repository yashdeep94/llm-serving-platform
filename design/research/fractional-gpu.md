# AWS fractional GPU (`g6f` / `gr6f`) — does a 1/8 L4 slice help us?

Researched 2026-12-09. Labels: **SOURCE** = primary vendor doc or vendor source code · **MEASURED** = benchmark with hardware stated · **VENDOR** = claim with no method · **COMMUNITY** = user report · **DERIVED** = arithmetic from labelled inputs.

---

## Bottom line

1. **`g6f` is real, `gr6f` is real, five sizes, confirmed from AWS's own spec page.** But the real framebuffer is **2.79 / 5.59 / 11.18 GiB**, not the 3/6/12 GB in the marketing copy — a ~7% shortfall that matters on the 1/8 slice.
2. **The mechanism is NVIDIA vGPU time-slicing** — not MIG, not MPS, not anything AWS-specific. Proven from AWS's own AMI source code.
3. **The memory-bandwidth question is answered: a slice gets the FULL 300 GB/s while it is scheduled, and 0% while it is not.** Not 1/8 of bandwidth continuously. So the "37.5 GB/s" fear is the **worst case, not the only case**.
4. 🚨 **But the decisive fact is one AWS does not publish: which vGPU scheduler they configure.** Best-effort → ~73 tok/s. Fixed-share → **~9 tok/s, which is *below* our 11 tok/s CPU baseline at 1.5x the price.** That is an **8x spread**, decided by an undocumented AWS setting, modulated by seven neighbours we cannot see.
5. ❌ **Recommendation: do not use g6f for the 17 Dec demo.** Every option costs under $1. **g6.xlarge — a whole L4 — eliminates the noisy-neighbour variable entirely for 28 cents more.**
6. ✅ **g6f is excellent *report* material as an analysed-and-rejected option.** Four findings here are things most teams will not have.

---

## 🚨 0. Correction to our own cost baseline

**Our CPU baseline figure was the x86 rate. The design is ARM64, which is 20% cheaper.**

**SOURCE**, AWS Fargate pricing: Linux/ARM is $0.032384/vCPU-hr + $0.003556/GB-hr (exactly 0.8x the x86 $0.04048 / $0.004445).

| | 4 vCPU / 8 GiB |
|---|---|
| ~~Fargate x86~~ *(what we were quoting)* | ~~$0.1975/hr~~ |
| ✅ **Fargate ARM64** *(what we are actually building)* | **$0.1580/hr** |

**Every GPU multiplier in this folder was therefore understated by 25%:**

| Instance | $/hr | ~~vs x86~~ | ✅ **vs ARM baseline** | $/30-min demo |
|---|---|---|---|---|
| **Fargate 4 vCPU/8 GiB ARM64** | **$0.1580** | — | **1.00x** | **$0.079** |
| g6f.large — 1/8 L4, 2 vCPU | $0.2020 | ~~1.02x~~ | **1.28x** | $0.101 |
| **g6f.xlarge — 1/8 L4, 4 vCPU** | **$0.2375** | ~~1.20x~~ | **1.50x** | $0.119 |
| g6f.2xlarge — 1/4 L4 | $0.4750 | ~~2.41x~~ | **3.01x** | $0.237 |
| g6f.4xlarge — 1/2 L4 | $0.9500 | ~~4.81x~~ | **6.01x** | $0.475 |
| gr6f.4xlarge — 1/2 L4, 128 GiB RAM | $1.0660 | — | 6.75x | $0.533 |
| **g6.xlarge — full L4, 24 GiB** | **$0.8048** | ~~4.08x~~ | **5.09x** | **$0.402** |
| g5.xlarge — full A10G | $1.0060 | — | 6.37x | $0.503 |

⚠️ Prices are **COMMUNITY** (instances.vantage.sh, 2026-12-09) — AWS's pricing page is JS-rendered and the table is not in the page text. **Worth 60 seconds in the console before this goes in the report.**

> **Two DERIVED observations worth keeping.** AWS prices the fraction **honestly and roughly linearly** — g6f.4xlarge ($0.95, half L4) vs g6.4xlarge ($1.3232, full L4) at identical CPU is a 28% saving for half the GPU. There is no gouging premium. The *cheapness* of g6f.xlarge comes from pairing a small CPU with a small slice.
>
> **g6f spot discounts are 48–67%, three to five times deeper than g6/g5 spot at 13–24%** — g6f is new and under-subscribed. **g6f.xlarge on spot at $0.104/hr is about two-thirds the price of our CPU Fargate baseline.** If the scheduler question ever resolves favourably, that is the genuinely interesting cell in this table.

---

## 1. The family — confirmed spec table

**SOURCE**, AWS *Specifications for accelerated computing instances*:

| Instance | GPU | **GPU memory (actual)** | AWS marketing | vCPU | RAM | Local NVMe |
|---|---|---|---|---|---|---|
| g6f.large | 0.125 × L4 | **2.79 GiB** | 3 GB | 2 | 8 GiB | 1×100 GB |
| g6f.xlarge | 0.125 × L4 | **2.79 GiB** | 3 GB | 4 | 16 GiB | 1×100 GB |
| g6f.2xlarge | 0.25 × L4 | **5.59 GiB** | 6 GB | 8 | 32 GiB | 1×200 GB |
| g6f.4xlarge | 0.5 × L4 | **11.18 GiB** | 12 GB | 16 | 64 GiB | 1×450 GB |
| gr6f.4xlarge | 0.5 × L4 | **11.18 GiB** | 12 GB | 16 | **128 GiB** | 1×450 GB |

All Nitro v4, **x86_64 only** (AMD EPYC 7R13), Linux and Windows.

**Fractional variants of other GPUs? No.** Exactly two fractional families exist, G6f and Gr6f. No g5f, no g6ef. G7/G7e are full-GPU Blackwell families with no fractional variant.

**13 regions**, GA 2025-07-29, expanded Nov 2025. us-east-1 included. On-Demand, Spot and Savings Plans all available.

---

## 2. ⭐ The mechanism, and the bandwidth answer

### It is NVIDIA vGPU time-slicing — proven, not guessed

Four independent **SOURCE** links in a chain:

1. **The L4 cannot do MIG.** NVIDIA's MIG supported-products list covers Blackwell, Hopper and Ampere only. **Ada Lovelace has no MIG.**
2. **AWS mandates the GRID (vGPU) driver and forbids the Tesla driver.** In AWS's driver-by-instance-type table, **G6f and Gr6f are the only rows in the entire table with "Tesla driver: No."**
3. **The fractions are exactly NVIDIA's published L4 Q-series profiles** — L4-3Q (3072 MB, max 8/GPU), L4-6Q (6144 MB, max 4), L4-12Q (12288 MB, max 2).
4. **AWS's own EKS AMI source hardcodes the PCI subdevice tuples and names the profiles in comments:**
   ```bash
   readonly GRID_REQUIRED_SUBDEVICES=(
     "27b8:1733" # L4:L4-3Q
     "27b8:1735" # L4:L4-6Q
     "27b8:1737" # L4:L4-12Q
   )
   ```
   An ECS AMI PR independently confirms `27b8:1733` on a real g6f.large (2026-11-17).

> **AWS never uses the words "vGPU", "time-slicing" or "MIG" anywhere.** The inference is forced, but it is an inference — say so.

### How time-slicing behaves — SOURCE, NVIDIA

> *"When multiple VMs access the vGPUs on a single GPU, the GPU performs the work for each VM **serially**."*
> *"**While processes are running on a vGPU, the vGPU has exclusive use of the GPU's engines.**"*

Strict round-robin, **2 ms default time slice** at ≤8 vGPUs/GPU, 480 Hz scheduling frequency.

### ⭐ Direct answer to the bandwidth question

**A 1/8 slice does NOT get 1/8 of the memory bandwidth. It gets 100% of the 300 GB/s while scheduled and 0% while not.** Average bandwidth = (share of wall clock) × 300 GB/s.

**MEASURED proxy** — Colfax Research, NVIDIA A30 (933 GB/s), same card both modes, four A30-6C time-sliced vGPUs vs four MIG-backed:

| Per-vGPU | Time-sliced, **idle neighbours** | Time-sliced, **4-way load** | MIG-backed |
|---|---|---|---|
| Memory bandwidth | **786 GB/s — 84% of the whole card** | **160 GB/s (~1/N)** | 196 GB/s flat |
| Large TF32 GEMM | 68,800 GFLOP/s | 14,500 | 16,000 flat |

Aggregate under load ~640 GB/s time-sliced vs ~784 MIG → **~18% context-switch tax** (DERIVED).

⚠️ **Caveats to state:** A30 not L4; microbenchmark not LLM decode; one measurement per cell; ~750 days old.

> **A second-order effect worth a line (DERIVED, reasoning not measurement):** the L4-3Q time slice is **2 ms**, while one decode step on Qwen3.5-2B at ~73 tok/s takes **~13.7 ms**. **A single decode step therefore spans ~7 preemptions**, each flushing L2 against another tenant. The effective share under contention should be *worse* than the nominal fraction, not equal to it.

### 🚨 3. The question AWS does not answer — and it decides everything

NVIDIA defines three schedulers. On a 1/8 slice they produce wildly different outcomes:

| Policy | Behaviour when neighbours are idle | Our 1/8 slice |
|---|---|---|
| **Best effort** (NVIDIA's default) | *"During idle periods, the scheduler maximizes resource utilization"* | **Can exceed 1/8 — approaches a full L4 if alone → ~73 tok/s** |
| **Equal share** | *"1/N of available GPU cycles, where N is the number of vGPUs **running**"* | 1/N of *running* vGPUs |
| **Fixed share** | *"the remaining 1/3rd remains unallocated"* — hard cap even when neighbours are idle | 🚨 **12.5% always → ~9 tok/s DERIVED** |

> ### **~9 tok/s is BELOW our 11 tok/s CPU Fargate baseline — at 1.5x the price.**
> An **8x performance spread**, decided by an AWS configuration choice they do not document, modulated by seven neighbours we cannot observe, on a fixed demo slot on 17 December.

**What AWS actually says**, the one sentence describing the mechanism (ECS developer guide):
> *"G6f instances provide hardware-partitioned fractions of an NVIDIA L4 GPU, where each instance exposes a fixed GPU slice (1/8, 1/4, or 1/2) with **dedicated GPU memory and compute**."*

**"Dedicated GPU memory" is true** — the framebuffer is genuinely hardware-partitioned. **"Dedicated compute" is at best a statement about scheduling shares and at worst misleading** — the SMs are not spatially divided, they are time-multiplexed serially. **That is a legitimate, well-evidenced critique of a vendor claim, and exactly what a capstone should surface.**

### 🔴 AWS publishes none of this

Searched the GA announcement, the regional expansion, the G6/G6f instance pages, the EC2 user guide, the ECS GPU docs, the AppStream fractional-GPU announcement, the WorkSpaces blog, and NVIDIA's vGPU 19.0 post:

1. **Which vGPU scheduler is configured** — nothing.
2. **Whether AWS co-locates different customers on one physical L4**, or how many neighbours to expect — nothing.
3. **Any QoS guarantee or noisy-neighbour statement for g6f** — nothing.
4. **Any LLM throughput benchmark on any g6f size, by anyone, with any engine** — six search strategies, zero results.

### 🚨 And we cannot measure our way out of it on the instance

**SOURCE**, NVIDIA bug 4041169 (status Open, updated 2026-04-28): *"CUDA profilers cannot gather hardware metrics on NVIDIA vGPU."* CUPTI's Event and Metric APIs are unsupported; profiling must be enabled per-VM by the **hypervisor administrator** — which on EC2 is AWS, not us. Nsight Compute device metrics likewise.

> **On g6f we would get end-to-end tok/s and nothing else — no `dram__throughput`, no occupancy, no SM utilisation.** For a capstone whose entire premise is *measured* capacity engineering, **that is close to disqualifying.**

### ⭐ The 20-minute experiment that would settle it

```
llama-bench -m Qwen3.5-2B-Q4_K_M.gguf -ngl 99 -p 512 -n 128
```
Run it on **g6f.xlarge** and on **g6.xlarge** back to back and compare tg128. Also run `nvidia-smi vgpu -q` and look for the scheduler policy field.

- g6f ≥ 50% of g6 → best-effort with quiet neighbours
- g6f ≈ 12% of g6 → fixed share

**This measurement does not exist anywhere in public. It would be the most original number in the report.**

---

## 4. ECS support — yes, with version floors and real gotchas

**Fractional scheduling is fully documented. SOURCE:**

```json
"resourceRequirements": [{ "type": "GPU", "value": "0.25" }]
```

| GPU value | Fraction | Instance types |
|---|---|---|
| 0.125 | 1/8 | g6f.large, g6f.xlarge |
| 0.25 | 1/4 | g6f.2xlarge |
| 0.5 | 1/2 | g6f.4xlarge, gr6f.4xlarge |

Only **one container per task** may request a fractional GPU. G6f and full-GPU instances can share one capacity provider. Works on **ECS on EC2 and ECS Managed Instances**; **Fargate and ECS Anywhere do not support it.**

**Can two tasks share one physical GPU on g6f? No — and we don't need them to.** ECS's managed GPU-sharing uses **NVIDIA MPS**, whose supported list is *"G4dn, G5, G6, G6e, G7, G7e, P3, P4d, P5…"* — **G6f is absent**. MPS partitions a *whole* GPU inside one guest; g6f partitions *below* the guest. Each g6f instance already owns exactly one vGPU.

### ✅ The GPU-optimized AMI does ship GRID — correcting a widely-repeated claim

Despite the ECS user guide never saying "GRID", the ECS AL2023 GPU AMI stages a GRID driver and auto-selects it at boot by PCI subdevice ID. Verified in AWS source: PR #564 added `archive-grid-kmod()` *"For instances like G6f that require GRID drivers"*; PR #823 tested on real hardware showing `g6f.large (27b8:1733) → flavor: grid`.

### 🚨 Two hard version floors

| AMI | Why |
|---|---|
| **≥ 20251027** | First ECS AL2023 GPU AMI supporting g6f at all |
| **≥ 20260323** | PR #653 — earlier AMIs **lack `nvidia-gridd`**, so *"all CUDA operations fail after a 24-hour unlicensed grace period"* with `CUDA error: device doesn't have valid Grid license`. A 30-min demo survives the grace period; **a multi-day soak test does not — and that is exactly what a capacity study is** |

**20260330** additionally pins GPU clocks to max at boot — relevant to benchmark reproducibility.

### Other ECS gotchas, all SOURCE

- 🚨 **g6f.large requires `vm.overcommit_memory = 1`** in UserData for GPU-enabled ECS tasks. **The cheapest g6f size is the one that needs a manual fix.**
- Set `ECS_ENABLE_GPU_SUPPORT=true`.
- The agent logs GPU `IntegerValue: 0` on g6f — cosmetic, AWS has acknowledged it. Don't panic at that line.
- **No minimum ECS agent version is published for fractional scheduling.** The MPS floors are a *different feature* and do not transfer. No reliable figure found.
- Manual GRID install pulls from `s3://ec2-linux-nvidia-drivers` and needs **AmazonS3ReadOnlyAccess** on the instance role — a private subnet needs an S3 gateway endpoint or NAT.

**EKS:** the accelerated-AMI table lists g6f and gr6f for AL2023 x86_64 NVIDIA and Bottlerocket. ⚠️ **Unverified:** how the NVIDIA device plugin advertises a g6f partition. Reasoned inference — the guest sees one PCI vGPU device, so it should report `nvidia.com/gpu: 1` with the fraction invisible to the scheduler. **Verify empirically; do not state as fact.**

---

## 5. 🚨 Quota — two codes, not one, and vCPUs not instances

**SOURCE**, AWS EC2 instance quotas:

| Quota | Code | Documented default |
|---|---|---|
| Running **On-Demand** G and VT instances | **L-DB2E81BA** | **0** |
| All **G and VT Spot** Instance Requests | **L-3819A6DF** | **0** |

> 🚨 **These are separate buckets, and the most common self-inflicted failure in community threads is raising one and launching the other. Request both, today, in the region we will demo in.**

**The unit is vCPUs, not instances** — *"On-Demand Instance quotas are managed in terms of the number of virtual central processing units (vCPUs)… regardless of the instance type."* Stopped instances don't count; **unused Capacity Reservations do**.

**A g6f consumes G-quota at full vCPU count — the GPU fraction is irrelevant.** Which produces the one genuinely strong, fully-sourced argument *for* g6f:

> ⭐ **g6f.large gets a GPU for 2 vCPUs of the scarcest quota, vs 4 for g5.xlarge or g6.xlarge — 2x the GPU workers per unit of G quota.** On an 8-vCPU grant that is 4 GPU workers instead of 2.

**Approval time: AWS publishes no SLA.** *"Larger increase requests take time to review, process, approve, and deploy"* and explicitly *"Quota increase requests don't receive priority support."* **No reliable figure found.**

⚠️ The documented default is 0, but AWS also auto-adjusts quotas from usage and Support often grants a nonzero start. **Check `Applied quota value` in the console rather than assuming 0.**

---

## 6. ⭐ What fits — and the hybrid architecture makes VRAM a non-issue

**Our model is not a dense transformer, and that changes this calculation entirely.** From the live config (**SOURCE**, `Qwen/Qwen3.5-2B`): 24 layers of which only **6 are full-attention** (`full_attention_interval: 4`), `num_key_value_heads: 2`, `head_dim: 256`.

**Weights MEASURED** (HTTP content-length): `Qwen3.5-2B-Q4_K_M.gguf` = **1.19 GiB**. *(The `mmproj-F16.gguf` is a further 637 MiB — **text-only serving does not need it. Don't load it.**)*

**KV cache, DERIVED** — only the 6 full-attention layers grow with context:
```
KV/token = 2 (K,V) × 6 layers × 2 kv_heads × 256 head_dim × 2 B = 12,288 B = 12.0 KiB/token
```

> **That is ~9x smaller than a dense 2B's ~112 KiB/token.** The hybrid architecture is doing us an enormous favour.

| | fp16 | q8_0 |
|---|---|---|
| 4k ctx, per sequence | 48.0 MiB | 24.0 MiB |
| **8 sequences @ 4k** | **384 MiB** | 192 MiB |

Plus the **constant** 19.7 MiB/sequence recurrent state → **67.7 MiB per sequence at 4k**.

| Instance | VRAM | after weights + CUDA ctx + compute bufs | sequences @ 4k |
|---|---|---|---|
| g6f.large / xlarge | 2.79 GiB | **~1,035 MiB free** | **~15** |
| g6f.2xlarge | 5.59 GiB | ~3,903 MiB | ~57 |
| g6f.4xlarge | 11.18 GiB | ~9,627 MiB | ~142 |

> ✅ **Our 8 slots at 4k need only ~542 MiB of KV. Qwen3.5-2B fits the 1/8 slice comfortably with ~490 MiB spare. VRAM is NOT the binding constraint on g6f for this model — compute share is.**

**What else fits each tier (DERIVED):**

| Slice | Usable | Verdict |
|---|---|---|
| **3 GB** (2.79 GiB) | ~2.26 GiB | **2B-class Q4_K_M only.** A 4B Q4_K_M (~2.5 GB) does **not** fit. ⚠️ A MEASURED full-L4 run shows llama.cpp holding Gemma 4 E2B Q4_0 in **2,930 MiB — already more than this slice's 2,857 MiB.** The margin is genuinely thin |
| **6 GB** (5.59 GiB) | ~5.1 GiB | **4B Q4_K_M comfortably.** An 8B Q4_K_M (~4.7 GB) leaves ~400 MiB → **~0 usable sequences**. **8B is not viable at 6 GB** |
| **12 GB** (11.18 GiB) | ~10.6 GiB | **8B Q4_K_M with ~10 sequences @ 4k.** Even 14B Q4_K_M fits with ~3 |

> ### 🚨 A sharp warning if anyone suggests vLLM instead
> In the same MEASURED full-L4 run, **vLLM reserved 18,228 MiB and SGLang 18,345 MiB for the *same 2B model*** because of default KV pre-allocation. **Neither fits on any g6f size at default settings.** llama.cpp's 2,930 MiB is the only one in the right ballpark. **Our engine choice, made for CPU reasons, turns out to be the right one for fractional GPUs too.** Worth saying in the report.

---

## 7. Cold start and the final comparison

GPU cold start is covered in full by the companion pass (see `cold-start-fargate.md` for the CPU baseline): **~2–4 min** for llama.cpp CUDA on ECS/EC2, **image pull dominates** at ~33 MB/s decompression-bound, **SOCI is Fargate-only**, and **ECS Managed Instances forbids custom AMIs**. Against our measured 45–85 s Fargate CPU baseline that is **2–5x worse**, almost entirely the multi-GB CUDA image.

Two additions:
- **Model load is not the problem** — 1.19 GiB on a 100 GB local NVMe is seconds.
- **A warm instance is the only real fix, and it changes the cost model qualitatively.** Holding a g6.xlarge warm for a 2-hour rehearsal-plus-demo block is **$1.61 total** — still trivial. **For this capstone "just leave it running" is the correct engineering answer**, and cold start belongs in the report as a scaling consideration, not a demo-day constraint.

### SageMaker, settled

- **Serverless Inference: GPU explicitly excluded.** *"Some of the features … are not supported for Serverless Inference, **including GPUs**."* Max 6 GB RAM, <60 s timeout. ❌ **Dead on arrival.**
- **Asynchronous: GPU yes, scale-to-zero yes, but no token streaming** — results go to S3 with an SNS notification. ❌
- **Real-time: GPU + streaming both work**, but ~1.5x EC2 price, AWS's feature matrix leaves scale-to-zero blank, and `ml.g6f.*` pricing could not be confirmed from any AWS page.

### The decision table for 17 Dec

| Path | $/hr | **$/demo** | Risk |
|---|---|---|---|
| ✅ **Fargate CPU ARM64** *(current)* | $0.1580 | **$0.079** | **Lowest.** Known 11 tok/s, already working |
| ⚠️ g6f.xlarge | $0.2375 | $0.119 | **High — unknown 9–73 tok/s** |
| ⚠️ g6f.2xlarge | $0.4750 | $0.237 | Medium-high |
| ✅ **g6.xlarge — full L4** | $0.8048 | **$0.402** | **Low. No neighbours. Our 73 tok/s reference applies directly** |

> ### Recommendation
> **g6f.xlarge saves 28 cents over a whole L4.** In exchange we accept a **9–73 tok/s** range governed by an undocumented AWS setting and seven invisible neighbours, **on a GPU where CUDA profiling is disabled so we cannot diagnose it live.** At demo scale, 28 cents does not buy that risk.
>
> **If we go GPU at all: g6.xlarge. If we stay CPU: nothing here changes that decision, and the $0.079/demo baseline is 5x cheaper still.**

---

## 8. 🚨 One more finding, and it hurts on any platform

**llama.cpp open bug #32316: `--cache-reuse` is silently disabled for Qwen3.5**, because the IMROPE RoPE variant makes `get_can_shift()` return false when `n_pos_per_embd() > 1`. Reported metrics: `prompt_tokens_cached_total = 0` against a 94% hit rate on a non-IMROPE control.

> **Every follow-up turn in a multi-turn conversation re-prefills the entire conversation from scratch.** Reported on Metal, but the cause is architecture-level and platform-independent.
>
> **This is a prefill-cost multiplier in exactly the demo we plan to give**, it compounds with the web-search prefill budget in `agent-tooling.md` §2.6, and on a time-sliced GPU it would hurt most of all — prefill is compute-bound, which is precisely where time-slicing is weakest. **Verify on our stack before building the multi-turn demo around cached prompts.**

---

## Operational gotchas, consolidated

| # | Gotcha | Label |
|---|---|---|
| 1 | **G6f/Gr6f are the only EC2 instances where the Tesla driver is "No".** GRID only — a stock datacenter-driver AMI will not work | SOURCE |
| 2 | **Use ECS AL2023 GPU AMI ≥ 20260323** — earlier ones lack `nvidia-gridd` and **all CUDA fails after a 24-hour grace period** | SOURCE |
| 3 | **g6f.large needs `vm.overcommit_memory = 1`** in UserData | SOURCE |
| 4 | **CUDA profiling is unavailable on vGPU** and only AWS can enable it. End-to-end tok/s is all we get | SOURCE |
| 5 | **G quota defaults to 0 vCPUs for BOTH On-Demand and Spot — separate buckets — and AWS publishes no approval SLA** | SOURCE |
| 6 | GRID install needs **AmazonS3ReadOnlyAccess**; a private subnet needs an S3 gateway endpoint | SOURCE |
| 7 | **`nvidia-smi` on g6f reports only our own slice** — we cannot see whether we have neighbours | SOURCE |
| 8 | **llama.cpp #32316 — `--cache-reuse` silently off for Qwen3.5**, so every follow-up turn re-prefills everything | SOURCE |
| 9 | **vLLM/SGLang reserve ~18 GB for a 2B by default** — neither fits any g6f size | MEASURED |
