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
| **B. llama.cpp** | a real GGUF model | **yes** | **yes** | streaming, markdown, prompt quality, **native tool calling** |
| **C. GPU host** | real vLLM | yes | yes | the actual deployed stack |

Neither A nor B is better; they cover different halves. A can saturate and shed
on demand but writes canned text. B writes real text and publishes metrics, but
a 14B model on a laptop cannot be pushed hard enough to queue.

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

## B. llama.cpp — a real model

`llama-server` is the local engine, **not Ollama**, and the reason is not
preference. Ollama is a wrapper around this same binary: it spawns
`llama-server` as a subprocess on an ephemeral port and passes `--no-jinja`.
That one flag disables llama.cpp's template-driven tool-call parsing, so
Ollama does the parsing itself in Go — and that parser does not recognise
every model's output. Measured with `qwen2.5-coder:14b` through Ollama, a
tool call came back as raw text in `content`:

```
finish_reason: stop
tool_calls: None
content: {"name": "web_search", "arguments": {"query": "..."}}
```

The gateway sees no `tool_calls`, and streams that JSON to the user as the
answer. Run the same model through `llama-server --jinja` and the same request
returns `finish_reason: tool_calls` with a proper `tool_calls` array.

Three things follow, and together they are why this replaced Ollama here:

* **`--jinja` parses tool calls from the model's own chat template.** It is the
  same class of mechanism as vLLM's `--tool-call-parser`, so it is the only
  way to exercise `NATIVE_TOOLS=on` locally.
* **`--metrics` publishes a Prometheus endpoint.** Ollama has none, so the ops
  panel degraded to `—`. See the note below on names.
* **`--parallel N` is the slot count**, the direct analogue of vLLM's
  `--max-num-seqs`. Set `MAX_NUM_SEQS` to the same number.

### Getting the pieces

The binary: `brew install llama.cpp`, or build it, or use the one Ollama
already ships at
`/Applications/Ollama.app/Contents/Resources/llama-server`.

A GGUF: any from Hugging Face, or reuse one Ollama has already pulled —
`ollama pull qwen3:14b`, then read the blob path out of its manifest at
`~/.ollama/models/manifests/registry.ollama.ai/library/qwen3/14b`.

### Running it

```
llama-server \
  --model /path/to/qwen3-14b.gguf \
  --alias qwen3-14b \
  --host 127.0.0.1 --port 8081 \
  --jinja \
  --metrics \
  --parallel 2 \
  --ctx-size 16384 \
  --chat-template-kwargs '{"enable_thinking":false}' \
  --no-webui
```

`--ctx-size` is divided among the slots, so 16384 across `--parallel 2` gives
each slot 8192 — matching the gateway's `MAX_MODEL_LEN`. Raising `--parallel`
without raising `--ctx-size` silently shrinks every slot instead.

`--chat-template-kwargs '{"enable_thinking":false}'` is for Qwen3, which
reasons by default and would otherwise spend the output budget on `<think>`
blocks before writing anything.

Then the gateway, against it:

```
docker compose up -d valkey
npm --prefix ui run build

cd services/gateway
INFERENCE_URL=http://localhost:8081 \
SERVED_MODEL_NAME="qwen3-14b" \
NATIVE_TOOLS=on \
REDIS_URL=redis://localhost:6379 \
UI_DIR="$PWD/../../ui/dist" \
MAX_NUM_SEQS=2 QUEUE_DEPTH_MAX=4 MAX_MODEL_LEN=8192 \
INFERENCE_READ_TIMEOUT_S=120 EMIT_METRICS=false EXPOSE_DEBUG=true \
../../.venv/bin/python -m uvicorn main:app --port 8000
```

`SERVED_MODEL_NAME` **must** match `--alias` exactly. The gateway sends it as
`model`, and llama-server rejects a name it does not have — the same way vLLM
rejects a mismatch against `--served-model-name`.

### Metric names, and the one honest gap

llama-server publishes the same quantities under different names, so the
gateway rewrites them at parse time (`ENGINE_ALIASES` in `main.py`):

| llama.cpp | vLLM |
|---|---|
| `llamacpp:requests_processing` | `vllm:num_requests_running` |
| `llamacpp:requests_deferred` | `vllm:num_requests_waiting` |
| `llamacpp:tokens_predicted_total` | `vllm:generation_tokens_total` |

**vLLM's names win.** A llama.cpp series only ever fills a vLLM name the
scrape did not provide, never overwrites one it did — a scrape carrying both
must degrade to the authoritative number, not the larger one.

There is no entry for `vllm:gpu_cache_usage_perc`, because llama-server
publishes no KV-cache occupancy. The panel shows `—` for it rather than a
figure derived from slot counts: KV pressure, not slot count, is the real
ceiling on vLLM, and inventing it locally would teach the wrong intuition.

`INFERENCE_READ_TIMEOUT_S` is raised to 120 because a 14B model on consumer
hardware runs at roughly 10–20 tok/s — about 12 tok/s measured on Apple
Silicon — well under the ~166 tok/s the L4 is sized for. Leave the deployed
value at 60.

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
pip install -r requirements-dev.txt
python tests/test_gateway.py
```

236 checks, no GPU, no Redis server, no Docker. The limiter's Lua runs for real
against fakeredis and a fake vLLM is mounted over an ASGI transport. Exits
non-zero on failure, so it can gate a deploy.
