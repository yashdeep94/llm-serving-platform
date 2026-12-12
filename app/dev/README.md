# Running locally

> This file is the detail: what each local setup can and cannot test.
> For first-time setup, and for pointing the gateway at a **smaller
> model** if your machine cannot hold a 14B one, start at
> [../../CONTRIBUTING.md](../../CONTRIBUTING.md).

The real inference tier is vLLM on an NVIDIA L4. That image is x86-64 + CUDA
only, so setup C needs an actual NVIDIA GPU — on Linux, or on Windows through
WSL2. It will not run on an Apple Silicon Mac (Rosetta does not provide a GPU)
or on any machine without one. There are three local options, and they test
different things.

| | Engine | Real tokens? | Engine `/metrics`? | Good for |
|---|---|---|---|---|
| **A. Mock** | `dev/mock_vllm.py` | no | **yes** | admission control, load behaviour, the ops panel |
| **B. Ollama** | your local model | **yes** | no | streaming, markdown, latency, prompt quality |
| **C. GPU host** | real vLLM | yes | yes | the actual deployed stack |

Neither A nor B is better; they cover different halves. A can saturate and shed
on demand but writes canned text. B writes real text but cannot be pushed hard
enough to queue, and publishes no engine metrics.

---

## A. Mock engine — the default

```
docker compose up --build
open http://localhost:8000          # chat
open http://localhost:8000/ops      # operator panel
```

Valkey, the mock engine, the gateway and the built SPA. The mock streams at a
set tokens/sec and **queues beyond `--max-num-seqs`**, which is what gives
admission control something real to push against.

Drive load at it:

```
python dev/load.py 30 12            # 30 seconds, 12 requests/second
```

With the committed settings (`MAX_NUM_SEQS=8`, `QUEUE_DEPTH_MAX=4`) that sheds
hard and the ops panel shows the queue riding its ceiling.

---

## B. Ollama — a real model

Ollama's OpenAI-compatible endpoint accepts our exact request payload,
`stream_options.include_usage` included, and returns the usage-only final chunk
with an empty `choices` list — the same shape vLLM uses. No gateway changes are
needed.

```
ollama serve                                    # if not already running
ollama list                                     # note the exact model name

docker rm -f capstone-valkey 2>/dev/null
docker run -d --name capstone-valkey -p 6379:6379 valkey/valkey:8-alpine

npm --prefix ui run build

cd services/gateway
INFERENCE_URL=http://localhost:11434 \
SERVED_MODEL_NAME="qwen2.5-coder:14b" \
REDIS_URL=redis://localhost:6379 \
UI_DIR="$PWD/../../ui/dist" \
MAX_NUM_SEQS=4 QUEUE_DEPTH_MAX=4 \
INFERENCE_READ_TIMEOUT_S=120 EMIT_METRICS=false \
../../.venv/bin/python -m uvicorn main:app --port 8000
```

`SERVED_MODEL_NAME` **must** match `ollama list` exactly. The gateway sends it
as `model`, and Ollama 404s a name it does not have — the same way vLLM
rejects a mismatch against `--served-model-name`.

### What does not work, and why that is fine

Ollama serves **no `/metrics`** (404). So `running`, `waiting` and KV cache are
unavailable and the ops panel shows them as `—` with the reason on screen. The
gateway's own figures — in flight, admitted, shed, rate limited — come from
Valkey and are unaffected. That degradation is deliberate: engine metrics are
best-effort, admission numbers are not.

`INFERENCE_READ_TIMEOUT_S` is raised to 120 because a 14B model on consumer
hardware runs at roughly 10–20 tok/s — about 14 tok/s on Apple Silicon, similar
on a mid-range desktop GPU — well under the ~166 tok/s the L4 is sized for.
Leave the deployed value at 60.

---

## C. A real GPU host

```
docker compose --profile gpu up --build
```

Needs an NVIDIA GPU and the container toolkit, with weights at `./models/model`.

---

## Tests

```
python -m venv .venv && . .venv/bin/activate
pip install -r services/gateway/requirements.txt "fakeredis[lua]"
python tests/test_gateway.py
```

94 checks, no GPU, no Redis server, no Docker. The limiter's Lua runs for real
against fakeredis and a fake vLLM is mounted over an ASGI transport. Exits
non-zero on failure, so it can gate a deploy.
