# `app/` — the system

Everything that runs: the gateway, the inference service, the SPA, the AWS
stack, and the tests.

For what the pieces are and why, read **[../ARCHITECTURE.md](../ARCHITECTURE.md)**.
For getting it running, read **[../CONTRIBUTING.md](../CONTRIBUTING.md)**.

```
services/gateway/        FastAPI gateway — main, pipeline, limits, artifacts, tools, auth
services/inference/      vLLM server image and entrypoint
services/builder/        documents out, uploads in. On AWS this is a Lambda
services/worker/         analytics consumer: SQS long poll -> partitioned JSONL in S3
services/limiter/        the extracted limiter the measurements REJECTED, kept
                         so the claim can be re-run rather than believed
services/model_fetcher/  init container, S3 -> task volume
ui/                      React SPA. Ships from S3 via CloudFront; the gateway
                         still carries it as a fallback
experiments/             the architecture bake-off that chose the boundaries
cdk/                     app.py and stack.py — SPEC values, overridable with -c
tests/test_gateway.py    285 checks; no GPU, no Redis server, no Docker
dev/                     mock engine and load generator, development only
scripts/                 seed the model to S3, measure throughput, break scenarios
load-test/               Artillery definitions for the graded load test
docker-compose.yml       the local stack
```

## Quick commands

```bash
# tests
PYTHONPATH=services/gateway .venv/bin/python tests/test_gateway.py

# build the SPA (the gateway serves the built output, not the source)
npm --prefix ui run build

# the whole local stack, no GPU and no model needed
docker compose up --build

# load, once something is listening on :8000
.venv/bin/python dev/load.py 30 12
```

## What changed from the material we were given

The starting point for this assignment was a CPU stack: llama.cpp's
`llama-server` on Fargate serving a Qwen3.5-2B GGUF, with a rate limiter hook
that allowed everything and no limit on how many requests were accepted. That
original README is kept verbatim at
[`design/given/capstone-README-as-given.md`](../design/given/capstone-README-as-given.md)
— it is worth reading to see what was handed over and what was built on top.

The substantive differences:

| | As given | Now |
|---|---|---|
| Engine | llama.cpp on CPU, Fargate | vLLM on an NVIDIA L4, Qwen3-14B-AWQ |
| Concurrency model | fixed decode slots (`--parallel`) | continuous batching with an admission cap (`--max-num-seqs`) |
| Rate limiting | a hook that allowed everything | token bucket in Lua on Redis, reserving and refunding |
| Admission control | none — every request accepted | expiring leases, shedding with `retry_after_s` |
| Request handling | two hooks | a stage chain that unwinds and refunds on rejection |
| Client | `curl` and Artillery | a React SPA with streaming, files, search and an ops console |
| Debug routes | public | 404 to anyone not in `OPS_ADMINS` |

The reasoning behind each is in [`design/`](../design/), including the options
that were considered and dropped.
