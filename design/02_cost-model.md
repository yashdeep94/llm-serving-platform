# 02 — Cost Model

Every costing in one place. Previously scattered across four files.

> **All rates are third-party reports of AWS pricing, gathered 2026-12-09. Re-check against the
> AWS pricing pages before any figure reaches a slide.** Throughput figures are **assumptions**
> except where marked measured — and nothing is measured by us yet.

---

## 1. Unit rates (us-east-1, Linux, on-demand)

| Item | Rate |
|---|---|
| Fargate vCPU | **$0.04048** / vCPU-hr |
| Fargate memory | **$0.004445** / GB-hr |
| Fargate **Graviton/ARM64** | **−20%** |
| Fargate Spot | up to −70% *(interruption mid-demo = disaster; reject)* |
| ALB | **$0.0225** / hr + LCU |
| NAT gateway | **$0.045** / hr + $0.045/GB |
| **S3 gateway endpoint** | **free** |
| **DynamoDB gateway endpoint** | **free** — AWS: *"no additional charge for using gateway endpoints."* S3 and DynamoDB are the only two |
| ECR interface endpoint | ~$0.01 / hr **per AZ** |
| ElastiCache Serverless **Redis** | $0.084/GB-hr, **100 MB minimum** |
| ElastiCache Redis OSS / Memcached | **1 GB minimum ≈ $91/mo — avoid** |
| DynamoDB on-demand | $0.625/M writes, $0.125/M reads, **no floor** |
| WAF | $5/ACL/mo + $1/rule/mo *(prorated hourly)* + $0.60/M requests |
| **g6.xlarge** (L4, 4 vCPU, 16 GiB) | **$0.8048** / hr |
| **g5.xlarge** (A10G, 4 vCPU, 16 GiB) | **$1.0060** / hr |
| **Lambda Managed Instances, GPU** | **EC2 on-demand + 9.75% management fee + $0.20/M requests** |
| **Bedrock Custom Model Import** | per **CMU-minute**, 5-min windows — **$0.05718** and **$0.1433** both quoted, sources conflict. Import free; ~$1.95/unit/month storage |
| Bedrock on-demand *(overflow tier)* | per token, **zero idle cost** |

## 2. Component costs

| Component | $/hr |
|---|---|
| Inference task, 4 vCPU / 8 GiB, **x86** | **$0.1975** |
| Inference task, 4 vCPU / 8 GiB, **ARM64** | **$0.1580** |
| Gateway task, 0.5 vCPU / 1 GiB | $0.0247 |
| ALB × 2 | $0.0450 |
| NAT gateway | $0.0450 |
| ElastiCache Serverless Redis (min) | $0.0084 — **$6.13/mo if left alive** |
| **DynamoDB, one table, all five state jobs** | **$0.010 for the demo, ~$0 idle** |
| DynamoDB as the stream buffer too | +$0.225 for the demo |
| EFS One Zone holding the GGUF weights | **~$0.24/month** |
| WAF, 1 ACL + 2 rules | $0.0096 |
| **UI — SPA served by the gateway** | **$0** (no new infra) |
| UI — SPA on S3 + CloudFront | ~$0 at demo scale; both have free tiers and the bundle is < 1 MB |
| UI — Open WebUI / LibreChat container, 0.5 vCPU / 1 GiB | $0.0247 + its own database |

> ### Finding 1 — the overhead is the story
> **Two ALBs + NAT = $0.090/hr, 29% of the class stack's bill, performing zero inference** —
> nearly **4x** the gateway task they exist to serve.

## 2a. ⭐ Scaling memory is the cheapest lever in the project — added 2026-12-09

Fargate bills vCPU and memory **separately**, and at 4 vCPU it allows **8–30 GiB**. Memory is
**$0.004445/GB-hr** (ARM: $0.003556), so the whole 8→30 GiB range costs less than a third of a
single extra vCPU.

| 4 vCPU, ARM64 | $/hr | **$/30-min demo** | vs 8 GiB | What it unlocks |
|---|---|---|---|---|
| **8 GiB** *(current)* | $0.1580 | **$0.0790** | — | Qwen3.5-2B at 11 tok/s, or **4B at 5.3** |
| 12 GiB | $0.1722 | $0.0861 | **+0.7¢/demo** | **MiniCPM5-15B-A2.5B at ~10 tok/s** |
| 16 GiB | $0.1864 | $0.0932 | +1.4¢/demo | same, with headroom |
| **24 GiB** | **$0.2149** | **$0.1074** | **+2.8¢/demo** | ⭐ **Qwen3.5-35B-A3B at ~8.6 tok/s** |
| 30 GiB | $0.2362 | $0.1181 | +3.9¢/demo | the ceiling |

> ### Finding 8 — the model-size constraint was self-imposed, and lifting it costs ~3 cents
> The 8 GiB ceiling was a choice, not a limit. **Going to 24 GiB costs 2.8 cents more per demo**
> and swaps a 2B for a **35B-total / 3B-active MoE** at ~8.6 tok/s against the 2B's 11 — because
> llama.cpp's CPU MoE path is a **true sparse gather** (8.3× measured over a dense model at the
> same footprint) and reads only the active experts per token.
>
> ⚠️ **The tok/s figures are DERIVED** from a bandwidth fit (B ≈ 14.39 GB/s) on our three measured
> points, ±4%. **One `llama-bench` run converts the whole table to measured.** Full working:
> `research/model-survey.md`.
>
> 🚨 **The one number that could kill it:** MoE sparse gather helps **decode**, not **prefill** — a
> batch of prompt tokens routes to many experts, so prefill touches most of the model. **No measured
> prefill figure exists for a 30B-A3B on 4 ARM vCPU.** Measure before committing.

## 3. Demo cost by design (30 minutes)

| Design | $/hr | 30 min |
|---|---|---|
| D1 monolith, 1 ALB | $0.2650 | $0.132 |
| **D2 two-tier (class stack)** | $0.3122 | **$0.156** |
| D3 + ElastiCache, x86 | $0.3206 | $0.160 |
| **D3 on Graviton** | $0.2761 | **$0.138** |
| D10 GPU g6.xlarge + ALB + NAT | $0.8723 | $0.436 |
| D10 GPU g5.xlarge + ALB + NAT | $1.0735 | $0.537 |

> ### ⚠️ GAP, 2026-12-14 — `$0.95/hr` is asserted but never itemised
>
> `design/13` §1 and §14 both quote **~$0.95/hr all-in**, and the `$1.21 per 1M output tokens`
> below divides by it. **No itemisation of $0.95 exists in this repo.** The nearest itemised
> figure is **D10 = $0.8723**, which covers only the g6.xlarge, two ALBs and the NAT gateway.
>
> What the shipped stack adds on top of D10, with the knob that sets each:
>
> | Missing from D10 | Knob | $/hr |
> |---|---|---|
> | Gateway Fargate tasks × 2 | `gateway_count: 2` | 2 × $0.0247 = **$0.0494** (§2) |
> | Analytics worker, 0.25 vCPU / 0.5 GiB | `worker_cpu/memory/count` | ~half a gateway task ≈ **$0.012** |
> | ElastiCache replication group, 2 × `cache.t4g.micro` | `cache_node_type`, `cache_replicas: 1` | **not priced here** — §2 lists Serverless, not node-based |
> | 200 GB gp3 root volume on the GPU instance | `inference_root_volume_gb: 200` | **not priced here** |
> | CloudFront, Lambda, SNS, SQS, DynamoDB, S3, NAT data | — | small, but non-zero |
>
> The first two alone put it over **$0.93**, so **$0.95 is a floor, not an all-in**. The two
> unpriced rows have to come off the AWS calculator before the number is quotable; until then
> say *"about a dollar an hour, and here is what I have not priced"*, which is a better answer
> than a round figure with no derivation behind it.
>
> **This file is also still a CPU-era document** — Fargate inference tasks, llama.cpp, EFS, GGUF.
> §2's component table does not cost the system that shipped.

> ### Finding 2 — features can be free
> **D3 on Graviton is cheaper than the plain class stack** while adding a token-bucket limiter,
> admission control, an exact cache and WAF. **Graviton's 20% more than pays for all of it.**
>
> ⚠ *Arithmetic footnote: the $0.2761 figure is tasks + ALBs + NAT + ElastiCache — **WAF is not
> actually in it.** Adding WAF's $0.0096/hr gives **$0.2857**, still under D2, so the conclusion
> holds; the sentence just over-claimed what the number covered.*

## 4. Production cost — per token, not per hour

Assumptions: CPU 4 vCPU / 2B Q4 ≈ **11.2 tok/s** aggregate across 4 shared slots; GPU g6.xlarge /
2B on vLLM ≈ **2,000 tok/s**. **The GPU figure is the shakiest input in this folder.**

| | tok/s | **$ / 1M output tokens** |
|---|---|---|
| CPU, Fargate, llama.cpp | ~11 | **$4.90** |
| GPU, g6.xlarge, vLLM | ~2,000 | **$0.11** |

> ### Finding 3 — **GPU is ~44x cheaper per token**, despite 4x the hourly rate.

> ### ❌ Correction, 2026-12-12 — the 2,000 tok/s this rests on is not what an L4 delivers
>
> Every figure in this section assumes **~2,000 tok/s** for a 2B model on a g6.xlarge. The model we
> are actually presenting is **Qwen3-14B-AWQ**, **measured at 217.6 tok/s at 8-way** on our own L4
> (`evidence/week-final-deploy/08-measure-throughput.txt`) — about 9× lower than the assumption.
>
> Recomputed on that basis: $0.95/hr ÷ (217.6 × 3600) = **~$1.21 per 1M output tokens**, against
> $0.35/hr ÷ (31 × 3600) = **~$3.14** for the CPU baseline. **The honest ratio is ~2.6×, not 44×.**
>
> *(This box said ~166 tok/s → ~$1.59 → ~2× until 2026-12-13. 166 was a third-party prediction;
> 217.6 is the measurement that replaced it.)*
>
> **Do not quote 44× in the presentation.** The qualitative findings here — that utilisation
> cancels in the per-token ratio, and that the real difference is granularity rather than
> efficiency — survive the correction. The multiplier does not.

**Break-even ≈ 45 sustained output tokens/sec:**

| Sustained load | CPU | GPU | Winner |
|---|---|---|---|
| 11 tok/s | 1 task, $0.198/hr | $0.805/hr | CPU |
| 25 tok/s | 3 tasks, $0.593/hr | $0.805/hr | CPU |
| **50 tok/s** | 5 tasks, $0.988/hr | $0.805/hr | **GPU** |
| 500 tok/s | 46 tasks, $9.09/hr | $0.805/hr | **GPU** |
| 2,000 tok/s | 182 tasks, $35.95/hr | $0.805/hr | **GPU** |

> ### Finding 4 — the reason CPU wins at low load is **granularity, not efficiency**
> Utilisation **cancels** in the per-token ratio — GPU is 44x cheaper at 1% utilisation and at
> 100%. What changes is the **absolute waste**: an idle GPU burns **$0.80/hr**, an idle CPU task
> **$0.20/hr**. You cannot buy a tenth of a GPU.
>
> This is also exactly why **serverless GPU (D11)** is interesting: it makes the purchasable unit
> small. See `03_the-unit-argument.md`.

## 5. Optimisations — taken, rejected, and inverted

| | Verdict |
|---|---|
| **Graviton / ARM64** | **take** — ~20% off, and llama.cpp runs well on ARM. Stack hardcodes `X86_64` + `LINUX_AMD64`; one-line change. **Benchmark before claiming it.** |
| **S3 gateway endpoint** | **take** — free, and the model fetch is the biggest transfer |
| **WAF rate-based rules** | **take** — ~half a cent for the demo, and it rejects **before the ALB target**, so blocked traffic costs no gateway CPU and no slot |
| **ElastiCache Serverless Redis** | **take** — ~$0.004 for the demo. *Redis specifically*: Redis OSS has a 1 GB floor, ~20x worse |
| **ECR interface endpoints instead of NAT** | **inverted — but only on the hourly rate.** At 2 AZs, 3 endpoints cost $0.06/hr vs NAT's $0.045/hr. ⚠ *NAT also charges **$0.045/GB processed** (row above), and image pulls are ~1.5 GB across both tasks per deploy = **+$0.068**, which flips the comparison for a demo involving more than one deploy.* So: endpoints lose on a long idle run, win on a deploy-heavy day. **The famous optimisation does not apply at our size *for the reason usually given*** — which is still the interesting finding |
| **ECS Service Connect** (kill the internal ALB) | **rejected** — **fixed 15-second timeout**; our generations run 5-30 s |
| **SOCI lazy loading** | **rejected** — accelerates the *image pull*, not the **1.3 GB model load** that dominates our cold start |
| **Fargate Spot** | **rejected** — up to 70% off, and an interruption mid-presentation is unrecoverable |

> ### Finding 7 — one DynamoDB table replaces the entire state tier
> Cache, token budget, conversation history, stream buffer and metering all fit one on-demand
> table with a `pk` prefix convention. **$0 idle, a free VPC gateway endpoint, survives task
> restarts, and conditional writes give quota correctness.** ElastiCache Serverless costs
> **$6.13/month if the stack is ever left alive** and its docs say **"Durability: Not supported."**
> **Every other store on that axis is now a *second* store that has to justify itself.**

> ### Finding 6 — the only tier with genuinely zero idle cost is one we do not run
> Every self-hosted option has a floor: Fargate cannot go below one task, a GPU instance bills
> whole. **Bedrock on-demand and Lambda GPU with scale-to-zero are the only two tiers on the list
> that cost nothing while idle** — which is exactly why they are interesting as a *second* tier
> (D21, D24) and not as a first one.

> ### ⚠ Blocker if we touch any G-instance path
> The EC2 quota **`Running On-Demand G and VT instances` defaults to 0 vCPUs.** Nothing on the
> GPU paths — D10's benchmark run, D15, D22 — deploys until a quota increase is approved.
> **Request it now if we want any of them; approvals are not instant and the date is 17 December.**

> ### Finding 5 — two optimisations blocked by the workload's own physics
> Service Connect's 15 s timeout and the NAT/endpoint inversion are both cases where the textbook
> answer is wrong *here*. **Those are better slides than if they had worked.**

---

## What still has to be measured

1. **CPU tokens/sec**, single-slot and saturated — `llama-bench`, `measure_throughput.py`
2. **GPU tokens/sec** — the 15-minute g6 run, ~$0.22 (`04_decisions.md`)
3. **Graviton vs x86** on the same model
4. **Cache hit rate** under the actual load shape
5. **Model load time** — baked into the image vs S3 vs EFS. Genuinely unknown: the published
   evidence contradicts itself and 1.3 GB sits on the crossover (`10_cold-start.md` §2)
6. **Does a client abort free the slot?** Not a cost figure, but it decides whether any of the
   above holds under load (`09_the-ui.md` §2)
