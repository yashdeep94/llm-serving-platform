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

```mermaid
flowchart TB
    subgraph client["Client"]
        SPA["React SPA<br/>streaming chat + operator console"]
    end

    subgraph aws["AWS"]
        ALB["Application Load Balancer"]

        subgraph gw["Gateway — FastAPI"]
            PIPE["Request pipeline<br/>budgets, bucket, safety, admission"]
            GEN["Streaming generator<br/>splits prose from file blocks"]
            ART["Artifact builders<br/>docx xlsx pptx pdf html csv json"]
            STATIC["Serves the built SPA"]
        end

        ENGINE["vLLM — Qwen3-14B-AWQ<br/>on one L4 GPU"]
        VALKEY[("Valkey<br/>bucket, leases, files, artifacts")]
        COGNITO["Cognito<br/>user identity"]
        CW["CloudWatch<br/>EMF metrics and logs"]
        S3[("S3<br/>model weights")]
    end

    WEB["Web search provider<br/>DuckDuckGo, Tavily or Brave"]

    SPA -->|"HTTPS, SSE"| ALB
    ALB --> gw
    PIPE <-->|"token bucket<br/>admission leases"| VALKEY
    PIPE -->|"verify JWT"| COGNITO
    GEN -->|"OpenAI-compatible<br/>chat completions"| ENGINE
    GEN -->|"only when the model<br/>asks for it"| WEB
    ART --> VALKEY
    ENGINE -->|"/metrics"| PIPE
    ENGINE -.->|"load weights at start"| S3
    gw --> CW
    STATIC --> SPA
```

The gateway serves the SPA itself, so there is one origin and no CORS. That
also means a generated `.html` file is same-origin content — which is why every
download is forced to `application/octet-stream` with `nosniff`. See
[Security](#security-decisions-worth-knowing).

---

## The request pipeline

Every request walks the same chain. Each stage either passes it on or rejects
it, and a rejection unwinds the stages behind it so nothing stays reserved.

```mermaid
flowchart TD
    REQ["POST /v1/chat or /v1/agent"] --> OB

    OB{"OutputBudget<br/>max_tokens within ceiling?"}
    OB -->|no| R400["400 output_budget"]
    OB -->|yes| IB

    IB{"InputBudget<br/>will the prompt fit?"}
    IB -->|no| R413["413 input_too_large"]
    IB -->|yes| RL

    RL{"RateLimit<br/>token bucket in Valkey"}
    RL -->|"costs more than<br/>the bucket holds"| R413b["413 request_too_large"]
    RL -->|"temporarily empty"| R429["429 rate_limited<br/>with retry_after_s"]
    RL -->|"reserve prompt + max_tokens"| SAFE

    SAFE{"InputSafety<br/>scan the prompt"}
    SAFE -->|blocked| R400b["400 blocked"]
    SAFE -->|ok| ADM

    ADM{"Admission<br/>take a lease"}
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
    participant V as Valkey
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
            G->>V: store the artifact, 24h TTL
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
outlives a request is in Valkey, so more than one gateway task can run.

```mermaid
flowchart LR
    subgraph V["Valkey"]
        B["bucket:&lt;identity&gt;:&lt;authed&gt;<br/><i>token balance, refilled by a Lua script</i>"]
        L["admit:inflight<br/><i>sorted set, scored by lease expiry</i>"]
        F["file:&lt;owner&gt;:&lt;id&gt;<br/><i>uploaded document text, 1h</i>"]
        A["artifact:&lt;owner&gt;:&lt;id&gt;<br/><i>generated file bytes, 24h</i>"]
        AL["artifacts:&lt;owner&gt;<br/><i>index, oldest evicted past 40</i>"]
    end
```

**Leases expire on their own.** A gateway that crashes mid-request cannot leak
GPU capacity forever — the lease falls out of the sorted set when its score
passes. Without that, one crash would permanently reduce the capacity of the
system.

**The limiter fails open.** If Valkey is unreachable the gateway serves
requests rather than refusing them, and logs that it is degraded. That is a
deliberate trade: an outage of the thing that *counts* requests should not
become an outage of the thing that *serves* them.

---

## Security decisions worth knowing

| Decision | Why |
|---|---|
| Nothing the model writes is executed | Generating a `.docx` by running model-written Python is remote code execution by design, and the host carries an instance role. The model emits content; the gateway assembles the file with ordinary libraries. |
| Generated `.html` and `.svg` download as `application/octet-stream` | The SPA and downloads share an origin. An HTML file rendered inline would run script on that origin and could read the auth token out of localStorage. |
| Spreadsheet cells starting `= + - @` get a leading apostrophe | Formula injection. The payload can arrive inside an uploaded document and be copied into a cell by the model. |
| Identity comes from a verified token, never the request body | `user_id` in the body is whatever the caller typed. Billing a forgeable identity bills nobody. |
| `/debug/*` returns 404, not 403, to anyone not in `OPS_ADMINS` | 403 confirms the route exists. Occupancy and shed counts tell a stranger exactly how little it takes to tip the service over. |
| Uploaded filenames are reduced to a bare name | They reach a `Content-Disposition` header and a Downloads folder. Path traversal and header injection are both removed at the boundary rather than trusted downstream. |

---

## Module map

```
app/
  services/gateway/
    main.py        routes, streaming, artifact storage, debug endpoints
    pipeline.py    the stage chain and its context
    limits.py      token bucket (Lua) and admission leases
    artifacts.py   file generation — the gate, the parsers, the builders
    tools.py       web search, the search router, upload text extraction
    auth.py        dev and Cognito token verification
                   (the safety scanner is a class in main.py)
  ui/src/
    components/    Chat, Composer, Answer, Diagram, ArtifactPanel, Ops
    lib/           SSE client, session storage, auth, types
  cdk/             the AWS stack
  tests/           one file, no GPU and no Redis server needed
  dev/             mock engine and load generator
design/            how the design was arrived at, and what was rejected
```

### Patterns, and where they actually are

These are load-bearing, not decoration:

- **Chain of Responsibility** — `pipeline.py`. Stages reject or pass, and the
  chain unwinds on rejection so nothing stays reserved.
- **Strategy** — artifact builders, search providers, safety scanners, token
  verifiers. Each is swapped by configuration.
- **Simple Factory** — `artifacts.make_builder`, `tools.make_search_provider`,
  `auth.make_verifier`, `main.make_safety_filter`, `main.make_rate_limiter`.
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
- **Null Object** — `NoopSearch`, `NoopRateLimiter`, `NoopSafetyFilter` and
  `NoopVerifier`, so no caller needs a null check on the *operation*:
  `search()` is always safe to call and `make_search_provider` never returns
  `None`. The separate `available` / `enabled` flags answer a different
  question — whether to advertise the capability to the UI, and whether to
  spend a sequence slot on the search router. Capability advertisement is not
  null-safety, and keeping them apart is the point.
- **Protection Proxy** — `ops_allowed` in front of every `/debug` route.
