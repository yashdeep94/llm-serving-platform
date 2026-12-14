# 10 — Cold Start: Where It Comes From and How To Kill It

**2026-12-09.** Asked directly: *if we go serverless, how do we reduce cold start?* This is the
research. It applies to **D7** (Lambda), **D11** (serverless GPU) and — less obviously but more
importantly — to **D3 scaling out**, which is the one that will actually bite us.

---

> ## ✅ SETTLED 2026-12-09 — full research in `research/cold-start-fargate.md`
>
> A dedicated research pass costed every phase against primary sources. **The headline of this
> file was wrong in one important way and right in another.** Sections 1 and 2 below have been
> rewritten; sections 3-5 stand.
>
> **1. Cold start is ~45-85 s on Fargate, once, during `cdk deploy`, and nobody but us sees it.**
> There is no Lambda-style "first request pays" path on ECS — the ALB does not route to a target
> until it has passed a health check, so a task still loading its model gets zero traffic. Cold
> start does **not** appear in the Artillery numbers if the task is healthy before the test starts.
>
> **2. It is not worth engineering around.** A warm task costs **$0.158/hr**; the 15-minute graded
> test costs **~$0.04**. Engineering around 60 seconds to save four cents is not a trade.
>
> **3. The weights are *not* the dominant term — that claim is withdrawn.** ENI provisioning
> (~14 s) + ALB registration (~15-40 s) together exceed the image pull, and the model read is
> ~2-10 s. **No single stage dominates.** See §1 below for the corrected table.
>
> ### 🚨 The two things that will actually bite us — neither is cold start
>
> **(a) CDK defaults `healthCheckGracePeriod` to 60 s** when a load balancer is attached
> (SOURCE, CDK docs). Our cold start is 45-85 s. **If model load pushes past 60 s, ECS kills and
> replaces the task, and we get a crash loop that reads as a deploy failure.** Container health
> check defaults compound it: interval 30 s x retries 3 with `startPeriod` disabled = 90 s to
> UNHEALTHY. **Set `healthCheckGracePeriod` 180-300 s and `startPeriod` 120-300 s.**
>
> **(b) ALB idle timeout defaults to 60 s.** Long CPU generations will hit it and produce 504s in
> the Artillery results that look like instability. Raise it before the graded run — and note this
> interacts with the `safe max_tokens` budget in `02_cost-model.md`.
>
> **(c) Use an HTTP `/health` check, never TCP.** `llama-server` binds its port *before* loading
> the model (SOURCE, `tools/server/server.cpp:760`) and returns 503 `{"message":"Loading model"}`
> until ready. **A TCP check passes instantly and tells you nothing.**

---

## 1. Phase breakdown — no single stage dominates

**Corrected 2026-12-09.** The original claim here was *"our cold start is not the container, it is
the weights."* **That is withdrawn.** Measured against primary sources, for 4 vCPU ARM64 with the
model baked into the image (~1.5 GB compressed), us-east-1:

| Phase | Estimate | Label | Fixable by |
|---|---|---|---|
| PROVISIONING + PENDING (ENI attach) | **~10-17 s** | MEASURED (Classmethod, n=10) | **nothing — this is Fargate** |
| **Image pull + unpack** | **~15-20 s** | MEASURED (AWS paper: ~10 s/GB) | SOCI, if the model is baked in |
| container create/start | ~0.5 s | MEASURED (AWS paper §V-C) | — |
| **model read 1.19 GiB + warmup** | **~2-10 s** | DERIVED — see §2 | where you put the weights |
| **ALB register + 1 health check** | **~15-40 s** | DERIVED from SOURCE | health-check interval |
| **Total to first ALB-served request** | **~45-85 s** | DERIVED | |

> **Two corrections to what this file used to say.**
>
> **The base image is 307 MB, not 1-2 GB.** Measured from the registry: the official
> `ghcr.io/ggml-org/llama.cpp:server` **arm64** manifest (b13119) is **306.90 MB compressed**
> across 6 layers. The "1-2 GB image" only exists once you bake the model in.
>
> **AWS says pull dominates; for us it does not.** The re:Invent CON307 deck states *"downloading
> and extracting the container image(s) has the largest impact on task launch times on AWS
> Fargate"* — true in general, and pull *is* our largest single phase. But at 1.5 GB it is only
> ~20 s of ~45-85 s. **ENI provisioning plus ALB registration together cost more than the pull
> does.** Anyone optimising only the pull is optimising 25-40% of the budget. That is the slide.

### SOCI, resolved

**Not worth it here.** SOCI needs the image mirrored to private ECR, a v2 index, and a re-push
that changes the digest; it is mutually exclusive with zstd compression. AWS's own measured
Fargate number is good — 1.3 GB image **19,740 +/- 527 ms -> 4,833 +/- 1,075 ms (4.1x)** — but
AWS also documents that SOCI's benefit *"shrinks when the workload needs to access all the image
data quickly after application startup"*, **which is a literal description of llama.cpp reading a
GGUF.** The pipelining argument assumes there is compute to overlap with the fetch; llama.cpp
startup is pure sequential I/O. **SOCI reliably saves the 307 MB of base image we never fully
read. It does not save the model.** Buys maybe 10-15 s on a one-off deploy, with added variance.

⚠️ One source caution for the report: the AWS paper's **abstract** claims a crossover at 80%
access density; its **§IV-E says "No crossover was observed."** Do not cite the 80% figure.

## 2. Getting the weights in faster

| Option | Time for 1.19 GiB | Cost per task start | Verdict |
|---|---|---|---|
| **bake into the image** | **+~13 s** of pull (DERIVED @ 10 s/GB) | ~$0.00057 Fargate time; $0.128/mo ECR | ✅ **simplest, fewest failure modes.** 13 s does not matter (§7 of the research file) |
| **init container from S3, parallel ranged GETs** | **~1-6 s** | ~$0.000032; free in-region via gateway endpoint | ✅ **fastest to first token** — *if* the init image is tiny, since ECS pulls *all* images before starting any container |
| ~~**mount EFS**~~ | ~2.4-5.4 s Elastic; **~12 s Bursting** | **$0.0384 every single start** — **~1,200x the S3 option** | ❌ **resolved against.** The old "2.8x slower under 500 MB, 4x faster over 2 GB" blog claim is superseded. Bursting mode is a trap on a tiny filesystem: it burns the burst floor then collapses to 1 MiBps |
| ~~**quantize harder** (Q4_K_M -> Q3_K_S)~~ | — | — | ❌ **Corrected — do not do this.** Smaller file and faster *load*, yes. **Not faster decode:** Q3_K has no repack path on CPU and falls off the accelerated integer-GEMM kernels. And the file only shrinks **18%**, not 28%, because this model's tied 248k-token embedding is forced to Q6_K whatever you pick. `research/model-and-quantization.md` §3 |

> **The compression fact that decides this.** A Q4_K_M GGUF is **near-incompressible** — a
> Microsoft teardown measured GGUF weights gaining essentially nothing from gzip while CUDA/system
> layers compressed to ~0.46x. So baking in 1.19 GiB adds 1.19 GiB to the compressed image, 1:1.
> **Baking in makes the pull worse by roughly as much as it saves.** Both options are fine; S3 is
> faster, baking in is simpler, and the difference is ~10 s on a deploy we watch once.

### What llama.cpp can and cannot do about load time

**mmap is NOT lazy on Linux.** `MAP_POPULATE` is applied unless a tensor exceeds 4 GiB
(SOURCE, `llama-mmap.cpp:710-752`, `llama-model-loader.cpp:1190-1193`), and ours does not. **So
mmap here means "loaded slow, fast first token", not the reverse** — and that is the better trade:
removing `MAP_POPULATE` on ARM64 got `/health` to 200 in 4.7 s instead of 9.3 s but then faulted
pages at 0.3 GiB/s instead of 1.8 GiB/s, **5% worse overall** (MEASURED, PR #28055).

| Lever | Verdict |
|---|---|
| `--no-warmup` | ❌ **Leave it ON.** It saves roughly *one 2-token forward pass* — a second unconditional probe decode runs regardless (`server-context.cpp:1510`). And the warmup is what keeps first-request latency out of our p99 |
| `dio` (DirectIO) | ❌ not our lever. Split evidence (10x better on a 120 GB model, 2x *worse* on a 15 GB one), and disabled by default in PR #19109 after OOM reports |
| `mlock` | ❌ adds nothing when `MAP_POPULATE` already did the read |
| parallel tensor load | ❌ **does not exist for CPU.** `load_all_data` is a single loop; there is no `--load-threads` |
| **`/models/sse`** | ✅ **our instrumentation.** Streams load progress 0.0-1.0 and is allowed through the 503 middleware — this is how we replace the estimates above with measurements |

**Page cache cannot be exploited across tasks** — each Fargate task is a fresh single-tenant
instance. **But within one start it probably helps:** the model is written to local ephemeral
storage seconds before llama-server reads it, so the `MAP_POPULATE` read may run at near-memcpy
speed. That is an argument for local disk over EFS, and it is free to confirm from the `load time`
line.

> **Measurement honesty.** There is **no reliable published figure** for llama.cpp load time at
> ~1.2 GiB on CPU ARM64. The public numbers (1.8-2.1 GiB/s) are all NVMe boxes; Fargate ephemeral
> storage is documented at **120 MiBps for 4 vCPU**, which would be ~10 s. **Quote the range, then
> measure it.** AWS also publishes **no Fargate per-task network bandwidth figure at all.**

## 3. The generalisation worth putting on a slide

> ### Every serious cold-start fix is the same fix: **stop re-loading, start restoring.**

| Level | Mechanism | Reported |
|---|---|---|
| **research** | FlashServe — checkpoints held in host **DRAM**, tiered | **0.58 s for a 7B model, 49x faster than loading from S3** |
| **research** | ServerlessLLM — weights cached on local **NVMe** | **1-2 s** |
| **platform** | Modal / Beam **memory snapshots** — restore a warmed container *and GPU memory state* | **71% average reduction, up to 88% on vLLM** |
| **AWS** | **Lambda SnapStart** — snapshot the initialised runtime, restore instead of re-init | sub-second claimed |

Three different layers of the stack independently arriving at *snapshot the loaded state* is a
genuinely interesting observation, and it is the kind of thing that wins a peer vote.

## 4. D7 — Lambda, and the thing that may have just changed

> **Superseded in part by D15.** Since this section was written, AWS shipped **GPU support on
> Lambda Managed Instances (18 Nov 2026)** with vLLM and SGLang base images, container images up
> to 32 GB, and opt-in scale to zero. For LLM serving on Lambda, **that is the path now** — the
> SnapStart-on-containers question below matters mainly for the CPU route. See **D15**.

**SnapStart now reportedly supports container images** (AWS, ~July 2026), raising the package
limit from **250 MB to 10 GB**. If true, this is the single fact that makes Lambda LLM serving
plausible, because **the snapshot captures the model already loaded in memory** — the expensive
stage disappears instead of being optimised.

> ❌ **SETTLED 2026-12-09 — SnapStart cannot help us, whatever the container-image question.**
>
> The container-image dispute is moot. SnapStart supports **Java 11+, Python 3.12+, .NET 8+** —
> AWS's own wording: *"Other managed runtimes… and OS-only runtimes are not supported."* A C++
> `llama-server` **is** an OS-only runtime. SnapStart also does not support EFS, nor ephemeral
> storage above 512 MB.
>
> It stays on the slide as the *conceptual* point — snapshot-and-restore is the right shape of
> answer, and §3 shows three layers of the industry converging on it independently. It just is not
> available to this workload. **That is a better slide than "we tried it", and it is honest.**

Everything else for Lambda:

| Lever | Note |
|---|---|
| **load the model at module scope**, outside the handler | warm invocations reuse it. Free, and the first thing to get wrong |
| **provisioned concurrency** | eliminates cold start by **paying for idle** — which defeats the entire reason to pick Lambda. See `03_the-unit-argument.md` |
| smaller quantization | as §2 |

**Hard caps that still rule D7 out for the graded system:** 10 GB memory, 15-minute timeout,
**no GPU**, and the vCPU allocation is tied to memory. D7 stays a rejected-with-reasons slide —
but now with a much better reason than "cold start is bad".

## 5. D11 — serverless GPU, off AWS

| Platform | Median cold start | Note |
|---|---|---|
| **Modal** | **~1.8 s** (A100 40 GB, Llama-3 8B) | memory snapshotting; sub-1 s spin-down |
| **Beam** | 2-3 s claimed, ~50 ms warm | vendor figure |
| **RunPod** | **~4.2 s** measured; vendor claims 48% under 200 ms via FlashBoot | the gap between measured and claimed is large |

> ⚠ **The 1.8 s and 4.2 s figures appear word-for-word on several sites — one origin, not three
> confirmations.** No source gives a same-model, same-hardware head-to-head. Present them as
> *reported*, not measured.

**The honest conclusion about keep-warm:** every platform's reliable cold-start fix is a
**minimum-warm-worker floor**, which reinstates idle cost. That is not a footnote — **it is
exactly the granularity argument from `03_the-unit-argument.md`.** Serverless GPU makes the
purchasable unit small; keep-warm makes it big again. **You cannot have scale-to-zero and
zero cold start; you choose where on that line to sit.** That sentence is the slide.

## 6. The cold start that will actually hurt us — D3 scaling out

Nobody will notice a cold start at `cdk deploy`. What matters is the **second task starting while
the TAs' Artillery run is already saturating the first one.**

| Do this | Why |
|---|---|
| **be warm before they arrive** — `desired_count ≥ 1`, running, with a warm-up prefill already done | the whole problem, deleted. Free. **Non-negotiable for 17 Dec.** |
| **scale on queue depth, not CPU** | CPU-based scaling reacts *after* the queue has formed; with a 60-90 s task start, that is far too late. We already have the queue — use its depth as the signal |
| **keep N+1 warm**, not N | the spare absorbs the ramp while the new task boots |
| **do not let a cold task into the load balancer early** | health check must require the model **loaded**, not just the port open. Otherwise the ALB routes real traffic to a task that will time out |

> ### ✅ SETTLED 2026-12-09 — scaling out mid-test cannot work, and that is now a *finding*
>
> This section asked whether the second task can arrive in time. **It cannot**, and the chain is
> fully sourced:
>
> | Step | Time | Source |
> |---|---|---|
> | ECS metrics reach CloudWatch | *"automatically sent to CloudWatch in 1-minute periods"* | SOURCE |
> | target-tracking alarm evaluation (3 datapoints) | ~3 min | SOURCE |
> | task launch to ALB-serving | ~45-85 s | DERIVED, §1 |
> | **ECS scale-out cooldown, default** | **300 s** | SOURCE |
> | **total before new capacity takes traffic** | **~4-6 min** | DERIVED |
>
> In a 15-minute test the second task arrives around **minute 5-7** and then sits mostly idle
> while Artillery is already past its ramp.
>
> **The only fixes cheat the *detection* step, not the launch step:** pre-set `desiredCount: 2`
> before the test, or use a **scheduled scaling action** to raise `minCapacity` ten minutes
> before the slot (scheduled actions *"can trigger a scaling activity immediately without waiting
> for the cooldown period to expire"* — SOURCE). Both are "don't autoscale", not "autoscale
> faster". **Nothing configurable shortens 14 s of ENI provisioning + 20 s of pull + 30 s of
> health check.**
>
> **This reframes the "scale on queue depth" row above.** Queue depth is still the right *signal*
> — it fires minutes earlier than CPU — but it cannot beat the ~1 min metric granularity plus the
> ~60 s launch. Queue-depth scaling buys us maybe 2-3 minutes of the 4-6, not the whole thing.
> **Present autoscaling as designed-and-demonstrated, not as what saves the load test.**

> **That last row is a real bug waiting to happen.** A TCP health check passes the moment
> `llama-server` binds its port — potentially 30+ seconds before it can answer anything.
> ❌ ~~**Use a `/health` that does a 1-token generation.**~~ **Corrected 2026-12-09 — do not.**
>
> A generation-based probe **cannot pass when all slots are busy**, which is the *defined state*
> during the Artillery run: llama-server has no rejection path, so the probe simply **queues**
> behind the load. Against `research/scaling-and-observability.md`'s `timeout 5` / `interval 10` /
> `unhealthyThresholdCount 5`, the target deregisters **~50 s into saturation** → no healthy
> targets → every client gets 503 → ECS restarts the task → another 60–240 s model load.
> **Mid-demo, unrecoverable.**
>
> **Use a flag-based `/ready` that reflects "model loaded" and nothing else.** The general rule is
> a good slide in itself: *never put work on the health path that contends for the resource under
> test.*

---

## 7. Scale-to-zero without paying cold start on the first token

**There is no Fargate equivalent of Lambda provisioned concurrency or EC2 Auto Scaling warm
pools.** Every option is a choice of where to sit on the idle-cost / cold-start line.

| Option | Verdict |
|---|---|
| **tiny always-on task** | ✅ **This is the answer.** 4 vCPU + 8 GiB Linux/ARM us-east-1 = **$0.158/hr** (DERIVED from the published $0.03238/vCPU-hr + $0.00356/GB-hr, per-second billing). **A 15-minute graded test costs ~$0.04. A whole day costs $3.79.** Engineering around 60 seconds to save four cents is not a trade worth making |
| **scheduled scaling before the demo** | ✅ the automated version of the above, bounded. Raise `minCapacity` 10 min before the slot |
| **scale to zero on `ALBRequestCountPerTarget`** | ⚠️ genuinely possible — AWS documents that a metric emitting real zeros permits scale-in to 0 with `minCapacity: 0` — but **scaling back up is the 4-6 min chain in §6, and the first user eats all of it as 503s.** Dismiss for a live demo; keep as a slide |
| **Fargate Spot** | ⚠️ a real *cost* lever (ARM64 Spot supported since 2024-09-06, up to 70% off → ~$0.05/hr) but it changes **nothing** about cold start, and an interruption mid-graded-demo is an uncompensated risk for $0.10 |
| **Lambda + SnapStart** | ❌ OS-only runtime, see §4 |

> **The sentence for the slide:** *scale-to-zero and zero-cold-start are the same dial, and
> everyone who claims both is paying for a warm floor somewhere.* This is the same argument as
> `03_the-unit-argument.md`, arriving from a different direction — which is why it is worth
> making twice.

---

## What to do

1. 🚨 **Raise `healthCheckGracePeriod` to 180-300 s and `startPeriod` to 120-300 s.** CDK's 60 s
   default is shorter than our 45-85 s cold start. **This is the single highest-value line in this
   file** — left alone it produces a crash loop that looks like a broken deploy.
2. 🚨 **Raise the ALB idle timeout** before the graded run. The 60 s default will turn long
   generations into 504s that get misread as instability. Reconcile with the `safe max_tokens`
   table in `02_cost-model.md`.
3. **Use an HTTP `/health`, not TCP, and not a generation probe.** A flag reflecting "model
   loaded" and nothing else. *Never put work on the health path that contends for the resource
   under test.*
4. **For the graded demo: be warm, and prove it.** Deploy → wait for the target to be healthy →
   hit `/health` and one real completion by hand → *then* start Artillery. Cold start is now
   invisible to every audience, including our own p99.
5. **Scale on queue depth** — but present it as designed-and-demonstrated, not as the thing that
   saves the load test. It buys 2-3 minutes of a 4-6 minute chain (§6).
6. **Measure one task launch** and settle all three open gaps at once: read `pullStartedAt` /
   `pullStoppedAt` / `startedAt` from `DescribeTasks`, plus llama.cpp's own `load time` line, plus
   `/models/sse` for the load curve. **This single measurement replaces every DERIVED number in
   §1 with a real one**, and the published evidence disagrees with itself badly enough that it is
   a genuine contribution.

---

## Sources

**Full phase-by-phase research with labelled sources: `research/cold-start-fargate.md`.**

[FlashServe — tiered memory, 0.58 s for 7B (ACM)](https://dl.acm.org/doi/10.1145/3795154.3795363) ·
[ServerlessLLM / efficient serverless LLM serving (arXiv)](https://arxiv.org/pdf/2411.15664) ·
[Optimizing cold starts for AI/ML inference on Lambda (AWS Builder)](https://builder.aws.com/content/3JuqndyBqvVn2pKNEgMAOJDcsJ9/optimizing-cold-starts-for-aiml-inference-on-aws-lambda) ·
[Whisper on Lambda + EFS — 3 min to ~20 s](https://dev.to/aws-builders/from-3-minute-cold-starts-to-20-seconds-whisper-on-aws-lambda-efs-for-openclaw-9c5) ·
[SnapStart comes to container images (InfoQ)](https://www.infoq.com/news/2026/09/lambda-snapstart-container-image/) ·
[Contradicting source — SnapStart not for container images (Pulumi)](https://www.pulumi.com/blog/aws-lambda-container-support/) ·
[Lambda cold start mitigation guide](https://hidekazu-konishi.com/entry/aws_lambda_cold_start_mitigation_guide.html) ·
[Serverless GPU cold-start benchmark](https://dev.to/mrzitoun/benchmarking-serverless-gpus-modal-vs-runpod-vs-replicate-cold-starts-2026-a5c) ·
[Modal / RunPod / Beam compared](https://introl.com/blog/serverless-gpu-platforms-runpod-modal-beam-comparison-guide-2025)
