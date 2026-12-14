# AWS deployment evidence — 2026-12-13

The deploy, the measurements, and the two reruns that replaced a broken result. Files are
numbered in the order they happened, so reading top to bottom is reading the day.

> ## 🔴 Read this before quoting any number
> **`09-artillery-collapse.txt` is a BROKEN run. Do not cite it.** It returned 150/150 HTTP 200
> and zero 429s because admission control and rate limiting were off on that stack —
> `10-ROOT-CAUSE-limits-were-off.txt` explains why. The run that counts is
> **`15-artillery-collapse-rerun.txt`**.
>
> One number from the broken run had leaked into the design docs: the **56.3 s** buffered
> response that justified raising the CloudFront origin timeout. **Fixed 2026-12-13** —
> `ARCHITECTURE.md` and `design/13_final-design.md` now cite **30.6 s**, the maximum from
> `15-artillery-collapse-rerun.txt`. The decision was right either way, and more conservatively
> so: at a 120 s origin timeout the margin is 89.4 s, not 63.7 s.

## The four files that carry the argument

| File | What it proves |
|---|---|
| **`08-measure-throughput.txt`** | **The capacity number everything else is calibrated from.** On our own L4: **217.6 aggregate tok/s**, **29.2 single-slot**, 93% scaling efficiency at 8 slots, **7.3 s/request** at full load → **μ = 1.09 req/s** by Little's Law. TTFT **46 ms** single-stream, **138 ms** at 8-way. |
| **`15-artillery-collapse-rerun.txt`** | **Above capacity, the system refuses and says so.** 150 arrivals / 60 s = 2.5 req/s, **2.3× over μ**: 113 × 200, **37 × 429**, **0 failures**. p99 **30,040 ms**. Against the broken run: 429s 0 → 37, p99 55,844 → 30,040 ms, `InFlight` −1.0 → 38.0, `RequestsQueued` 65 (over the bound) → 30 (at it). **Admission control nearly halved the tail** — bounding the queue is what lets admitted requests finish in 30 s instead of 56. |
| **`16-artillery-containment-rerun.txt`** | **Below capacity it refuses nothing.** 96 arrivals / 240 s = 0.4 req/s, 37% of μ: **96 × 200, zero 429s**, p99 **7,117 ms**. The same mechanism produces both outcomes, which is what makes it *control* rather than a cap. |
| **`10-ROOT-CAUSE-limits-were-off.txt`** | How a green result was wrong, and how it was caught. Worth reading as process, not just as a bug. |

## The deploy, in order

| | |
|---|---|
| `01-preflight.txt` | account, region, GPU quota before touching anything |
| `02-bootstrap-repair.txt` | the CDK bootstrap ECR repo was missing while CloudFormation reported it present |
| `03-cdk-deploy.txt` | `cdk deploy --all` — no arguments, no manual model upload |
| `04-storage-stack.txt` | all three store names derived from account + region, nothing pasted between stacks |
| `05-model-seed.txt` | the fetcher found an empty S3 prefix and seeded it from HuggingFace |
| `06-services-up.txt` | both ECS services at desired count |
| `07-smoke-test.txt` | a real generation through the public ALB with no credentials — the path Artillery uses |

## The builder extraction, and the ALB→Lambda move

`12` verifies the split locally; `14` moves file parsing out of the gateway; `17` deploys it on
Fargate; `18`–`21` flip the document service to a **Lambda behind the internal ALB** and fix the
target-group wiring. `20-lambda-builder-verified.txt` is the proof it runs there.

Why it was split at all is measured in **`app/experiments/README.md`**, not here: sharing a
process with chat cost chat +123% p50. This directory shows it deployed; that one shows why.

| | |
|---|---|
| `22-burst-cold.txt` · `23-burst-warm.txt` | 10 concurrent uploads: **1.925 s cold, 0.312 s warm**, 10/10 × 200. Lambda cold start, bounded and measured |
| `26-large-upload-verified.txt` | the 8 MB upload limit is now a limit the system **honours** rather than advertises — the real ceiling had been ~786 KB, about 10% of the documented range, and everything above it failed in a way that blamed the service |
| `13`, `24`, `25` | redeploys: CloudFront edge, Multi-AZ cache, the UI fix and `/ops`, the presigned-upload handoff |
| `11`, `27`, `28` | teardowns. `27` shows an instance stuck on the ASG draining hook and the lifecycle action being completed by hand |

## Screenshots

`ui-01`…`ui-07` are from this deployment. **`ui-03-edit-mode-leaks-across-new-chat.png` is a bug
being caught, not a feature working** — the fix is in `Chat.tsx`. `ui-05-ops-withheld.png` and
`ui-07-ops-console-working.png` are the same URL with and without `-c ops_admins=…`; without it
every `/debug/*` route 404s.

## What this directory does NOT prove

- **Time-to-healthy per tier.** Nothing here times it. The ~45 s vs ~5–8 min contrast in
  `design/13` §4 is estimated from image and model sizes, and Scenario E cannot measure it
  against an ASG capped at 1.
- **vLLM's abort behaviour.** The Stop button depends on it. It is verified locally against
  llama.cpp (`../local-break/11-abort-cancellation.txt`), not against vLLM on AWS.
- **Anything about the stack as it stands today.** These runs predate the analytics worker and
  the safety-mode default change. The six headline numbers should be re-measured on whatever is
  actually deployed on presentation day.
