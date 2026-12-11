# 09 — The UI Is Compulsory, So It Is Architecture

**2026-12-09.** The UI is a required deliverable, not a skin we bolt on at the end. That changes
the designs, because **a chat UI makes hard demands on the backend** — and several of our
candidate designs cannot meet them.

> I did **not** drive Playwright into claude.ai / ChatGPT / Gemini to look at them. They sit behind
> your logged-in sessions, and the feature set is well enough documented that opening your personal
> accounts to a browser agent buys nothing. Everything below is from docs and published research.

---

## 1. The reframe: a chat UI is a list of backend requirements

Each affordance users expect is a constraint on the architecture.

| What the user sees | What the backend must do | Breaks in |
|---|---|---|
| tokens appearing as they generate | SSE / chunked transfer **end to end**, nothing buffering in between | **D6**, **D8**, **D17** — *not* D5, see below |
| **Stop button** | client abort must **propagate** and **free the slot** | every design — see §2 |
| Regenerate / edit and resend | the request must be **replayable** → conversation stored server-side, not in the browser | D1, D2 (no store) |
| conversation sidebar, titles | a conversation store | D1, D2 |
| reload mid-answer, answer still there | **resumable stream** — ordered buffer + a **server-generated stream id** *(not `Last-Event-ID` — it does not survive a reload)* | **D3**; DynamoDB is enough, Redis is not required |
| "you are #4 in queue, ~12 s" | admission layer that **exposes** position | needs **D3**'s queue |
| model picker | a router | needs **D12** |
| token-budget meter | per-user accounting on `/metrics` | D3+ |
| markdown, code highlight, copy | nothing — pure client | — |

> ### ✅ The ALB does stream — but the first token is the risk
> *"ALB buffers"* is true of **Lambda targets only**, where the response is a 1 MB JSON envelope
> and the ALB computes `Content-Length` itself. For **IP/ECS targets** AWS documents gRPC
> server-side streaming and native WebSockets and provides **no buffering control at all**.
>
> The **idle timeout resets on every byte**, so a generation that is already emitting tokens never
> trips the 60 s default. **The danger is the silent gap before the first token**, where a long
> CPU prefill sends nothing.
>
> ⚠ **Fix: an SSE comment heartbeat (`: ping`) every ~15 s from the moment the request is
> accepted.** HTTP/2 PING frames **do not** work — AWS states they do not reset the ALB idle
> timeout. It must be application-level bytes.
>
> And the real buffering risk is inside our own task: use `StreamingResponse`, set
> `X-Accel-Buffering: no`, and **no gzip middleware on the SSE route.**

> **Finding — the UI retroactively justifies D3 and D12.** The queue was argued for on capacity
> grounds; it turns out to be the only way to build an honest "you are #4 in line". The shared
> store argued for as a cache is also the resumable-stream buffer. **The features we already chose
> are the ones a good chat UI needs.** That is the cleanest slide in the deck.

## 2. The Stop button is the most important feature in the whole project

It is the only feature that improves **user experience and throughput at the same time.**

In a slot-based runtime, a user who hits Stop — or closes the tab, or whose phone sleeps — is
**still holding a slot** unless the abort propagates all the way down:

```
browser aborts fetch
  → uvicorn must notice (request.is_disconnected / the ASGI disconnect message)
    → the gateway must close its httpx stream to llama-server
      → llama-server must cancel the task and release the slot
```

**Break any link and capacity leaks.** With `--parallel 4`, four abandoned generations and the
service is dead while looking perfectly healthy.

> **This is Week 3's connection pool, exactly.** A connection not returned to the pool is a leak.
> The only difference is that the thing leaking costs 20 seconds of CPU instead of a socket.
>
> **It is also an Artillery hazard.** Load generators abort on timeout. If aborts do not free
> slots, the TA's load test will take the service down in a way that looks like a capacity problem
> and is actually a leak. **Test it before the demo:** start 4 generations, kill all 4 clients,
> check `/metrics` shows 0 busy slots.

> ### ✅ ANSWERED from source, 2026-12-09 — this is no longer the project's biggest unknown
> **llama-server releases the slot within ~1 second of the socket closing.** Verified in
> `server-http.cpp` / `server-queue.cpp`: the SSE loop's `should_stop` is wired to
> `req.is_connection_closed`; the response reader's **RAII destructor** posts a
> `SERVER_TASK_TYPE_CANCEL` **to the front of the queue**, whose handler calls `slot.release()`.
> Aborted requests do **not** leak slots.
>
> **What is still unverified is the middle of the chain, and it is narrower than we thought:**
> FastAPI → httpx is ours, and **an ALB may hold the upstream connection open after the
> downstream client has gone.** That is the 10-minute test — Artillery with a short client
> timeout plus `GET /slots` — and it makes a strong Break demo.

> ### ⚠ Stop and resume collide — pick one
> The AI SDK docs say **do not use `resume: true` if you need abort** *(docs, not AWS)*. The two
> most interesting stream features in this project are **mutually exclusive in the reference
> implementation.**
>
> **Take Stop.** It is the one feature that improves UX *and* throughput, and resume is a
> roadmap item. But **say the conflict out loud** — "we chose the one that gives capacity back"
> is a far better answer than appearing not to have noticed.
>
> ### ✅ And this is settled too, from source rather than from `curl`
> **llama-server queues unboundedly and forever.** `update_slots()` calls
> `queue_tasks.defer(task)` onto a `std::deque` with **no cap, no 429, no shed** — the only 503 in
> the whole server is `"Loading model"`. Under a ramp, TTFT grows without limit while the server
> reports healthy. *(The "server busy 503" circulating online is **Ollama's** behaviour, not
> llama.cpp's.)*
>
> **So the bounded queue at the gateway is not a nicety — it is the only backpressure in the
> system**, and `llamacpp:requests_deferred` pinned at zero is the proof it is working.

## 3. Perceived performance — the number that should drive capacity planning

English prose reads at roughly **250 wpm ≈ 5 tokens/sec**. Above that, generation is faster than
the reader and the extra speed is invisible. Below it, the user is *waiting on the text*.

Now compare against our own estimates (`04_decisions.md` §2), 2B on 4 vCPU:

| | tok/s | vs reading speed |
|---|---|---|
| 1 slot busy | ~11 | **2.2x faster than reading** — feels instant |
| 2 slots busy | **~7.2** | **above reading speed** — 1.4x |
| 4 slots busy | **~4.8** | **just under reading speed** |

> ❌ **Corrected 2026-12-09.** This table said 5.6 and 2.8. Those came from the assumption that
> aggregate tokens/sec is fixed on CPU, which measurement disproved — aggregate rises
> sub-linearly, so the old figures were pessimistic by ~1.75x at four slots.
> **This materially weakens the argument below.** At 4.8 vs a 5 tok/s reading-speed floor, four
> slots is *marginal*, not *half speed* — so "cap slots at 2" is no longer a slam dunk. See the
> decision flagged in `05_what-to-build.md` §3e.

> ### The design principle this gives us
> **The capacity target is not "maximise aggregate tokens/sec". It is "keep every admitted user
> above ~5 tok/s".**
>
> Those are different systems. Maximising aggregate says *add slots*. Keeping users above reading
> speed says **cap slots at 2 and queue the rest** — a queued user who waits 10 s and then reads
> at full speed has a better experience than four users all watching text crawl.
>
> **This converts Little's Law from a capacity formula into a UX decision**, and it is the single
> best argument in the deck for why admission control exists.

Supporting thresholds, all from secondary sources — cite carefully:

- **TTFT**: ~200 ms feels instant, ~500 ms responsive, **~1 s is the limit of held attention**
  (Nielsen Norman's classic figures, reached via blogs — I could not open the originals).
- A QoE paper proposes **0.01 s/token fluent, 0.05 s/token tolerable, 0.1 s/token the boundary**
  — i.e. ~100 / 20 / 10 tok/s.
- **Peak-end rule:** the same paper finds latency *near the end* of a response is weighted
  heavily. **A stall in the last few tokens hurts more than a slow start** — another argument
  against over-subscribing slots, since contention gets worse as concurrent generations pile up.

## 4. Build it or adopt it

| | What | Cost | Verdict |
|---|---|---|---|
| **A** | **llama-server's built-in web UI** (it ships one) | free | **Reject as the deliverable.** It talks *straight to llama-server*, bypassing our gateway — no admission control, no cache, no auth, no metrics. **Keep it as the debug/fallback page**, and the fact that it bypasses everything is itself the argument for the gateway. |
| **B** | **Open WebUI / LibreChat** pointed at our gateway | +1 container ≈ **$0.025/hr** + its own DB | **Reject.** It becomes the thing being demoed instead of our design, and none of our features (queue position, slot meter, token budget) exist in it. **Licence matters too:** LibreChat is MIT; Open WebUI is BSD-3 **plus a branding clause** — awkward in a graded submission. |
| **C** | **Our own SPA on S3 + CloudFront** | ~$0 at demo scale | The production answer. Two origins → **CORS**, or put CloudFront in front of the API too and inherit D5's **30 s origin response timeout, 3 retries and request collapsing** (`research/ingress-and-streaming.md` §5). |
| **D** | **Our own SPA served as static files by the FastAPI gateway** | **$0, no new infra** | **Recommended for submission.** One origin, no CORS, no CDN buffering, nothing extra to deploy or break. Artillery hits the API, not the static files, so it steals no CPU under test. |

> **Take D, put C on the roadmap slide.** It is the professor's own warning applied honestly:
> *"the more features you add... the more chances something goes wrong."* A CloudFront
> distribution that mangles SSE five minutes before the demo is exactly that failure.
>
> ❌ **Correction:** an earlier version of this file said to disable CloudFront compression for
> `text/event-stream`. **That was wrong** — the content type is not in CloudFront's compressible
> list, and compression needs a `Content-Length` that chunked SSE lacks. **The compression risk is
> our own origin: do not put `GZipMiddleware` on the SSE route.**
>
> If you do take C, the things to actually verify are the **30 s origin response timeout** (raise
> it) and **request collapsing** (use the managed `CachingDisabled` policy, or POST).

## 5. The feature list, ranked by (UX gain ÷ risk)

**Free — client-side only, zero backend cost. Do all of these.**

| Feature | Why it matters |
|---|---|
| **optimistic echo** of the user's message | removes *all* perceived latency from the first paint. The single cheapest UX win available |
| typing indicator keyed to a **real** TTFT estimate from `/metrics` | an honest "~2 s" beats a spinner |
| markdown, code highlighting, copy button | the baseline everyone expects |
| auto-scroll that **stops when the user scrolls up** | the most-missed detail in homemade chat UIs |
| `aria-live` on the streaming region, keyboard send/stop | accessibility, and nobody else will do it |

**Cheap and high-value — these are our design made visible.**

| Feature | Needs | Why it is worth it |
|---|---|---|
| **Stop button** | abort propagation (§2) | UX *and* throughput |
| **queue position + estimated wait** | D3 admission layer | turns a 30 s wait from "broken" into "working" |
| **live slot meter** ("3 of 4 busy") | `/metrics` | **shows the examiners the thesis of the project on screen** |
| **cached-answer badge** | exact cache | keeps us honest when Artillery replays payloads, and makes the hit rate visible rather than hidden in a number we report |
| **token-budget meter** | Week 10 token bucket | a rate limiter the user can see is a feature, not a punishment |

**Real features with real cost — pick at most two.**

| Feature | Needs | Cost / risk |
|---|---|---|
| conversation sidebar + titles | Postgres | **a generated title costs a slot.** Use the first 40 chars of the prompt instead — that trade-off is itself a good slide |
| resumable stream on reload | ordered buffer + **server-generated stream id** | **DynamoDB is enough — Redis is not required**, costs $0.225 for the demo, and unlike the Vercel design the partial answer **survives the task dying** (`research/state-and-storage.md` §4). Security edge: anyone holding a stream id can re-attach, so scope ids to the session. ⚠ **And see the Stop-button collision below** |
| regenerate / edit-and-resend | conversation tree (`07_the-hard-parts.md`) | the branching model, not just a button |
| model picker (fast / quality) | D12 router | two models resident, or a second task |
| share link | **revocable row, not a JWT** (`06_security.md`) | |

**Out of scope — the roadmap slide:** voice, attachments, RAG, web search, multi-user workspaces.

## 6. What changes in the designs

Added as a **fifth axis** in `00_design-catalogue.md`, and the per-design UI consequences are now
on each design there. The short version:

- **D1 / D2** can serve a chat UI but **not a good one** — no store means no history, no
  regenerate, no resume.
- **D3** is the first design where the whole free-and-cheap feature list is buildable.
- **D5 / D6 / D8** are **UI-hostile**: each breaks token streaming, which is the one thing the UI
  cannot do without.
- **D12** is the only design where the **model picker** is real rather than cosmetic.

---

## Sources

[Chat UI comparison — Open WebUI / LibreChat / AnythingLLM](https://acta.ai/blogs/open-webui-vs-librechat-vs-anythingllm) ·
[llama.cpp's built-in server UI](https://markaicode.com/vs/open-webui-vs-llamacpp/) ·
[Vercel AI SDK resumable streams](https://ai-sdk.dev/docs/ai-sdk-ui/chatbot-resume-streams) ·
[Why AI streams break on reconnect](https://ably.com/blog/token-streaming-for-ai-ux) ·
[When Redis is enough for stream resumption](https://ably.com/blog/ai-chat-stream-resumption) ·
[TTFT thresholds](https://costhawk.ai/glossary/ttft) ·
[Generation beyond reading speed is hidden](https://clickhouse.com/resources/engineering/llm-inference-latency) ·
[QoNext — QoE thresholds and the peak-end effect (arXiv)](https://arxiv.org/pdf/2509.21889) ·
[S3+CloudFront vs Amplify cost](https://dev.to/aws-builders/recheck-the-differences-between-aws-amplify-hosting-and-amazon-s3-amazon-cloudfront-2d2c) ·
[SPA routing on S3/CloudFront](https://docs.aws.amazon.com/prescriptive-guidance/latest/patterns/deploy-a-react-based-single-page-application-to-amazon-s3-and-cloudfront.html)
