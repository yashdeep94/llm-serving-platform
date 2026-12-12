# Running this locally

The deployed system runs vLLM on an NVIDIA L4. That image is x86-64 + CUDA
only, so it **cannot** run on an Apple Silicon Mac — Rosetta does not provide a
GPU. You do not need one to work on this. Pick whichever of the three setups
matches what you are changing.

| | Engine | Real model output? | Engine metrics? | Needs | Good for |
|---|---|---|---|---|---|
| **A. Mock** | `dev/mock_vllm.py` | no | **yes** | nothing | admission control, load behaviour, the ops console |
| **B. Ollama** | a model on your machine | **yes** | no | RAM | the chat UI, prompts, markdown, files, search |
| **C. GPU host** | real vLLM | yes | yes | an NVIDIA GPU | the actual deployed stack |

A and B cover different halves and neither is the better one. A can saturate
and shed on demand but writes canned text. B writes real text but cannot be
pushed hard enough to queue, and publishes no engine metrics.

**If your machine is short on memory, start with A.** It needs no model at all
and it exercises the part of this project that the grade is actually about.

---

## Prerequisites

- **Python 3.11+** (3.14 is what it is developed against)
- **Node 20+**
- **Docker** — for Valkey, and for setup A

---

## First-time setup

```bash
git clone git@github.com:yashdeep94/llm-serving-platform.git
cd llm-serving-platform/app

python3 -m venv .venv
.venv/bin/pip install -r services/gateway/requirements.txt "fakeredis[lua]"

npm --prefix ui install
npm --prefix ui run build
```

Run the tests straight away — they need no GPU, no Redis server and no Docker,
so if they pass your environment is sound:

```bash
PYTHONPATH=services/gateway .venv/bin/python tests/test_gateway.py
```

94 checks. The limiter's Lua runs for real against fakeredis, and a fake engine
is mounted over an ASGI transport. It exits non-zero on failure, so it can gate
a deploy.

---

## A. Mock engine — no model needed

```bash
cd app
docker compose up --build
```

Then open <http://localhost:8000> for the chat and <http://localhost:8000/ops>
for the operator console.

That brings up Valkey, the mock engine, the gateway and the built SPA. The mock
streams at a set tokens per second and **queues beyond `--max-num-seqs`**,
which is what gives admission control something real to push against.

Drive load at it:

```bash
.venv/bin/python dev/load.py 30 12      # 30 seconds, 12 requests/second
```

With the committed settings it sheds hard and the ops console shows the queue
riding its ceiling.

---

## B. Ollama — a real model

Ollama's OpenAI-compatible endpoint accepts our exact request payload,
`stream_options.include_usage` included, and returns the usage-only final chunk
with an empty `choices` list — the same shape vLLM uses. **No gateway changes
are needed to point at a different model.**

### Choosing a model that fits your machine

Two environment variables decide everything: `INFERENCE_URL` and
`SERVED_MODEL_NAME`. Nothing else in the gateway knows or cares which model is
behind them.

| Your RAM | Try | Roughly |
|---|---|---|
| 32 GB+ | `qwen2.5-coder:14b` | ~9 GB |
| 16 GB | `qwen2.5-coder:7b` or `qwen3:8b` | ~5 GB |
| 8 GB | `qwen2.5-coder:3b`, `qwen3:4b` or `llama3.2:3b` | ~2–3 GB |

`ollama pull <name>` prints the real size before it downloads. If the machine
starts swapping, drop a size — a model that fits in RAM and runs at 8 tok/s is
far more useful here than one that thrashes.

```bash
ollama serve            # if it is not already running
ollama pull qwen2.5-coder:7b
ollama list             # copy the name EXACTLY as shown
```

### Running the gateway against it

```bash
docker rm -f capstone-valkey 2>/dev/null
docker run -d --name capstone-valkey -p 6379:6379 valkey/valkey:8-alpine

cd app && npm --prefix ui run build

cd services/gateway
INFERENCE_URL=http://localhost:11434 \
SERVED_MODEL_NAME="qwen2.5-coder:7b" \
REDIS_URL=redis://localhost:6379 \
UI_DIR="$PWD/../../ui/dist" \
MAX_NUM_SEQS=4 QUEUE_DEPTH_MAX=4 \
INFERENCE_READ_TIMEOUT_S=180 EMIT_METRICS=false \
AUTH_MODE=dev DEV_AUTH_SECRET=localtestsecret \
../../.venv/bin/python -m uvicorn main:app --port 8000
```

`SERVED_MODEL_NAME` **must** match `ollama list` exactly. The gateway sends it
as `model`, and Ollama 404s a name it does not have — the same way vLLM rejects
a mismatch against `--served-model-name`.

### If your model has a smaller context window

This is the one setting that genuinely has to change with the model. The
gateway sizes its budgets from `MAX_MODEL_LEN`, which defaults to **8192**. A
model that only serves 4096 will reject prompts the gateway thought were fine,
and the failure looks like a confusing upstream 400.

Check the model's context length, then set all three together:

```bash
MAX_MODEL_LEN=4096          # the model's real limit
MAX_OUTPUT_TOKENS=1024      # must leave room for the prompt
MAX_INPUT_TOKENS=2048       # the conversation alone
MAX_CONTEXT_TOKENS=1200     # search results and attachments
```

The rule the gateway enforces is `prompt + output <= MAX_MODEL_LEN`, so keep
`MAX_INPUT_TOKENS + MAX_CONTEXT_TOKENS + MAX_OUTPUT_TOKENS` under it with a
little headroom for the system prompt.

### What a smaller model does worse, and what to do about it

Nothing breaks, but two features lean on instruction-following and degrade
first:

- **File generation.** The model is asked to wrap documents in a
  ` ```file name="x.docx" ` fence. Smaller models wander off the format more
  often. There is a salvage path that recovers the file anyway, so you will
  still get a download — the filename may just be less apt.
- **The search router.** It is asked to answer with a query or `NONE` in at
  most 12 words. A small model is more likely to answer in a sentence, which
  is read as `NONE`, so it searches less often. To test the search path
  regardless, pin it on with `"web_search": true` in the request body.

Both are tuned in `services/gateway/artifacts.py` and `tools.py` — the prompts
are at the top of each file with comments explaining what each line is
defending against.

### What does not work on Ollama, and why that is fine

Ollama serves **no `/metrics`** (404), so `running`, `waiting` and KV cache are
unavailable and the ops console shows them as `—` with the reason on screen.
The gateway's own figures — in flight, admitted, shed, rate limited — come from
Valkey and are unaffected. That degradation is deliberate: engine metrics are
best-effort, admission numbers are not.

`INFERENCE_READ_TIMEOUT_S` is raised locally because a 14B model on Metal runs
around 14 tok/s, well under what the L4 is sized for. Leave the deployed value
at 60.

---

## C. A real GPU host

```bash
cd app
docker compose --profile gpu up --build
```

Needs an NVIDIA GPU and the container toolkit, with weights at `./models/model`.

---

## Environment variables

Everything has a working default; these are the ones you will actually touch.

| Variable | Default | What it does |
|---|---|---|
| `INFERENCE_URL` | `http://localhost:8080` | where the engine is |
| `SERVED_MODEL_NAME` | `qwen3-14b-awq` | must match the engine exactly |
| `MAX_MODEL_LEN` | `8192` | the model's window — prompt **and** output |
| `MAX_OUTPUT_TOKENS` | `2048` | ceiling on `max_tokens` per request |
| `MAX_INPUT_TOKENS` | `4096` | ceiling on the conversation |
| `MAX_CONTEXT_TOKENS` | `3500` | ceiling on search results plus attachments |
| `MAX_NUM_SEQS` | `32` | admission cap; set it to the engine's own value |
| `QUEUE_DEPTH_MAX` | `30` | how many may wait before shedding starts |
| `ANON_BURST_TOKENS` | `8000` | anonymous bucket size — must cover one maximal request |
| `REDIS_URL` | *(empty)* | Valkey; empty means the limiter is disabled |
| `AUTH_MODE` | `off` | `off`, `dev` or `cognito` |
| `OPS_ADMINS` | *(empty)* | emails allowed to open `/debug` and the ops console |
| `EXPOSE_DEBUG` | `true` | whether this deployment has an ops console at all |
| `SEARCH_PROVIDER` | `duckduckgo` | `duckduckgo`, `tavily`, `brave` or `none` |
| `UI_DIR` | `/app/ui` | the built SPA to serve |

To see the operator console locally you need **both** `EXPOSE_DEBUG=true` and
your email in `OPS_ADMINS`, then sign in as that user. With `AUTH_MODE=off`
there are no identities to check, so the console is open to anyone who can
reach it.

---

## Common problems

**`404 model not found`** — `SERVED_MODEL_NAME` does not match `ollama list`.
Copy the name including the tag.

**Every request returns `429 rate_limited` with a full bucket** —
`ANON_BURST_TOKENS` is smaller than one maximal request. It must be at least
`MAX_INPUT_TOKENS + MAX_OUTPUT_TOKENS`.

**The chat loads but answers never arrive** — the gateway cannot reach the
engine. `curl $INFERENCE_URL/v1/models` from the same shell.

**The UI shows an old version after a change** — the gateway serves the
*built* SPA. Run `npm --prefix ui run build` again.

**A diagram renders tiny and unreadable** — click the diagram and use the zoom
controls, or the expand button for a full-screen view. If it renders at
roughly a sixth of its proper size, that is a layout bug rather than a big
diagram; see the comment on `transition` in `ui/src/index.css`.

---

## Before you open a pull request

```bash
PYTHONPATH=services/gateway .venv/bin/python tests/test_gateway.py
npm --prefix ui run build          # also type-checks
```

Both must be clean. If you changed behaviour, add a check to
`tests/test_gateway.py` — it is one plain file with a `check(name, condition)`
helper, no framework to learn.
