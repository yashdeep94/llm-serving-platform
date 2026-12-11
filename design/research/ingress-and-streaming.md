# Research — Ingress: How the Token Stream Reaches the Browser

Verified **2026-12-09** against `docs.aws.amazon.com`. Anything not from AWS docs is tagged
**[BLOG]** or **[UNVERIFIED]**.

> **This file corrects two claims that were wrong elsewhere in this folder.** See §5.

---

## 1. "ALB buffers responses" is true of **Lambda targets only**

The blog claim that kept appearing is real — and it is about the wrong target type.

**Why an ALB → Lambda target cannot stream** (`application/lambda-functions.html`):

- *"The maximum size of the **response JSON** that the Lambda function can send is **1 MB**."* The
  response is a single JSON envelope — structurally incapable of incremental delivery.
- *"The load balancer **does not honor hop-by-hop headers, such as `Connection` or
  `Transfer-Encoding`**."* A Lambda target cannot even ask for chunked encoding.
- *"You can omit the `Content-Length` header because **the load balancer computes it** before
  sending responses to clients."* Computing it requires the whole body. **That is buffering, in
  AWS's own words.**
- Lambda's response-streaming doc lists Function URLs, `InvokeWithResponseStream` and API Gateway
  proxy integration as the supported paths. **ALB is not listed.**

**Why ALB → IP/ECS target does stream.** There is **no AWS sentence that says so directly** — that
sentence does not exist. What exists is a chain of official statements that are only possible if
the ALB does not buffer:

1. **gRPC server-side streaming is supported** — *"unary, client-side streaming, server-side
   streaming, and bi-directional streaming."* Server-side streaming **is** incremental delivery of
   a response body.
2. **Native WebSockets** — the TCP connection *"becomes a persistent WebSocket connection between
   the client and the target through the load balancer."*
3. The idle-timeout guidance assumes byte-at-a-time flow: *"send at least 1 byte of data before
   each idle timeout period elapses."*
4. **There is no buffering attribute to turn off**, on the load balancer, the listener or the
   target group — because there is nothing to turn off.

> ### How to say this if challenged
> *"AWS documents gRPC server-side streaming and native WebSockets over ALB and provides no
> response-buffering control. Buffering is documented only for the Lambda target type, where the
> response is a size-capped JSON envelope."*
>
> **Confidence: high, but it is inference from official docs, not a quotation.** Say that plainly
> rather than overclaiming.

**What actually breaks SSE behind an ALB is not the ALB.** It is (a) the 60-second idle timeout
before the first token, (b) **a buffering proxy inside your own task** — nginx, or FastAPI's
`GZipMiddleware`, which will happily collect the whole stream — or (c) CloudFront misconfiguration.

> **Concrete action for our gateway:** use `StreamingResponse`, set `X-Accel-Buffering: no`, and
> **put no gzip middleware on the SSE route.**

## 2. ALB idle timeout — it resets on every byte

| | |
|---|---|
| default | **60 s** (`idle_timeout.timeout_seconds`) |
| range | **1–4000 s** |
| resets per byte? | **Yes** — *"inactive, with no data being sent or received"* |

A 5–30 s generation that emits tokens continuously never trips the default. **The danger is the
gap before the first token**, where a long CPU prefill sends zero bytes.

> **Fix: an SSE comment heartbeat (`: ping\n\n`) every ~15 s from the moment the request is
> accepted.** Optionally also raise the idle timeout to ~180 s.
>
> ⚠ **HTTP/2 PING frames do not work for this.** AWS: *"Application Load Balancers do not support
> HTTP/2 PING frames. These do not reset the connection idle timeout."* **The heartbeat must be
> application-level bytes.**

Separate ceiling: `client_keep_alive.seconds`, default **3600 s**, range 60–604800, and it *does
not* reset on traffic. Irrelevant at 30 s; relevant only if one SSE connection is held over an hour.

## 3. API Gateway — the 29 s / 5 min / 15 min conflict, settled

**HTTP API (v2) cannot stream at all.** *"Response streaming is only supported for REST APIs."*
Maximum integration timeout **30 s**, *"Can be increased: No"*. **Dead end.**

**REST API with `responseTransferMode: STREAM`** (a 2025 feature):

- set on the integration request; `BUFFERED` is the default and the default for all pre-existing APIs
- **only for `HTTP_PROXY` or `AWS_PROXY`** integration types — `HTTP_PROXY` at our ALB is the shape
- request streaming is **not** supported
- **incompatible with endpoint caching, content encoding and VTL response transformation**
- first **10 MB** unrestricted, then 2 MB/s

| Figure | What it actually is |
|---|---|
| **29,000 ms** | default integration-timeout quota, **BUFFERED only**. Adjustable for Regional and private APIs |
| **15 minutes** | max **total** stream duration with STREAM |
| **5 minutes** | max **idle** gap, Regional/private. **Edge-optimized is only 30 s** |

> ⚠ **AWS's own page contradicts itself** — `response-streaming-http.html` says 15 minutes, then
> two paragraphs later says *"API Gateway streams your response for up to 5 minutes."* The
> idle-vs-total reading reconciles them. **Present it as a documentation inconsistency, not as a
> number.**
>
> **[UNVERIFIED]** how far the 29 s quota can actually be raised. The announcement and the quotas
> page state **no ceiling**. The widely repeated 300 s is community-sourced. **Do not quote it.**

## 4. Lambda Function URL + `RESPONSE_STREAM` — two facts that kill it for us

- `RESPONSE_STREAM`: max response **200 MB** (vs 6 MB buffered); first 6 MB uncapped, then 2 MB/s
- ⚠ **"Lambda function URLs do not support response streaming within a VPC environment."** Our
  llama.cpp task is in a VPC behind an ALB. **A Function URL gateway cannot reach it privately and
  cannot stream from inside the VPC.**
- ⚠ **"Lambda supports response streaming on Node.js managed runtimes."** Python needs a custom
  runtime or the **Lambda Web Adapter** — exactly the kind of exotic choice that costs marks on a
  stack graded for resembling the class's.
- cost trap: *"Streamed responses are not interrupted or stopped when the invoking client
  connection is broken. Customers are billed for the full function duration."*
- **[UNVERIFIED]** max duration. No Function-URL-specific timeout is documented. The current quotas
  page says **1,800 s**; the long-cited figure is **900 s**. **Cite 900 s unless you check the console.**
- **[UNVERIFIED]** CloudFront in front of a streaming Function URL — **no AWS doc addresses the
  combination at all**, neither to endorse nor to warn.

## 5. CloudFront — ⚠ two corrections to what this folder said

**It does stream, and AWS says so outright:** *"If your origin returns `Transfer-Encoding:
chunked`, CloudFront returns the object to the client **as the object is received at the edge
location**."*

> ### ❌ Correction 1 — the compression warning was wrong
> This folder said *"exclude `text/event-stream` from CloudFront compression."* **There is nothing
> to exclude.** CloudFront's list of compressible Content-Types is exhaustive and **does not
> contain `text/event-stream`**. Compression also *requires* a `Content-Length` header, which a
> chunked SSE response does not have. It is excluded twice over.
>
> **The real compression risk is our own origin** — if FastAPI's `GZipMiddleware` sets
> `Content-Encoding`, CloudFront passes the already-buffered mess straight through.

> ### ❌ Correction 2 — the actual CloudFront traps, neither of which was in this folder
>
> **(a) Origin response timeout: 30 s default, range 1–120 s — and it is also an *inter-packet*
> timeout** (*"the amount of time… after receiving a packet of a response from the origin and
> before receiving the next packet"*). **CPU-only TTFB can exceed 30 s.** Worse: on GET/HEAD,
> CloudFront **retries up to 3 times** — a retried LLM generation is 3x the cost and a duplicated
> answer.
>
> **(b) Request collapsing.** *"If there are simultaneous requests for the same object… CloudFront
> pauses before forwarding the additional requests to the origin… CloudFront sends the response
> from the original request to all the requests."* **Two users asking the same question
> concurrently get one generation fanned out to both.** Fix: managed `CachingDisabled` policy, or
> POST.

Other settings: origin keep-alive 5 s (1–300) · connection timeout 10 s, 3 attempts · response
completion timeout unset = unenforced · allowed methods must include POST · WebSocket idle 10 min.

## 6. WebSockets are strictly worse here

**API Gateway WebSocket API** — all **non-adjustable**: idle **600 s**, max connection **7,200 s**,
frame **32 KB**, message **128 KB**, binary frames unsupported.

> **Reject.** It is **not a proxy** — the Fargate task cannot write into the socket. It must call
> the `@connections` POST API per token from a separate process, keyed on a connection id stored in
> DynamoDB. **You would be building a token-relay service.** And billing is per message **metered
> in 32 KB increments** — one token per message means paying a full metered message per token.

**ALB native WebSockets** are a reasonable fallback (same 1–4000 s idle, no message cap) but buy
nothing for a unidirectional stream and **lose `EventSource`'s free browser auto-reconnect**. Note
also: *"if there is a connection upgrade, Application Load Balancer listener routing rules and AWS
WAF integrations no longer apply."*

**SSE over the ALB wins**: plain HTTP, no extra service, no message cap, browser-native reconnect,
and it is the reference stack.

## 7. The HTTP/2 target-group trap

| Client | Target group version | Result |
|---|---|---|
| HTTP/1.1 | HTTP/1.1 | ✅ |
| HTTP/2 | HTTP/1.1 | ✅ |
| **HTTP/1.1** | **HTTP/2** | ❌ **Error** |
| gRPC | gRPC | ✅ |

> **Leave the target group at HTTP/1.1.** "Optimising" it to HTTP/2 makes **every HTTP/1.1 client
> fail.** Front-end HTTP/2 is on by default and is fine (HTTPS listeners only).

**NLB**, for completeness: L4, never parses HTTP, so it cannot buffer. TCP idle **350 s** (60–6000);
TLS listeners fixed at 350 s. A valid escape hatch that gives up path routing, WAF and HTTP health
checks. **No need for it.**

## 8. Summary

| Option | Streams? | Timeout ceiling | Main risk |
|---|---|---|---|
| **ALB → IP/ECS target (SSE)** ⭐ | **Yes** *(inferred, see §1)* | idle 60 s default, **1–4000 s**, resets per byte | silent first-token gap; **gzip middleware in our own task** |
| ALB → Lambda target | **No** | — | 1 MB JSON envelope; ALB computes Content-Length |
| API GW HTTP API | **No** | 30 s, non-adjustable | dead end |
| API GW REST + STREAM | Yes | **15 min total / 5 min idle**; edge-optimized idle only 30 s | no caching/VTL; doc self-conflicts; an extra hop off-reference |
| API GW REST BUFFERED | No | 29 s *(ceiling undocumented)* | 504 on any generation over 29 s |
| Lambda Function URL | Yes | 900 s *(1800 s per current quotas — verify)* | **no streaming inside a VPC**; Python needs Lambda Web Adapter; billed after client disconnect |
| CloudFront → ALB | **Yes** | origin response **30 s**, 1–120 s, **inter-packet too** | **3 retries**; **request collapsing** |
| API GW WebSocket | Yes | idle 10 min, max 2 h, both fixed | not a proxy; per-token billing in 32 KB units |
| ALB native WebSocket | Yes | 1–4000 s | WAF and listener rules stop applying; loses auto-reconnect |

**Cost:** ALB $0.0225/hr + $0.008/LCU-hr ≈ $22/mo at 1 LCU · API GW REST $3.50/M · HTTP API $1.00/M ·
WebSocket $1.00/M messages + $0.25/M connection-minutes · **CloudFront effectively $0** (1 TB/mo
always-free).

## 9. Claims that could NOT be verified from AWS docs

1. **No AWS sentence states ALB streams from IP/ECS targets.** The conclusion is inferential (§1).
2. **The ceiling on the REST integration-timeout quota increase.** 300 s is community-sourced only.
3. **Lambda Function URL max duration** — 900 s vs 1,800 s unresolved.
4. **CloudFront in front of a streaming Function URL** — undocumented either way.
5. An alleged **`response_streaming_enabled` ALB target-group attribute** mentioned in one blog
   **does not exist.** The attribute list was enumerated. **Do not cite it.**
