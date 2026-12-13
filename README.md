# LLM Serving Platform

A self-hosted LLM serving platform: an inference gateway that keeps a single
GPU predictable under load, with a streaming chat interface on top of it.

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

## What it does

**Serving**

- vLLM serving Qwen3-14B-AWQ on one NVIDIA L4, behind a FastAPI gateway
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
- 236 checks that run with no GPU, no Redis server and no Docker

---

## Screens

| | |
|---|---|
| ![Chat](evidence/week-final-ui/t1-first-run.png) | ![Generated file in the side panel](evidence/week-final-ui/t11-artifact-panel.png) |
| A streaming answer | A generated document, open for revision |

---

## Getting started

```bash
git clone git@github.com:yashdeep94/llm-serving-platform.git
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

---

## Reading the code

**[ARCHITECTURE.md](ARCHITECTURE.md)** is the place to start — the deployment
topology, the request pipeline, an agent turn end to end, and the security
decisions, all with diagrams.

```
app/services/gateway/   the gateway: pipeline, limiter, artifacts, tools
app/services/builder/   documents OUT (docx/xlsx/pptx/pdf) and uploads IN,
                        extracted because it is heavy and because parsing a
                        stranger's file next to the credentials was the worst
                        thing the gateway did. On AWS it is a Lambda
app/services/worker/    analytics consumer: Redis Streams -> partitioned lake
app/services/limiter/   the extracted limiter the measurements REJECTED,
                        kept so the claim can be re-run rather than believed
app/ui/                 the React SPA
app/cdk/                the AWS stack
app/tests/              one file, no framework to learn
app/dev/                mock engine
app/experiments/        the architecture bake-off: load generator, A/B runner,
                        and the numbers that chose the shape
design/                 how the design was arrived at, and what was rejected
evidence/               screenshots of each behaviour checked by hand
```

**[app/experiments/README.md](app/experiments/README.md)** is worth reading
next. Monolith, microservices, event-driven and serverless were not argued
about — they were built in Docker and load-tested against each other, and two
of the conclusions are the opposite of what the design documents originally
claimed.

The `design/` folder is the part most projects do not keep: the cost model, the
options that were considered and dropped, and the corrections made when
research contradicted an assumption.
