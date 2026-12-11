# Research — Capacity Signalling, Autoscaling, Health and Evidence

Verified **2026-12-09** against `docs.aws.amazon.com` unless tagged **[blog]**, **[community]**
or **[unverified]**.

---

## 1. ⭐ ALB Target Optimizer — AWS shipped `--parallel N` as a load-balancer feature

**Launched 20 Nov 2025.** This is the most directly relevant thing found on this axis.

You set a **target control port** on the target group (immutable after creation) and run AWS's
agent as an **inline proxy in front of the app** — image
`public.ecr.aws/aws-elb/target-optimizer/target-control-agent:latest`, configured with
`TARGET_CONTROL_DATA_ADDRESS`, `TARGET_CONTROL_CONTROL_ADDRESS`,
`TARGET_CONTROL_DESTINATION_ADDRESS` and **`TARGET_CONTROL_MAX_CONCURRENCY` (0–1000, default 1)**.

The agent tracks in-flight requests and **signals the ALB when the target can accept another one.**
**When no target is ready the ALB returns HTTP 503 immediately.**

> ### Why this matters so much here
> AWS's stated use case is *"compute-intensive workloads… such as complex data processing or
> inference"* where each instance handles very few concurrent requests. **That is exactly
> `--parallel 4`.** Set `MAX_CONCURRENCY = N` and the load balancer will never oversubscribe a
> slot — admission control moves from our gateway code into AWS's own backpressure.
>
> **Either answer is a good slide.** Adopt it and we have AWS-native backpressure that turns
> saturation into instant 503s. Reject it and we reject a named, dated AWS feature with reasons —
> which is a stronger position than not knowing it exists.

Metrics it adds: `TargetControlWorkQueueLength`, `TargetControlRequestCount`,
`TargetControlRequestRejectCount`, `TargetControlActiveChannelCount`,
`TargetControlChannelErrorCount`.

**Limitations, all documented:** routing forced to **round robin only** · **sticky sessions
unsupported** · **WebSocket requests return HTTP 501** · more LCU usage · the control port can
**never** be changed.

> ⚠ **[unverified]** No AWS doc confirms ECS/Fargate support or shows a sidecar example. It is an
> ordinary container image and an `awsvpc` task shares a network namespace, so a sidecar *should*
> work **[community]** — but the control port is immutable, so **prototype before committing.**
>
> **Also note the collision:** it forces round robin, and `least_outstanding_requests` is the
> correct algorithm for variable-length generations. **You cannot have both.**

## 2. AWS's own docs describe our system and recommend our metric

`capacity-autoscaling-best-practice.html` calls this shape a **"worker-based server"**: *"there's
always a maximum concurrency… If the concurrency limit is reached, the application places
additional requests into a backlog queue."*

Its recommendation, verbatim:

> *"Request concurrency is usually the best metric… have your application report them to
> CloudWatch. Each replica… can publish the number of concurrent requests as a custom metric at a
> high frequency… at least once every minute… take the total concurrency and divide it by the
> number of replicas."*

**Quote this on a slide.** It is AWS independently prescribing the design.

⚠ **Raw queue depth fails target tracking's requirement.** AWS: the metric *"must increase or
decrease proportionally to the capacity"*, and a policy on raw depth *"can cause your service to
scale out far beyond what the workload requires."* **Normalise: `busy_slots / running_tasks`.**
Use metric math (`e1 = m1 / m2`) rather than pre-dividing; the divisor **`AWS/ECS LiveTaskCount`**
is documented as *"well suited for auto scaling alarms"* and is **free**.

## 3. ⚠ Autoscaling cannot help inside a 15-minute load test

AWS's own benchmark (ECS faster-autoscaling announcement, 18 Jun 2026), target tracking on CPU:
60 s metrics → trigger at **363 s**, tasks provisioned at **386 s**. 20 s metrics → **86 s** /
**109 s**. *"Provisioned" means running, not useful.*

| Stage | target tracking, 60 s | step scaling, 10 s high-res |
|---|---|---|
| metric publish + ingest | 0–60 s | 0–10 s |
| alarm evaluation | ~60–180 s **[inferred]** | 10–30 s |
| actuation | ~10–30 s | ~10–30 s |
| task to RUNNING | ~30–60 s **[community]** | ~30–60 s |
| **model load (ours)** | **60–240 s** | **60–240 s** |
| **total** | **≈ 5–8 min** | **≈ 2–5 min** |

> ### The slide
> **Even in the best case, autoscaling cannot respond inside the Artillery window, because model
> load alone is 60–240 s and dominates every other term.** Say it to the TA before they find it —
> owning it beats being caught by it. **The answer is to pre-scale, not to react.**

⚠ **Trap:** the 76%-faster ECS autoscaling applies **only to the predefined
`ECSServiceAverageCPUUtilizationHighResolution` / `…Memory…` metrics.** A custom busy-slots metric
**does not get the fast path.**

⚠ **Target tracking evaluates at one-minute granularity** and therefore **throws away sub-minute
data.** High-resolution metrics + target tracking is wasted money. **High-res only pays off with
step scaling** — and AWS's queue-scaling doc recommends exactly that: *"publish a high-resolution
queue metric every 10 seconds and configure a scale-out alarm to breach on a single data point."*

## 4. Health checks — the fact that defeats the obvious defence

> *"The load balancer starts routing traffic to a newly registered target as soon as the
> registration process completes and the target passes the first initial health check,
> **irrespective of the configured threshold**."*

**`HealthyThresholdCount` does not apply at initial registration. One passing check = live
traffic.** Raising the threshold buys nothing on startup.

**So the health endpoint itself must be honest.** That is the entire defence against the
TCP-check hazard: a `/ready` that returns **503 until the model is loaded and slots are
initialised**, and 200 only after.

`healthCheckGracePeriodSeconds` stops ECS **killing** the task. `/ready` stops the ALB **routing**
to it. **Both are needed; they solve different problems.**

⚠ Container `healthCheck.startPeriod` **maxes out at 300 s**. ~~Against a 240 s worst-case model
load that is thin.~~

> ✅ **Corrected 2026-12-09 — the 240 s worst-case model load is withdrawn, and this risk is
> downgraded.** The dedicated cold-start pass (`cold-start-fargate.md`) costed every phase:
> **total cold start is ~45–85 s**, of which the model read is **~2–10 s**. There is no path to
> 240 s on this model at this size. **`startPeriod 300` is comfortable, not thin.**
>
> But the *reason* to set it high is unchanged and now better evidenced: **CDK defaults
> `healthCheckGracePeriod` to 60 s** when a load balancer is attached, which is *shorter than our
> real cold start*. Leaving the default produces a kill-and-replace loop that reads as a broken
> deploy. The numbers changed; the instruction did not.

## 5. The money chart — 429 versus 504, in two different namespaces

A 429 comes from **our gateway**, so it lands in a *target* counter. A 504 comes from **the ALB**,
so it lands in an *ELB* counter. Two different series on one graph:

| | graceful 429 | saturated 504 |
|---|---|---|
| `HTTPCode_Target_4XX_Count` | **rises** | flat |
| `HTTPCode_ELB_504_Count` | **flat at 0** | **rises** |
| `TargetResponseTime` | **low and flat** — rejection is instant | **climbs to the idle timeout and pins** |
| `HealthyHostCount` (Minimum) | steady | may dip |

> **That contrast is the clearest possible proof of graceful degradation**, and it needs no
> narration. Pair it with flat `TargetResponseTime` under rising `RequestCountPerTarget`.

Two corrections to what gets put on slides:

- ⚠ **`SurgeQueueLength` does not exist for ALB.** Classic Load Balancer only. **Cut it** — and if
  a TA asks, knowing that is a point in our favour.
- ⚠ **`RejectedConnectionCount` is the *ALB's* connection ceiling, not our app's.** At our scale it
  is flat zero. **Do not present it as the rejection metric** — that is the classic misread.

`TargetResponseTime` measures time until the target sends **response headers** — for a streaming
response that is effectively **TTFT as the ALB sees it**, and it supports `pNN.NN` percentiles.
Best single latency metric available without instrumenting anything.

## 6. Metrics: resolution, cost, and EMF

- High resolution = `StorageResolution: 1`; alarms may then use a **10 s or 30 s** period.
- **High-res metrics are not priced differently per metric** — same $0.30/metric/mo tier. The cost
  is call volume, plus **high-resolution alarms at $0.30/alarm/mo vs $0.10**.
- ⚠ **The CloudWatch pricing page contradicts itself on `PutMetricData`** — $0.01 per *million* in
  the text, $0.01 per *1,000* in worked Example 6. **Do not quote a figure.**
- ⚠ A brand-new metric takes **up to 2 minutes** to be readable and **up to 15 minutes** to appear
  in `list-metrics`. **Publish a zero at startup so the metric exists before the TA arrives.**

**Verdict on resolution: 10 seconds, not 1 — and the reason is evidence, not scaling.** A
15-minute test at 60 s gives **15 points per series**, too coarse to show a saturation knee. At
10 s it gives **90**.

**EMF is not cheaper.** You pay logs ingest ($0.50/GB) **and** the generated custom metrics. It
wins on *per-request* publishing and on landing TTFT as both a metric and a queryable log event.
⚠ And on ECS, unlike Lambda, **stdout does not auto-extract EMF** — it needs the CloudWatch agent
as a sidecar on tcp/udp **25888**. ⚠ A high-cardinality dimension such as `requestId` creates
**one custom metric per unique value** — a bill detonation.

> **For a 15-minute demo: plain `PutMetricData` with statistic sets, flushed every 10 s.** Fewer
> moving parts than a CW-agent sidecar. ⚠ Caveat: **statistic sets cannot produce percentiles** —
> publish raw values or compute percentiles in-process if p95 TTFT goes on a slide.

## 7. Warming — what is real and what is not

**There is no Fargate warm pool.** EC2 Auto Scaling warm pools do not apply. Do not claim one.

| | Feature | Use |
|---|---|---|
| **1** | **Scheduled scaling** (`scaleOnSchedule`) | **The correct answer for a scheduled load test.** Raise `minCapacity` before the window. AWS: a scheduled action *"can trigger a scaling activity immediately without waiting for the cooldown"*, and explicitly recommends combining scheduled + target tracking *"when capacity is needed immediately."* **Pre-warming as a first-class feature, not a hack.** |
| **2** | `minCapacity > 1` | keeping a spare is just floor capacity |
| **3** | **Task scale-in protection** | the task sets `ProtectionEnabled=true` while generating, so scale-in cannot kill it mid-stream. **Wrap it around slot occupancy** — strong Defend material |
| **4** | ALB **slow start** (30–900 s) | ⚠ **reject with reasons:** incompatible with `least_outstanding_requests` *and* `weighted_random`, and it solves JIT warm-up, not model loading. A task is loaded or it is not; a linear ramp is the wrong shape |

## 8. Deployment circuit breaker

**Enable it — on a successful deploy it costs exactly zero extra time.** It only acts on failure.

⚠ **But the failure cost is large.** `BOUNDED_PERCENT` (default) computes `0.5 × desiredCount`
**clamped to a minimum of 3**, so at our size it is always 3 failures — each burning a full task
start plus the 300 s grace period. **≈ 15–20 minutes before it rolls back.** During the demo that
is fatal. *(Recomputed 2026-12-09 against the measured 45–85 s task start rather than the old
240 s estimate: 3 × (85 s start + 300 s grace) ≈ **19 minutes**. The conclusion stands — if
anything the grace period, not the model load, is what makes this so slow.)*

> **Set `thresholdConfiguration={type=COUNT,value=1}` and `resetOnHealthyTask=false`** for the
> demo stack — fail on the first bad task, not the third.
>
> ⚠ **Rollback requires a prior deployment in `COMPLETED` state. With none, the deployment simply
> stalls with no tasks launched.** **Do one known-good deploy well before 17 December.**

`earlySuccessCriteria` (`healthyPercent`) completes a rolling deployment once a chosen percentage
is healthy — a real lever for shortening a live-demo deploy.

## 9. Dashboards in CDK — reproducible evidence

`new cloudwatch.Dashboard(...)` is fully supported. Two settings matter for screenshots:

- ⚠ **`periodOverride: INHERIT`** — the default is `Auto`, which **silently re-periods every graph
  to fit the time range**, throwing away the 10-second resolution you paid for.
- **`start` / `end`** pinned to an absolute ISO-8601 window so the dashboard reopens on exactly the
  load-test window. (`defaultInterval` and `start` are mutually exclusive.)

**Three dashboards are free**, $3/month after.

---

## Recommended configuration

**Publish** `busy_slots`, `queue_depth`, `slots_total`, TTFT, tokens/sec — namespace
`Capstone/Gateway`, **dimension `{ServiceName}` only**, `StorageResolution: 1`, flushed via
`PutMetricData` every **10 s**. Publish a `0` at startup.

**Scale** with **step scaling, not target tracking**: `scaleOnMetric`, `evaluationPeriods: 1`
(the CDK default, and exactly AWS's "breach on a single datapoint" advice), metric period 10 s,
scaling metric `e1 = Sum(busy_slots) / LiveTaskCount`, target ≈ `0.7 × N`,
`cooldown: 300 s` ≈ model load time. ~~`minCapacity: 2`, `maxCapacity: 6`.~~

> ### ❌ Corrected 2026-12-09 — `minCapacity: 2` contradicts three other files
> - `../05_what-to-build.md` §4 **explicitly skips multi-task autoscaling**, because model load
>   time makes scale-out useless inside a 15-minute window. That reasoning still holds.
> - Every figure in `../02_cost-model.md` assumes **one** inference task. A second adds
>   **$0.1975/hr** and destroys the "D3 on Graviton is cheaper than D2" finding.
> - **Two *gateway* tasks break the in-process limiter and cache** — `state-and-storage.md` §3:
>   *"N gateway tasks = each user gets N× their quota… no amount of care in the Python fixes it."*
>
> **Use `minCapacity: 1` for inference.** The one place a second task is defensible is **X10**
> (`../11_combinations.md` §5): autoscale the *gateway*, which has no model to load, and accept
> that doing so forces the state out of the process. That causal chain is itself the argument for
> the shared store.
**`scaleOnSchedule` to raise `minCapacity` before the TA's window — this, not reactive
autoscaling, is what makes the demo work.** Add task scale-in protection.

**Health:** `/ready` returning 503 until loaded · `interval 10` · `timeout 5` ·
`healthyThresholdCount 2` · `unhealthyThresholdCount 5` · `matcher '200'` ·
`deregistration_delay 60` · `idle_timeout 120` · `healthCheckGracePeriodSeconds 300`

> ⚠ **`idle_timeout 120` silently doubles the budget the entire `safe max_tokens` table is
> derived from** (`../04_decisions.md` §2 assumes the 60 s default). Raising it is reasonable —
> but **re-derive that table if you do**, and say on the slide that you changed it. Likewise
> `deregistration_delay 60` is shorter than the 28–54 s service time plus queue wait, so a
> deploy mid-generation will cut streams; 120 s is the safer value.
(**raise from the reference's 240**) · container `startPeriod 300` (the documented maximum).
Routing `least_outstanding_requests` — **unless** Target Optimizer is adopted, which forces round
robin. **No slow start either way.**

**Dashboard:** one, `periodOverride: INHERIT`, pinned window, five panels — busy_slots/task vs
target · `TargetResponseTime` p50/p95/p99 · **`HTTPCode_Target_4XX_Count` vs
`HTTPCode_ELB_504_Count`** · `RequestCountPerTarget` + `HealthyHostCount` (Minimum) ·
`LiveTaskCount` vs desired.

## Conflicts and unverified

1. **20-second fast autoscaling is CPU/memory predefined-metric only** — our custom metric does not get it.
2. **Target tracking discards sub-minute data** — high-res + target tracking is wasted.
3. **CloudWatch pricing self-contradicts on `PutMetricData`** — do not quote.
4. **Target Optimizer on Fargate is unverified**, and the control port is immutable. Prototype first.
5. Target-tracking alarm datapoint counts are **not documented**; the 60–180 s estimate is inference.
6. ~~**Fargate task start (~30–60 s) has no official figure** — community only.~~
   ✅ **Resolved 2026-12-09.** Phase-by-phase MEASURED figures now exist in
   `cold-start-fargate.md` §1: ENI ~10–17 s (n=10), image pull ~10 s/GB (AWS-authored paper, n=5),
   container start ~350 ms, ALB register + one check 0–30 s. **Total ~45–85 s, DERIVED from
   measured parts.** Three gaps remain and are stated there: no published llama.cpp load figure
   at ~1.2 GiB on ARM64, no AWS Fargate per-task *network* bandwidth figure at all, and no AWS
   SOCI number for the read-the-whole-file case.
7. ~~**`startPeriod` max 300 s** is thin against a 240 s model load.~~
   ✅ **Resolved** — the 240 s figure was never sourced and is withdrawn. See §4 above.
8. **`SurgeQueueLength` does not exist on ALB.**
