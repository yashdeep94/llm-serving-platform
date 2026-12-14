# Architecture

This document is for someone who has just cloned the repository and wants to
know what the pieces are before touching any of them. For getting it running,
see [CONTRIBUTING.md](CONTRIBUTING.md).

## The problem the design is built around

One GPU can hold a fixed number of sequences at once. Past that, a request has
to wait, and a request that waits long enough times out — the client gives up,
but the GPU keeps generating for it anyway. The capacity is spent and nobody
gets an answer.

So the system's job is not to be fast. It is to stay **predictable** as load
rises: accept what it can serve, refuse the rest immediately and say so, and
never start work it cannot finish. Nearly every design decision below follows
from that.

A second constraint shapes the rest: the model serves a fixed number of tokens
per sequence covering **prompt and output together**. Context is the scarce
resource, not disk — so everything that adds to a prompt is budgeted before the
request is admitted, not after.

---

## Deployment topology

### The whole system in one frame

```mermaid
flowchart LR
    USER["<b>Browser</b><br/>chat UI · ops console"]
    EDGE["<b>Public load balancer</b>"]
    GW["<b>Gateway tier</b><br/>admission · limits · safety<br/>also serves the SPA"]
    STATE[("<b>Redis</b><br/>limiter and<br/>admission state")]
    STORE[("<b>Object + table storage</b><br/>artifacts · conversations")]
    IEDGE["<b>Internal load balancer</b>"]
    ENGINE["<b>Inference tier</b><br/>vLLM · one GPU"]
    WEB(["<b>Web search</b><br/>outside the VPC"])

    USER --> EDGE --> GW
    GW <--> STATE
    GW <--> STORE
    GW --> IEDGE --> ENGINE
    GW -.->|"only when the model asks"| WEB

    style USER fill:#2a2a35,color:#fff
    style EDGE fill:#7a2d2d,color:#fff
    style IEDGE fill:#7a2d2d,color:#fff
    style GW fill:#1e3a4a,color:#fff
    style ENGINE fill:#2d4a22,color:#fff
    style STATE fill:#4a3728,color:#fff
    style STORE fill:#4a3728,color:#fff
    style WEB fill:#3a3a3a,color:#fff
```

**Deliberately coarse: tiers and direction, nothing else.** No counts, no
ports, no instance types — those live in the sections that own them, and a
second copy of a number is a second place for it to go stale. The detailed
version, with every component and its configuration, is §2 of
[design/13_final-design.md](design/13_final-design.md).

Everything below refines this picture. The two that follow split it by the
single most useful question about the system — **"does a user wait for this?"**
Drawn together, the things that answer yes and the things that answer no
produced seventeen edges across fourteen boxes and were unreadable.

### 1. The request path — everything a user waits for

```mermaid
flowchart TB
    SPA["React SPA"] -->|"HTTPS · SSE"| CF["CloudFront<br/>*.cloudfront.net · managed cert"]
    CF -->|"default behaviour<br/>cached"| SPAB[("S3 · built SPA")]
    CF -->|"/v1/* · /debug/* · /health<br/>no cache · Authorization forwarded<br/>compress off, so SSE is not buffered"| ALB["Application Load Balancer"]
    LOAD["Artillery<br/>stream: false"] -->|"direct — buffered replies<br/>run to 30.6 s"| ALB
    ALB --> PIPE

    subgraph gw["Gateway · FastAPI · 2+ tasks"]
        direction TB
        PIPE["① Request pipeline<br/>budgets · bucket<br/>safety · admission"]
        GEN["② Streaming generator<br/>splits prose from file blocks"]
        PIPE --> GEN
    end

    PIPE -->|"bucket · leases"| REDIS[("Redis")]
    PIPE -->|"verify JWT · AUTH_MODE=dev"| COGNITO["Dev verifier · DynamoDB-backed<br/>CognitoVerifier exists but<br/>no user pool is provisioned"]
    GEN <-->|"always streamed"| ENGINE["vLLM<br/>Qwen3-14B-AWQ<br/>one L4 GPU"]
    GEN <-->|"only when a file<br/>was asked for"| BUILD["Builder · AWS Lambda<br/>docx · xlsx<br/>pptx · pdf"]
    GEN -->|"only when the<br/>model asks"| WEB["Web search"]
    GEN -->|"store + index"| REDIS

    style ENGINE fill:#2d4a22,color:#fff
    style gw fill:#eef2fb,color:#1f2328
```

**Read it top to bottom: that is the order a request happens in.** The
pipeline runs before the generator because every stage in it can refuse, and
refusing before the GPU is touched is the whole point. Only two hops are on
*every* request — the engine, and Redis for the bucket. The builder and the
web search are conditional, which is why extracting the builder cost idle
chat 0.4 ms and extracting the limiter would have cost 29 ms.

### 2. Off the request path — nothing here can make a user wait

> All of this is **in the stack and exercised locally, not yet on AWS** — it postdates the last
> deploy, and no file in `evidence/week-final-deploy/` touches it; the DLQ proof
> (`evidence/local-break/13-sqs-dlq.txt`) is LocalStack. The gateway runs `ANALYTICS_MODE=sns` (`stack.py`), publishing to an
> **SNS topic** that fans out to an **SQS queue with a dead-letter queue**; the worker is its own
> Fargate service (`AnalyticsWorker`) that long-polls the queue; and the lake is its own bucket —
> `info7375-usage-<account>-<region>`, separate from the artifact bucket because artifacts are
> meant to expire and usage history is meant to survive. Locally the identical images run against
> localstack under `docker compose --profile events up`; the endpoint URLs are the only lines
> that differ between a laptop and AWS.
>
> **This replaced a Redis stream on 2026-12-14.** The stream was reasonable while the cache was
> already in the stack, and wrong for three specific reasons: the replication group has no
> snapshots, so a teardown took the backlog; the stream was capped at `MAXLEN` and dropped the
> *oldest* entries first, which is the history a lake exists to keep; and a message that could
> never be parsed had nowhere to go. `design/13` §5 has the full comparison, including the line
> past which the trade reverses.

```mermaid
flowchart TB
    GW["Gateway"] -.->|"Publish · fire and forget<br/>never awaited"| TOPIC(["SNS · usage topic"])
    TOPIC -.->|"raw message delivery"| QUEUE[("SQS · usage queue<br/>14-day retention")]
    QUEUE -.->|"long poll · 20 s"| WORK["Analytics worker<br/>deletes only after flush"]
    QUEUE -.->|"after 3 failed receives"| DLQ[("SQS · dead letter")]
    WORK -.->|"whole-object PUT<br/>ack only after it lands"| LAKE[("S3 · usage lake<br/>dt=… / hh=…")]

    WEIGHTS[("S3 · model weights")] -.->|"loaded once at start"| ENGINE["vLLM engine"]
    ENGINE -.->|"/metrics · polled"| GW
    GW -.-> CW["CloudWatch<br/>EMF metrics · logs"]
    BUILD["Builder · Lambda"] -.-> CW

    style LAKE fill:#1e3a2a,color:#fff
    style QUEUE fill:#4a3728,color:#fff
    style DLQ fill:#3a1e1e,color:#fff
```

**Every arrow here is dotted, and that is the claim being made.** An analytics
event is worth strictly less than the answer it describes, so the request path
appends and moves on; if the append fails the user never finds out. The engine
loads 9 GB of weights at start and that is why its cold start is 5–8 minutes
while the gateway's is 45 seconds — the two tiers are split along that gap.

### 3. Where it actually runs — the VPC

The two pictures above are logical: who calls whom. This one is physical:
what sits in which subnet, and what can reach the internet. They answer
different questions, and the second one is the security question.

```mermaid
flowchart TB
    USER["Browser"]
    ART["Artillery<br/><i>hits the ALB directly</i>"]
    CF["<b>CloudFront</b><br/>SPA from S3 · API to the ALB<br/>the only HTTPS in the system"]
    BLD["<b>Builder · Lambda</b><br/><b>OUTSIDE the VPC, deliberately</b><br/>an ALB reaches a Lambda target through<br/>the Lambda service API, not through the VPC —<br/>so there is no ENI, and none of the<br/>cold-start cost attaching one used to carry"]

    subgraph vpc["VPC · 10.0.0.0/16 · 2 availability zones"]
        direction TB

        subgraph pub["PUBLIC subnets ×2 — routed to the internet gateway"]
            direction TB
            ALB["<b>Public ALB</b><br/>:80 HTTP only ⚠️<br/>the only thing in the VPC<br/>with an inbound route"]
            NAT["NAT gateway ×1<br/>outbound only"]
        end

        subgraph priv["PRIVATE subnets ×2 — egress via NAT, no inbound route"]
            direction TB
            GW["<b>Gateway tasks</b> ×2<br/>ECS <b>Fargate</b> · no public IP<br/>autoscales 2–4 on CPU"]
            IALB["Internal ALB · scheme: internal<br/>:8080 → inference<br/>:8090 → builder (lambda target)"]
            INF["<b>Inference task</b> ×1<br/>ECS on <b>EC2</b> · vLLM · one L4<br/>ASG ×1, mixed instances:<br/>g6.xlarge → g5.xlarge → g6e.xlarge<br/>pinned: min 0 / max 1 / desired 1<br/>no public IP"]
            CACHE[("<b>ElastiCache for Redis</b><br/>replication group: primary + 1 replica<br/>Multi-AZ, automatic failover<br/>buckets + admission leases<br/><i>Redis locally too, since 2026-12-14</i>")]
        end

        S3EP(["S3 gateway endpoint<br/>a route, not an ENI"])
    end

    AWS["S3 · DynamoDB<br/>CloudWatch"]
    NET["The open internet<br/>web search"]

    USER -->|"HTTPS"| CF
    CF -->|"/v1/* · /debug/* · /health"| ALB
    ART -->|":80"| ALB
    ALB -->|":8000"| GW
    GW -->|":8090"| IALB
    IALB -.->|"invoke"| BLD
    GW -->|":6379"| CACHE
    GW -->|":8080"| IALB
    IALB --> INF
    INF -.->|"model download"| S3EP
    GW -.->|"artifacts · chats"| S3EP
    S3EP -.-> AWS
    GW -.->|"search only"| NAT
    NAT -.-> NET

    style ALB fill:#7a2d2d,color:#fff
    style CF fill:#1e3a5f,color:#fff
    style BLD fill:#1e3a5f,color:#fff
    style INF fill:#2d4a22,color:#fff
    style pub fill:#fbeeee,color:#1f2328
    style priv fill:#eef2fb,color:#1f2328
```

**What this says, and one thing it admits.**

| | where | reachable from the internet? |
|---|---|---|
| Public ALB | public subnet | **yes, inbound** — `:80` open, and deliberately: the graded load test POSTs over `:80` unredirected |
| ⚠️ **`:443`** | **not on the ALB** | the stack synthesizes **three** listeners: `:80` on the public ALB, and `:8080` and `:8090` on the internal one. There is no certificate on the ALB itself, so the CloudFront→ALB hop crosses the AWS backbone in cleartext, and anything sent to the ALB address **directly** — which is exactly what the graded load test does — is cleartext on the internet. Browser traffic is not: CloudFront terminates HTTPS at the edge on its own managed certificate and proxies `/v1/*`, `/debug/*` and `/health` (`stack.py:1834-1864` for the API behaviour, `1873-1915` for the distribution and the `/v1/*`, `/debug/*`, `/health` paths). A `:443` listener with an ACM certificate was the original intent; CloudFront is what shipped instead, because it needs no domain |
| NAT gateway | public subnet | outbound only |
| Gateway tasks | private subnet | no. No public IP, no inbound route; only the ALB's security group may reach `:8000` |
| Internal ALB | private subnet | no. `internet_facing=False`, and `open=False` on the listener — only the gateway's security group may reach `:8080` |
| Inference task | private subnet | no. Only the internal ALB's security group may reach `:8080` |
| ElastiCache for Redis | private subnet | no. Only the gateway's security group may reach `:6379` |

The synthesized template has exactly **five** security-group ingress rules,
and every one of them names another security group rather than a CIDR:

```
GatewaySg      :8000  <- PublicAlb SG      "Load balancer to target"
InternalAlbSg  :8080  <- GatewaySg         "Gateway to internal ALB"
InternalAlbSg  :8090  <- GatewaySg         "Gateway to builder, same ALB"
InferenceSg    :8080  <- InternalAlb SG    "Load balancer to target"
CacheSg        :6379  <- GatewaySg         "Gateway to ElastiCache"
```

The analytics worker had a sixth rule here until 2026-12-14. It no longer
reaches the cache at all: its transport is SQS, so it needs the internet
gateway path to AWS APIs and nothing inside the VPC.

A chain, not a mesh: each tier accepts traffic only from the one in front of
it, and the GPU is three hops from anything addressable. The only rule in the
stack that admits an address range at all is the public listener's own
`0.0.0.0/0` on `:80`.
| S3, DynamoDB | outside the VPC | reached from inside; S3 now via the gateway endpoint rather than the NAT |

**The inference tier is private, not isolated, and the difference is worth
being precise about.** A *private* subnet has a default route to the NAT, so
the GPU task technically could reach the internet — it simply never does. An
*isolated* subnet has no such route, so it could not. Today nothing in this
stack is isolated.

The S3 gateway endpoint is the first step toward closing that, and the one
with no downside: it is a route table entry rather than an ENI, so it costs
nothing per hour and nothing per gigabyte, and it takes the model download —
an entire quantised 14B, the largest transfer this stack ever makes — off
the NAT where it was billed per gigabyte.

Finishing the job means moving the inference tier to a subnet with no NAT
route, which then needs **interface** endpoints for everything the task
still talks to: ECR API and ECR Docker (to pull the image), CloudWatch Logs
(to log), and SSM Messages (for `execute-command`). Those are ENIs — roughly
$7/month each per AZ — which is the actual reason it has not been done yet
on a stack that is torn down between demos, and is a more honest reason than
pretending the current layout is isolation.

### Why these boundaries and not others

The split is not a matter of taste — it was measured. A full microservice
variant and a monolith were built side by side in Docker and load-tested
against each other; `app/experiments/README.md` has the numbers. The rule that
came out of it:

> **Extract what is heavy and whose failure is loud.
> Keep what is hot and whose failure is silent.**

| component | where it runs | what the measurement said |
|---|---|---|
| inference | its own tier | GPU vs CPU — different hardware, different scaling axis |
| rate limiter | **inside the gateway** | 5 calls per request; extracted, it cost +131% p50, and when it died the gateway kept serving with **no capacity control and no log line** |
| artifact builder | **its own service, on Lambda** | sharing a process cost chat −37% at p99 under document load; its failure is loud, local, and survivable. It runs on a minority of turns, so it is billed per build rather than per hour |
| analytics | **its own worker, async** | never on the request path at all |

The limiter and the builder are both ordinary Python modules and both equally
extractable. The measurements said to treat them oppositely. That is the part
of this design worth arguing about.

#### Extracting it was one decision. Where it then runs was another.

Once the builder was out of the gateway it became a thing being billed, and
the two ways to host it are priced on opposite axes. Both were built, both
were deployed to AWS, and one fixture was run through each:

| | first call | warm, at the client | warm, inside the service | billed |
|---|---|---|---|---|
| Fargate task | 0.254 s | 0.143 s | 15.6 ms | **$18.02/month, always** |
| Lambda function | 2.165 s | 0.192 s | 11.2 ms | **$0.005 per 1,000 builds** |

Break-even is around **3.5 million builds a month**. This system's measured
peak is single digits per minute, so the always-on task was spending 720 hours
a month to do roughly twenty seconds of work. **The builder runs on Lambda.**

Two things in that table matter more than the row that decided it.

**Lambda is slower warm at the client while being faster inside it** — 192 ms
against 143 ms, on 11.2 ms of parsing against 15.6. The ~60 ms difference is
ALB→Lambda invoke overhead, and it is charged on *every* call, where the cold
start is charged once per idle period. The honest summary of this choice is
not "serverless is cheaper": it is *a small constant tax per request to escape
a large constant tax per hour*, and that trade only pays because this
particular service is idle most of the time.

**One cold start measured 656.75 ms** (`evidence/week-final-deploy/20-lambda-builder-verified.txt`,
the single `Init Duration` in that run). The larger sample disagrees with it and is the one to
quote: `22-burst-cold.txt` caught **eight** cold starts at 368/376/383/393/421/429/443/449 ms,
**median 421 ms**. *(Corrected 2026-12-14: this line claimed 656.75 was "measured twice thirteen
milliseconds apart"; there is only one such sample in `evidence/`.)* It is
survivable here for a reason specific to this system rather than a general
one: it lands on a turn that has already waited ~7 s for the model, and only
on the first file after the function goes idle. On a latency-sensitive path it
would not be.

Both runtimes have a cold path, incidentally, and that is easy to miss. The
Fargate task's first call was 102.7 ms against 15.6 ms warm — the same lazy
`python-docx` import, on a container that was already running. Lambda pays
that *plus* container init. It is not that one design has a cold start and the
other does not.

**The Fargate deployment was then deleted rather than kept as a toggle.** It
is in git history, and `services/builder/main.py` still runs it for local
development under docker-compose. Both front doors import `core.py`, which is
why the table above compares two deployments of one program instead of two
programs that happen to agree — and why a local reproduction is still worth
something now that the comparison is over.

The scenario that would reverse this is a burst: N concurrent uploads pay N
cold starts on Lambda, where one warm container would have serialized them.
That is a real limit of the choice, not a hypothetical one.

The SPA is served from S3 through CloudFront, and the API reaches the same
distribution under `/v1/*`, so there is still **one origin and no CORS** — the
property is preserved, the coupling is not. It used to hold because the SPA was
COPYed into the gateway image, which meant a CSS change cost a backend image
build and an ECS rollout, and a gateway outage took the interface down with it.

That also means a generated `.html` file is same-origin content — which is why
every download is forced to `application/octet-stream` with `nosniff`. See
[Security](#security-decisions-worth-knowing).

The image still contains the SPA as well. It costs nothing, and it means the
ALB URL serves the whole application if the distribution ever misbehaves.

**Load tests keep hitting the ALB directly, and that is not laziness.**
CloudFront's origin response timeout is time-to-first-byte, configurable to
120 s before a support case (the default is 30 s, and it is set to 120 here). The SPA streams (`stream: true`), so a human request
produces its first byte in 46 ms (138 ms at 8-way) and never approaches it. Artillery sends
`stream: false`, so the gateway buffers the whole generation — a maximum of
30.6 s in the collapse rerun. Routing that through the edge would add a
failure mode to the graded measurement and make the numbers incomparable with
every earlier run.

---

## The request pipeline

Every request walks the same chain. Each stage either passes it on or rejects
it, and a rejection unwinds the stages behind it so nothing stays reserved.

```mermaid
flowchart TD
    REQ["POST /v1/chat<br/>or /v1/agent"] --> OB

    OB{"① OutputBudget<br/>max_tokens within ceiling?"}
    OB -->|no| R400["400 output_budget"]
    OB -->|yes| IB

    IB{"② InputBudget<br/>will the prompt fit?"}
    IB -->|no| R413["413 input_too_large"]
    IB -->|yes| RL

    RL{"③ RateLimit<br/>token bucket in Redis"}
    RL -->|"costs more than<br/>the bucket holds"| R413b["413 request_too_large"]
    RL -->|"temporarily empty"| R429["429 rate_limited<br/>with retry_after_s"]
    RL -->|"reserve prompt + max_tokens"| SAFE

    SAFE{"④ InputSafety<br/>scan the prompt"}
    SAFE -->|blocked| R400b["400 blocked"]
    SAFE -->|ok| ADM

    ADM{"⑤ Admission<br/>take a lease"}
    ADM -->|"engine full"| R429b["429 at_capacity"]
    ADM -->|"lease taken"| GEN["Stream from the engine"]

    GEN --> SETTLE["Settle<br/>refund unused tokens<br/>release the lease"]

    R429b -.->|unwind| REFUND["Refund the reservation"]
    R400b -.->|unwind| REFUND
```

**Why this order.** The cheap checks run first so an abusive request is refused
before it costs anything. The bucket is charged *before* admission because a
reservation is a number in Redis, while a lease stands for GPU occupancy — and
the GPU should not be held while something cheaper could still reject.

**Why it reserves rather than bills afterwards.** `max_tokens: 4000` and
`max_tokens: 50` occupy the GPU for very different lengths of time. Counting
requests prices the wrong thing, so the bucket reserves the worst case up front
and hands back the difference once the answer is actually finished. A client
cannot get a long answer cheaply by lying about how long it will be.

**Two different 429s, and the difference is the whole project.**

| Code | Meaning | What the client should do |
|---|---|---|
| `at_capacity` | the system is full; this request was shed instead of queued behind a timeout | retry shortly — it is not about you |
| `rate_limited` | *this* caller has spent their token budget | wait for `retry_after_s` |

The UI says these differently on purpose. Collapsing them into "try again
later" hides the one number an operator needs during an incident.

---

## An agent turn, end to end

`/v1/chat` is the frozen contract the graded load test drives — same shape,
same keys, unchanged. `/v1/agent` is a strict superset that the product UI
uses: same pipeline, same engine, plus retrieval and file generation.

```mermaid
sequenceDiagram
    autonumber
    participant U as Browser
    participant G as Gateway
    participant V as Redis
    participant R as Router<br/>(the model, 32 tokens)
    participant S as Search provider
    participant E as vLLM engine

    U->>G: POST /v1/agent (SSE opens)
    G->>G: pipeline, stopping before admission
    G->>V: reserve prompt + context allowance + max_tokens

    Note over G,R: Does this question need the web?<br/>The user is never asked — they cannot know in advance.
    G->>R: last few turns + "query, or NONE"
    R-->>G: "latest stable release of vLLM"

    alt a query came back
        G-->>U: status: searching
        G->>S: search
        S-->>G: results
        G-->>U: sources
    end

    G->>G: assemble context, trim to the model window
    G->>V: refund the allowance retrieval did not use

    G->>V: take an admission lease
    alt no capacity
        G-->>U: error: at_capacity
    else admitted
        G->>E: chat completions, stream
        loop each token
            E-->>G: delta
            G->>G: split prose from file blocks
            G-->>U: delta (prose only)
        end
        opt the turn produced a file
            G->>V: store the artifact (S3 + DynamoDB when configured)
            G-->>U: artifacts
        end
        G-->>U: done (+ cut_off if it hit the length limit)
    end

    G->>V: settle — charge actual tokens, release the lease
```

Two details worth knowing before you change anything here:

**The router is skipped when the engine is busy.** It occupies a sequence
without holding an admission lease, which is fine at idle and is not fine under
load — that would be capacity already promised to someone else. Under load the
system simply stops offering to search.

**File blocks never reach the chat.** The model writes a document inside a
fence, and the fence arrives a token at a time. Forwarding those tokens means a
user who asked for a four-page document watches four pages of markdown scroll
past before the download appears. A splitter holds them back and the file is
delivered as a card instead. It counts nested fences, because a document can
legitimately *contain* one — a ` ```mermaid ` diagram is the usual case.

---

## State

The gateway holds nothing in process memory that matters. Everything that
outlives a request is in Redis or, for generated files, in S3 and DynamoDB —
so more than one gateway task can run.

This was a diagram. It is a table now, because seven labelled boxes with no
arrows between them is a list drawn expensively — and a table has room for the
column that actually matters, which is what happens when the key goes away.

| Key | Structure | TTL | If it is lost or evicted |
|---|---|---|---|
| `bucket:<identity>:<authed>` | string, refilled by a Lua script | yes | **The limit stops applying.** The Lua reads `if tokens == nil then tokens = burst`, so an evicted bucket hands its owner a full balance — and the heaviest spender is the likeliest eviction under `volatile-lru`. |
| `admit:inflight` | sorted set, scored by lease expiry | yes | **Admission resets to zero in-flight** while real requests are still generating, and the GPU is over-admitted. |
| `file:<owner>:<id>` | extracted document *text*, not bytes | 1 h | An attachment silently stops being found; the model answers about a file it was never shown. |
| `artifact:<owner>:<id>` | generated file bytes, base64 in JSON | 24 h | *Default build only.* The download 404s. Up to ~2.7 MB per value, which is why these are the keys that cause the eviction above. Moved out — see below. |
| `artifacts:<owner>` | sorted index, oldest dropped past 40 | yes | *Default build only.* The sidebar list empties while the blobs stay, costing memory nobody can reach. Moved out — see below. |
| `auth:dev:secret` | string, claimed with `SETNX` | **none** | **Every signed-in user is silently signed out.** The next task to start mints a fresh secret, every outstanding JWT fails to verify, and an unverifiable token is treated as anonymous *by design* — so nothing logs an error. |

Conversations are not in that table at all, and that is the point of them:
they live in the browser, and for a signed-in caller on a deployment with a
table, in DynamoDB under `CHAT#<id>` beside the artifacts. Losing Redis
costs a user nothing of their chat history either way.

Two things worth saying out loud from that last column. **Only two of the
seven are cache** in the sense that losing them is free. And **the one with no
TTL and the worst failure — `auth:dev:secret` — lives in a store whose own
documentation says durability is not supported.**

That row used to be an argument, not an observation: accounts themselves were
in Redis too, so losing the node lost the accounts. They have since moved —
see below — which changes what this row costs. Losing `auth:dev:secret` now
signs everyone out and nothing more, because the account they signed up with
is still there to sign back into. A session, not data.

### Generated files moved out of Redis

The last two rows are the ones that got fixed, and the reasoning generalises,
so it is worth writing down rather than just changing the table.

Those two keys were not a cache. They were the **only** copy of a file the
user had been shown a download button for, in a store that ElastiCache
Serverless does not offer durability for, under a `volatile-lru` policy that
evicts by *recency*, not by importance. The TTL made it worse rather than
better: 24 hours on the index against a 30-day S3 lifecycle on the bytes
would have expired the pointer while the object kept paying rent.

They are now two things with two lifetimes that agree:

| | bytes | metadata |
|---|---|---|
| default build | `artifact:<owner>:<id>` in Redis, 24 h | `artifacts:<owner>` sorted set, 24 h |
| `ARTIFACT_BUCKET` / `ARTIFACT_TABLE` set | S3, `artifacts/<owner>/<id>`, 30-day lifecycle rule | DynamoDB, `pk=OWNER#<owner>` `sk=ART#<id>`, `ttl = created_at + 30 d` |

Both are chosen by a Simple Factory at startup (`artifact_store.py`,
`meta_store.py`), both keyed on one environment variable, and both refuse to
start rather than quietly downgrade: a bucket configured without boto3 raises,
and a table configured without a bucket is rejected in the lifespan, because
an index pointing at blobs that were never uploaded is worse than neither.

Three measurements, all on the local stack:

- **One generation costs Redis 485 KB** on the default path and **0 on the
  durable path.** 73 KB of real files become 485 KB once base64 and JSON are
  paid for. At the 8 MB ceiling used in the eviction demo, sixteen documents
  are enough to push the rate-limit bucket out — which is exactly how that
  demo was provoked.
- **`FLUSHALL` plus a restart: the default stack went 4 artifacts → 0, the
  durable stack stayed at 4,** and all four still downloaded byte-for-byte
  with Redis empty. That is the whole claim, and it is the first time Redis
  being a cache has been true rather than assumed.
- The sidebar list went from **41 serial round trips** (a `ZREVRANGE` and a
  `GET` per id, on the event loop serving the SSE streams) to **one Query**.

What this does *not* fix: a missing object now returns **503, not 404**. A
404 would tell the user their file is gone, and a transient S3 error is not
that. The distinction only exists because the metadata survives independently
of the bytes, which is itself a consequence of the split.

### Accounts moved out of Redis too

Same reasoning, one step further, and the generalisation is the point: the
question is never *"is this hot?"* but *"what does losing it cost?"*

An account was the worst case in the whole table. A user creates it once and
expects it to outlive everything else they do, and it was sitting in a single
`cache.t4g.micro` with no replica, no snapshots, and `volatile-lru` eviction —
a node chosen to be disposable *because* nothing durable was supposed to be in
it. The moment accounts arrived, the justification for that node stopped being
true, and nothing said so.

| | where | key |
|---|---|---|
| before | Redis hash | `user:<email>` |
| now | DynamoDB | `pk = USER#<email>`, `sk = ACCOUNT`, record as one JSON `doc` |

Three things that are better rather than merely different:

- **The create is atomic.** Redis needed `HSETNX` for the "do not overwrite"
  guarantee and then a second `HSET` for the rest of the record — a crash in
  between left an account holding only its `sub`. DynamoDB does it in one
  conditional write, `attribute_not_exists(pk)`. Two simultaneous signups for
  one address cannot both win.
- **No `ttl` attribute is written, deliberately.** The table has TTL enabled
  for artifacts, and DynamoDB only expires items that carry the attribute, so
  leaving it off is what makes an account permanent. One stray `ttl` here
  would delete every account thirty days after signup, silently. A test
  asserts its absence.
- **The cache went back to being a cache.** That is what keeps losing a node
  survivable: nothing in it is the only copy of anything.

Accounts share the artifact table by default — one table, two item collections
(`USER#` and `OWNER#`). That is not a shortcut: the deployed stack has exactly
**one data-owning service**, since the inference tier owns no data at all, so
database-per-service has nothing to separate. The `user_table` context key
exists so that stops being a one-way door — set it and accounts get their own
table, because `user_store.py` reads `USER_TABLE` first and falls back to
`ARTIFACT_TABLE`. The split costs an environment variable and no code.

Synth refuses `auth_mode=dev` with neither table configured, rather than
quietly writing accounts back into the cache.

**Storage does not go through the rate limiter.** It used to: `limiter.redis`
was reached at 29 call sites for uploads, artifacts, the dev signing secret
and the analytics stream. Reaching through the limiter to get at a database
is a service locator, and it cost two real things. With `LIMITER_URL` set,
`RemoteLimiter.redis` is `None` by design — so the microservice shape could
not store an artifact, could not accept an upload, and
`make_verifier("dev", None)` raised outright: **`LIMITER_URL` plus
`AUTH_MODE=dev` refused to boot**, reproduced before the fix and booting
after it. And the limiter's handle is built with `socket_timeout=0.25`, which
is right for a token bucket — fail fast, fail open — and wrong for a 2.7 MB
artifact write. Two handles to the same server now, at 0.25 s and 2 s, which
is the point: they want opposite things.

**Everything that can be created can be deleted.** `DELETE /v1/artifacts/{id}`
and `DELETE /v1/files/{id}` did not exist, so a file generated by mistake
waited out a 30-day lifecycle rule with its bytes sitting in S3 the whole
time. Both are idempotent, because the client removes the item from the list
first and a retry after a dropped response is the normal case. Two details
are deliberate: the artifact delete removes **metadata first, bytes second**,
so a crash in between leaves an unreferenced object the lifecycle rule sweeps
rather than a record pointing at bytes that are gone; and deleting an id that
belongs to **another owner** returns exactly what deleting a missing one
returns, so the response cannot be used to probe which ids exist.

**Identity is two questions, not one.** `limits.py` answers them separately
because they want opposite things. *Billing* wants FEW identities — one noisy
network should share one bucket — so it falls back to the client IP.
*Ownership* wants NO collisions — two people behind one campus NAT must not
see each other's files — so it falls back to a signed per-browser cookie.
Collapsing the two into one `client_identity` is what made an anonymous
visitor open the app and find eight files they had never generated.

**The signing key is shared, not per process.** The dev verifier used to mint
its secret at startup, so with two gateway tasks a token issued by one was
rejected by the other and the user was silently signed out on every other
request. It is now claimed in Redis with `SETNX`: whichever task starts first
sets it, the rest read it. This is the change that made `gateway_count: 2`
safe, and it is why that default moved.

**Leases expire on their own.** A gateway that crashes mid-request cannot leak
GPU capacity forever — the lease falls out of the sorted set when its score
passes. Without that, one crash would permanently reduce the capacity of the
system.

**The limiter fails open.** If Redis is unreachable the gateway serves
requests rather than refusing them, and logs that it is degraded. That is a
deliberate trade: an outage of the thing that *counts* requests should not
become an outage of the thing that *serves* them.

**The builder fails closed, and says so.** The opposite choice, for the
opposite reason. A limiter that cannot be reached can be guessed around; a
document cannot. `RemoteBuilder.build_all` returns `None` on an outage —
deliberately not `[]` — so "the builder is down" is never recorded as "the
model produced no files". The answer is still delivered, because a builder
outage must not cost the user their chat.

Failing closed was not enough on its own. The streaming path strips the file
fences out of the visible answer, so the first version of this shipped the
user a sentence reading *"I have put together three files for you"* above
nothing at all. `collect_artifacts` now returns `(records, degraded)`, and on
an outage the stream emits `artifacts_degraded` carrying the unstripped
source. The user gets the content and a line explaining that the files could
not be built. **Failing closed is correct; failing closed quietly is not** —
that is the lesson the extracted-limiter experiment taught, applied here.

---

## Observability across a process boundary

The moment a request crosses from one service to another, "check the logs"
stops meaning anything on its own. `tracing.py` carries an X-Ray-format
`X-Amzn-Trace-Id` through `contextvars`, so it survives `await` without being
threaded through every function signature. Every log line a request produces,
in either service, carries the same short root id and that service's own span:

```
builder-1          event=built            trace=5cd9366ac6c7 span=1351fffed2e93c83
gateway-hybrid-1   event=request_complete trace=5cd9366ac6c7 span=de798b7a54f11e07
gateway-hybrid-1   event=artifacts_built  trace=5cd9366ac6c7 span=de798b7a54f11e07
```

An inbound header is honoured if the ALB or a client sent one, and generated
if not. The response echoes the header with `Parent` set to the *gateway's
own* span rather than the one it received, which is what X-Ray expects and
what makes the gateway a real node in the trace instead of a pass-through.

The root is logged in short form — the last 12 hex digits. The full 35-character
value would otherwise be the widest column in every log line for the life of
the project, and 12 digits is enough to grep one run.

---

## Security decisions worth knowing

| Decision | Why |
|---|---|
| Nothing the model writes is executed | Generating a `.docx` by running model-written Python is remote code execution by design, and the host carries an instance role. The model emits content; the gateway assembles the file with ordinary libraries. |
| Generated `.html` and `.svg` download as `application/octet-stream` | The SPA and downloads share an origin. An HTML file rendered inline would run script on that origin and could read the auth token out of localStorage. |
| Spreadsheet cells starting `= + - @` get a leading apostrophe | Formula injection. The payload can arrive inside an uploaded document and be copied into a cell by the model. |
| Identity comes from a verified token, never the request body | `user_id` in the body is whatever the caller typed. Billing a forgeable identity bills nobody. |
| `/debug/*` returns 404, not 403, to anyone not in `OPS_ADMINS` | 403 confirms the route exists. Occupancy and shed counts tell a stranger exactly how little it takes to tip the service over. **This holds only when `AUTH_MODE` is set**, because `ops_allowed` short-circuits to `True` when `AUTH_MODE == "off"` — and for a while it was not set: the stack hardcoded `EXPOSE_DEBUG=true` and passed no `AUTH_MODE`, so the gateway fell to its own default of `off` and `/debug/*` answered anyone on the internet. The Protection Proxy was correct; its policy input was missing. **FIXED 2026-12-12** — `stack.py` now carries an `auth_mode` knob defaulting to `dev` and passes it to the gateway, so the gate has a policy to enforce. Deploy with `-c ops_admins=you@example.com` or the gate closes on everyone, which is the safe failure. |
| Uploaded filenames are reduced to a bare name | They reach a `Content-Disposition` header and a Downloads folder. Path traversal and header injection are both removed at the boundary rather than trusted downstream. |

---

## Module map

```
app/
  services/gateway/
    main.py           routes, streaming, artifact storage, debug endpoints
    pipeline.py       the stage chain and its context
    limits.py         token bucket (Lua), admission leases, the two identities
    artifacts.py      file generation — the gate, the parsers, the builders
    artifact_store.py where the BYTES go — Redis or S3
    meta_store.py     where the INDEX goes — Redis or DynamoDB
    user_store.py     where ACCOUNTS go — DynamoDB, or Redis for local dev
    chat_store.py     conversations, for signed-in callers only
    tools.py          web search, the search router, upload text extraction
    auth.py           dev and Cognito token verification
    analytics.py      usage events — Noop / Log / Sns sinks
    tracing.py        X-Amzn-Trace-Id through contextvars
    remote_builder.py talks to the builder service; fails CLOSED
    remote_limits.py  talks to a limiter service; fails OPEN
                      (kept for the bake-off, NOT the shipped path)
                      (the safety scanner is a class in main.py)
  services/builder/   the extracted document builder — stateless
  services/limiter/   the extracted limiter — the experiment that said "no"
  services/worker/    SQS consumer → partitioned lake in S3
  ui/src/
    components/       Chat, Composer, Answer, Diagram, ArtifactPanel, Ops
    lib/              SSE client, session storage, chat sync, auth, types
  cdk/                the AWS stack
  tests/              one file, no GPU and no Redis server needed
  dev/                mock engine, and provision.py for the LocalStack bucket
                      and table
  experiments/        the architecture bake-off: load generator, A/B runner,
                      and README.md with the measurements that chose the shape
design/               how the design was arrived at, and what was rejected
```

`services/limiter/` is deliberately still in the tree. It is the variant the
measurements rejected, and keeping it means the claim "extracting the limiter
was worse" can be re-run by anyone who doubts it rather than taken on trust:

```bash
docker compose --profile micro up -d --build   # the rejected shape
docker compose --profile hybrid up -d --build  # the shipped shape
```

### Patterns, and where they actually are

These are load-bearing, not decoration:

- **Chain of Responsibility** — `pipeline.py`. Stages reject or pass, and the
  chain unwinds on rejection so nothing stays reserved.
  The chain is also **sliceable**, which is the part that is not textbook and
  the part that earns the pattern: `Pipeline.run()` takes `stop_before=` and
  `start_at=`, and `/v1/agent` runs it in two halves — `stop_before="admission"`
  before the web search, `start_at="admission"` after it. The search therefore
  happens *between* two halves of one chain, so no GPU admission lease is held
  across a third-party network round trip. A monolithic `handle()` could not
  express that without duplicating the stage list; because the stages are
  objects in a sequence, the seam is just an index. Unknown stage names raise
  rather than silently running the whole chain.
- **Strategy** — artifact builders, search providers, safety scanners, token
  verifiers, the analytics sinks (`NoopSink`, `LogSink`, `SnsSink`), and
  the two artifact stores (`RedisBlobStore`/`S3BlobStore`,
  `DynamoMetaStore`) and the chat store. Each is swapped by configuration.
- **Simple Factory** — `artifacts.make_builder`, `tools.make_search_provider`,
  `auth.make_verifier`, `main.make_safety_filter`, `main.make_rate_limiter`,
  `analytics.make_sink`, `remote_builder.make_builder_client`,
  `remote_limits.make_limiter`, `artifact_store.make_blob_store`,
  `meta_store.make_meta_store`, `chat_store.make_chat_store`.
  These are parameterized factory *functions*, not GoF Factory Method: each
  resolves a config string to one of a closed set of products. The distinction
  is deliberate. The product set here is fixed and chosen at startup, so a
  class hierarchy whose subclasses exist only to pick a sibling would be
  ceremony. Naming it honestly is worth more than claiming the catalogue
  entry.
- **Factory Method** — `SafetyFilter.new_scan()`. This one *is* the GoF
  pattern: the base class declares it, `KeywordSafetyFilter` overrides it, and
  the caller at `generate()` holds a `SafetyFilter` and receives an
  `OutputScan` whose concrete class the subclass chose. The motivation is
  performance rather than style — see the quadratic-to-linear argument above
  `OutputScan` — which is why the polymorphism earns its keep.
  It now has **two clients at two different boundaries**. `generate()` scans
  the answer stream — what reaches the *user*. `scan_outbound()` scans what
  reaches a *third party*: native tool-call arguments (via
  `native_tools.screen()`, which takes the scanner as a required argument so
  the module cannot be wired in without one) and the router's search query.
  One definition of "what must not escape", three channels, and neither call
  site knows the concrete scan class.
  One caveat, recorded because it was briefly untrue in the code: the
  outbound scanner is built **directly** rather than through
  `safety.new_scan()`. Routing it through the configured filter made it a
  no-op whenever `SAFETY_MODE=off` — the default — because that selects
  `NoopSafetyFilter`, whose inherited `new_scan()` returns the base
  `OutputScan` that blocks nothing. `SAFETY_MODE` governs what reaches the
  user's screen, and Break Scenario D turns it off deliberately; what reaches
  a third party is a different threat and is not a knob.
- **Bulkhead** — three of them, at three different resources.
  `UPLOAD_SLOTS = asyncio.Semaphore(4)` bounds CPU-bound document parsing
  against the SSE streams, with a measurement behind it: a 51 KB `.docx` took
  `/health` p50 from 3.6 ms idle to 196 ms. The admission lease is the same
  pattern one level up, at the GPU. And web search has its **own httpx pool**
  (20 connections, separate from inference's 200) — they shared one, which
  made the inference pool reachable from the open internet: a slow search
  provider would hold connections every `/v1/chat` then queued behind, for a
  resource that has nothing to do with the GPU.
- **Circuit Breaker** — `RemoteBuilder`, three consecutive failures then open
  for 15 s, with one trial request after. It exists because a *stopped*
  builder and a *hung* builder fail very differently and only the first was
  cheap. Measured with `docker pause`, which is exactly a hung process:
  requests 1–3 took **22.4 s each** (the 20 s timeout plus generation), then
  the breaker tripped and requests 4–5 took **2.37 s** — the healthy time,
  *(⚠️ these two figures were never captured to a file: unlike the stopped-builder
  pair below, they are not in `evidence/`. Re-run `docker pause` and record it,
  or drop the digits — `evidence/README.md` promises every number traces to a file)*,
  meaning the builder call cost nothing at all. After the window a single
  trial request went through, succeeded, and closed the breaker. A stopped
  builder, by contrast, refuses the connection in under a millisecond: 6.97 s
  against 6.89 s healthy.
- **Null Object** — `NoopSearch`, `NoopRateLimiter`, `NoopSafetyFilter`,
  `NoopVerifier` and `NoopSink`, so no caller needs a null check on the
  *operation*:
  `search()` is always safe to call and `make_search_provider` never returns
  `None`. The separate `available` / `enabled` flags answer a different
  question — whether to advertise the capability to the UI, and whether to
  spend a sequence slot on the search router. Capability advertisement is not
  null-safety, and keeping them apart is the point.
- **Protection Proxy** — `ops_allowed` in front of every `/debug` route.
- **Remote Proxy** — `RemoteBuilder` and `RemoteLimiter`. Both modules used to
  call themselves Strategy in their own docstrings while this file called them
  Remote Proxy; they now agree, and on this name. Strategy varies the
  *algorithm* behind an interface, and nothing about the algorithm varies here
  — it is the same Lua against the same Redis, the same python-docx either
  side of the hop. What varies is the address. Each stands in for a
  local object, duck-typing the interface the caller already used, so
  `collect_artifacts` is one `if` away from either shape and the bake-off could
  swap architectures with an environment variable instead of a rewrite. This
  is the pattern that made "measure it rather than argue about it" affordable:
  `BUILDER_URL` set or unset is the entire difference between the monolith and
  the hybrid, which is also why their numbers are comparable at all.
- **Null Object, again** — `make_builder_client()` returns `None` rather than a
  no-op when `BUILDER_URL` is unset, and that is deliberate *against* the
  pattern here. The caller must branch, because the two paths differ in more
  than behaviour: the in-process path bundles the files into a `.zip` itself,
  the remote one has the builder do it. A silent no-op would have produced
  documents with no bundle and no error.

#### Named here because they are *not* patterns

Claiming a pattern the code does not implement costs more than omitting one,
so the three most tempting mislabels are recorded explicitly:

- **Command — not present.** Native tool dispatch is a string `if/elif` inside
  a closure (`run_tool` in `main.py`): no invocable object, no `execute()`,
  nothing queued, stored or undone. A real `Tool` base with `name`, `schema()`,
  `available` and `run(args)` plus a registry would be the pattern, and would
  mechanically fix two bugs this review found — a tool whose provider is
  missing would deregister instead of being declared, and the result budget
  would live on the object that produces the result. It is a genuine seam,
  left open knowingly rather than papered over with the name.
  `ask.py` is likewise **not** a Command. It is a regex, a validator and three
  pure functions; the honest description is a *client-rendered terminal tool* —
  the gateway ends the turn, the browser starts the next one.
- **`native_tools.py` implements no GoF pattern.** It is a protocol adapter:
  schema literals, a fragment reducer, and pure transforms into OpenAI message
  shapes. Useful, and not a catalogue entry.
- **`StreamSplitter` is not State.** `inside`/`depth`/`greedy` are flags in one
  incremental lexer, not state objects with delegation. `go_greedy()` swaps a
  compiled regex at runtime, which *resembles* swapping a Strategy but swaps a
  pattern, not an object behind an interface. Same restraint as the Simple
  Factory entry above.
