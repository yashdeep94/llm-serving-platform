# Research — AWS Services Sweep: Beyond the Syllabus

Researched **2026-12-09**. The class-taught options are covered in `../00_design-catalogue.md`. This file sweeps the wider
AWS catalogue for anything that materially improves the design. **Four real wins, three
disqualifiers, and one correction to an idea that looked obvious.**

> Every price below comes from third-party sources reporting AWS rates. **Re-check against the AWS
> pricing pages before any of it reaches a slide.**

---

## 1. The disqualifiers — things that look right and are not

### ECS Service Connect — **fixed 15-second timeout**

The obvious cost win: Service Connect replaces the internal ALB with sidecar-based service
discovery, saving the **$0.0225/hr** ALB base charge and a network hop. Service Connect itself is
free; you pay in sidecar resources (AWS reportedly suggests +0.25 vCPU and +64 MiB per task).

> **It has a fixed 15-second timeout, and guidance is explicit that tasks needing >15 s per request
> should avoid it.** Our generations run **5-30 seconds**. Half our requests would be cut.

**Rejected — and it is a great slide**, because it is the cost optimisation that the workload's
own physics forbids. Keep the internal ALB with its tunable `idle_timeout`.

### SOCI lazy loading — solves the wrong half of the cold start

Fargate automatically uses a SOCI index, if present, to start a container before the whole image
has downloaded. Measured gains are real but modest — one benchmark reports median cold start
**49 s → 35 s (~29%)**, with the main benefit being *predictability*.

> **But it only accelerates the image pull.** Our cold start is dominated by **downloading a 1.3 GB
> GGUF from S3 and loading it into RAM**, which SOCI does not touch. One source says so directly:
> if startup is mostly spent loading a large model into memory, lazy image loading will not remove
> that cost.

**Rejected for our bottleneck**, and only relevant at all if we baked the model into the image.

### AWS App Runner / SageMaker Serverless

Covered in `engines-and-models.md` §2 — SageMaker Serverless caps around 6 GB with no GPU. App Runner has request
timeout limits and hides exactly the knobs the assignment is built on, the same objection the
professor raised against Ollama.

---

## 2. The wins

### (a) AWS WAF rate-based rules — reject before you pay for anything

Since **August 2024** WAF rate-based rules support limits **as low as 10 requests per evaluation
window**, at no additional feature cost.

**Why it matters more than the price:** the WAF decision happens **before the request reaches the
ALB target**, so blocked traffic consumes **no gateway CPU, no slot, nothing**. That is the
cheapest possible rejection, and it is the outermost ring of Chain of Responsibility (week 7,
note 39).

Cost: ~$5/web ACL/month + ~$1/rule/month, **prorated hourly**, plus ~$0.60 per million requests.
**For a 30-minute demo: about half a cent.**

**The design point to make, not to blur:** WAF limits **requests per IP**; our token bucket limits
**tokens per user**. Different units, different purposes. WAF is the volumetric blunt instrument at
the edge; our limiter is the fairness mechanism inside. **Layered, not redundant** — and saying
exactly that is the week 10 answer.

### (b) ElastiCache Serverless (Valkey) — the cache is effectively free at demo scale

Valkey serverless has a **100 MB minimum** at ~$0.084/GB-hr plus ECPUs.

> **100 MB × $0.084 = $0.0084/hr → about $0.004 for a 30-minute demo.**

This removes the main objection to Hybrid 2's response cache: there is no cluster to provision, no
idle cost worth naming, and no capacity planning. *(Note: Redis OSS and Memcached have a **1 GB**
minimum — roughly $91/month — so **Valkey specifically** is the one to pick. One secondary source
claims "Minimum: None"; AWS's own page says 100 MB. Trust AWS.)*

### (c) DynamoDB on-demand for limiter state — no floor at all

$0.625 per million writes, $0.125 per million reads, **no monthly minimum**. 100k limiter writes
≈ **6 cents**.

| | **ElastiCache Serverless** | **DynamoDB on-demand** |
|---|---|---|
| floor | ~$0.004 for the demo | **none** |
| latency | **sub-ms** | ~5-10 ms |
| atomic increment | **native, trivial** | `UpdateExpression ADD`, conditional writes **bill even on failure** |
| TTL eviction | native | TTL is **lazy**, deletion is not prompt |

**Recommendation: Redis/Valkey.** We need the response cache anyway, so the limiter rides along in
the same store for free, and sub-millisecond atomic increments are the right primitive for a token
bucket on the critical path. **DynamoDB is the better answer for the *usage ledger*** in the async
tail, where durability matters and latency does not — which is a nice polyglot-persistence point
(week 6, note 25).

### (d) Graviton — confirmed in `engines-and-models.md`, ~20% off compute

---

## 3. Smaller items worth one line each

| Service | Verdict |
|---|---|
| **S3 Express One Zone** | single-digit-ms S3 could cut the model fetch. **Untested by us**; a measurable experiment if there is time |
| **EFS volume for the model** | Fargate supports EFS; the model persists across task starts, removing the S3 download. **No source compared EFS vs S3 for this directly — it is a genuine open question and a good experiment** |
| **NLB instead of the internal ALB** | NLB idle default is 350 s vs ALB's 60 s, which suits long generations — but you lose HTTP health checks and path routing. Same base price |
| **Step Functions** | the right home for week 11's Saga if we ever add multi-step agentic flows. Out of scope |
| **Kinesis Firehose** | cheapest path for the usage ledger into S3 (week 8's immutable log) |
| **ADOT / X-Ray** | week 4 used an X-Ray sidecar; tracing a 30 s streaming request is genuinely interesting, but it is another sidecar on the critical path |
| **Fargate ephemeral storage** | 20 GiB default, raisable to 200 GiB — plenty for a 1.3 GB GGUF |
| **Bedrock** | the road not taken. One slide: managed, elastic, no cold start, per-token cost, zero control over slots — which is the whole thing this course is about |

---

## 4. Updated cost model

| Topology | $/hr | 30-min demo |
|---|---|---|
| Class stack, two-tier | $0.3122 | $0.156 |
| Hybrid 2 (+ ElastiCache Serverless) | $0.3206 | $0.160 |
| **Hybrid 2, Graviton, internal ALB removed** | **$0.2536** | **$0.127** |

**19% cheaper than the class stack, with a response cache, a token limiter and WAF added.**

The caveat on that last row: removing the internal ALB means either collapsing to a monolith or
using Service Connect — **and Service Connect is disqualified by its 15-second timeout.** So the
honest version is that we keep the internal ALB and land near **$0.134** on Graviton, or we argue
for the monolith on its own merits (**D1** in the catalogue).

> That is the kind of thing worth saying out loud in the presentation: *the obvious optimisation
> was blocked by the workload's own physics, so we took the 20% from Graviton instead and kept the
> tier boundary.*

---

## 5. What this changes

Nothing in the catalogue's recommendation, and it strengthens it:

> **Hybrid 2** — class stack + admission layer + **ElastiCache Serverless Valkey** (response cache
> *and* limiter state) + Week 5 event tail, on **Graviton**, with **WAF rate-based rules** at the
> edge and an **S3 gateway endpoint**.
>
> **Prototype API Gateway + Cognito (Hybrid 3) on day one** and keep it only if streaming survives.

Added by this sweep: **WAF** as the outermost ring, **Valkey serverless** as the store, **DynamoDB**
for the async ledger, and three rejections — **Service Connect, SOCI and EFS-vs-S3** — that are
worth more as reasoned slides than as untested features.

---

## Sources

[ECS Service Connect: the Envoy tax](https://fortem.dev/blog/ecs-service-discovery-guide/) ·
[Service Connect vs load balancers](https://kloudvin.com/learn/aws-zero-to-hero/ecs-service-connect-vs-load-balancers-discovery-resilience/) ·
[SOCI on Fargate (AWS docs)](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html) ·
[SOCI measured cold starts](https://dev.to/aws-builders/defeating-the-fargate-cold-start-chaos-with-soci-43l9) ·
[WAF lower rate limits (AWS What's New)](https://aws.amazon.com/about-aws/whats-new/2024/08/aws-waf-rate-based-rules-lower-rate-limits) ·
[WAF on ALB patterns](https://stackharbor.com/en/knowledge-base/awsops-waf-on-alb-managed-rules/) ·
[ElastiCache pricing (AWS)](https://www.aws.amazon.com/elasticache/pricing/) ·
[ElastiCache serverless vs nodes](https://leanopstech.com/blog/elasticache-serverless-vs-node-pricing/) ·
[DynamoDB on-demand pricing](https://www.opslyft.com/blog/dynamodb-pricing-explained-on-demand-vs-provisioned)
