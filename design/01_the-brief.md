# 01 — The Real Brief (Week 12 announcement, 2026-12-08)

Supersedes `archive/01_brief-and-open-questions.md`.

> 📖 **For the detailed read with diagrams, see `12_given-material-and-requirements.md`** — the
> architecture, the request path, every knob, the Break scenarios and the graded requirements,
> all in one file. This file stays the short version of the announcement itself.


---

## 1. What the professor actually said

**By Thursday 11 December** — *a suggested progression, **not** a graded checkpoint
(confirmed 2026-12-11). Nothing is submitted on this date.*
1. SLM tested **locally, natively, not dockerized**
2. a system **wrapped around it with Docker**, tested
3. **uploaded to AWS** and tested

**The only graded date is Thursday 17 December.**

**The model:** `Qwen3.5-2B`, **Q4_K_M GGUF**, as quantized in class. Self-quantizing is allowed.

**On Thursday 11 Dec** he demonstrates **Artillery** against the AWS SLM. *"Your design needs to be
able to be tested the same way, so TAs can design a load to see how well your design works."*

**On Thursday 17 Dec** we present the deployed model and its features.

**Grading:**
- TAs run **Artillery against our gateway after we present**; the result goes to Claude for grading.
- **`stack.py` goes to Claude**, checked for *"commonalities with the stacks we designed in class...
  in order to ensure you are using one of our class foundation models instead of one proposed
  entirely by AI."*
- **TA grade = 50%. Peer vote = 50%.** *"So, your presentation needs to look good."*

**Operational:** CPU is fine, no GPU required. Fargate GPU is allowed and would give higher
tokens/sec at higher cost — **present the trade if we use it**. They need our **`/metrics`
performance numbers to tailor the Artillery load**. Keep it up ~30 min (~50 cents), then
`cdk destroy`.

**The scoping warning, which is a grading signal:**
> *"The more features you add, the more bonus points you get, but also the more chances something
> goes wrong, so be careful. Don't design too many implementations, just the basic and anymore you
> fancy."*

**Windows note:** App Protection blocks `llama-server`; the llama.cpp site's Windows install
instructions are the stated workaround. *(Not our problem on macOS.)*

---

## 2. The reference stack we are given

`W12L1/capstone-llm-serving` — this is the **working core**, not a skeleton.

```
client (curl / Artillery)
   |
   v
public ALB :80  ──>  Gateway (Fargate, FastAPI :8000)
                       - RateLimiter hook      <- STUDENT EXTENSION, no-op today
                       - SafetyFilter Strategy <- off by default
                       - EMF metrics to CloudWatch
                       |
                       v
                  internal ALB :8080
                       |
                       v
                  Inference task (Fargate, 4 vCPU, 8 GiB)
                       1. ModelFetcher  (init container, S3 -> /models/model.gguf)
                       2. llama-server :8080  --parallel N  --ctx-size  --metrics

S3 model bucket lives OUTSIDE the stack, so it survives cdk destroy.
```

**What ships working:** VPC (2 AZ, 1 NAT), both ALBs, the init-container pattern with
`ContainerDependencyCondition.SUCCESS`, streaming SSE, EMF metrics, a CloudWatch dashboard,
`/health`, `/v1/chat`, `/debug/{config,slots,metrics}`, and a background poller that scrapes
llama-server's Prometheus `/metrics` into CloudWatch.

**What the README says it deliberately does NOT do — and these are our openings:**
> *"limit how many requests it accepts, or limit how many tokens one request may ask for."*

**The API is stateless by design** — the client sends the whole conversation every time, like the
real Claude Messages API. So `07_the-hard-parts.md`'s conversation DAG and resumable-stream work is
**out of scope** unless we choose to add storage as a bonus feature.

### Everything marked `SPEC:` is a design decision we must defend

From `cdk/stack.py`, all overridable with `-c name=value`:

| Knob | Default | What it decides |
|---|---|---|
| `inference_slots` | 4 | `llama-server --parallel`, the **decode slots** |
| `inference_ctx` | 8192 | total context, **split across slots** — ⚠ *only because we pass `--parallel` explicitly; see below* |
| `inference_cpu` / `memory` | 4096 / 8192 | 4 vCPU, 8 GiB |
| `inference_threads` | 4 | usually = vCPU count |
| `inference_read_timeout_s` | 60 | max silence between upstream chunks |
| `alb_idle_timeout_s` | 60 | **both** ALBs |
| `health_grace_s` | 240 | ECS waits this long — the model must download *and* load |
| `safety_mode` | off | `off / input / input_output` |
| `enable_thinking` | false | Qwen3.5 thinking mode |

**`inference_slots` × `inference_ctx` is the trade to talk about in the presentation.** Context is
split across slots, so 4 slots at 8192 total = 2048 tokens each.

> ### ⚠ Verify this on the pinned build — the default changed, and we are saved by an accident
> Read from llama.cpp `master` (2026-12-09): `--parallel` now defaults to **`-1` = auto**, and the
> auto path **also forces `kv_unified = true`**, under which `n_ctx_seq = n_ctx` — one sequence
> may use the **whole** context and the split does not happen.
>
> **We almost certainly still get the split, because the class stack passes `--parallel N`
> explicitly** (from `inference_slots`), which bypasses the auto path and leaves the per-slot
> division in force. So the 2048-tokens-each figure is probably right — **but it is right by
> accident, and the opposite regime is one flag away.** One look at the startup log (it prints
> `n_ctx`, `n_ctx_seq` and `kv_unified`) settles it. Do that before the number goes on a slide.
>
> **Separately**: `research/model-and-quantization.md` §1 found Qwen3.5-2B is a *hybrid* whose KV
> cache is tiny — 12 MiB per 1k tokens. **So slots × context is no longer a memory trade on this
> model.** The framing here predates that finding. It is still a *quality* trade (how much
> conversation fits), which is a weaker but still real argument.

More slots = more concurrency and
a shorter usable conversation, and every slot shares the same vCPUs so each request also gets
*slower*.

---

## 3. The formula the whole project hangs on

```
slots_needed         = arrival_rate x seconds_per_request
max_sustainable_rate = slots / seconds_per_request
```

**Little's Law, same as the Week 4 connection pool rule** (note 29), with generation time instead of
query time.

> **One request holds one slot for its whole generation.** The one difference from a DB pool: busy
> slots share the same vCPUs, so **adding slots makes each individual request slower.** Both effects
> have to be measured — `scripts/measure_throughput.py` does single-slot vs full-load tokens/s.

The README's own Week 4 comparison, which is excellent slide material:

| | Week 4 Microservices | Capstone LLM Serving |
|---|---|---|
| Scarce resource | DB connections in a pool | **decode slots and vCPUs** |
| Cost of one request | ~10-100 ms of a connection | **~5-30 s of a slot** |
| Collapse / containment rates | 100/s and 20/s | **~2/s and ~0.3/s** |
| Unit of rate limiting | requests | **tokens** (one request is 50 or 5,000) |
| Primary instrument | ALB latency per service | **slots busy vs queued**, TTFT p99 |
| Cold start | seconds | **model download + load before healthy** |
| Fails but stays up | payment 402s | **safety filter bypass** |

---

## 4. Files referenced by the README — what arrived and what is still missing

**Updated 2026-12-10.** A second drop, `week12/capstone-llm-serving-new/`, closed most of this gap.
It is an **overlay, not a replacement** — it contains only the files below, so both folders are live.

**Arrived** in `capstone-llm-serving-new/`:

| File | What it is |
|---|---|
| `load-test/load-test.yml` | **collapse** test — `duration: 60`, `arrivalCount: 30` → 0.5 req/s |
| `load-test/load-test-containment.yml` | **containment** test — `duration: 240`, `arrivalCount: 12` → 0.05 req/s |
| `load-test/prompts.csv` | 10 systems-design prompts, cycled in sequence |
| `scripts/break_scenarios.py` | the Break phase CLI, 312 lines, scenarios A–D + bonus E–F |

Both YAMLs set `http.timeout: 180` — Artillery's own default is 10 s, far too short for an LLM, and
that override is itself a spec point worth a sentence in the presentation.

> ⚠ **The containment file contradicts its own header comment.** The comment says *"10 arrivals over
> 120 s = 0.083 requests/s"*; the YAML below it says `duration: 240, arrivalCount: 12` = **0.05/s**.
> Since the TA asks us point-blank for `duration`, `arrivalCount` and `arrivalRate`, quote **our own
> measured numbers**, not either of these.

**Still missing:** `LOCAL_SETUP.md`, `RUNBOOK.md`, `ASSIGNMENT.md`.

The notebook (`sd-capstone-claude-26.ipynb`, 32 cells) covers Parts 1-4 end to end — local install,
getting/quantizing the model, docker-compose, S3 upload, `cdk deploy`, smoke tests, the dashboard,
containment tests and `cdk destroy` — so most of RUNBOOK's content is there. A second notebook,
`sd-capstone-claude-26-testing.ipynb` (17 cells), is the **testing/Break companion** and carries the
graded requirement verbatim. **ASSIGNMENT.md is the one real gap left.**

---

## 5. What this means for scope

The core already works. **Our grade comes from the ring around it**, and from the presentation.
`05_what-to-build.md` is the plan.
