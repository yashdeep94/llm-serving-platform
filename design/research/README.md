# Research notes

Raw research behind the decisions. **`../00_design-catalogue.md` is the canonical list of
designs** — these files are the working-out, kept whole so the sources and the reasoning survive.

| File | What is in it |
|---|---|
| **`inference-engines.md`** | ⭐ **the engine axis.** Nine engines checked against primary sources, one survivor. Intel's two CPU stacks are archived; vLLM has no quantized ARM path; ONNX Runtime GenAI has no server. **The elimination is the slide** |
| **`concurrency-and-batching.md`** | ⭐ **how many simultaneous users, and which levers raise it.** Measured batch curves, the 4-vCPU roofline, llama-server's unbounded queue, why speculative decoding is rejected |
| **`model-and-quantization.md`** | ⭐ **Qwen3.5-2B is a hybrid** — 6 of 24 layers carry KV. Measured sub-3B CPU numbers with their provenance dispute, the Q4_K_M decision, KV quantization as a negative result, the Graviton-generation probe |
| **`cold-start-fargate.md`** | ⭐ **cold start, settled.** Phase-by-phase with labelled sources: ~45–85 s once at deploy, nobody ever sees it, not worth engineering around. **Two real traps it surfaced instead** — CDK's 60 s `healthCheckGracePeriod` default and the 60 s ALB idle timeout. Also: mmap is *not* lazy on Linux, SOCI does not help a file read in full, EFS costs 1,200× S3 per start |
| ⭐ **`model-survey.md`** | **the answer to "can we run something bigger than 2B".** Yes — via **MoE + RAM, not a bigger dense model.** 35B-A3B at ~8.6 tok/s for **+2.8¢/demo**. Also: the field moved past Qwen3.5 (Qwen4 shipped days ago), Gemma 4 is Apache-2.0 but its **tool calling is broken today**, thinking is ON by default at 32k tokens, and ⛔ no 27B dense Qwen (llama.cpp #31551) |
| ⭐ **`file-upload-and-features.md`** | **measured**: a PDF page is **1,013 Qwen tokens**, a slot holds **1.1 pages**, and one upload at default `-b 2048` is a **101× tail blow-up** for every other user. `-b 256` is the highest-value one-line change in the project. Plus the **491-token tool tax** and why the prompt cache makes trimming the wrong fix. Ends with a build-ranking of all four features |
| ⭐ **`security-threats.md`** | prompt injection, SSRF/egress, the AWS layer. **OWASP is on the 2026 edition with renumbered items**; **19 shipped products** breached through markdown-image exfil and **every allowlist was bypassed**; on Fargate **no network control can stop a task reading its own credentials** |
| ⭐ **`ui-rendering.md`** | **the most heavily *measured* file in the folder** — bundle sizes gzipped from real tarballs, DOMPurify and `remend` probed locally, Mermaid and CSP in real headless Chrome. **Found a mid-stream exfiltration window no final-output test can catch**, a **second exfil channel in Mermaid that `securityLevel:'strict'` does not close**, and that the "naive re-parse is too slow" premise is **false** (1.3 ms/frame). Corrects CVE-2026-23630 — it is **Docmost**, not Mermaid |
| ⭐ **`security-file-upload.md`** | **parser hardening, from the installed source.** 🚨 **`pypdf` 6.16.1 carries 26 advisories, 16 reachable from `extract_text()`** — pin **6.21.4+**. All availability-only, which is *why* the budget goes to resource bounds not sandboxing. **A thread timeout cannot stop this work and `SIGALRM` is unusable in FastAPI's threadpool — a subprocess is the only thing that bounds CPU.** `python-docx` amplifies memory **22× on benign input** |
| **`fractional-gpu.md`** | the g6f track, closed. A 1/8 L4 slice gets **full bandwidth while scheduled, 0% while not** — but AWS doesn't publish the scheduler, an **8× spread**, and CUDA profiling is disabled on vGPU. **Recommends against g6f for this demo** |
| **`agent-tooling.md`** | tool calling + web search: BFCL, four open llama.cpp bugs, Bing/Google CSE dead, Brave ToS **forbids benchmarking**, measured Tavily token budgets, FixtureProvider mandatory |
| **`rag-and-vector-storage.md`** | bge-small wins on quality-per-byte (36.8 MB); brute-force search **measured at 0.156 ms**; three CDK money traps |
| `serving-mechanics.md` | llama.cpp slots vs vLLM PagedAttention. **Read the correction box at the top** — the slot model is right for llama.cpp, the KV-block model for vLLM |
| `engines-and-models.md` | the physics that filters candidates, the engine comparison, **the Fargate-has-no-GPU finding**, the model table |
| `class-weeks-as-building-blocks.md` | each week of the course re-read as an architectural building block |
| `aws-services.md` | the wider AWS sweep — WAF, Valkey, Service Connect, SOCI, endpoints |
| `production-patterns.md` | what people actually run: serverless GPU, LiteLLM, LangGraph, semantic caching, chat storage |
| `ingress-and-streaming.md` | ALB / CloudFront / API Gateway and SSE — what survives the hop |
| `scaling-and-observability.md` | task-start latency, health checks, the scaling signal, `/metrics` |
| `state-and-storage.md` | where conversations live, idle cost and atomicity per store |
| `industry-reference.md` | sourced vs folklore, with a confidence key |

**Costs:** `../02_cost-model.md` is canonical. Cost figures still appear inside these files as
part of the working-out; where they disagree, the consolidated file wins.

## ✅ All four tracks landed — 2026-12-09

| Track | Question | Landed as | Headline |
|---|---|---|---|
| **T1 · Fractional GPU** | does a 1/8 L4 slice get 1/8 of the **memory bandwidth**? | `fractional-gpu.md` | **No — full bandwidth while scheduled.** But the scheduler is undocumented (8× spread) and profiling is disabled. **Against g6f** |
| **T2 · Agent features** | tool calling, web search, upload-vs-RAG, streaming markdown | `agent-tooling.md` + `file-upload-and-features.md` | **`-b 256`.** And naive upload is viable at exactly **one page** |
| **T3 · Bigger model** | best model per byte at each size; **does MoE help on CPU?** | `model-survey.md` | **Yes, 8.3× measured.** 35B-A3B for +2.8¢/demo |
| **T4 · Security** | injection, exfil, untrusted parsing, SSRF, WAF, auth | `security-threats.md` | **Bound the blast radius; don't claim prevention** |

✅ **All research files are written.** `security-file-upload.md`'s first pass was **halted by
Anthropic's cyber safeguards** for straying from documentation into attack construction; the file
here is the defensive-scope re-run, and it contains no attack artefacts.

**Designs:** these files no longer list designs. The A-G / H-M / Hybrid 1-4 / P1-P6 candidates
were all folded into **D1-D25** (now D1-D28+) in `../00_design-catalogue.md`, which carries a mapping table at
the bottom showing where each old label went. **Nothing was dropped.**
