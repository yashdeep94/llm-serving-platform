# Cold start on ECS Fargate — CPU llama.cpp, Qwen3.5-2B Q4_K_M

Researched 2026-12-09. Labels: **SOURCE** = primary vendor doc or code · **MEASURED** = benchmark with hardware stated · **VENDOR** = vendor claim, no method · **COMMUNITY** = user report · **DERIVED** = arithmetic from labelled inputs.

---

## Bottom line

**Cold start costs ~45–85 s, once, during `cdk deploy`, and nobody but the team ever sees it.** There is no Lambda-style "first request pays" path on ECS: the ALB does not route to a target until it has passed a health check, so a task still loading its model receives zero traffic.

**It is not worth engineering around.** Keeping one task warm costs **$0.158/hour**; a 15-minute graded test costs **~$0.04**. Engineering around a 60-second cold start to save four cents is not a trade worth making.

**Two things in this report are worth acting on, and neither is about cold start:**

1. **CDK defaults `healthCheckGracePeriod` to 60 s**, and our cold start may exceed it → ECS kills and replaces the task → a crash loop that reads as a deploy failure.
2. **ALB idle timeout defaults to 60 s** → long CPU generations produce 504s in the Artillery results that look like instability.

---

## 0. Premise correction: the image is 307 MB, not 1–2 GB

**MEASURED (from the registry, 2026-12-09):** the official `ghcr.io/ggml-org/llama.cpp:server` **arm64** manifest (digest `sha256:6a7b3531…`, version b13119) has 6 layers totalling **306.90 MB compressed** — one 250.54 MB layer, one 41.15 MB, one 15.17 MB, the rest trivial. It is a genuine multi-arch index with amd64/arm64/s390x.

The "1–2 GB image" only exists if the model is baked in: 307 MB + ~1.19 GiB ≈ **1.5 GB compressed**, because a Q4_K_M GGUF does not compress (see §2).

---

## 1. Phase breakdown — does image pull dominate?

### Correct phase names

**SOURCE**, [ECS task lifecycle]: image pull does **not** happen in PENDING. It happens in **ACTIVATING** — *"This is the state where Amazon ECS pulls the container images, creates the containers, configures the task networking, registers load balancer target groups, and configures service discovery."* PROVISIONING is ENI provisioning; PENDING is "waiting on the container agent"; target-group registration is also ACTIVATING.

### AWS's own verdict

**SOURCE**, re:Invent 2023 CON307 deck, slide 10: *"Downloading and extracting the container image(s) has the largest impact on task launch times on AWS Fargate."*

**SOURCE**, Fargate pull-behavior doc: *"container images or container image layers are not cached on the instance… the whole container image needs to be pulled… for each Fargate task. The time it takes to pull the images is directly correlated to the time taken to start a Fargate task."*

### Measured phase numbers

| Phase | Figure | Label / source |
|---|---|---|
| PROVISIONING→PENDING (ENI etc.) | median **~14.0 s**, range 10.6–17.0 s over 10 runs | MEASURED — Classmethod, 1 vCPU/2 GB, ap-northeast-1, derived from `createdAt`/`pullStartedAt`/`pullStoppedAt`/`startedAt`. Arch not stated |
| Fargate image pull, 1.3 GB image | **19,740 ± 527 ms** (n=5) baseline; **4,833 ± 1,075 ms** with SOCI v2 | MEASURED — AWS-authored paper, ECR same region (arXiv 2607.06868) |
| Pull scaling rate | *"Pull time scales linearly with image size at approximately 10 s/GB"* | MEASURED — same paper |
| Pull, 434 MB image on 1 vCPU | median **15.7 s** (≈28 MB/s — 1 vCPU is decompression-bound) | MEASURED — Classmethod |
| Container start from local image | **~350 ms** | MEASURED — same AWS paper, §V-C |
| llama.cpp model load | **no reliable figure found** at this size/arch — see §5 | — |
| ALB registration + first health check | 0–30 s at CDK defaults — see §4 | DERIVED from SOURCE |

### DERIVED budget — 4 vCPU ARM64, model baked in (~1.5 GB image), us-east-1, no SOCI

| Phase | Estimate |
|---|---|
| PROVISIONING + PENDING | ~10–17 s |
| Image pull + unpack (~1.5 GB @ ~10 s/GB) | ~15–20 s |
| Container create/start | ~0.5 s |
| llama.cpp read 1.19 GiB + warmup | ~2–10 s (page cache likely warm, see §5) |
| ALB register + 1 health check | ~15–40 s |
| **Total to first ALB-served request** | **~45–85 s** |

> **Verdict on "image pull dominates": half-confirmed.** Pull *is* the largest single phase and AWS says so explicitly — but at 1.5 GB it is only ~20 s of a ~45–85 s total. **ENI provisioning (~14 s) + ALB registration (~15–40 s) together exceed it.** Anyone optimising only the pull is optimising ~25–40% of the budget.

---

## 2. Model in image vs init container vs EFS

**The fact that kills the compression argument (MEASURED):** a Microsoft Tech Community teardown of LLM container cold start found the **4.9 GB of GGUF weights (56% of the image) gained essentially nothing from gzip**, while CUDA/system layers compressed to ~0.46×. **A Q4_K_M GGUF is near-incompressible — baking in 1.19 GiB adds 1.19 GiB to the compressed image, 1:1.**

| Option | Time to get 1.19 GiB local | Cost per task start | Notes |
|---|---|---|---|
| **(a) Baked into image** | **+~13 s** of pull (DERIVED @ 10 s/GB) | ~$0.00057 of Fargate time; ECR storage $0.128/mo (SOURCE, Price List) | **Billing starts at the image pull** (SOURCE, Fargate pricing) — this is billed time, not just latency. File lands in page cache during unpack |
| **(b) Init container from S3** | **~1–6 s** with ranged GETs (DERIVED) | ~$0.000032 (80 GETs); free in-region via gateway endpoint | **But** the init container's own image must also be pulled during ACTIVATING (SOURCE, task lifecycle — ECS pulls *all* images before starting containers), and `dependsOn: SUCCESS` serialises it before llama-server starts. Use a tiny init image or the saving evaporates |
| **(c) EFS mount** | **~2.4–5.4 s** Elastic; **~12 s** Bursting (DERIVED) | **$0.0384 every task start** on Elastic read throughput @ $0.03/GB (SOURCE, Price List) — **~1,200× option (b)** | One Zone forces single-AZ placement (SOURCE). Requires PV ≥1.4.0 |

**S3 throughput (SOURCE, AWS whitepaper — the current User Guide has dropped this number):** *"make concurrent requests for byte ranges of an object at the granularity of 8–16 MB. Make one concurrent request for each 85–90 MB/s of desired network throughput."* Single-stream ≈ 85–90 MB/s → **~14–15 s** for 1.278 GB (DERIVED). With ~15 parallel ranged GETs you are bounded by task network, not S3. First-byte latency **100–200 ms** (SOURCE).

**EFS traps (SOURCE, EFS performance specs):** One Zone read latency ~1 ms, per-FS read 3 GiBps, **per-client read 500 MiBps** (1,500 MiBps only with `amazon-efs-utils` ≥2.0 — *no reliable figure found* for what Fargate's `aws-fargate-supervisor` runs, so assume 500). **Bursting mode is a trap on a tiny filesystem:** burst floor 100 MiBps → ~12 s, then it collapses to the 1 MiBps metered minimum. Use **Elastic**. Also set lifecycle *Transition into Standard: on first access* — by default files move to IA after 30 days and **never come back** (SOURCE).

**Fargate network bandwidth: AWS publishes no per-task-size figure at all.** (SOURCE — absence confirmed across networking, task-size, quota and pricing pages.) The per-vCPU table that circulates online is the **EBS** performance table, not network: 4 vCPU = 5,000 IOPS / **120 MiBps** / 1,150 Mbps baseline, *"shared between the task's ephemeral storage and the attached volume."* That 120 MiBps is a real floor on how fast anything lands on disk — **~10 s for 1.19 GiB** (DERIVED).

> **Answer: (b) S3 with parallel ranged GETs through a gateway endpoint is fastest to first token and ~1,200× cheaper per start than EFS** — provided the init image is small. **Baking in makes the pull worse by roughly as much as it saves** (~13 s of pull vs ~1–6 s of download), and pull time is billed. But baking in is the simplest, has the fewest failure modes, and 13 s does not matter for this use case (§7).

---

## 3. SOCI lazy loading — does it help *here*?

**Requirements (SOURCE, ECS Fargate SOCI doc):** Linux PV 1.4.0; x86_64 **or ARM64**; **images must be in a private ECR registry** (so `ghcr.io/ggml-org/...` must be mirrored); **gzip or uncompressed only — zstd is not supported**, so SOCI and the zstd trick are mutually exclusive; **SOCI Index Manifest v2 only**, which changes the image digest and needs a re-push; AWS recommends it only for images **>250 MiB compressed**.

**AWS-published Fargate numbers (MEASURED, AWS-authored paper, Table V, n=5):** 1.3 GB image **19,740 ± 527 ms → 4,833 ± 1,075 ms (4.1×)**; 2.5 GB image **5,088 ± 1,297 ms** — pull time becomes roughly constant with image size. Note the **±1,075 ms variance**: SOCI pull on Fargate is noticeably less consistent.

### Does it help when the big thing is a model file read in full at startup?

The sources **genuinely conflict**:

- **Against** (SOURCE, AWS "Under the hood" blog + CON307 slide 49): SOCI's benefit shrinks when the workload *"needs to access all the image data quickly after application startup"* or *"frequently accesses filesystem metadata."* **That is a literal description of llama.cpp reading a GGUF.**
- **Against** (SOURCE, Lambda SOCI doc — different implementation, same mechanism): *"Lambda does not download the remainder of the image in the background"* — pure on-demand.
- **For** (MEASURED, AWS paper §IV-E): on a synthetic 1 GB image SOCI gave a consistent **1.35× speedup at every access density including 100%**, because lazy fetch pipelines with execution. Fargate's SOCI *does* run a background prefetcher (§III-E), unlike Lambda's.
- ⚠️ **Internal inconsistency:** that paper's **abstract claims a crossover at 80% access density**, but **§IV-E says "No crossover was observed."** Do not cite the 80% figure — the measured table contradicts it.

**Assessment (DERIVED):** the pipelining argument assumes the container has *compute* to overlap with the fetch. llama.cpp's startup is pure sequential I/O — there is nothing to overlap. The 1.19 GiB crosses the wire either way; SOCI only converts a bulk layer download into 80+ FUSE range requests at 10–50 ms first-access latency each (SOURCE, §III-F). **SOCI reliably saves the 307 MB of base image never fully read; it does not save the model.**

**Is there an AWS number for the model-file case? No — no reliable figure found.** The one public attempt (dev.to, Ollama + DeepSeek-R1 1.5B on ECS) states no image size, no task size, no sample count, and its ">50%" claim has its data only in an unreadable screenshot; the author even notes Fargate sometimes fails to select the SOCI snapshotter when an index exists. **COMMUNITY, do not rely on it.**

> **Verdict: not worth it for this stack.** ECR mirror + index generation + v2 re-push buys maybe 10–15 s on a one-off deploy, with added variance and a new failure mode.

---

## 4. ⚠️ Health checks — the part that will actually bite

### The correction that matters most

**SOURCE**, ECS best practices, verbatim:
> *"**For newly registered targets, only a single successful health check is required to consider the target healthy, regardless of the healthy threshold count setting.** The healthy threshold count only applies when a target is transitioning from an unhealthy state back to a healthy state."*

ELB docs agree: *"The load balancer starts routing traffic to a newly registered target as soon as the registration process completes and the target passes the first initial health check, irrespective of the configured threshold."*

**So `HealthyThresholdCount: 5` costs nothing on a cold start.** At CDK's default `interval: 30 s` you wait **0–30 s** for that one check, plus registration (`Elb.RegistrationInProgress`, duration undocumented). AWS's recommended speed-up is interval 5 s + healthy threshold 2 → *"the health-check process takes 10 seconds compared to the default of two minutes and 30 seconds"* — but note that 2:30 is the **unhealthy→healthy recovery** case, not cold start.

### What `healthCheckGracePeriodSeconds` actually does

**SOURCE**, CreateService API: *"The period of time… that the Amazon ECS service scheduler **ignores unhealthy** Elastic Load Balancing, VPC Lattice, and container health checks after a task has first started. If you do not specify a health check grace period value, the default value of 0 is used."*

**It does not delay traffic. It only stops ECS from killing a slow-starting task.**

### 🚨 The concrete trap in our stack

**SOURCE**, CDK docs: `ApplicationLoadBalancedFargateServiceProps.healthCheckGracePeriod` — *"**Default: defaults to 60 seconds** if at least one load balancer is in-use and it is not already set."*

Our DERIVED cold start is **~45–85 s**. **If model load pushes past 60 s, ECS starts killing and replacing the task, and we get a crash loop that looks like a deploy failure.**

Same risk on the container health check: ECS `healthCheck` defaults are interval 30 s, timeout 5 s, **retries 3**, **`startPeriod` disabled** (SOURCE, task definition parameters) → **90 s to UNHEALTHY**. `startPeriod` maxes at 300 s.

> **Set `healthCheckGracePeriod` to 180–300 s and `startPeriod` to 120–300 s.**

### And use HTTP, not TCP

`llama-server` binds the HTTP port **before** loading the model (SOURCE, `tools/server/server.cpp:760`) and returns **503 `{"message":"Loading model"}`** on `/health` until ready (SOURCE, `tools/server/README.md` 489–499).

> **A TCP health check passes immediately and tells you nothing. Use the HTTP `/health` path** — it is correctly gated and exempt from API-key auth.

### Total `cdk deploy` → first served request

**No reliable published figure.** CloudFormation creates the ECS service last and polls `DescribeServices` until it stabilises (SOURCE, AWS DevOps blog); AWS publishes no duration for ALB provisioning or service stabilisation. DERIVED from the pieces: ALB creation (minutes) + VPC/ECR + ~45–85 s task start. One dev.to LLM-on-Fargate write-up estimates "~6 minutes" for a comparable stack (COMMUNITY, no method).

---

## 5. Does llama.cpp have anything that shortens model load?

Verified against llama.cpp master as of 2026-12-09.

### The big one — mmap is NOT lazy on Linux

**SOURCE**, `src/llama-mmap.cpp:710-752`:
```c
#ifdef __linux__
    posix_fadvise(fd, 0, 0, POSIX_FADV_SEQUENTIAL);
    if (prefetch && lazy_ranges.empty()) { flags |= MAP_POPULATE; }
#endif
```

`init_mappings(prefetch=true)` is called unconditionally (`llama-model.cpp:2027`), and `lazy_ranges` is non-empty only for **tensors >4 GiB** (`llama-model-loader.cpp:1190-1193`). **A 1.19 GiB Q4_K_M model has no lazy tensors, so `MAP_POPULATE` applies and the whole file is read synchronously inside `mmap()`.**

Open PR #28055 proposes removing this; `@ggerganov` (2026-09-28): *"I'm just not familiar with the purpose of this flag so can't tell if the change makes sense."* **Not merged.**

> **So mmap does not mean "loaded fast, slow first token" — on current Linux master it means "loaded slow, fast first token."**

And the alternative is measurably worse: on an ARM64 CPU-only device with page cache dropped, removing `MAP_POPULATE` got `/health` to 200 in **4.7 s instead of 9.3 s**, but the first prompt then faulted pages in at **0.3 GiB/s vs 1.8 GiB/s**, making the **total 5% worse** (MEASURED, PR #28055, `@pt7777`). Moving the cost to the first request also moves it to a slower code path.

### Load modes

**SOURCE**, `llama-server(1)`, default `auto`: `auto` (mmap unless unsupported) · `none` · `mmap` · `mlock` · `mmap+mlock` · `dio`. The old `--mmap`/`--mlock`/`--dio` flags were deprecated around b10875.

- **`dio` (DirectIO):** disables mmap, opens `O_DIRECT`, bypasses page cache, reads single-threaded into anonymous RAM (RSS rises by the full model size). **Evidence is split:** PR #18012 reports 110 s → 10.5 s on a DGX Spark with GPT-OSS-120B; in the *same PR* `@lemmi` measured `--no-mmap` going **17.5 s → 36.2 s** on btrfs RAID0, with raw direct I/O 3.3× slower than buffered. **Disabled by default in PR #19109** after OOM reports. No reliable figure at 1–2 GiB or on ARM64 servers. Its benefit is avoiding page-cache double-buffering on 100 GB models. **Not our lever.**
- **`mlock`:** pins pages after faulting them in. With `MAP_POPULATE` already doing the read, adds essentially nothing for a model that fits in RAM. Needs `--ulimit memlock` / `IPC_LOCK` or it warns and continues.
- **`--no-warmup`:** warmup is **not** an empty run despite the log string — it is a real decode of **2 tokens (BOS+EOS)**, one full forward pass over every weight (SOURCE, `common/common.cpp:1514-1552`). **But disabling it doesn't skip the pre-ready compute:** `common_context_can_seq_rm()` runs *another* unconditional 2-token decode at `server-context.cpp:1510` regardless. **`--no-warmup` saves roughly one 2-token forward pass. Not a lever — and leaving it on protects p99.**
- **No parallel tensor loading exists for CPU.** `load_all_data` is a single loop; the `std::async` paths are GPU upload and optional tensor validation. There is no `--load-threads`.
- **`/models/sse`** streams load progress (0.0–1.0, throttled to 200 ms) and is allowed through the 503 middleware — **that is our instrumentation** if we want real numbers instead of estimates.

### Page cache across tasks: structurally unavailable

Each Fargate task is a fresh single-tenant instance, so every start is a cold read (SOURCE, Fargate pull-behavior). The "second load is faster" effect cannot be exploited across tasks.

**However (DERIVED, worth testing):** whether baked in or downloaded by an init container, the model is *written to local ephemeral storage seconds before llama-server reads it* — so it may still be in page cache, making the `MAP_POPULATE` read near-memcpy speed. **This is an argument for local-disk approaches over EFS**, and it is cheap to confirm from the `load time` line.

### Measured load throughput, for context

**No reliable figure for a 1–2 GiB Q4 GGUF on CPU ARM64.** What exists:
- ARM64 CPU-only, cold cache, 15.1 GiB Q4_K_S: *"reads the whole file at about 1.8 GiB/s and is ready after 9.3 s"* (MEASURED, PR #28055)
- Graviton4 r8g.24xlarge, 353 GiB Q4_0: `load time = 169556.41 ms` → ~2.08 GiB/s (MEASURED, Arm Learning Paths)
- At 1.8–2.1 GiB/s, 1.19 GiB would be **~0.6 s** — **but those are NVMe/local-SSD boxes.** Our binding constraint is Fargate ephemeral storage at a documented **120 MiBps** for 4 vCPU → **~10 s** (DERIVED). The truth is between, depending on page cache. **Quote a range, not a number.**

Note `load time` in llama.cpp's own output is deliberately re-measured *through the first eval* to capture deferred faults (SOURCE, `src/llama.cpp:337-340`), so it already includes warmup.

---

## 6. Scale-out mid-load-test — confirmed useless

The chain, all SOURCE:

| Step | Time |
|---|---|
| ECS metrics to CloudWatch | *"metric data is automatically sent to CloudWatch in 1-minute periods"* |
| Target-tracking alarm evaluation (3 datapoints, standard construction) | ~3 min |
| Task launch to ALB-serving | ~45–85 s (DERIVED, §1) |
| Scale-out cooldown default for ECS | **300 s** |
| **Total before new capacity takes traffic** | **~4–6 min** |

In a 15-minute test the second task arrives around minute 5–7 and then sits mostly idle while Artillery is already past its ramp.

**Can it be made useful?** Only by cheating the *detection* step, not the launch step: pre-set `desiredCount: 2` before the test, or use a **scheduled scaling action** to raise capacity before the run. Both are "don't autoscale", not "autoscale faster". **Nothing configurable shortens ~14 s of ENI provisioning + ~20 s of pull + ~30 s of health check.**

One more reason not to bother: with `desiredCount: 1` and CDK's default `minHealthyPercent: 50` / `maxHealthyPercent: 200`, a *redeploy* mid-test would start the new task before stopping the old (SOURCE, rolling update doc) — but a *scale-out* adds a task that will not take traffic for minutes.

---

## 7. What the user actually experiences — three different things

**(a) Cold start the team sees during deploy — REAL, and the only one that matters.**
~45–85 s per task launch (DERIVED), inside a `cdk deploy` that takes several minutes anyway. Watched once. Cost: patience, and ~$0.00057 of billed Fargate time.

**(b) Cold start a user sees mid-session — DOES NOT EXIST** with `desiredCount: 1` and a pre-warmed task.
The ALB only routes to targets that have passed a health check (SOURCE). A task still loading its model is in `initial` state and receives zero traffic. **There is no "first request pays the cold start" path on ECS the way there is on Lambda.** The only ways a user could see it: the task dies and is replaced mid-demo (→ 503s until the replacement is healthy — exactly the crash-loop risk from §4), or someone redeploys mid-demo.

**(c) Cold start in the Artillery numbers — NO**, if the task is already healthy when Artillery starts. Nothing in the cold-start path is on the request path.

What *will* show up in p95/p99 and is easy to misattribute to "cold start":
- **First-request effects inside llama.cpp** — largely eliminated by the default warmup + the probe decode, both of which complete before `/health` returns 200. **A genuine argument for leaving `--no-warmup` off.**
- **ALB idle timeout 60 s** (CloudFormation default) vs long CPU generations — a real source of mysterious 504s on a 2B doing long completions on 4 vCPU. **Check this before blaming cold start.**
- **CPU contention** once concurrency exceeds what 4 vCPU can serve.

> **Procedure for the graded run:** deploy → wait for the target to be healthy → hit `/health` and one real completion by hand → *then* start Artillery. Cold start is now invisible to every audience.

---

## 8. Scale-to-zero without paying cold start on the first token

**Short answer: not on Fargate. There is no Fargate equivalent of Lambda provisioned concurrency or EC2 Auto Scaling warm pools.**

| Option | Verdict |
|---|---|
| **Tiny always-on task** | ✅ **This is the answer.** 4 vCPU + 8 GiB Linux/ARM in us-east-1 = **$0.158/hour** (DERIVED from SOURCE: $0.03238/vCPU-hr + $0.00356/GB-hr, per-second billing, 1-min minimum). A 15-minute graded test = **~$0.04**. A whole day = **$3.79** |
| **Scheduled scaling before the demo** | ✅ **The automated version of the above.** Application Auto Scaling scheduled actions set min/max on a cron and *"can trigger a scaling activity immediately without waiting for the cooldown period to expire"* (SOURCE). Raise `minCapacity` 10 min before the slot |
| **Scale to zero via `ALBRequestCountPerTarget`** | ⚠️ Possible but self-defeating. SOURCE: *"When a metric emits real 0 values to CloudWatch (for example, ALBRequestCountPerTarget), Application Auto Scaling can scale in to 0… the scalable target's minimum capacity must be set to 0."* But scaling back up is the §6 chain — ~4–6 min — and the first user eats all of it as 503s. **Dismiss for a live demo** |
| **Fargate Spot** | ⚠️ Legitimate *cost* lever, not a cold-start one. ARM64 Fargate Spot supported since 2024-09-06 (SOURCE) at up to 70% off → ~$0.05/hr. But a Spot interruption mid-graded-demo is an uncompensated risk for $0.10 |
| **Lambda (container image) + SnapStart** | ❌ **Dismiss.** SnapStart supports Java 11+, Python 3.12+, .NET 8+ — *"Other managed runtimes… and OS-only runtimes are not supported"* (SOURCE). A C++ `llama-server` is an OS-only runtime. SnapStart also does not support EFS or ephemeral storage >512 MB. Provisioned concurrency would work but is strictly worse than leaving a Fargate task up |
| **SOCI / zstd / dio / `--no-warmup`** | Shave seconds off (a), change nothing about (b) or (c) |

---

## Gaps stated rather than guessed

1. **No reliable figure exists for llama.cpp model-load time at ~1.2 GiB on CPU ARM64.** Public measurements are all NVMe boxes at 1.8–2.1 GiB/s; Fargate ephemeral storage is documented at 120 MiBps for 4 vCPU.
2. **AWS publishes no Fargate per-task network bandwidth figure at all.**
3. **No AWS-published SOCI number for the model-file-read-in-full case**, and the one AWS paper addressing access density contradicts itself between abstract and results table.

**All three would be settled by one instrumented task launch** reading `pullStartedAt` / `pullStoppedAt` / `startedAt` plus llama.cpp's own `load time` line.
