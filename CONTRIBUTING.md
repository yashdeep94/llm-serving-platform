# Running this locally

Works on macOS, Linux and Windows. The deployed system runs vLLM on an NVIDIA
L4, and that image is x86-64 + CUDA only — so whether you can run the *real*
engine locally depends on your machine, not on your operating system:

- **Apple Silicon Mac** — no. Rosetta does not provide a GPU. Use setup A or B.
- **Any machine without an NVIDIA GPU** — same. Use setup A or B.
- **Linux or Windows with an NVIDIA GPU** — yes, setup C runs the real thing.

You do not need a GPU to work on this. Pick whichever of the three setups
matches what you are changing.

| | Engine | Real model output? | Engine metrics? | Needs | Good for |
|---|---|---|---|---|---|
| **A. Mock** | `dev/mock_vllm.py` | no | **yes** | nothing | admission control, load behaviour, the ops console |
| **B. llama.cpp** | a model on your machine | **yes** | **yes** | RAM | the chat UI, prompts, markdown, files, search, **tool calling** |
| **C. GPU host** | real vLLM | yes | yes | an NVIDIA GPU | the actual deployed stack |

A and B cover different halves and neither is the better one. A can saturate
and shed on demand but writes canned text. B writes real text and publishes
metrics, but a 14B model on a laptop cannot be pushed hard enough to queue.

**If your machine is short on memory, start with A.** It needs no model at all
and it exercises the part of this project that the grade is actually about.

---

## Prerequisites

- **Python 3.11+** (3.14 is what it is developed against)
- **Node 20+**
- **Docker** — for Redis, and for setup A

| | Get them with |
|---|---|
| **macOS** | `brew install python node` and Docker Desktop |
| **Linux** | your package manager, plus Docker Engine + the Compose plugin |
| **Windows** | [python.org](https://python.org) and [nodejs.org](https://nodejs.org) installers, plus Docker Desktop with the WSL2 backend |

On Linux, add yourself to the `docker` group (`sudo usermod -aG docker $USER`,
then log out and back in) or every `docker` command below needs `sudo`.

### If you are on Windows

Every command block below is written for a POSIX shell. Three mechanical
substitutions make them PowerShell, and nothing else differs:

| POSIX | PowerShell |
|---|---|
| `.venv/bin/python` | `.venv\Scripts\python` |
| `FOO=bar command` | `$env:FOO = "bar"` on its own line first |
| `\` at end of line | `` ` `` at end of line |

The one genuinely awkward block — setup B's gateway launch — is written out in
full for PowerShell below, so you do not have to do the translation yourself.

Or skip all of it: run the commands inside **WSL2** (`wsl --install`, then
Ubuntu) and every block works verbatim. If you are going to use setup C on
Windows you will want WSL2 anyway, because that is where Docker's GPU
passthrough lives.

---

## First-time setup

```bash
git clone git@github.com:yashdeep94/llm-serving-platform.git
cd llm-serving-platform/app

python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

npm --prefix ui install
npm --prefix ui run build
```

On Windows that first Python line is `py -m venv .venv`, and the pip line is
`.venv\Scripts\pip install -r requirements-dev.txt`. The two `npm` lines are the same everywhere.

Run the tests straight away — they need no GPU, no Redis server and no Docker,
so if they pass your environment is sound:

```bash
PYTHONPATH=services/gateway .venv/bin/python tests/test_gateway.py
```

285 checks. The limiter's Lua runs for real against fakeredis, and a fake engine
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

That brings up Redis, the mock engine, the gateway and the built SPA. The mock
streams at a set tokens per second and **queues beyond `--max-num-seqs`**,
which is what gives admission control something real to push against.

Drive load at it:

```bash
.venv/bin/python dev/load.py 30 12      # 30 seconds, 12 requests/second
```

With the committed settings it sheds hard and the ops console shows the queue
riding its ceiling.

### The other shapes, as compose profiles

The architecture was chosen by building the alternatives and load-testing
them, not by arguing. They are all still here, so any claim in
`app/experiments/README.md` can be re-run rather than believed:

| profile | what comes up | port | why it exists |
|---|---|---|---|
| *(none)* | redis, mock engine, gateway | 8000 | the monolith baseline |
| `hybrid` | the above + `builder` + `gateway-hybrid` | 8020 | **the shipped production shape** |
| `micro` | the above + `limiter` + `gateway-micro` | 8010 | the full split, which the measurements rejected |
| `events` | + `worker` | — | the async analytics tail |
| `durable` | + `localstack` + `provision` + `gateway-durable` | 8030 | artifacts in S3 and DynamoDB instead of Redis |
| `bench` | the load generator | — | runs *inside* the Docker network |

> **`hybrid` is the shipped shape, but not the shipped *hosting*.** On AWS the
> document service is an **AWS Lambda** behind the internal ALB, not a
> container — decided by measurement on 2026-12-13 and written up in
> `ARCHITECTURE.md`. Compose keeps running `services/builder/main.py`, the
> HTTP server, because the gateway talks plain HTTP to `BUILDER_URL`; pointing
> it at a Lambda image locally would make the gateway speak an invoke envelope
> on a laptop and not in production, which is backwards for a thing whose
> purpose is reproducing production. Both front doors import `core.py`, so
> they return identical bytes.

Each gateway variant is the **same image**, differing only by
`BUILDER_URL` / `LIMITER_URL` / `ARTIFACT_BUCKET` / `ARTIFACT_TABLE`. That is
what makes the numbers comparable: nothing differs except the thing under
test. They also bind different ports,
so two shapes can run side by side and be hit alternately.

```bash
docker compose --profile hybrid up -d --build
docker compose --profile hybrid run --rm bench bench.py \
  --url http://gateway-hybrid:8000 --requests 300 --workers 8 --label hybrid
```

`durable` needs one extra step, because the bucket and the table are not
created by the app — the app refuses to invent storage it would then own:

```bash
docker compose --profile durable up -d --build
docker compose --profile durable run --rm provision
```

`provision` is idempotent. It creates the artifact bucket with a 30-day
lifecycle rule on `artifacts/`, the usage lake bucket, the table with TTL
enabled on `ttl`, and the SNS→SQS bus with its dead-letter queue — mirroring
what `cdk/stack.py` expects to already exist in AWS. To see that the split is real:

```bash
docker exec app-redis-1 redis-cli FLUSHALL
```

The artifacts on `:8000` are gone; the ones on `:8030` are still there and
still download. LocalStack is pinned to `localstack/localstack:3` — `latest`
now exits demanding a pro auth token.

> **Run the load generator inside the network, not from the host.** On macOS,
> Docker Desktop's port forwarder intermittently refuses connection bursts,
> which cost a full afternoon of chasing imaginary gateway crashes. `bench`
> is a container on `app_default` for that reason alone.

> **Check the outcome shape before reading any percentile.** A p50 is
> meaningless if the run was `{"ok": 1, "rate_limited": 199}` or if the
> answers were truncated before they produced anything. Both happened, both
> produced believable-looking numbers, and `app/experiments/README.md` records
> all four measurement bugs for the next person.

---

## B. llama.cpp — a real model

`llama-server` is llama.cpp's OpenAI-compatible server. It accepts our exact
request payload, `stream_options.include_usage` included, and returns the
usage-only final chunk with an empty `choices` list — the same shape vLLM
uses. **No gateway changes are needed to point at a different model.**

### Why this and not Ollama

Ollama is a wrapper around this same binary — it spawns `llama-server` as a
subprocess and passes `--no-jinja`, which disables llama.cpp's
template-driven tool-call parsing. Ollama then parses tool calls itself, and
its parser does not recognise every model's output. Measured with
`qwen2.5-coder:14b`, a tool call came back as raw text in `content` instead of
a `tool_calls` array — so the gateway saw no tool call and streamed the JSON
to the user as the answer.

Running `llama-server` yourself gets you three things Ollama will not:

* **`--jinja`** parses tool calls from the model's own chat template. It is the
  same class of mechanism as vLLM's `--tool-call-parser`, and the only way to
  exercise `NATIVE_TOOLS=on` locally.
* **`--metrics`** publishes a Prometheus endpoint, so the ops console shows
  real engine numbers instead of `—`.
* **`--parallel N`** is the slot count — the direct analogue of vLLM's
  `--max-num-seqs`.

### Getting the binary and a model

The binary: `brew install llama.cpp` on macOS, your package manager or a build
on Linux, or a release from the llama.cpp repository. If you already have
Ollama installed it ships one at
`/Applications/Ollama.app/Contents/Resources/llama-server`.

The model: any GGUF from Hugging Face. If you have Ollama, `ollama pull
qwen3:14b` is a convenient downloader — the blob path is listed in
`~/.ollama/models/manifests/registry.ollama.ai/library/qwen3/14b`. You are
only borrowing the file; Ollama itself is not in the loop.

### Choosing a model that fits your machine

**Which number matters depends on your machine.** On an Apple Silicon Mac
memory is unified, so compare against total system RAM. On a Windows or Linux
box with a discrete NVIDIA GPU, the model is offloaded to **VRAM** — compare
against that instead, because a model that overflows VRAM spills to system RAM
and slows to a crawl.

| RAM (Mac) or VRAM (discrete GPU) | A model that fits | Download |
|---|---|---|
| 24 GB+ | `qwen3:14b` or `qwen2.5-coder:14b` | ~9 GB |
| 16 GB | `qwen3:8b` or `qwen2.5-coder:7b` | ~5 GB |
| 8 GB | `qwen3:4b`, `qwen2.5-coder:3b` or `llama3.2:3b` | ~2–3 GB |

14B on 24 GB is what this was developed against, so it is the known-good row.
Leave headroom — the download size is the weights alone, and the KV cache for
your context window sits on top of it. If the machine starts swapping, drop a
size: a model that fits and runs at 8 tok/s is far more useful here than one
that thrashes.

**For tool calling, pick a model that can do it.** `qwen3` can; `qwen2.5-coder`
emits a format llama.cpp's template cannot parse into `tool_calls`.

### Running the engine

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
each slot 8192, matching the gateway's `MAX_MODEL_LEN`. Raising `--parallel`
without raising `--ctx-size` silently shrinks every slot instead.

`--chat-template-kwargs '{"enable_thinking":false}'` is for Qwen3, which
reasons by default and would otherwise spend the output budget on `<think>`
blocks before writing any answer.

### Running the gateway against it

macOS and Linux:

```bash
docker rm -f capstone-redis 2>/dev/null
docker run -d --name capstone-redis -p 6379:6379 redis:8-alpine

cd app && npm --prefix ui run build

cd services/gateway
INFERENCE_URL=http://localhost:8081 \
SERVED_MODEL_NAME="qwen3-14b" \
NATIVE_TOOLS=on \
REDIS_URL=redis://localhost:6379 \
UI_DIR="$PWD/../../ui/dist" \
MAX_NUM_SEQS=2 QUEUE_DEPTH_MAX=4 MAX_MODEL_LEN=8192 \
INFERENCE_READ_TIMEOUT_S=180 EMIT_METRICS=false EXPOSE_DEBUG=true \
AUTH_MODE=dev DEV_AUTH_SECRET=localtestsecret \
../../.venv/bin/python -m uvicorn main:app --port 8000
```

Windows PowerShell — same thing, but the variables have to be set before the
command rather than on it:

```powershell
docker rm -f capstone-redis
docker run -d --name capstone-redis -p 6379:6379 redis:8-alpine

cd app
npm --prefix ui run build

$env:INFERENCE_URL            = "http://localhost:8081"
$env:SERVED_MODEL_NAME        = "qwen3-14b"
$env:NATIVE_TOOLS             = "on"
$env:REDIS_URL                = "redis://localhost:6379"
$env:UI_DIR                   = "$PWD\ui\dist"
$env:MAX_NUM_SEQS             = "2"
$env:QUEUE_DEPTH_MAX          = "4"
$env:MAX_MODEL_LEN            = "8192"
$env:INFERENCE_READ_TIMEOUT_S = "180"
$env:EMIT_METRICS             = "false"
$env:EXPOSE_DEBUG             = "true"
$env:AUTH_MODE                = "dev"
$env:DEV_AUTH_SECRET          = "localtestsecret"

cd services\gateway
..\..\.venv\Scripts\python -m uvicorn main:app --port 8000
```

`$env:` variables last for that PowerShell window only, which is what you want
— open a new window to get a clean slate.

`SERVED_MODEL_NAME` **must** match `--alias` exactly. The gateway sends it as
`model`, and llama-server rejects a name it does not have — the same way vLLM
rejects a mismatch against `--served-model-name`.

`MAX_NUM_SEQS` **must** match `--parallel`. The gateway admits against its own
number; set it higher than the engine's and requests queue inside llama-server
where admission control cannot see them.

### If your model has a smaller context window

This is the one setting that genuinely has to change with the model. The
gateway sizes its budgets from `MAX_MODEL_LEN`, which defaults to **8192**. A
model that only serves 4096 will reject prompts the gateway thought were fine,
and the failure looks like a confusing upstream 400.

Check the model's context length, then set all three together:

```bash
MAX_MODEL_LEN=4096
MAX_OUTPUT_TOKENS=1024
MAX_INPUT_TOKENS=2048
MAX_CONTEXT_TOKENS=1200
```

The rule the gateway enforces is `prompt + output <= MAX_MODEL_LEN`, so keep
`MAX_INPUT_TOKENS + MAX_CONTEXT_TOKENS + MAX_OUTPUT_TOKENS` under it with a
little headroom for the system prompt. Remember `--ctx-size` is the total
across slots, so it needs to be `MAX_MODEL_LEN * --parallel`.

### What a smaller model does worse, and what to do about it

Nothing breaks, but three features lean on instruction-following and degrade
first:

- **File generation.** The model is asked to wrap documents in a
  ` ```file name="x.docx" ` fence. Smaller models wander off the format more
  often. There is a salvage path that recovers the file anyway, so you will
  still get a download — the filename may just be less apt.
- **The search router.** It is asked to answer with a query or `NONE` in at
  most 12 words. A small model is more likely to answer in a sentence, which
  is read as `NONE`, so it searches less often. To test the search path
  regardless, pin it on with `"web_search": true` in the request body. (With
  `NATIVE_TOOLS=on` the router is skipped entirely and the model calls the
  tool itself.)
- **Using what it retrieved.** A model can be handed search results and still
  answer "I don't have real-time access to the internet". Measured:
  `qwen2.5-coder:14b` did exactly that on sources `qwen3:14b` used correctly.
  That is a model-quality limit, not a gateway fault — check the `sources` row
  under the answer to see what it was actually given.

Both of the first two are tuned in `services/gateway/artifacts.py` and
`tools.py` — the prompts are at the top of each file with comments explaining
what each line is defending against.

### Engine metric names, and the one honest gap

llama-server publishes the same quantities under different names, so the
gateway rewrites them at parse time (`ENGINE_ALIASES` in `main.py`):

| llama.cpp | vLLM |
|---|---|
| `llamacpp:requests_processing` | `vllm:num_requests_running` |
| `llamacpp:requests_deferred` | `vllm:num_requests_waiting` |
| `llamacpp:tokens_predicted_total` | `vllm:generation_tokens_total` |

**vLLM's names win.** A llama.cpp series only ever fills a vLLM name the scrape
did not provide, never overwrites one it did.

There is no entry for `vllm:gpu_cache_usage_perc`, because llama-server
publishes no KV-cache occupancy. The console shows `—` for it rather than a
figure derived from slot counts: KV pressure, not slot count, is the real
ceiling on vLLM, and inventing it locally would teach the wrong intuition.

`INFERENCE_READ_TIMEOUT_S` is raised locally because a 14B model on consumer
hardware runs at roughly 10–20 tok/s — around 12 tok/s measured on Apple
Silicon, similar on a mid-range desktop GPU — well under what the L4 is sized
for. Leave the deployed value at 60.

---

## C. A real GPU host

This is the deployed stack, running locally. **Linux, or Windows via WSL2** —
not macOS, and not a Windows container.

```bash
cd app
docker compose --profile gpu up --build
```

You need, in this order:

1. An NVIDIA GPU with enough VRAM. The 14B AWQ weights are ~9 GB, but vLLM
   also reserves KV cache up to `GPU_MEMORY_UTILIZATION` (0.90 in
   `docker-compose.yml`) of the whole card — the L4 it is sized for has 24 GB.
   On a 16 GB card, lower `MAX_MODEL_LEN` or `MAX_NUM_SEQS` first.
2. A current NVIDIA driver — check with `nvidia-smi`.
3. The **NVIDIA Container Toolkit**, so Docker can see the GPU. On Windows this
   goes inside your WSL2 distribution, not on Windows itself.
4. Weights at `app/models/model`. See `app/models/README.txt`.

Confirm the toolkit works before blaming the stack:

```bash
docker run --rm --gpus all nvidia/cuda:12.4.0-base-ubuntu22.04 nvidia-smi
```

If that prints your GPU, `--profile gpu` will work. If it does not, the
toolkit is the problem and no amount of editing compose will fix it.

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
| `ANON_BURST_TOKENS` | `10000` | anonymous bucket size — must cover one maximal request |
| `REDIS_URL` | *(empty)* | Redis; empty means the limiter is disabled |
| `AUTH_MODE` | `off` | `off`, `dev` or `cognito` |
| `OPS_ADMINS` | *(empty)* | emails allowed to open `/debug` and the ops console |
| `EXPOSE_DEBUG` | `true` | whether this deployment has an ops console at all |
| `SEARCH_PROVIDER` | `duckduckgo` | `duckduckgo`, `tavily`, `brave` or `off`. Only the exact string `off` disables search; anything unrecognised falls back to DuckDuckGo |
| `NATIVE_TOOLS` | `off` | `on` lets the model call tools itself, instead of the gateway's search router deciding |
| `UI_DIR` | `/app/ui` | the built SPA to serve |

To see the operator console locally you need **both** `EXPOSE_DEBUG=true` and
your email in `OPS_ADMINS`, then sign in as that user. With `AUTH_MODE=off`
there are no identities to check, so the console is open to anyone who can
reach it.

---

## Common problems

**`404 model not found`** — `SERVED_MODEL_NAME` does not match the engine's
model name. On setup B that is whatever you passed to `--alias`; check it with
`curl -s localhost:8081/v1/models`.

**The gateway refuses to start, naming a burst floor** — `ANON_BURST_TOKENS`
or `USER_BURST_TOKENS` is smaller than one maximal request. It must be at least
`MAX_INPUT_TOKENS + MAX_CONTEXT_TOKENS + MAX_OUTPUT_TOKENS`, which is **9,644**
at the defaults (4096 + 3500 + 2048). `check_burst_floor` asserts this at
startup rather than letting every request 429 against a full bucket.

**The chat loads but answers never arrive** — the gateway cannot reach the
engine. `curl $INFERENCE_URL/v1/models` from the same shell.

**The UI shows an old version after a change** — the gateway serves the
*built* SPA. Run `npm --prefix ui run build` again.

**(Windows) `.venv\Scripts\python` is not recognised** — you are in `cmd`, or
PowerShell's execution policy blocked the activation script. You do not need to
activate anything: call the interpreter by its full path, as the blocks above
do.

**(Windows) `host.docker.internal` / the gateway in Docker cannot reach
llama-server** — a container cannot see `localhost` on the host. Setup B runs
the gateway outside Docker precisely to avoid this. If you do containerise it,
set `INFERENCE_URL=http://host.docker.internal:8081` and start llama-server
with `--host 0.0.0.0` so it accepts connections from outside the loopback.

**(Linux) `permission denied` on the Docker socket** — you are not in the
`docker` group. See Prerequisites.

**(Linux) `docker compose` is not a command** — you have the old standalone
`docker-compose`. Install the Compose plugin, or substitute `docker-compose`
in every command here.

**Port 8000, 6379 or 8081 is already in use** — something from a previous run
is still up. `docker ps` then `docker rm -f <name>`, and check for a stray
`uvicorn`.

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
