# 03 — "The Obvious Unit Is the Wrong Unit" — the spine of the presentation

Yash's observation: **per-hour vs per-token is itself a presentation point.** It is, and it is
bigger than one slide — it is the thread that ties the whole talk together, because **the same
mistake appears three times in this system** and the course already taught the lesson once.

---

## 1. The reconciliation, stated precisely

| Unit | Measures | Fact about |
|---|---|---|
| **$ / hour** | what you **buy** | the **infrastructure** |
| **$ / 1M tokens** | what you **use** | the **workload** |
| the gap | **idle capacity** | your **utilisation** |

A worked check, and it contains a trap:

| Utilisation | CPU $/1M tok | GPU $/1M tok |
|---|---|---|
| 1% | $489.83 | $11.18 |
| 10% | $48.98 | $1.12 |
| 100% | $4.90 | $0.11 |

> **Utilisation cancels. The ratio is 44x at every single row.**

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

> ### ❌ Correction, 2026-12-09 — the sentence that used to follow was a sleight of hand
>
> It said: *"'GPU is cheaper per token' is true at all loads, and the common explanation — 'GPUs
> only pay off at high utilisation' — is **wrong as stated**."*
>
> **The arithmetic above is right; that conclusion does not follow from it.** Each row compares
> the two platforms **at their own utilisation, not at the same workload.** CPU at 1% is 0.11
> tok/s. GPU at 1% is 20 tok/s. Those are not the same system doing the same job, so the ratio
> between them is not a decision.
>
> **Hold the workload fixed instead** — 11 tok/s, the design's actual operating point:
>
> | at 11 tok/s sustained | $/hr | utilisation | **$/1M tokens** |
> |---|---|---|---|
> | Fargate CPU | $0.1975 | ~100% | **$4.90** |
> | g6.xlarge GPU | $0.8048 | ~0.55% | **$20.32** |
>
> **The CPU is 4x cheaper at our actual load.** Which is precisely *"GPUs only pay off at high
> utilisation"* — the claim this file set out to refute. It is also exactly what
> `02_cost-model.md` §4 already says with its **break-even at ~45 tok/s**. The two files
> contradicted each other and nobody noticed.
>
> **A grader who spots this in a file whose thesis is "the obvious unit is the wrong unit" will
> enjoy it a great deal.** Drop the refutation; keep the granularity argument, which is the real
> insight and survives untouched. **The chart to show is $/hr against *absolute* sustained
> tokens/sec** — which is what §5 of this file already specifies.

The reason CPU wins below ~45 tok/s is **granularity**:

> You cannot buy a tenth of a GPU. The smallest unit is too large for small load, so you pay for
> capacity you cannot use. **An idle GPU wastes $0.80/hr; an idle CPU task wastes $0.20/hr.**

That distinction — *efficiency vs granularity* — is the kind of thing that separates an answer
that sounds right from one that is right. **It is also why serverless GPU (`00_design-catalogue.md` D11, 2-4 s cold
starts) is interesting: it makes the purchasable unit small.**

### ⚠ Correction — and it is the better slide

**"You cannot buy a tenth of a GPU" stopped being true on 18 November 2026,** three weeks before
this presentation. AWS added GPU support to Lambda Managed Instances, and the supported list
includes **`g6f` and `gr6f` — *fractional* L4 instances sold in 3, 6 and 12 GB slices**, with
scale-to-zero and a documented `PerExecutionEnvironmentMaxConcurrency` (default 4, max 48).

**Our 1.3 GB Q4 model fits in the 3 GB slice.** See **D15** in `00_design-catalogue.md`.

> **Do not quietly patch this out of the talk — lead with it.**
>
> *"The granularity argument is the reason CPU wins below 45 tokens a second. Three weeks ago AWS
> made it fractional. The economics we built this system around have a shelf life, and we can
> tell you exactly when it expires: at 45 sustained output tokens per second, or whenever the
> billing granularity gets finer than the workload — whichever comes first."*
>
> An argument with a stated expiry date is a stronger argument than one presented as permanent,
> and **no other group will have noticed a release from three weeks ago.**

The underlying principle survives intact and gets sharper: **what matters is not the price of the
unit, it is whether the unit is smaller than your workload.** Fractional GPU does not refute that
— it is that principle being applied by AWS.

---

## 2. The same mistake, three times in one system

| Where | The obvious (billing/provisioning) unit | The right (work) unit | Taught in |
|---|---|---|---|
| **Rate limiting** | requests | **tokens** — one request is 50 or 5,000 | week 10, note 55 |
| **Capacity** | tasks, or vCPU | **slot-seconds** — `slots = rate x service_time` | week 3 pool rule |
| **Cost** | $ per hour | **$ per million tokens** | *our finding* |

**Every row has the same shape: the obvious unit is the one the vendor bills you in, and the right
unit is the one the work is actually done in.** The course taught this once, explicitly, for rate
limiting. We found it twice more.

> ### The line for the talk
> *"Three times in this system the obvious unit was the wrong one. Requests, not tokens. Tasks,
> not slot-seconds. Hours, not tokens. Each time, the obvious unit is how someone bills you, and
> the right unit is how the work is actually done."*

That is a thesis, not a feature list — and a 12-minute talk with a thesis beats one with a tour.

---

## 3. How to build the slide

**Do not show a table.** Show **one chart**: sustained output tokens/sec on x, $/hour on y, two
lines.

- **CPU** steps upward — you add a whole Fargate task at a time
- **GPU** is flat until saturation — one box absorbs everything
- **They cross at ~45 tok/s.** Put a vertical line there and label it

Then one sentence under it:

> *"Below the crossover we are correct. Above it we are wrong, and here is what we would build
> instead."*

**Naming the boundary of your own design's validity is the strongest move available in a design
review.** Most teams present a system. Presenting where the system stops being the right answer is
a different level, and it pre-empts the hardest question in Q&A by asking it yourself.

---

## 4. Honesty requirements for this slide

The numbers behind the crossover are **assumptions, not measurements**:

- CPU ~11 tok/s aggregate — **we can and must measure this** with `llama-bench` and
  `measure_throughput.py`
- GPU ~2,000 tok/s on an L4 with vLLM — **extrapolated, and the shakier of the two.** The 15-minute
  GPU run in `04_decisions.md` §5 exists to replace it with a real figure (~$0.22)
- Prices are third-party reports of AWS rates — **check the pricing pages**

**Put the assumptions on the slide.** A crossover at "~45 tok/s, from our measured CPU figure and
one measured GPU run" is defensible. The same chart with no provenance invites exactly one question
and we would not have an answer.
