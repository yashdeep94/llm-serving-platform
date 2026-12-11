# File upload, RAG-vs-naive, and the four-feature ranking

Researched 2026-12-09. Labels: **SOURCE** = doc/config/code read directly · **MEASURED (ours)** = measured in this project with the method stated · **DERIVED** = arithmetic, formula shown · **COMMUNITY**.

> **Measurement provenance for every "MEASURED (ours)" number here.** A pure-Python byte-level BPE was built from Qwen3.5-2B's real `vocab.json` + `merges.txt` (248,044-entry vocab, pretokenizer regex lifted from `tokenizer.json`), validated by confirming **zero unresolved BPE pieces** across all inputs and that `"Hello world"` → 2 tokens. The real `chat_template.jinja` from `Qwen/Qwen3.5-2B` was rendered with Jinja2. Document figures come from three real PDFs parsed with `pypdf` 6.16.1.

---

## ⭐ Bottom line

1. **Naive document injection is dead on arrival at `--parallel 4`.** A PDF page measures **733–1,286 Qwen3.5 tokens** (median **1,013**). After the 491-token tool block and a reserve for the answer, a 2048-token slot holds **1.1 pages**. There is no crossover to find — RAG wins from page two.

2. **But the binding constraint is prefill time, not context.** Qwen3.5-2B's KV cache is tiny, so we *could* raise `--ctx-size` — and it wouldn't help. A 10-page document is **102 s of prefill** on the i7 anchor, **~200 s on Fargate**. Context is free; prefill is not.

3. 🔴 **File upload is the single most dangerous feature for the Artillery numbers.** At the default `-b 2048`, one 2-page upload makes every other user's inter-token gap go from **0.21 s to ~21 s — a 101× tail blow-up.**

4. **RAG doesn't make upload cheap; it makes it *bounded*.** Retrieval costs a **fixed ~1,000 uncacheable prefill tokens per turn** instead of a cost that grows with the document.

5. **Indexing is nearly free compared to injecting** — ~1.7 s once vs 102 s every turn, a **61× ratio**.

6. ⭐ **The prompt cache is the most under-exploited lever in the project, and it is free.**

---

## 1. Tokens per page of real PDF — MEASURED (ours)

| Document | Pages | Chars | Qwen tokens | **tok/page** | chars/token |
|---|---|---|---|---|---|
| Attention Is All You Need | 15 | 39,510 | 10,998 | **733** | 3.59 |
| Llama 2 paper | 77 | 260,447 | 77,980 | **1,013** | 3.34 |
| Orca (OSDI'22) | 19 | 90,281 | 24,430 | **1,286** | 3.70 |

**Use 1,000 tokens/page.** Two findings that matter and are easy to get wrong:

- ⚠️ **Extracted PDF text costs ~1.6× more tokens per character than clean prose.** Clean English on this tokenizer is **5.63 chars/token**; extracted PDF is **3.34–3.70**. Hyphenation, ligatures, equations, reference lists and column-join noise all fragment the BPE. **Budgeting from a clean-prose ratio under-counts by ~60%.**
- ⚠️ **Qwen3.5's 248k vocab is unusually efficient on prose** (5.63 chars/token vs ~4.0 for GPT-style tokenizers). **Do not reuse GPT token estimates** — they overcount prose by ~40% and undercount extracted PDF.

### What actually fits in a slot — DERIVED

Reserving 60 tokens for the user turn + scaffold and 350 for the answer (output shares the slot):

| Config | Tokens/slot | With 3 tools | No tools |
|---|---|---|---|
| `--parallel 4 -c 8192` **(current)** | 2,048 | 1,147 tok = **1.1 pages** | 1,638 = 1.6 pages |
| `--parallel 2 -c 8192` | 4,096 | 3,195 = 3.2 pages | 3,686 = 3.6 pages |
| `--parallel 4 -c 16384` | 4,096 | 3,195 = 3.2 pages | 3,686 = 3.6 pages |
| `--parallel 1 -c 8192` | 8,192 | 7,291 = 7.2 pages | 7,782 = 7.7 pages |

**The crossover question has a degenerate answer: naive injection is viable only for a single page.** Even at `--parallel 1` — forfeiting the entire concurrency story the capstone is about — you get 7 pages.

### Chunk-size budget — MEASURED (ours)

Real chunking of the Attention paper, 15% overlap, both tokenizers measured:

| Target (bge tok) | #chunks | avg bge | **avg Qwen** | top-3 | top-4 | top-5 |
|---|---|---|---|---|---|---|
| 512 (bge's ceiling) | 26 | 443 | 459 | 1,377 ❌ | 1,836 ❌ | 2,294 ❌ |
| 384 | 34 | 340 | 355 | 1,064 ⚠️ | 1,420 ❌ | 1,774 ❌ |
| **256** | 48 | 240 | **251** | 752 ✅ | **1,004 ✅** | 1,254 ❌ |
| 192 | 64 | 181 | 188 | 564 ✅ | 752 ✅ | 941 ✅ |
| 128 | 94 | 123 | 128 | 384 ✅ | 512 ✅ | 640 ✅ |

**Recommendation: 256-token chunks, top-4 → ~1,004 Qwen tokens.** ⚠️ **Chunking at bge-small's native 512 ceiling is a trap — top-3 alone overflows the slot.**

> A hypothesis that had to be discarded: bge's BERT WordPiece (30,522 vocab) and Qwen's BPE (248,044) were expected to diverge sharply, so "512 bge tokens" would mean something very different in Qwen tokens. **Measured, they agree within ~10%** (ratio 0.89–1.09 across prose and both PDFs). One chunk-size number serves both — good news, but it was not safe to assume.

---

## 2. 🔴 Prefill cost and head-of-line blocking

Anchor: **Qwen3.5-2B Q4_K_M prefill ≈ 99 tok/s** on Intel i7-6700T 4C/8T — our existing **COMMUNITY** figure with raw logs (`research/model-and-quantization.md` §2a), *not* a measurement. Fargate 4 vCPU ≈ 2 physical cores, so a conservative **50 tok/s** column is carried.

| Pages | Tokens | Prefill @99 | Prefill @50 (Fargate) |
|---|---|---|---|
| 1 | 1,013 | 10.2 s | 20.3 s |
| 2 | 2,026 | 20.5 s | 40.5 s |
| 5 | 5,065 | 51.2 s | 101.3 s |
| 10 | 10,130 | 102.3 s | 202.6 s |
| 77 | 78,001 | 788 s | **26 minutes** |

> 🚨 **A user who uploads the Llama 2 paper has started a 26-minute job that produces no output token until it finishes.** Add an upload page cap before anything else.

### What one upload does to the other three users

llama.cpp mixes prefill chunks and decode tokens in the **same forward pass**, so a pass carrying a prefill chunk takes as long as that chunk. Decode-only pass at `--parallel 4` using our own 19.3 tok/s aggregate: ~4 tokens per pass, **207 ms/pass** → other users normally see a token every 0.21 s.

| `-b` | Prefill chunk | Others' worst inter-token gap | vs normal |
|---|---|---|---|
| **2048 (default)** | 20.69 s | **20.89 s** | **101×** |
| 512 | 5.17 s | 5.38 s | 26× |
| **256** | 2.59 s | **2.79 s** | **13×** |
| 128 | 1.29 s | 1.50 s | 7× |

⚠️ **Correction to an earlier assumption: the HOL knob is `-b` (logical batch, default 2048), not `-ub` (physical, default 512)** — both verified in the server README argument table. `-ub` splits the chunk for the kernel, but the scheduler iteration is bounded by `-b`.

> ### ⭐ `-b 256` is the single highest-value one-line change in the project.
> It costs prefill throughput (our own table already flags "small `-b` hurts prefill") and buys a **7.5× improvement in the worst-case tail Artillery will measure.** Present it as the stated trade: **p99 TTFT versus prefill throughput.** That is exactly the kind of defended decision the course grades.

### Index once vs inject every turn — DERIVED

Prefill is compute-bound, FLOPs ≈ 2 × params × tokens. The 2B at 99 tok/s implies ~400 GFLOP/s. bge-small-en-v1.5 is 33M params:

```
implied bge-small prefill ≈ 99 × (2.0e9 / 33e6) ≈ 6,000 tok/s
10-page document = 10,130 tokens
  embed once with bge-small:  1.7 s   (paid at upload)
  inject naively through 2B:  102.3 s (paid EVERY turn)
  ratio: 61×
```

⚠️ Caveat: this assumes equal FLOP efficiency. bge-small's 384 hidden dim is less kernel-efficient, while the 2B gets fast Q4 kernels. Treat it as a **band of 2,000–6,000 tok/s**; even the pessimistic end leaves the argument intact (5 s once vs 102 s per turn). **No reliable measured bge-small CPU throughput on 4 vCPU was found** — a `llama-bench` run would settle it and is a legitimate original contribution.

### The uncomfortable honest line

RAG's retrieval block is **~1,000 tokens that change on every query, so the prompt cache cannot help it**: ~10 s @99, ~20 s @50 of fresh prefill per turn, with the same HOL behaviour. **RAG converts an unbounded cost into a bounded one. It does not make file upload cheap.** Say this out loud in the presentation rather than letting a TA find it.

---

## 3. Parsing in the gateway

*(Upload security — zip bombs, XXE, SSRF via DOCX external relationships, parser CVEs — is in `research/security-file-upload.md`. Mechanics and cost only here.)*

> ### 🚨 Correction — the library below is right, the version is not
> **`pypdf` 6.16.1 carries 26 published advisories, 16 of them reachable from plain
> `PdfReader(...)` + `extract_text()` on untrusted input, including hard infinite loops.**
> **Pin `pypdf >= 6.21.4`** (lowest version clearing all 26; latest is 7.3.1) **and pin
> `lxml >= 6.2.1` yourself** — `python-docx`'s floor is `lxml>=3.1.0` and resolution will not do it
> for you. Still pure Python, still BSD-3-Clause, no new system deps on Graviton.
> See `research/security-file-upload.md`.

| Format | Library | Licence | Notes |
|---|---|---|---|
| PDF | **`pypdf`** ⚠️ **6.21.4+, not 6.16.1** | BSD-3-Clause *(verified in the installed `LICENSE`)* | Pure Python, **no system deps** — matters for a slim Fargate image. Has built-in abuse guards: emitted `Exceeded 5000 form XObject invocations while extracting text` on a real paper and **degraded gracefully**. ⭐ **Recommended.** |
| PDF | `pdfplumber` | MIT | Better tables, built on pdfminer.six, substantially slower. Only if tables matter. |
| PDF | `PyMuPDF` / `fitz` | ⚠️ **AGPL-3.0** | Fastest and best quality, but **AGPL**. For a university project that may end up in a public repo this is a real licensing hazard. **Avoid.** |
| DOCX | **`python-docx` 1.2.0** | MIT *(verified in package metadata)* | Needs `lxml`. |
| CSV | stdlib **`csv`** | PSF | Do not pull in pandas for this. |

Node equivalents if the gateway were JS: `unpdf` / `pdf-parse`, `mammoth`, `papaparse`. **Our gateway is FastAPI — stay in Python.** A second runtime this week is pure risk.

**Parse cost — MEASURED (ours):** 0.42 s for 15 pages, 1.82 s for 77, 0.26 s for 19 → **~0.02 s/page**. Negligible for PDFs, but it is *CPU stolen from inference* on a 4 vCPU box, and it scales: a 1,000-page PDF is ~20 s of a core doing nothing but parsing. **Cap pages.**

> ### ⚠️ The failure mode that will bite you in the live demo
> `pypdf.extract_text()` returns an **empty string for scanned PDFs** (no text layer) **and raises no exception.** The user uploads, nothing happens, and you are debugging on stage. Ten-minute guard:
> ```python
> if len(text) / max(1, n_pages) < 100:
>     return "This file appears to be a scan. Text extraction is not supported."
> ```
> (Real PDFs measured at ~2,600 chars/page, so 100 is a very safe floor.)

**Chunking for bge-small:** `model_max_length` **512** and `max_position_embeddings` **512** (SOURCE, the model's own `config.json` / `tokenizer_config.json`), 384 dims, 12 layers. **Anything past 512 is silently truncated.** Chunk at **256 bge tokens, ~15% overlap**.

---

## 4. Serving the embedding model alongside chat

From the current `tools/server/README.md` (**SOURCE**):

- **`--embedding` / `--embeddings`**: *"restrict to only support embedding use case; use only with dedicated embedding models (default: disabled)"*. 🚨 **This flag disables generation. You cannot serve chat and embeddings from one instance by setting it.**
- `/v1/embeddings` *"requires that the model uses a pooling different than type `none`"*; `--pooling {none,mean,cls,last,rank}`.
- The non-OpenAI `/embedding` endpoint additionally supports `--pooling none`.

✅ **The clean answer is the router.** Current `llama-server` is a multi-model router (`--models-preset` INI, `/models/load`, `/models/unload`, routing on the request's `"model"` field, `--models-max`, LRU eviction). One router process, two children: the 2B and bge-small. **No second container — but there *is* a second process, competing for the same 4 vCPU.**

⭐ **A second reason bge-small is the right pick** beyond its 36.8 MB: its **512 max positions make the 3.5 GiB KV-reservation OOM structurally impossible.** Qwen3-Embedding-0.6B has a huge context and will try to reserve for it.

---

## 5. ⭐ The 491-token tool tax — and why trimming is the wrong fix

Rendering the real Qwen3.5-2B template with three realistic tools (`web_search`, `search_documents`, `calculator`) — **MEASURED (ours)**:

| Configuration | Prompt tokens | Overhead |
|---|---|---|
| No tools, 1 user message | 20 | — |
| + 1 tool | 325 | **+305** |
| + 2 tools | 431 | +411 |
| **+ 3 tools** | **511** | **+491** |

Decomposed: **~201 tokens of fixed boilerplate** (the `# Tools` header plus Qwen's format-instruction block and `<IMPORTANT>` reminder, emitted whenever `tools` is non-empty **regardless of count**) plus **79–106 tokens per tool schema**.

**491 tokens is 24% of a 2048-token slot, gone before the user types anything.** Trimming works — the `web_search` schema goes **106 → 53 tokens** by cutting descriptions to the bone, 290 → 159 across three tools.

> ### But trimming is mostly the wrong fix, because the prefix is cacheable.
> **SOURCE:** `--cache-prompt` defaults to **enabled** and `-sps/--slot-prompt-similarity` defaults to **0.10**, so llama.cpp picks the slot with the best prefix match and reuses the KV. **The tool block is identical on every request, so it is paid once per slot, then ~0.** This inverts the usual advice about tool-definition cost.
>
> ⭐ **And we can prove it live.** The `timings` object in every response carries **`cache_n`** (tokens reused) alongside `prompt_n`. **Put `cache_n/(cache_n+prompt_n)` on the CloudWatch dashboard** — a free, demo-able metric that directly supports the capacity argument.

> ### 🚨 The rule that follows
> The system prompt and tool block must be **byte-identical on every request and must come first.** A timestamp, a request ID, or a per-user greeting above the tools **silently destroys the cache for every token after it.** Likewise, put retrieved RAG chunks and search results at the **end** of the prompt, never the top. **Add a test that asserts `cache_n > 0` on the second request.**

---

## 6. Qwen3.5 has a dedicated handler in llama.cpp, by name — SOURCE

`common/chat.cpp`, in the template-detection chain:

```cpp
// Qwen3-Coder XML tool calls, also used by Nemotron Nano 3, Qwen3.5 and StepFun-3.5-Flash
if (src.find("<tool_call>") != npos && src.find("<function=") != npos &&
    src.find("<parameter=") != npos && ...) {
    return common_chat_params_init_qwen3_coder;
}
```

Independently corroborated by Qwen's own model card, which tells vLLM/SGLang users to pass **`--tool-call-parser qwen3_coder`** for Qwen3.5-2B. **Two primary sources agree.**

> ### 🚨 Qwen3.5 does NOT use JSON-in-`<tool_call>` like Qwen2.5/Qwen3. It uses an XML pseudo-format:
> ```
> <tool_call>
> <function=web_search>
> <parameter=query>
> continuous batching
> </parameter>
> </function>
> </tool_call>
> ```
> `<tool_call>` / `</tool_call>` are single added tokens (ids **248058/248059**). **Anything in the gateway that regex-hunts for JSON tool calls will find nothing.**

From `common/parsers/qwen3-coder.cpp`:
- Format is `COMMON_CHAT_FORMAT_PEG_NATIVE`; the GBNF grammar is **generated from the PEG parser**, and `grammar_lazy = false` — *"The grammar scans for the triggers itself, so the sampler runs it from the first token."*
- `tool_choice` is fully honoured: `min_calls = REQUIRED ? 1 : 0`; `NONE` disables the tool parser and grammar entirely.
- Required arguments are accepted **in any order** via `p.permute(...)`, with the source comment *"as Qwen does not always adhere to the order provided"* — **llama.cpp carries an explicit small-model-reliability workaround here.**

### Streaming tool calls work, and grammar overhead is near zero — SOURCE

- `common_chat_parse(input, is_partial, params)` plus `common_chat_msg_diff::compute_diffs()` produce `tool_call_delta`; `tools/server/server-chat.cpp` emits `delta["tool_calls"]` with incremental `function.arguments` in SSE chunks. ✅ **The widely-cited May-2025 claim that streaming doesn't work with tools in llama-server is obsolete.**
- Grammar cost: `common_sampler_sample()` takes `grammar_first = false` by default and uses **grammar-based rejection sampling** — sample normally through top-k/top-p, then check the *single* sampled token, falling back to the full grammar-apply path only on rejection. So the common case is **one grammar check per token, not 248,044.** llama.cpp's own source carries `// TODO: measure grammar performance`, so **no reliable published figure exists** — but ⚠️ this holds *only if top-k is set*. With Qwen's recommended `top_k=20` you're fine; **with `top_k=0` the rejection path would scan the whole vocab.**

### Two more things to check before Thursday

- `defer_loading` exists in `common/chat.h` (*"withheld from the system prompt, a tool_reference reveals it later"*) — progressive disclosure of tool definitions, the natural fix for the 491-token tax. ❌ **But the Qwen3.5 template has no `defer_loading` support**, so it is unavailable without a custom template. **Don't plan on it.**
- 🚨 `llama-server` now ships **built-in server tools** (`--tools read_file,write_file,exec_shell_command,...`) and an **MCP stdio client** (`--mcp-servers-config`). The README says of both: *"do not enable in untrusted environments"* and *"The child process runs with the same privileges as the server."* **Enabling `--tools` on an ALB-reachable Fargate task is remote code execution.** ⭐ Free material for the security slide: **name the feature, show you knew it existed, and say you deliberately did not enable it.**
- `--jinja` now defaults to **enabled** (`common/common.h:681, bool use_jinja = true`) — but **a pinned older build may require it explicitly.** One-command check: `curl localhost:8080/props | jq '.chat_template_caps'` → look for `supports_tools` / `supports_tool_calls`.

### The two-hop cost of a tool-using turn — MEASURED (ours)

A full `web_search` round trip against the real template, five realistic snippets as the tool result:

| | Prompt tokens |
|---|---|
| Hop 1 (3 tools + user message) | **515** |
| Hop 2 (after tool result) | **1,045** |
| New tokens at hop 2 (uncacheable) | **530** |
| — of which the 5-snippet result block | **464** (~93 tok/snippet) |

**After one search, 1,045 of a 2,048-token slot is consumed before the answer begins.** This should drive the search-result trimming policy — and it **corroborates the independently measured 691-token Tavily block in `research/agent-tooling.md` from a different direction.**

---

## 7. ⭐ Ranking all four features

| # | Feature | Hours | Peer-vote | TA/rubric | Inference cost | Artillery |
|---|---|---|---|---|---|---|
| 1 | **Streaming markdown** (`remend`) | **0.5–1** | **Very high** | Low | **Zero** (client) | 🟢 none |
| 2 | **Mermaid + `mermaid.parse` gate** | 2–3 | **Very high** | Medium | **Zero** (client) | 🟢 none |
| 3 | **Sanitisation** (DOMPurify + CSP) | 2–3 | None | **High** | **Zero** (client) | 🟢 none |
| 4 | **`-b 256` + page cap + bounded queue** | **0.5** | None | **Very high** | Negative (improves) | 🟢 **improves p99 7.5×** |
| 5 | **Tool calling** | 8–12 | High | **Very high** | 491 cacheable + 530/turn | 🔴 **halves sustainable rate** |
| 6 | **Web search** (+ fixture provider) | 4–6 on top of #5 | **Very high** | High | ~700 tok/turn | 🔴 see #5 |
| 7 | **File upload, naive, 1-page cap** | 3–4 | Medium | Medium | ~1,000 tok/turn | 🔴 **101× tail at default `-b`** |
| 8 | **Full RAG** | 12–16 | **Low marginal** over #7 | High | ~1,000 tok/turn | 🟡 bounded ~10–20 s |

### Ranked by demo impact per hour

1. **Streaming markdown — 0.5 h.** Nothing else comes close. At ~5 tok/s per user the stream *is* the visual experience, and raw `**asterisks**` flickering on a projector reads as broken. `remend` (9.95 KB gzip, zero deps, Apache-2.0) does it in half an hour.
2. **`-b 256` + upload cap — 0.5 h.** Invisible, but it is the difference between a load test that produces a defensible p99 and one that produces a 21-second stall the TAs will ask about.
3. **Mermaid — 2–3 h.** Highest peer-vote return of any real feature. In a *systems-design* class, asking the model to draw the architecture and watching it render live is the moment people remember. ⚠️ **Gate on `mermaid.parse(text, {suppressErrors: true})` and fall back to a highlighted code block — a 2B emits invalid Mermaid often, and the failure must look deliberate.**
4. **Sanitisation — 2–3 h.** Zero peer-vote value, high rubric value. With search and upload in the mix the model will echo attacker-controlled text from fetched pages: **indirect prompt injection → stored XSS.** One defence-in-depth slide is worth more to the TA grade than another feature.
5. **Web search — 4–6 h on top of tool calling.** The capability that makes a 2B look like a real assistant. **The fixture provider is not optional:** 3,000 Artillery requests through a live search API is both a cost and, under Brave's terms, a policy problem.
6. **Tool calling — 8–12 h.** Gates #5 and #7, carries the most GoF weight, and is where the risk is.
7. **File upload, naive, hard-capped at one page — 3–4 h.** Honest and demoable: *"we cap it at one page, and here is the measured arithmetic showing why."* **That framing scores better than a RAG pipeline that quietly does the same thing.**
8. **Full RAG — cut it.** 12–16 h for something that **looks identical on screen** to #7, in the week before a presentation, on a team already carrying a load test.

### 🔴 Explicit Artillery damage flags

- **Tool calling turns one request into two or more.** Little's Law: `max_rate = slots / seconds_per_request`. Using our own `--parallel 4` figures (4.8 tok/s per user, 41.6 s for a 200-token answer), a search-enabled turn adds a ~40-token tool-call decode (~8 s), the search API (~1 s), and 530 tokens of fresh prefill (~5–11 s): **≈59 s vs 41.6 s, so sustainable arrival rate drops ~30%.** ⚠️ **If the TAs load-test the tool path without knowing this, the numbers look like a bug. Expose two endpoints and tell them which is which.**
- **File upload at default `-b 2048` is a 101× tail amplifier.** Do not let it into the load test unguarded.
- **Prompt-cache fragility.** Any per-request variation above the tool block turns a free 491-token prefix into a 491-token-per-request tax.
- ✅ **Everything client-side (markdown, Mermaid, sanitisation) is free. Build all of it.**

### GoF patterns this unlocks (the rubric is 50% of the TA grade)

These are *genuine* uses, not demos:

- **Strategy** — search provider: Tavily / SearXNG / **FixtureProvider for load tests**. ⭐ The fixture provider is a real operational need, which makes the pattern honest.
- **Proxy** — a caching proxy in front of the search API. Deterministic demo, keeps Artillery off a paid quota, textbook Proxy.
- **Decorator** — wrapping each tool with timeout / retry / metrics / budget decorators, stacked.
- **Chain of Responsibility** — the gateway pipeline (rate limiter → safety filter → admission control → tool router) already *is* one; name it.
- **Adapter** — normalising each vendor's response to one `SearchResult`.
- **Command** — each tool invocation as a Command object in a registry.
- **Template Method** — `BaseTool.handle()` = `validate() → execute() → format()`.
- **Memento** — llama.cpp literally offers `/slots/{id}?action=save|restore` for slot prompt caches.

> **The Strategy/Proxy pair around the search provider is the strongest to present, because it exists for a measurable reason (cost, determinism, terms compliance) rather than because the rubric asked for a pattern.**

---

## 8. Honest gaps

- **No measured bge-small CPU throughput on 4 vCPU.** The 6,000 tok/s is a FLOP-ratio derivation with the work shown; the real band is probably 2,000–6,000. A `llama-bench` run would settle it and is genuinely novel.
- 🚨 **The 99 tok/s prefill anchor is a COMMUNITY figure, not a measurement.** **Every wall-clock number in §2 scales linearly with it.** Re-run on the actual Fargate task before any of these seconds go on a slide.
- **No published grammar-sampling overhead figure** for llama.cpp; the source itself says `// TODO: measure`.
- 🚨 **Qwen3.5-2B's published BFCL-V4 43.6 is a *thinking-mode* score** — the model card's section header is literally "General Agent (Thinking)" — while the same card states the 2B *"operates in non-thinking mode by default"*, and our config sets `enable_thinking=false`. **The non-thinking tool-calling score is unpublished, so our actual configuration has no benchmark behind it at all.** Worth one honest sentence in the presentation.
- Web search budget was exhausted partway through, so some secondary questions rest on source reading rather than corroborating search.
