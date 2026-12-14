# `dev/` — the local-only helpers

Three scripts that exist so the system can be run and exercised without a GPU,
an AWS account, or a model download. None of them ships in any image.

| File | What it is |
|---|---|
| `mock_vllm.py` | A fake engine that speaks vLLM's `/v1/chat/completions` and `/metrics`. Emits tokens at `MOCK_TOKENS_PER_SEC`, so service time is a knob and admission control can be driven to collapse on a laptop. |
| `load.py` | A dependency-free arrival generator — `python dev/load.py 30 12` is 30 seconds at 12 req/s. Artillery is the graded tool (`app/load-test/`); this is for a quick look. |
| `provision.py` | Creates the buckets and the DynamoDB table in localstack, mirroring what `cdk/storage_stack.py` creates on AWS. Idempotent. |

**How to actually run things is in [`CONTRIBUTING.md`](../../CONTRIBUTING.md)** — §A the mock
engine, §B a real model under `llama-server`, §C a GPU host, and the test command. This file
used to repeat all of it and had drifted: it claimed 236 checks where the suite reports **285**,
and a read timeout that disagreed with CONTRIBUTING's. One copy is enough, and it is that one.
