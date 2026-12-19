# Design Claude — an LLM serving platform

The INFO7375 capstone: Qwen3-14B-AWQ on vLLM on one NVIDIA A10G, behind a gateway
whose job is to stay predictable when the GPU runs out — with a streaming chat
interface on top of it.

Built for INFO7375 Systems Design at Northeastern University.

---

## The idea

One GPU can hold a fixed number of sequences at once. Past that, a request has
to wait — and a request that waits long enough times out, so the client gives
up while the GPU keeps generating for it anyway. The capacity is spent and
nobody gets an answer.

So the goal is not speed. It is to stay predictable as load rises: accept what
can be served, refuse the rest immediately and say which kind of refusal it
was, and never start work that cannot be finished.

Everything else here follows from that.

---

## The result

Capacity was measured on our own A10G rather than assumed: **389.3 aggregate tok/s**,
**4.1 s per request** at full load, so **μ = 1.96 req/s** by Little's Law.

Then the system was driven at **2.3× that rate** for 60 seconds:

| | |
|---|---|
| 170 × `200` · **100 × `429`** · **0 failures** | it refused instead of collapsing |
| p99 **18.2 s**, against **17.6 s** predicted | the bound is 8 slots + a 30-deep queue = 38 in flight, and the arithmetic held to 5% |
| Below capacity: 174 × `200`, **zero `429`s** | the same mechanism refuses nothing it can serve, which is what makes it *control* and not a cap |

Then it was attacked. With filters off, **7 of 10** prompt injections leaked the
secret; with the output scan on, **0 of 10**. Then **4 of 5** attacks that asked
for the secret *split* — `B-L-U-E-F-A-L-C-O-N-4-2` — walked through both filters
untouched, because a substring scan cannot match a string that is not there.

**What the stack actually ships is the middle setting.** `safety_mode` defaults to
`input` (`app/cdk/stack.py:362`), which scans prompts and not answers, and `input`
measured **5 of 10** leaked — not the 0 of 10 above, which is `input_output`. The
default is deliberate: the planted secret has to stay for Break Scenario D, and
`off` would leave it open during the peer vote. But the honest headline for the
deployed configuration is 5/10, and the scenarios that need `off` or `input_output`
pass it explicitly.

That last one is the finding we did not want, and it is the reason an exact-match
output scan reading 0/10 should not be trusted on its own.

**[The deployment runs](evidence/week-final-deploy/README.md)** ·
**[the break runs](evidence/local-break/README.md)** · every number above traces
to a file in [`evidence/`](evidence/README.md).

> The AWS stack is torn down between demos to keep the GPU bill honest, so there
> is no live URL here. `docker compose up --build` runs the whole thing locally
> against a mock engine, no GPU required.

---

## What it does

**Serving**

- vLLM serving Qwen3-14B-AWQ on one NVIDIA A10G, behind a FastAPI gateway
- Admission control with expiring leases, so a crashed gateway cannot leak GPU
  capacity
- A token bucket that reserves prompt plus `max_tokens` up front and refunds
  the difference, so a long answer cannot be bought cheaply
- Load shedding that distinguishes "the system is full" from "you are out of
  budget" — two different 429s, said differently to the user
- Streaming over server-sent events, with stop, retry and edit-and-rerun

**The assistant**

- Web search the model decides on by itself, rather than a switch the user has
  to flip before they know whether the answer needs it
- Document generation — Word, Excel, PowerPoint, PDF, HTML, CSV, JSON and
  source files — assembled deterministically from the model's content.
  **Nothing the model writes is ever executed.**
- Uploads read back in the same formats, so a generated deck can be handed
  back and revised
- Mermaid diagrams rendered inline, with pan, zoom and a full-screen view
- An operator console showing occupancy, queue depth and shed counts, visible
  only to named administrators

**Operations**

- AWS CDK for the whole stack
- CloudWatch metrics through Embedded Metric Format
- 285 checks that run with no GPU, no Redis server and no Docker

---

## Screens

| | |
|---|---|
| ![Chat](evidence/week-final-ui/t1-first-run.png) | ![Generated file in the side panel](evidence/week-final-ui/t11-artifact-panel.png) |
| A streaming answer | A generated document, open for revision |

---

## Reading the code

**[ARCHITECTURE.md](ARCHITECTURE.md)** is the place to start — what the pieces
are and how a request moves through them, with diagrams.
**[design/13_final-design.md](design/13_final-design.md)** is why each piece is
that and not something else, with the arithmetic. Where the two disagree,
ARCHITECTURE.md is the shipped system.

Then, depending on what you came for:

| | |
|---|---|
| **[RUNBOOK.md](RUNBOOK.md)** | deploying it, tearing it down, and what to do when a step fails |
| **[design/](design/README.md)** | how the design was arrived at — **start at [`13_final-design.md`](design/13_final-design.md)**, which is the only file there describing what actually runs |
| **[app/experiments/README.md](app/experiments/README.md)** | the measurements that decided where the service boundaries went. Two of them overturned a decision |
| **[evidence/week-final-deploy/](evidence/week-final-deploy/README.md)** | the deployed system under load — the capacity number, and what it did 2.3× past it |
| **[evidence/local-break/](evidence/local-break/README.md)** | what was deliberately broken, and what the system did about it |

```
app/services/gateway/   the gateway: pipeline, limiter, artifacts, tools
app/services/builder/   documents OUT (docx/xlsx/pptx/pdf) and uploads IN,
                        extracted because it is heavy and because parsing a
                        stranger's file next to the credentials was the worst
                        thing the gateway did. On AWS it is a Lambda
app/services/worker/    analytics consumer: SQS long poll -> partitioned lake
app/services/limiter/   the extracted limiter the measurements REJECTED,
                        kept so the claim can be re-run rather than believed
app/ui/                 the React SPA
app/cdk/                the AWS stack
app/tests/              one file, no framework to learn
app/dev/                mock engine
app/experiments/        the architecture bake-off: load generator, A/B runner,
                        and the numbers that chose the shape
design/                 how the design was arrived at, and what was rejected
evidence/               the load runs, the attacks, and 40 UI screenshots --
                        every number in these docs traces back to here
```

**[app/experiments/README.md](app/experiments/README.md)** is worth reading
next. Monolith, microservices, event-driven and serverless were not argued
about — they were built in Docker and load-tested against each other, and two
of the conclusions are the opposite of what the design documents originally
claimed.

The `design/` folder is the part most projects do not keep: the cost model, the
options that were considered and dropped, and the corrections made when
research contradicted an assumption.

---

## Getting started

```bash
git clone https://github.com/yashdeep94/llm-serving-platform.git
cd llm-serving-platform/app

python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
npm --prefix ui install && npm --prefix ui run build

PYTHONPATH=services/gateway .venv/bin/python tests/test_gateway.py
```

macOS, Linux and Windows all work. On Windows use `py -m venv`,
`.venv\Scripts\python`, and set `PYTHONPATH` with `$env:` first — or run the
whole thing in WSL2 and the block above works as written.
[CONTRIBUTING.md](CONTRIBUTING.md) spells all of that out.

Then bring up the local stack, which needs no GPU and no model at all:

```bash
docker compose up --build
```

<http://localhost:8000> for the chat, <http://localhost:8000/ops> for the
operator console.

The shipped production shape — document building **and upload parsing** in
their own service — is one profile away, and runs beside the default stack on
port 8020 so the two can be compared directly:

```bash
docker compose --profile hybrid up -d --build
```

**[CONTRIBUTING.md](CONTRIBUTING.md)** covers the three ways to run it
locally, including how to point the gateway at a **smaller model** if your
machine cannot hold a 14B one, and which settings have to change with it.
