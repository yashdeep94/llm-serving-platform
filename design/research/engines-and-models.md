# Research — Inference Physics, Engines and Models

> **⚠ Partly superseded, 2026-12-09.** The engine comparison here was a first pass. The thorough
> one — nine engines against primary sources, with the Intel-archived finding and the no-quantized-
> ARM-path finding — is **`inference-engines.md`**. The model table here is superseded by
> **`model-and-quantization.md`**, which found that Qwen3.5-2B is a hybrid architecture. **Where
> they disagree, those two win.** This file is kept for the physics argument and the
> Fargate-has-no-GPU finding, which still stand.


Research date **2026-12-09**. Written before the TA clarification on whether the model and engine
are fixed, so it covers both worlds. Sources at the end; **every price is from third-party blogs
reporting AWS rates and must be re-checked against the AWS pricing pages before it goes in a
slide.**

---

> **Trimmed 2026-12-09.** The topology candidates A-G, the cost model and the scoring table that
> used to live here are now in `../00_design-catalogue.md` and `../02_cost-model.md`.
> What is left is the part that exists nowhere else: the physics, the engine comparison, the
> Fargate-GPU finding, and the model table.


## 1. The physics that filters the candidates

Four facts kill most designs before the style argument even starts.

**(a) Cold start is minutes, not seconds.** 1.3 GB GGUF pulled from S3, then loaded into RAM.
`health_grace_s` defaults to **240**. Any design whose scaling story is "add capacity when load
arrives" cannot respond inside a 15-minute presentation window.

**(b) A request holds a slot for 5-30 seconds.** ❌ *Corrected 2026-12-09 — both halves of this
were wrong.* Even taking 5-30 s at face value, four slots gives **0.13-0.8 req/s**, not 0.3-2
(`slots / seconds_per_request`). And 5-30 s was itself optimistic: on the corrected per-user rate
a 128-256 token answer occupies a slot for **28-54 s**, so the real figure is **~0.07-0.15 req/s**.
See `../05_what-to-build.md` §3e. The whole
system is dimensioned by `slots = arrival_rate x seconds_per_request`.

**(c) Artillery tests a synchronous HTTP endpoint.** This disqualifies any design where the
response is a job ID collected later — their load test would measure enqueue latency, which is
meaningless.

**(d) Fargate has no GPU.** See §5. This matters because the professor's announcement refers to
"a GPU on Fargate".

---


## 2. Inference engines

**Measured CPU results favour llama.cpp decisively:**

- An arXiv paper (2608.23841) on a matched **AWS r6i.8xlarge CPU**, Qwen2.5-32B at 4-bit, found
  **llama.cpp ~2.9x faster than vLLM's CPU backend** — 4.75 vs 1.65 tok/s decode.
- An arm64 report: llama.cpp 72.7 tok/s vs vLLM 10.1 single-request; 236.9 vs 68.3 at 8 concurrent.
  The author notes thread-count choices favoured vLLM in one setup, so configuration matters.

| Engine | Best at | On our target (CPU, 2B, Fargate) |
|---|---|---|
| **llama.cpp / llama-server** | **CPU, quantized GGUF** | **the right tool** — fast, ~1.3 GB, quick load, prebuilt image, OpenAI-compatible API, `--metrics` |
| **vLLM** | GPU, high concurrency, PagedAttention | CPU backend is an afterthought; ~2.9x slower in the matched test |
| **SGLang** | GPU, **shared prefixes** (RadixAttention) — one source reports +29% over vLLM on shared context, ~3.8% on unique prompts | GPU-oriented |
| **TensorRT-LLM** | **highest raw GPU throughput** — ~8% over vLLM at 1 request, ~13% at 50 | **~28 min cold start** in that test, 1-2 weeks of setup, vendor lock-in |
| **TGI** | easiest path on HF Inference Endpoints / SageMaker | below vLLM and SGLang on throughput |
| **Ollama** | convenience | it *is* llama.cpp with a wrapper that **hides the exact flags the assignment is built on** |

> **The conclusion worth defending:** "llama.cpp is not production-grade" is true **for GPU fleets
> at high concurrency** and **false for CPU-served small models**, which is our target. Choosing
> vLLM here would be worse on performance, cost and cold start simultaneously. The right place for
> that knowledge is the **Defend slide** — which is exactly where the professor has already slotted
> it: *"We're going to hold vLLM back as the 'what production does' comparison for the Defend
> phase."*

**Benchmark caveat:** tokens/sec figures for the same engine and GPU differ by 2-3x between
articles. Several tables are internally inconsistent. **Measure ours; cite only what we measured.**

---


## 3. Fargate has no GPU — and the announcement assumes it does

Multiple 2026 sources state **Fargate does not support GPUs on either ECS or EKS**, and point GPU
work at EC2-backed ECS, EKS with GPU node groups (g5/p4/p5), or SageMaker. Google Cloud Run and
Azure Container Apps do offer GPU; AWS Fargate does not.

The announcement says: *"if you chose to use a GPU on Fargate, your tokens/sec will be higher."*

> ### ✅ SETTLED 2026-12-09 — primary source found
> **AWS's ECS developer guide lists `gpu` among the task definition parameters that are "not
> valid in Fargate tasks"** (*Amazon ECS task definition parameters*, Fargate section). The ECS
> GPU page — *"Amazon ECS task definitions for GPU workloads"* — ties GPU support to **container
> instances** from the p2/p3/p4d/p5/g3/g4/g5/g6/g6e/g6f families and **never mentions Fargate at
> all**.
>
> So the answer is **no**, from AWS's own documentation rather than from blogs — though note the
> form of the evidence: *the `gpu` parameter is invalid*, plus silence everywhere else. The docs
> never print the sentence "Fargate does not support GPUs."
>
> **This is now safe to raise with the TA**, and it is a good slide: the announcement offers a
> GPU option on a platform whose task definition cannot express one. Fargate tops out at **32
> vCPU / 244 GB, Linux only** — large, and entirely CPU.
>
> Sources: `AmazonECS/latest/developerguide/fargate-tasks-services.html` (invalid parameter list)
> and `AmazonECS/latest/developerguide/ecs-gpu.html` (GPU on container instances only).

**My earlier sources were third-party blogs — the AWS pages above now supersede them.** Before
relying on this, check the AWS Fargate docs or the What's New feed. **If it holds, it is worth
raising politely with the TA**, and it strengthens the CPU choice: the GPU option the announcement
offers may not exist on the stated platform, and the alternatives (ECS on EC2, EKS) are a different
stack and a much bigger change than `stack.py` is graded for.

---


## 4. Models

The professor specified **Qwen3.5-2B** (the notebook adds "or 4B"). If choice opens up:

| Model | Size | Notes |
|---|---|---|
| **Qwen3.5-2B** | 2.3B | the specified one; ranked 6th in the ≤4B class on one Nov-2026 index (score 177); hybrid thinking mode |
| **Qwen3.5-4B** | 4B | **76.2 on GPQA Diamond** — far above the 3-4B field; the free upgrade if 4B is allowed |
| Phi-4-mini | 3.8B | strongest *cited* reasoning in class — MMLU ~67-69, GSM8K 88.6; ~3 GB, 128K context |
| Gemma 3 4B | 4B | reported 71.3 HumanEval, 89.2 GSM8K |
| Llama 3.2 1B/3B | 1-3B | 1B is the edge/mobile pick; one source advises against it for new work |

**Our brief says output accuracy does not matter.** So model choice should be argued on
**tokens/sec, memory and load time**, not benchmark scores — and a **smaller model is a defensible
systems decision** because it raises tokens/sec and shortens cold start. If 4B is allowed,
Qwen3.5-4B vs 2B is a clean measured comparison for the slides: better answers against fewer
tokens/sec and a longer load.

Benchmark figures above conflict between sources and some pages look auto-generated. **Official
model cards only, if any of this is quoted.**

---


## Sources

Engines and benchmarks: [arXiv 2608.23841](https://arxiv.org/pdf/2608.23841) ·
[vLLM arm64 vs llama.cpp](https://jacar.es/en/vllm-cpu-arm64-vs-llama-cpp-benchmark/) ·
[Spheron H100 benchmarks](https://www.spheron.network/blog/vllm-vs-tensorrt-llm-vs-sglang-benchmarks/) ·
[Spheron decision framework](https://www.spheron.network/blog/llm-inference-optimization-2026/) ·
[DeployBase engines](https://deploybase.ai/articles/best-llm-inference-engine)

AWS platform: [Fargate GPU status](https://squareops.com/blog/kubernetes-vs-ecs-vs-fargate-aws-container-platform-2026/) ·
[Lambda GenAI guide](https://www.rack2cloud.com/aws-lambda-genai-architecture-guide/) ·
[Lambda cold starts for ML](https://builder.aws.com/content/3JuqndyBqvVn2pKNEgMAOJDcsJ9/optimizing-cold-starts-for-aiml-inference-on-aws-lambda) ·
[SageMaker real-time vs serverless](https://wring.co/blog/aws-sagemaker-inference-guide)

Pricing: [AWS VPC pricing](https://aws.amazon.com/vpc/pricing/) ·
[Fargate rates](https://www.cloudzero.com/blog/fargate-cost/) ·
[Fargate official rates summary](https://fortem.dev/blog/aws-fargate-pricing-real-costs/) ·
[NAT vs VPC endpoints](https://c3x.dev/blog/aws-vpc-endpoint-cost-vs-nat-gateway/) ·
[ECR endpoints](https://dev.to/hstiwana/nat-gateways-killing-your-container-costs-amazon-ecr-vpc-endpoints-to-the-rescue-21k5)

Models: [SLMs under 10B, Nov 2026](https://gpuwerk.com/blog/best-small-language-models/) ·
[SLMs in production](https://blog.codercops.com/blog/small-language-models-production-phi4-qwen-edge-2026)
