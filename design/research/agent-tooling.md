# Tool calling and web search on a small self-hosted model

Researched 2026-12-09. Labels: **SOURCE** = primary vendor doc or code · **MEASURED** = benchmark/run with hardware stated · **VENDOR** = claim with no method · **COMMUNITY** = user report · **DERIVED** = arithmetic from labelled inputs.

---

## Bottom line

**Three things changed that make this much easier than expected, and three that make it harder.**

Easier:
1. **`--jinja` is now the default in llama.cpp**, and a template-derived **autoparser** generates a PEG parser plus a GBNF grammar automatically. *"My model has no tool parser"* is largely an obsolete problem.
2. **Web search costs ~691 tokens, measured**, not the 2,900 a naive config produces. One JSON field (`chunks_per_source: 1`) cuts it 46%.
3. **Tavily's `include_answer` does the summarisation on their GPU for 113 tokens** — strictly better than summarising on our 4 vCPU.

Harder:
1. **The BFCL leaderboard is frozen at a Dec-2025 snapshot** and contains no 2026 model. Every Qwen3.5 number in circulation is a vendor self-report.
2. **Bing is retired, Google CSE is closed to new customers, Brave removed its free tier** — the obvious options are all gone.
3. **Four open llama.cpp tool-calling bugs** hit our exact shortlist, one of which would silently corrupt an evaluation.

---

## Part 1 — Tool calling

### 1.1 The benchmark is stale, and that is itself the finding

| Claim | Label | Evidence |
|---|---|---|
| Current version is **BFCL V4**; there is no V5 | SOURCE | Blog series tops out at post 17; 18–22 are 404 |
| V4 released 2025-07-17 | SOURCE | `CHANGELOG.md`, PR #1019 |
| Leaderboard cites commit `f7cf7359` (**2025-12-17**) as the run used | SOURCE | leaderboard.html |
| **Repo is dormant — last commit of any kind 2026-03-23** | SOURCE | GitHub commits API; latest PyPI `bfcl-eval` is 2026.3.23 |
| Score CSVs have a 2026-10-17 `last-modified` but **Dec-2025 content** | SOURCE + DERIVED | Models merged into the repo during 2026 are absent from the CSV → the mtime is a redeploy, not a rescore |

> **This is a genuinely defensible slide.** *"Anyone citing 'BFCL says X' about a 2026 model is citing a vendor, not Berkeley"* — and we can prove it from the repo's own commit history.

### 1.2 ⚠️ V4's weighting makes it the wrong headline number for us

**SOURCE**, CHANGELOG PR #1019 + `TEST_CATEGORIES.md`:

| Segment | V3 weight | **V4 weight** |
|---|---:|---:|
| Non-Live (AST) | 33% | **10%** |
| Live (user-contributed AST) | 33% | **10%** |
| Irrelevance | 0% | **10%** |
| Multi-Turn | 33% | **30%** |
| **Agentic** (web search + memory) | 0% | **40%** |

**40% of V4 overall is web-search and memory, where small local models score 0–25.** V4 overall therefore *systematically understates* a small model's basic function-calling ability. **For our use case, read the Non-Live AST / Live / Multi-Turn columns, not overall.**

### 1.3 Official MEASURED scores — the models in our range

Official BFCL harness, V4, commit f7cf7359, published 2025-12-17. "FC" = native function-calling mode, "Prompt" = prompted.

| Model | **Overall** | Non-Live AST | Live | **Multi-Turn** | Irrel. Det. | Fmt. sensitivity Δ |
|---|---:|---:|---:|---:|---:|---:|
| Nanbeige4-3B-Thinking-2511 (FC) | **51.40** | 81.58 | 79.42 | 51.12 | 83.09 | — |
| Qwen3-32B (FC) | **48.71** | 88.77 | 82.01 | 47.87 | 76.37 | — |
| xLAM-2-8b-fc-r (FC) | 46.68 | 84.58 | 67.95 | **70.00** | 63.28 | — |
| **Qwen3-8B (FC)** | **42.57** | 87.58 | 80.53 | 41.75 | 79.07 | — |
| Qwen3-30B-A3B-Instruct-2507 (FC) | 41.39 | 85.77 | 77.94 | 30.00 | 79.90 | — |
| **Qwen3-14B (FC)** | 41.03 | 84.94 | 80.01 | 34.75 | 81.94 | — |
| **Qwen3-4B-Instruct-2507 (FC)** | **35.68** | 87.88 | 76.39 | 22.12 | 84.93 | — |
| Llama-3.3-70B-Instruct (FC) | 31.90 | 88.02 | 76.61 | 21.50 | 53.53 | — |
| **Gemma-3-12b-it (Prompt)** | 30.43 | 79.44 | 74.24 | 5.75 | 70.29 | **67.5** |
| **Phi-4 (Prompt)** | 28.79 | 69.56 | 60.70 | 3.88 | 87.55 | **81.5** |
| Qwen3-1.7B (FC) | 28.41 | 82.92 | 74.61 | 11.00 | 76.54 | — |
| Llama-3.1-8B-Instruct (Prompt) | 25.83 | 84.00 | 70.76 | 11.12 | 42.70 | **74.5** |
| Llama-3.2-3B-Instruct (FC) | 21.95 | 82.67 | 58.33 | 4.00 | 52.06 | — |
| Gemma-3-4b-it (Prompt) | 19.62 | 61.12 | 60.84 | 0.38 | 53.94 | **69.5** |
| ~~Ministral-8B-Instruct-2410 (FC)~~ | ~~11.10~~ | **0.00** | **0.00** | 0.00 | 100.00 | — |

> ⚠️ **Ministral-8B's 11.10 is a harness failure, not a measurement.** 0.00 on *every* AST category plus 100% on irrelevance is the signature of a broken template. Same pattern for Nemotron-Ultra-253B and Falcon3-1B. **Do not cite these three as capability numbers.**

**Three reading notes that matter more than the ranking:**

1. **Tool-specialist models dominate multi-turn and collapse on agentic.** xLAM-2-8b scores **70.00 multi-turn** — better than Qwen3-32B's 47.87 — but 6.50 on web search. If we need single- and multi-turn tool calls and *not* web/memory agents, xLAM-2-8b is far stronger than its overall rank suggests.
2. **Format sensitivity is brutal and is the most citable robustness result on the board.** ToolACE-2-8B and Phi-4 both show an **81.5-point max delta** across system-prompt formats; Llama-3.1-8B 74.5; Gemma-3 models 67–70. **A Gemma-3 or Phi-4 BFCL number is near-meaningless without pinning the exact prompt format.**
3. **Gemma 3 has no FC mode on BFCL at all** — every row is prompt-mode, which is why its multi-turn is 0.38–10.75.

### 1.4 Vendor-only numbers, with a calibration factor

Qwen reports BFCL-V4 directly on the Qwen3.5 cards (**VENDOR**, thinking mode, method not stated):

| Model | BFCL-V4 (vendor) | TAU2-Bench |
|---|---:|---:|
| Qwen3.5-0.8B | 25.3 | 11.6 |
| **Qwen3.5-2B** | **43.6** | 48.8 |
| **Qwen3.5-4B** | **50.3** | 79.9 |
| **Qwen3.5-9B** | **66.1** | 79.1 |
| Qwen3.5-27B | 68.5 | 79.0 |

> **DERIVED calibration.** Where Qwen's self-reports overlap the official harness they run **3–5 points high**: Qwen3-4B-2507 vendor 39.9 vs official **35.68**; Qwen3-235B-A22B vendor 54.8 vs official **52.15**. So Qwen3.5-9B's 66.1 probably corresponds to low-60s officially — still a very large jump over Qwen3-8B's 42.57, but **never verified by the BFCL harness**. Cite as vendor-reported.

⚠️ **Independent reproductions of BFCL V4 disagree by up to ~10 points on the same model.** Liquid AI ran every competitor on one harness and got Qwen3.5-4B = **54.01** against Qwen's own 50.3, and Qwen3-30B-A3B-Thinking = 50.53 against the official 41.39 for the Instruct variant. **Any cross-vendor BFCL V4 comparison needs that error bar stated.**

### 1.5 ✅ llama.cpp has quietly solved the parser problem

Two structural changes, both **SOURCE** from master read 2026-12-09:

1. **`--jinja` is the default.** `common/common.h:681` — `bool use_jinja = true;`. `common/arg.cpp` registers `--jinja` / `--no-jinja` as a toggle pair. **You no longer pass `--jinja`; you pass `--no-jinja` to turn it off.**
2. **An autoparser derives the tool-call format from the chat template.** It runs a git-diff-style differential analysis of the Jinja template — renders it with and without tool calls, extracts the markers, and **generates a PEG parser plus a GBNF grammar**. Classifies formats as `JSON_NATIVE`, `TAG_WITH_JSON`, or `TAG_WITH_TAGGED`. (`docs/autoparser.md`, `common/chat.h`)

**Dedicated parsers that exist** (`common/parsers`): `deepseek, gemma4, gpt-oss, kimi-k2, lfm2, ministral3, minicpm5, qwen3-coder`, and 15 others. **87 chat templates ship**, including `Qwen3.5-4B.jinja`, `google-gemma-4-31B-it.jinja`, `ibm-granite-granite-4.1.jinja`, `HuggingFaceTB-SmolLM3-3B.jinja`.

### 1.6 🚨 Four open bugs that hit our shortlist

| Issue | Opened | Impact on us |
|---|---|---|
| **#21771** — Qwen3 `TAG_WITH_TAGGED` fails on `array<object>` parameter values; partial tool_call leaks | 2026-04-11, **open ~8 months** | **Design every tool schema to avoid list-of-object arguments.** Cheap to avoid, expensive to debug live |
| **#34012** — the tool-call grammar **silently renames a call to an unlisted tool into a listed one** | 2026-12-07 | 🚨 **Corrupts evaluation.** Grammar-constrained decoding converts a hallucinated tool name into a valid one, inflating apparent accuracy. If we measure tool-calling accuracy through llama.cpp, this is a confound we must disclose |
| **#32348** — Qwen3.5-9B `tool_choice=required` fails to reach a tool call **with prompt-cache reuse** | 2026-11-15 | Hits the single best small model in the survey. Workaround: disable prompt-cache reuse when forcing a tool call |
| **#32561** — Gemma 4 tool calls: grammar refuses JSON-quoted values, **model loops until the token cap** | 2026-11-18 | Gemma 4 has a *dedicated* parser and is still broken for a common argument shape. **Avoid Gemma 4 for tool calling right now** |

### 1.7 Viability cross-reference

| Model | BFCL evidence | llama.cpp status | Verdict |
|---|---|---|---|
| **Qwen3-8B / Qwen3-32B** | ✅ MEASURED official (42.57 / 48.71) | template + autoparser; bug #21771 | ✅ **Safest pick** — the only models with both a real official score and mature tooling |
| **Qwen3.5-9B / 4B** | ⚠️ VENDOR only (66.1 / 50.3) | `Qwen3.5-4B.jinja` ships; GGUFs widely available; bug #32348 | ⚠️ **Best capability per byte, unverified.** Strong if we run BFCL ourselves |
| xLAM-2-8b / 3b | ✅ MEASURED, excellent multi-turn | **no dedicated parser, no shipped template** | ⚠️ verify the autoparser handles it before committing |
| Nanbeige4-3B-Thinking | ✅ MEASURED **51.40** — best small score on the board | no parser, no template, no first-party GGUF | ⚠️ most interesting result, least usable |
| **Granite 4.1** | ⚠️ VENDOR BFCL **v3** only (3B 60.8 / 8B 68.3) | ✅ **first-party GGUF + dedicated template, cited in the official llama.cpp docs** | ✅ best *tooling* story; score is v3 so not comparable |
| **LFM2.5-8B-A1B** | ⚠️ VENDOR BFCLv4 49.73 | dedicated `lfm2.cpp` parser + first-party GGUFs | ✅ strong practical pick |
| Gemma 4 | VENDOR Tau2 only; ~32–34 BFCLv4 per Liquid | ❌ **open blocking bug #32561** | ❌ avoid for tool calling |
| Phi-4 / Gemma 3 | MEASURED but weak, **67–81 point format sensitivity** | generic/autoparser | ❌ weak and prompt-fragile |

### 1.8 ⚠️ Not yet verified — the token cost of tool schemas

**No reliable figure found** for the prompt-token overhead of a 3-tool schema in Qwen's chat template. This matters: **tool definitions sit in every single prompt**, so it is pure recurring prefill. The web-search research budgets **250 tokens** for "system prompt + tool schema (1 tool, 3 params)" (§2.5) — that is a DERIVED planning figure, not a measurement. **Settle it with one `/tokenize` call once the gateway exists.**

---

## Part 2 — Web search

### 2.1 🚨 Three of the obvious options are dead

| Provider | Status | SOURCE |
|---|---|---|
| **Bing Web Search API** | ❌ **RETIRED 11 Aug 2025.** *"Any existing instances of Bing Search APIs will be decommissioned completely, and the product will no longer be available to be used or new customer signup."* | Microsoft Lifecycle |
| ↳ successor, *Grounding with Bing Search* | ❌ unusable for us. **$14/1k**, and *"Sponsored subscriptions or subscriptions based on free credits are not eligible"* — excludes Azure for Students. Worse: *"Developers and end users don't have access to raw content"* — you get an **Azure OpenAI**-generated answer, not results, which defeats the entire self-hosted architecture | Azure AI Foundry docs |
| **Google Custom Search JSON** | ❌ **closed to new customers, shuts down 1 Jan 2027.** You cannot sign up | Google docs |
| **Brave Search** | ⚠️ **free tier removed Feb 2026.** Now $5/mo credit ≈ 1,000 queries, card required | brave.com/search/api |
| **DuckDuckGo** | ❌ no official web-results API exists. Only the Instant Answer endpoint | — |

> **DuckDuckGo, MEASURED 2026-12-09** (US residential, `api.duckduckgo.com`): of four realistic agent queries, **three returned a completely empty 1,252-byte payload** (`what is ecs fargate`, `ECS Fargate pricing 2026`, `who won the 2026 world cup` — all zero results, zero abstract). It works only for Wikipedia-style entity lookups. **Fast, free, and empty.** The `ddgs` Python packages scrape the HTML endpoints — fragile under Artillery load from an AWS IP, and indefensible in a TA interview.

### 2.2 ⚠️ Brave's terms conflict with this project specifically

**SOURCE**, Brave API ToS (last updated 2026-09-01):
- **§3(b)(i)** bars *"store, cache, or create a database of Search Results … other than transient storage"* → **a caching decorator over Brave is a ToS violation.**
- **§3(b)(xiii)** bars using results to *"train … **benchmark** or otherwise improve artificial intelligence models"* → 🚨 **our project is literally graded on a benchmark. Do not run the Artillery saturation test against Brave.**
- Attribution: the blog says the free credit requires attribution; **§4(d) says *"Customer may provide attribution"*** — a direct conflict. Just display "POWERED BY BRAVE" + logo; it costs nothing and resolves the ambiguity.

Exa's **§4.2(a)** is similarly restrictive, barring reproduction of anything obtained through the service *"except for temporary files that are automatically cached by your web browser"*.

### 2.3 The comparison

| Provider | $/1k | Free tier | p50 latency | Caching allowed? |
|---|---|---|---|---|
| **Tavily** ⭐ | **$8 basic / $16 advanced** | **1,000 credits/mo, no card; keyless access with no account at all; students get 4 months x 4,000 credits** | **0.63–1.49 s basic** (measured) | ✅ no explicit prohibition — **the least restrictive paid ToS** |
| Exa | $4 lite / $7 auto | $10/mo + $10 onboarding, no card | **249 ms** (fastest) | ❌ effectively forbidden |
| Brave | $5.00 | $5 credit ≈ 1,000 q | 540 ms | ❌ forbidden, **and benchmarking forbidden** |
| SerpAPI | **$25** | 250/mo | **8.20 s** (slowest) | ✅ **the most caching-friendly ToS** |
| **SearXNG self-hosted** | **$0** | n/a | depends on upstream | ✅ no vendor ToS |

### 2.4 ⭐ The measured token budget — this is the load-bearing result

**MEASURED** via Tavily keyless access, 2026-12-09. Token column DERIVED as chars ÷ 4.

| Config | Wall | ~tokens | % of a 2048-token slot |
|---|---|---|---|
| basic, n=3, chunks=3 *(default)* | 1.49 s | 957 | 47% |
| basic, n=5, chunks=3 | 0.75 s | 1,285 | 63% |
| **basic, n=10, chunks=3** | 0.77 s | **2,912** | 🚨 **142% — overflows** |
| advanced, n=5 | 2.50 s | 2,038 | 🚨 99.5% |
| advanced, n=10 | 2.32 s | 4,006 | 🚨 196% |
| basic, n=3, `include_raw_content` | 2.16 s | **9,558** | 🚨 **467% — catastrophic** |
| ⭐ **basic, n=5, `chunks_per_source: 1`** | 1.29 s | **691** | ✅ **34%** |
| ⭐ **`include_answer: true`** (the answer alone) | +0.17 s | **113** | ✅ **5.5%** |

**Two counter-intuitive measured results worth a slide:**
- **`ultra-fast` returns MORE text than `basic`** (9,222 vs 5,814 chars at n=5). "Fast" ≠ "small".
- **`chunks_per_source=1` is the single highest-leverage knob**: 1,285 → 691 tokens, **−46%, for one line of JSON.**

⚠️ **Brave's defaults are a trap too:** `count` defaults to **20** *and* `extra_snippets` is ON by default, adding up to 5 extra excerpts per result → a 20-result, 120-excerpt payload unless you explicitly set both down. Brave's LLM-Context endpoint has a **floor of 1,024 tokens**, which is already half our slot.

### 2.5 ❌ Summarise-then-inject on our own model: rejected, with arithmetic

**DERIVED.** Summarising a 3,000-token result set to 300 tokens on our box:
- prefill 3,000 tok @ 60 t/s = **50 s**
- decode 300 tok @ 11 tok/s aggregate = **27 s**
- **≈ 77 s for the summarisation pass alone**, before the user's answer starts — **and it burns a whole slot for over a minute, i.e. 25% of our concurrency.**

Versus **11.7 s** of prefill for a 691-token trimmed block. **Deterministic trimming is ~6.6x cheaper**, and `include_answer` does the summarisation on Tavily's GPU for 113 tokens and +0.17 s.

### 2.6 The prefill sensitivity table — the Build→Break→Defend slide

Every second here is a second during which **all four users' streams stall**:

| Search block | @30 t/s prefill | @60 t/s | @120 t/s |
|---|---|---|---|
| 400 tok (trimmed hard) | 13.3 s | 6.7 s | 3.3 s |
| **700 tok (recommended)** | 23.3 s | **11.7 s** | 5.8 s |
| 1,285 tok (Tavily default n=5) | 42.8 s | 21.4 s | 10.7 s |
| **2,912 tok (default n=10)** | 97 s | **48.5 s** | 24.3 s |

⚠️ **We do not know our own prefill rate.** No reliable figure exists for Qwen3.5-2B Q4_K_M on 4 vCPU ARM. **One command settles the whole table:**
```
llama-bench -m qwen3.5-2b-q4_k_m.gguf -p 512,1024,2048 -n 128 -t 4
```

### 2.7 Recommended slot budget

| Component | Tokens |
|---|---|
| System prompt + tool schema (1 tool, 3 params) | 250 |
| Conversation history (last 2 turns) | 300 |
| **Search results block** | **700** |
| Headroom for the generated answer | 400 |
| Safety margin | 398 |
| **Total** | **2,048** |

**Enforce it in the gateway, not by hope.** Count tokens on the assembled block and hard-truncate at 768, dropping **whole results** from the bottom — never mid-sentence, because a truncated URL produces a broken citation in the UI. **Log every truncation; that log is evidence for the report.**

### 2.8 SearXNG as a self-hosted fallback

| Item | Finding | Label |
|---|---|---|
| Image | 99.1 MiB compressed, `searxng/searxng` | MEASURED (registry API) |
| Marginal cost **as a sidecar in our existing task** | **$0.00** — Fargate bills at the *task* level | DERIVED from SOURCE |
| As a separate 0.5 vCPU task | $0.0123 per 30-min demo | DERIVED |
| 🚨 **JSON output is OFF by default** | `search.formats` defaults to `[html]` — **the #1 "why doesn't it work"** | SOURCE |
| 🚨 **Google is DISABLED by default upstream** | `searx/settings.yml` ships `google`, `google images`, `google play` with `disabled: true` | **SOURCE — upstream turned it off because it doesn't work reliably** |
| Valkey | **not needed** — upstream ships `limiter: false` | SOURCE |

**MEASURED datacenter-IP evidence, 2026-12-09:** three public SearXNG instances probed with `?format=json` — one returned HTML, one connection-failed, one returned **HTTP 429 on the very first request**. Three for three unusable from an unknown IP. That is exactly the posture our Fargate task will be in, and **an Artillery saturation run is precisely the traffic pattern that gets an IP CAPTCHA'd for a week.**

> **Verdict: SearXNG is a legitimate *fallback*, not a primary.** $0 marginal, graceful failure mode (engine suspended → fewer results, not a hard error), and a real "we control our own dependency" architecture story. Hard 3-second timeout, Google disabled, 3–4 non-Google engines.

### 2.9 🚨 The cost blowup nobody would see coming

**DERIVED.** An Artillery run to saturation fires *every* virtual user at the search tool. **5 arrivals/sec for 10 minutes = 3,000 requests.**
- Tavily's 1,000 free credits: **gone in 3.3 minutes**
- Brave's $5 credit: likewise, then 2,000 queries at $5/1k = **$10 — 20x the entire demo budget, silently, with no spending cap on Brave's public pricing page**
- SerpAPI's 250/month: gone in under a minute

> ### ⭐ **A `FixtureProvider` is mandatory, and it is not a compromise.**
> An env-var-selected canned result set used for every load test. It protects the budget, it keeps us inside Brave's and Exa's ToS, **and it makes the load test measure the right thing** — our gateway and model under contention, rather than Tavily's p99. This is the correct engineering answer, not a shortcut.

### 2.10 Free GoF patterns this hands us

The project is graded on genuine pattern use, so these should be load-bearing rather than decorative:

- **Strategy** — a `SearchProvider` interface with `TavilyProvider`, `BraveProvider`, `SearxngProvider`, `FixtureProvider`, swapped by config.
- **Adapter** — each provider's wire format → one internal `SearchResult(title, url, snippet, score)`.
- **Decorator** — `TimeoutDecorator`, `TokenBudgetDecorator`, `CachingDecorator`. ⚠️ **And here is the genuinely interesting constraint for the TA interview: a caching decorator is forbidden by Brave's and Exa's ToS.** Point it at SearXNG or SerpAPI instead. A pattern blocked by a licence term is a better discussion than a pattern that just works.
- **Chain of Responsibility** — Tavily → SearXNG → fixture.
- **Circuit Breaker / State** — trip after N failures so a blocked SearXNG doesn't add 3 s to every request.

---

## Build cost

| Task | Hours | Note |
|---|---|---|
| **Tool schema + prompting so a 2B reliably emits a well-formed call** | **4–8** | 🚨 **the dominant risk and the dominant cost.** Needs GBNF grammar constraint plus several prompt iterations |
| Gateway handler: async HTTP, timeout, retry, error envelope | 2–3 | must be async or it blocks the event loop |
| Result trimming + token counting + hard cap | 2–3 | tokenizer must match the server's — easiest is llama-server's `/tokenize` |
| Tool-call loop (detect → execute → re-prompt → stream) | 3–5 | **the second round-trip means a second prefill. Design for it** |
| UI: citations, "searching…" state, source chips | 3–4 | the visible loading state is what stops it looking hung |
| Pattern wiring | 2–3 | mostly refactoring |
| SearXNG sidecar | 1–2 | |
| **Fixture mode for load tests** | **1–2** | **do not skip** |
| Integration, debugging, rehearsal | 4–6 | |
| **Total** | **22–36 h** | ~1 working week for one person |

## Infrastructure traps

- 🚨 **Egress.** A Fargate task in a private subnet needs a **NAT Gateway** to reach Tavily — ~$0.045/hr **plus $0.045/GB**, which would exceed our entire compute cost. **Put the task in a public subnet with `assignPublicIp: ENABLED`** and `natGateways: 0`, and defend it explicitly as an ephemeral-demo topology.
- **API key in a CDK `environment` block lands in CloudFormation and in git.** Use Secrets Manager, or at minimum a gitignored `.env`.

## Open items

1. **Prefill t/s for our model on 4 vCPU — no reliable figure found.** One `llama-bench` run settles §2.6 entirely.
2. **Tool-schema token overhead — no reliable figure found.** One `/tokenize` call.
3. Free-tier **rate limits** (RPS/RPM) are unpublished for Brave, Exa and Tavily; only Exa's 10 QPS Starter figure is documented.
4. Benchmarks not reached before the search budget ran out: ACEBench, ComplexFuncBench, ToolBench, MCP-Universe. Stated as a gap rather than guessed.
