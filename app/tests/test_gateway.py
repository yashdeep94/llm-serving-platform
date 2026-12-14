"""Smoke test for the gateway: real Lua against fakeredis, fake vLLM upstream.

Covers the two features the class stack left as gaps -- the token bucket and
admission control -- plus the vLLM conversion, without needing a GPU, a Redis
server or Docker. Everything runs in-process: the limiter's Lua scripts execute
for real against fakeredis, and a fake vLLM upstream is mounted over an ASGI
transport.

    python3 -m venv .venv && . .venv/bin/activate
    pip install -r ../requirements-dev.txt
    python test_gateway.py

One file rather than a list spelled out here, because this docstring was one
of three places that spelled it out and they had already drifted: boto3
became a gateway dependency when artifacts moved to S3 and none of the three
said so, so a venv built from these instructions skipped the store tests
without reporting anything.

Exits non-zero if anything fails, so it can gate a deploy.

It has already earned its keep once: it caught the rate limiter running BEFORE
the output-budget check, which let one request with max_tokens=99999 drain a
caller's entire bucket and lock them out. See the ordering note in main.py.
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "services", "gateway"))

os.environ["REDIS_URL"] = "redis://localhost:6379"
os.environ["EMIT_METRICS"] = "false"
os.environ["MAX_NUM_SEQS"] = "2"          # tiny, so admission is reachable
os.environ["QUEUE_DEPTH_MAX"] = "1"       # max_inflight = 3
os.environ["MAX_OUTPUT_TOKENS"] = "2048"
os.environ["ANON_REFILL_TPS"] = "100"
os.environ["ANON_BURST_TOKENS"] = "1000"

import io

import fakeredis.aioredis
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse, StreamingResponse

import limits
import main

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  -- " + str(detail)) if detail and not cond else ""))


# ---------------------------------------------------------------- fake vLLM
upstream = FastAPI()
HOLD = {"seconds": 0.0}
NTOK = {"n": 5}


@upstream.get("/metrics")
async def metrics():
    return PlainTextResponse(
        'vllm:num_requests_running{model_name="qwen3-14b-awq"} 2.0\n'
        'vllm:num_requests_waiting{model_name="qwen3-14b-awq"} 7.0\n'
        'vllm:gpu_cache_usage_perc{model_name="qwen3-14b-awq"} 0.42\n'
        'vllm:num_preemptions_total{model_name="qwen3-14b-awq"} 3.0\n'
        "llamacpp:requests_processing 99.0\n"
    )


@upstream.post("/v1/chat/completions")
async def completions(request: Request):
    body = await request.json()
    if body.get("model") != "qwen3-14b-awq":
        return PlainTextResponse("model not found", status_code=404)

    async def gen():
        if HOLD["seconds"]:
            await asyncio.sleep(HOLD["seconds"])
        for i in range(NTOK["n"]):
            yield "data: " + json.dumps(
                {"choices": [{"delta": {"content": "tok%d " % i}}]}) + "\n\n"
        if body.get("stream_options", {}).get("include_usage"):
            # vLLM's final usage-only chunk: empty choices
            yield "data: " + json.dumps(
                {"choices": [], "usage": {"completion_tokens": 123}}) + "\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


async def run():
    # wire fakeredis into the limiter, re-registering the real Lua
    fr = fakeredis.aioredis.FakeRedis(decode_responses=True)
    main.limiter.redis = fr
    # The gateway's storage handle is now its OWN, not the limiter's -- see
    # limits.make_store. Both point at the same fakeredis here, which is also
    # true of the real deployment: two handles, one server.
    main.store = fr
    main.limiter._take = fr.register_script(limits.TAKE_LUA)
    main.limiter._give_back = fr.register_script(limits.GIVE_BACK_LUA)
    main.limiter._acquire = fr.register_script(limits.ACQUIRE_LUA)
    main.rate_limiter = main.TokenBucketRateLimiter()

    main.client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upstream), base_url="http://up")
    main.INFERENCE_URL = "http://up"

    gw = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://gw",
        headers={"x-forwarded-for": "10.0.0.1, 203.0.113.9"})

    print("\n=== 1. happy path, non-streaming ===")
    r = await gw.post("/v1/chat", json={"messages": [{"role": "user", "content": "hi"}],
                                        "max_tokens": 50})
    body = r.json()
    check("200 OK", r.status_code == 200, r.text[:200])
    check("text assembled", body.get("text", "").startswith("tok0 "), body)
    check("exact token count from vLLM usage chunk (123, not 5)",
          body.get("output_tokens") == 123, body.get("output_tokens"))
    check("lease released after completion", await main.limiter.inflight() == 0)

    print("\n=== 2. streaming ===")
    async with gw.stream("POST", "/v1/chat",
                         json={"messages": [{"role": "user", "content": "hi"}],
                               "max_tokens": 50, "stream": True}) as resp:
        chunks = [l async for l in resp.aiter_lines() if l.startswith("data: ")]
    kinds = [json.loads(c[6:])["type"] for c in chunks]
    check("stream yields deltas then done",
          kinds.count("delta") == 5 and kinds[-1] == "done", kinds)
    check("lease released after stream closed", await main.limiter.inflight() == 0)

    print("\n=== 3. output budget ===")
    r = await gw.post("/v1/chat", json={"messages": [{"role": "user", "content": "hi"}],
                                        "max_tokens": 99999})
    check("oversized max_tokens -> 400", r.status_code == 400, r.status_code)
    check("names the limit", r.json().get("limit") == 2048, r.json())

    print("\n=== 4. token bucket (burst 1000, refill 100/s) ===")
    await fr.flushall()
    # Each request reserves 400 but is charged only the 123 actually generated,
    # so draining a 1000-token burst takes ~8 requests, not 3.
    codes = []
    for _ in range(12):
        rr = await gw.post("/v1/chat", json={"messages": [{"role": "user", "content": "x"}],
                                             "max_tokens": 400})
        codes.append(rr.status_code)
    check("bucket eventually 429s a flooding client", 429 in codes, codes)
    check("refunds keep the first few flowing (not 429 immediately)",
          codes[0] == 200 and codes[3] == 200, codes)
    rr = await gw.post("/v1/chat", json={"messages": [{"role": "user", "content": "x"}],
                                         "max_tokens": 400})
    check("429 carries Retry-After", rr.status_code != 429 or "retry-after" in
          {k.lower() for k in rr.headers}, dict(rr.headers))
    if rr.status_code == 429:
        check("429 reason is rate_limited (not capacity)",
              rr.json().get("error") == "rate_limited", rr.json())

    print("\n=== 5. refund: unused tokens come back ===")
    await fr.flushall()
    before = await fr.hget("bucket:ip:203.0.113.9", "tokens")
    await gw.post("/v1/chat", json={"messages": [{"role": "user", "content": "x"}],
                                    "max_tokens": 900})
    after = float(await fr.hget("bucket:ip:203.0.113.9", "tokens"))
    # reserved 900, used 123 -> ~777 refunded, so balance should be near 1000-123
    check("charged actual (123), not reserved (900)", after > 700,
          "balance=%.1f" % after)

    print("\n=== 6. admission control (max_inflight = 2 + 1 = 3) ===")
    await fr.flushall()
    HOLD["seconds"] = 1.5
    tasks = [asyncio.create_task(gw.post(
        "/v1/chat", json={"messages": [{"role": "user", "content": "x"}],
                          "max_tokens": 10})) for _ in range(6)]
    results = await asyncio.gather(*tasks)
    HOLD["seconds"] = 0.0
    codes = [r.status_code for r in results]
    shed = [r for r in results if r.status_code == 429]
    check("max_inflight is 3", main.limiter.max_inflight == 3, main.limiter.max_inflight)
    check("6 concurrent -> some shed with 429", len(shed) > 0, codes)
    check("exactly 3 admitted", codes.count(200) == 3, codes)
    if shed:
        j = shed[0].json()
        check("shed reason is at_capacity (not rate_limited)",
              j.get("error") == "at_capacity", j)
        check("shed carries Retry-After",
              "retry-after" in {k.lower() for k in shed[0].headers})
    check("all leases released afterwards", await main.limiter.inflight() == 0,
          await main.limiter.inflight())

    print("\n=== 7. client disconnect mid-stream releases the lease ===")
    await fr.flushall()
    NTOK["n"] = 50
    HOLD["seconds"] = 0.0
    try:
        async with gw.stream("POST", "/v1/chat",
                             json={"messages": [{"role": "user", "content": "x"}],
                                   "max_tokens": 100, "stream": True}) as resp:
            async for _ in resp.aiter_lines():
                break  # walk away after the first line
    except Exception:
        pass
    await asyncio.sleep(0.2)
    check("abandoned stream does not leak capacity",
          await main.limiter.inflight() == 0, await main.limiter.inflight())
    NTOK["n"] = 5

    print("\n=== 8. /debug/slots rebuilt from vLLM /metrics ===")
    r = await gw.get("/debug/slots")
    j = r.json()
    check("200 OK", r.status_code == 200, r.text[:200])
    check("running parsed from labelled series", j.get("running") == 2, j)
    check("waiting parsed", j.get("waiting") == 7, j)
    check("capacity = MAX_NUM_SEQS", j.get("capacity") == 2, j)
    check("kv cache usage surfaced", j.get("kv_cache_usage") == 0.42, j)

    print("\n=== 9. prometheus parsing ignores llamacpp: lines ===")
    prom = main.parse_prometheus(
        'vllm:num_requests_running{model_name="m"} 2.0\nllamacpp:requests_processing 99.0\n')
    # The decoy in the fixture is 99.0 against a real 2.0, so a reader that
    # treats the two engines as interchangeable reports 99 running sequences
    # on an engine running 2 -- straight into the admission panel and the
    # CloudWatch alarms. llama.cpp names are read now (it is the local
    # engine), but only ever to FILL a vLLM name the scrape omitted.
    check("the deployed engine's name wins over the llama.cpp alias",
          list(prom) == ["vllm:num_requests_running"], prom)
    check("and it keeps its own value, not the alias's",
          prom.get("vllm:num_requests_running") == 2.0, prom)

    print("\n=== 10. identity uses LAST x-forwarded-for entry ===")
    class FakeReq:
        headers = {"x-forwarded-for": "1.2.3.4, 5.6.7.8, 203.0.113.9"}
        client = None
        class state: pass
    ident, authed = limits.client_identity(FakeReq())
    check("takes ALB-appended last hop, not spoofable first",
          ident == "203.0.113.9" and not authed, ident)

    print("\n=== 11. fail-open when Redis is down ===")
    broken = limits.Limiter(redis_url="", max_inflight=3, lease_ttl_s=10)
    ok, _, _ = await broken.charge("ip", False, 100)
    g, _, _ = await broken.acquire()
    check("no Redis -> charge allows", ok)
    check("no Redis -> admission allows", g)
    check("no Redis -> limiter reports unbacked", not broken.backed)

    print("\n=== 12. Chain of Responsibility: unwind refunds on rejection ===")
    await fr.flushall()
    # Fill admission to the bound with held requests, then send one more. The
    # rate limiter charges it BEFORE admission refuses it, so without the
    # chain's unwind that reservation would be lost forever -- capacity leaking
    # out of a caller's budget every time the system is busy.
    HOLD["seconds"] = 1.5
    held = [asyncio.create_task(gw.post(
        "/v1/chat", json={"messages": [{"role": "user", "content": "x"}],
                          "max_tokens": 10})) for _ in range(3)]
    await asyncio.sleep(0.3)
    before = float(await fr.hget("bucket:ip:203.0.113.9", "tokens") or 0)
    shed = await gw.post("/v1/chat",
                         json={"messages": [{"role": "user", "content": "x"}],
                               "max_tokens": 300})
    after = float(await fr.hget("bucket:ip:203.0.113.9", "tokens") or 0)
    await asyncio.gather(*held)
    HOLD["seconds"] = 0.0
    check("shed at capacity", shed.status_code == 429, shed.status_code)
    check("rejected request's 300-token reservation was refunded",
          after >= before - 1, "before=%.0f after=%.0f" % (before, after))

    print("\n=== 13. incremental output scanner ===")
    f = main.KeywordSafetyFilter("BLUEFALCON42", check_outputs=True)
    sc = f.new_scan()
    split = any(sc.feed(c) for c in ["the code is BLUE", "FALCON42 done"])
    check("catches a secret split across chunks", split)
    sc2 = f.new_scan()
    check("no false positive on the same words apart",
          not any(sc2.feed(c) for c in ["blue ", "falcon ", "42 ", "text"]))
    sc3 = main.NoopSafetyFilter().new_scan()
    check("noop filter scans nothing", sc3.feed("BLUEFALCON42") is None)

    print("\n=== 14. auth is additive, never a gate ===")
    r = await gw.post("/v1/chat", json={"messages": [{"role": "user", "content": "x"}],
                                        "max_tokens": 10})
    check("anonymous /v1/chat still 200 (the Artillery guarantee)",
          r.status_code == 200, r.status_code)
    r = await gw.post("/v1/chat",
                      headers={"authorization": "Bearer garbage.token.here"},
                      json={"messages": [{"role": "user", "content": "x"}],
                            "max_tokens": 10})
    check("an invalid token is ignored, not rejected", r.status_code == 200,
          r.status_code)

    print("\n=== 15. input budget: prefill is bounded and priced ===")
    await fr.flushall()
    # A prompt far past the per-request input budget. Rejected at the gateway
    # for free, rather than at the engine after taking a sequence slot.
    huge = "x" * (main.MAX_INPUT_TOKENS * 4 + 10_000)
    r = await gw.post("/v1/chat", json={"messages": [{"role": "user", "content": huge}],
                                        "max_tokens": 1})
    check("oversized prompt -> 413, not 200", r.status_code == 413, r.status_code)
    check("413 names the limit", r.json().get("limit") == main.MAX_INPUT_TOKENS,
          r.json())

    # The cheap-to-buy / expensive-to-serve request: max_tokens=1 with a large
    # prompt. Before input was priced this cost ONE token from a 1000-token
    # bucket, so the limiter could not see the only expensive thing about it.
    await fr.flushall()
    big = "y" * 1600                       # ~400 tokens
    before = (await main.limiter.peek("1.2.3.4", False))["balance"]
    r = await gw.post("/v1/chat", json={"messages": [{"role": "user", "content": big}],
                                        "max_tokens": 1},
                      headers={"x-forwarded-for": "1.2.3.4"})
    after = (await main.limiter.peek("1.2.3.4", False))["balance"]
    check("200 (fits the budget)", r.status_code == 200, r.status_code)
    check("a big prompt with max_tokens=1 is NOT free at the bucket",
          (before - after) >= 390, "charged %s, expected ~400" % (before - after))

    # Settlement: the prompt half is kept, the unused OUTPUT half comes back.
    # prompt ~400 + max_tokens 500 reserved = ~900; engine emits 123; so the
    # caller should end up charged ~523, not 900 (never refunded) and not 123
    # (prefill given away free).
    await fr.flushall()
    before = (await main.limiter.peek("5.6.7.8", False))["balance"]
    r = await gw.post("/v1/chat", json={"messages": [{"role": "user", "content": big}],
                                        "max_tokens": 500},
                      headers={"x-forwarded-for": "5.6.7.8"})
    after = (await main.limiter.peek("5.6.7.8", False))["balance"]
    charged = before - after
    check("settles to prompt + ACTUAL output, not prompt + max_tokens",
          500 <= charged <= 560, "charged %s (expected ~523)" % charged)

    print("\n=== 16. generated files ===")
    import artifacts as A

    # The gate: a file appears only when the user asked for one.
    check("explicit request is detected",
          A.wants_file([{"role": "user", "content": "give me a pdf of the plan"}]))
    check("an ordinary question is not a file request",
          not A.wants_file([{"role": "user", "content": "what is a pdf?"}]))
    check("asking how to write code is not a file request",
          not A.wants_file([{"role": "user",
                             "content": "how do I write a python script?"}]))

    # The fence is pulled out of the prose, not shown in it.
    answer = ('Here it is.\n\n```file name="p.md"\n# Plan\nbody\n```\n\nDone.')
    visible, specs = A.extract(answer)
    check("file block removed from the visible answer",
          "# Plan" not in visible and "```" not in visible, visible)
    check("spec extracted", len(specs) == 1 and specs[0]["ext"] == ".md", specs)

    # Streaming must never leak the document into the chat.
    for size in (1, 5, 40):
        sp = A.StreamSplitter()
        seen = "".join(sp.feed(answer[i:i + size])
                       for i in range(0, len(answer), size)) + sp.finish()
        if "# Plan" in seen or "```" in seen:
            break
    else:
        size = None
    check("stream suppresses the file at every chunk size", size is None)

    # ...and leaves ordinary answers byte-identical.
    plain = "Normal answer with ```python\nx = 1\n``` in it.\n"
    sp = A.StreamSplitter()
    out = "".join(sp.feed(plain[i:i + 3]) for i in range(0, len(plain), 3)) + sp.finish()
    check("ordinary answers pass through untouched", out == plain, repr(out))

    # Salvage: the model ignored the protocol but the user still asked.
    msgs = [{"role": "user", "content": "give me a docx runbook for rollbacks"}]
    salvaged = A.salvage("Sure.\n\n```markdown\n# Runbook\nstep\n```\n", msgs)
    check("a non-conforming reply still yields a file",
          len(salvaged) == 1 and salvaged[0]["ext"] == ".docx", salvaged)

    # Builders produce real files.
    built = A.build_all([
        {"name": "a.docx", "ext": ".docx", "body": "# T\n\npara\n\n- one\n- two"},
        {"name": "b.xlsx", "ext": ".xlsx", "body": "h1,h2\n1,2"},
        {"name": "c.pdf", "ext": ".pdf", "body": "# T\n\npara"},
    ])
    check("docx is a real OOXML package",
          built[0]["data"][:2] == b"PK", built[0].get("error"))
    check("xlsx is a real OOXML package",
          built[1]["data"][:2] == b"PK", built[1].get("error"))
    check("pdf is a real PDF", built[2]["data"][:5] == b"%PDF-", built[2].get("error"))
    check("several files are also bundled", A.bundle(built) is not None)

    # Spreadsheet formula injection -- the payload must become text.
    csv_out = A.CsvBuilder().build('a,b\n=HYPERLINK("http://x"),ok', "t").decode()
    check("a formula is neutralised in csv", "'=HYPERLINK" in csv_out, csv_out)
    check("xlsx neutralises it too",
          A.defuse_cell("=cmd|'/c calc'!A1").startswith("'"))

    # Types that must never be served with a type a browser will execute.
    check("svg is relabelled for download",
          A.download_mime("x.svg", "image/svg+xml") == "application/octet-stream")
    check("html is relabelled for download",
          A.download_mime("x.html", "text/html") == "application/octet-stream")
    check("pdf keeps its real type",
          A.download_mime("x.pdf", "application/pdf") == "application/pdf")

    # Filenames reach a header and a Downloads folder.
    # The whole path is discarded, not escaped: what reaches the header and
    # the user's Downloads folder is a bare name.
    for attempt in ("../../etc/passwd", "..\\..\\windows\\system32\\a.txt",
                    "/abs/path/x.md"):
        got = A.safe_name(attempt)
        if "/" in got or "\\" in got or got.startswith("."):
            break
    else:
        attempt = None
    check("no filename can carry a path", attempt is None, attempt)
    check("quotes cannot be injected into the header",
          '"' not in A.safe_name('a".docx'))

    # A document can CONTAIN a fence. Reading the inner one as the end of the
    # file truncated the document and spilled the rest into the chat -- and
    # only when a chunk boundary fell inside "```mermaid", which is why it
    # looked intermittent.
    nested = (
        "Here is the file.\n\n"
        '```file name="path.md"\n'
        "# Request path\n\nSteps first.\n\n"
        "```mermaid\ngraph TD\n    A[User] --> B{Check}\n```\n\n"
        "That is the flow.\n"
        "```\n\nDone."
    )
    cleaned, specs = A.extract(nested)
    check("a nested fence does not end the file",
          len(specs) == 1 and "That is the flow." in specs[0]["body"],
          repr(specs[0]["body"][-40:]) if specs else "no spec")
    check("the diagram stays in the file",
          bool(specs) and "```mermaid" in specs[0]["body"])
    check("and none of it reaches the chat",
          "graph TD" not in cleaned and "Steps first" not in cleaned,
          repr(cleaned))

    leaked = None
    for size in (1, 2, 3, 4, 7, 11, 40, 500):
        sp = A.StreamSplitter(greedy=True)
        seen = "".join(sp.feed(nested[i:i + size])
                       for i in range(0, len(nested), size)) + sp.finish()
        if "graph TD" in seen or "Steps first" in seen:
            leaked = size
            break
    check("no chunk size leaks the document into the stream",
          leaked is None, "leaked at chunk size %s" % leaked)

    check("binary formats are told not to use mermaid",
          "mermaid block works in .md and .html only" in A.instructions())

    print("\n=== 17. slide decks ===")
    check("a deck is recognised as a file request",
          A.wants_file([{"role": "user",
                         "content": "make me a powerpoint about retries"}]))
    check("so is 'slide deck'",
          A.wants_file([{"role": "user",
                         "content": "give me a slide deck on caching"}]))
    # "presentation layer" is an OSI layer, not a request for a deck.
    check("the presentation LAYER is not a deck",
          not A.wants_file([{"role": "user",
                             "content": "write a presentation layer in Go"}]))
    check("a deck request picks .pptx",
          A.requested_ext([{"role": "user",
                            "content": "build me a deck on admission control"}])
          == ".pptx")
    # Format words beat shape words: "pdf presentation" is a PDF.
    check("an explicit format still wins",
          A.requested_ext([{"role": "user",
                            "content": "a pdf presentation of the runbook"}])
          == ".pdf")

    deck = A.build_all([{
        "name": "d.pptx", "ext": ".pptx",
        "body": ("# Admission Control\n\n## Why we shed\n- queues time out\n"
                 "- shedding keeps p50 honest\n\n| Knob | Value |\n| --- | --- |\n"
                 "| seqs | 4 |\n"),
    }])[0]
    check("pptx is a real OOXML package",
          deck.get("data", b"")[:4] == b"PK\x03\x04" and "error" not in deck,
          deck.get("error", ""))
    if "data" in deck:
        from pptx import Presentation
        prs = Presentation(io.BytesIO(deck["data"]))
        titles = [sl.shapes.title.text for sl in prs.slides if sl.shapes.title]
        has_table = any(sh.has_table for sl in prs.slides for sh in sl.shapes)
        check("headings became slides", "Why we shed" in titles, titles)
        check("a markdown table became a real table", has_table)

    # A word count is not a file format. Found by asking for a 3000-word
    # essay and getting a .docx back.
    check("a word COUNT is not a Word document",
          not A.wants_file([{"role": "user",
                             "content": "write an exhaustive 3000-word essay "
                                        "on consensus protocols"}]))
    check("but a Word document still is",
          A.wants_file([{"role": "user",
                         "content": "make me a word document about retries"}]))

    # Uploads of the formats this gateway can also write. A product that
    # hands you a deck and cannot read one back is asking you to retype it.
    for ext, body in ((".docx", "# Runbook\n\n- Freeze the pipeline\n"),
                      (".xlsx", "Step,Budget\nFreeze,2 min"),
                      (".pptx", "# Deck\n\n## Why\n- because\n")):
        rec = A.build_all([{"name": "t" + ext, "ext": ext, "body": body}])[0]
        if "data" not in rec:
            check("%s round-trips through upload" % ext, False, rec.get("error"))
            continue
        import tools as T0
        back = T0.extract_text("t" + ext, rec["data"])
        check("%s round-trips through upload" % ext,
              len(back.strip()) > 5, repr(back[:80]))
    try:
        import tools as T0
        T0.extract_text("payload.exe", b"MZ\x90")
        check("an executable is still refused", False, "accepted")
    except Exception as exc:
        check("an executable is still refused",
              getattr(exc, "status", None) == 400, str(exc))

    print("\n=== 18. the operations console is not public ===")
    # The deployment switch is necessary but no longer sufficient: with auth
    # on and no admin listed, an anonymous visitor must be told nothing and
    # shown nothing.
    main.EXPOSE_DEBUG, main.AUTH_MODE, main.OPS_ADMINS = True, "dev", set()
    r = await gw.get("/v1/capabilities")
    check("capabilities hides ops from a stranger", r.json()["ops"] is False,
          r.text)
    r = await gw.get("/debug/slots")
    check("/debug/slots 404s for a stranger", r.status_code == 404, r.status_code)
    r = await gw.get("/debug/config")
    check("/debug/config 404s for a stranger", r.status_code == 404, r.status_code)

    # With no identities at all there is nobody to check, so the old switch
    # stands alone.
    main.AUTH_MODE = "off"
    r = await gw.get("/v1/capabilities")
    check("with auth off the deployment switch still governs",
          r.json()["ops"] is True, r.text)
    main.EXPOSE_DEBUG = False
    r = await gw.get("/v1/capabilities")
    check("and off means off", r.json()["ops"] is False, r.text)
    main.EXPOSE_DEBUG, main.AUTH_MODE = True, "dev"

    print("\n=== 19. deciding when to search ===")
    import tools as T
    check("chit-chat never reaches the router", T.router_skip("hi", False, False))
    check("an attached document is the material",
          T.router_skip("what does this say about retries?", True, False))
    check("editing an artifact is not a research turn",
          T.router_skip("add a total row", False, True))
    check("a real question does reach the router",
          not T.router_skip("what is the latest vLLM release?", False, False))
    check("NONE means no search", T.clean_query("NONE") == "")
    check("prose means no search",
          T.clean_query("I would need to search the web for that") == "")
    check("a query survives",
          T.clean_query('"latest vLLM release notes"') == "latest vLLM release notes")
    check("a query is capped at 12 words",
          len(T.clean_query(" ".join(["w"] * 40)).split()) == 12)
    # A failing engine must mean "no search", never a failed turn.
    async def dead(*a, **k):
        raise RuntimeError("engine down")
    bad = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(503)), base_url="http://x")
    q = await T.route_search(bad, "http://x", "m",
                             [{"role": "user", "content": "what is new"}], "what is new")
    check("a router failure is silent and means no search", q == "", q)
    await bad.aclose()

    # ------------------------------------------------------------------
    print("\n=== 20. uploads cannot exhaust the limiter's own storage ===")
    # An upload used to be stored whole -- 8 MB kept to deliver 14k characters
    # of prompt context. These live in the SAME Redis as the token bucket and
    # the admission leases, and that store fails OPEN, so one client's
    # attachments could switch off the admission control this project is
    # about. The artifact path already made this argument; uploads escaped it.
    await fr.flushall()
    big = ("lorem ipsum " * 200_000).encode()          # ~2.4 MB of text
    r = await gw.post("/v1/files", files={"file": ("big.txt", big, "text/plain")})
    check("a large upload is accepted", r.status_code == 200, r.status_code)
    body = r.json()
    check("the response still reports the WHOLE file, not what we kept",
          body["chars"] == len(big.decode()), body["chars"])
    check("and still says it will be truncated for the prompt",
          body["truncated"] is True)

    owner = "testclient"
    keys = [k async for k in fr.scan_iter(match="file:*")]
    stored = await fr.get(keys[0])
    import tools as TT
    kept = TT.unpack(stored)["text"]
    check("but the STORED copy is bounded by the context budget",
          len(kept) <= TT.MAX_CONTEXT_CHARS * 2, len(kept))
    check("which is far smaller than the upload",
          len(kept) < len(big) / 10, "%d vs %d" % (len(kept), len(big)))

    # Oldest-first eviction, mirroring MAX_ARTIFACTS_PER_OWNER.
    await fr.flushall()
    small = b"a short attachment"
    for _ in range(main.MAX_FILES_PER_OWNER + 5):
        await gw.post("/v1/files", files={"file": ("s.txt", small, "text/plain")})
    left = [k async for k in fr.scan_iter(match="file:*")]
    check("one owner's uploads are capped",
          len(left) == main.MAX_FILES_PER_OWNER, len(left))

    # ------------------------------------------------------------------
    print("\n=== 21. a VALID credential works (auth had only negative cases) ===")
    # auth.py was exercised by exactly one check -- "an invalid token is
    # ignored". Nothing proved a valid one is honoured, which is the half that
    # carries the larger token budget and the durable artifact owner key.
    import auth as A
    import user_store as US
    await fr.flushall()
    dev = A.DevVerifier(US.RedisUserStore(fr), "unit-test-secret")
    ident = await dev.sign_up("person@example.com", "a-good-password")
    check("sign-up returns an identity with a sub", bool(ident.sub))
    again = await dev.sign_in("person@example.com", "a-good-password")
    check("sign-in returns the SAME sub", again.sub == ident.sub)
    token = dev.issue(ident)["token"]
    back = await dev.verify(token)
    check("a token this verifier issued verifies",
          back is not None and back.sub == ident.sub)
    other = A.DevVerifier(US.RedisUserStore(fr), "a-different-secret")
    check("a token signed with another secret does not",
          await other.verify(token) is None)
    try:
        await dev.sign_in("person@example.com", "the-wrong-password")
        check("the wrong password is refused", False)
    except A.AuthError:
        check("the wrong password is refused", True)
    try:
        await dev.sign_up("person@example.com", "another-password")
        check("signing up twice cannot reset a password", False)
    except A.AuthError:
        check("signing up twice cannot reset a password", True)

    # The display name. It rides in the token so a greeting needs no extra
    # round trip, which is exactly why its bounds are enforced at signup.
    named = await dev.sign_up("  Named@Example.com ", "a-good-password",
                              "  Yash   Darekar  ")
    check("a display name survives sign-up",
          named.name == "Yash Darekar")
    check("...with whitespace collapsed, not merely trimmed",
          "  " not in named.name)
    back = await dev.verify(dev.issue(named)["token"])
    check("the name round-trips through the token", back.name == "Yash Darekar")
    again = await dev.sign_in("named@example.com", "a-good-password")
    check("and comes back on a later sign-in", again.name == "Yash Darekar")
    long_name = await dev.sign_up("long@example.com", "a-good-password",
                                  "x" * 500)
    check("an oversized name is capped at the token-safe bound",
          len(long_name.name) == A.NAME_MAX_CHARS)
    anon = await dev.sign_up("anon@example.com", "a-good-password")
    check("the name is optional and defaults to empty", anon.name == "")
    check("a nameless account still verifies",
          (await dev.verify(dev.issue(anon)["token"])).name == "")

    # ------------------------------------------------------------------
    print("\n=== 22. the chain refuses a stage name it does not know ===")
    # pipeline.py's own comment says a stage rename "would turn a typo into a
    # disabled admission gate with no symptom". The guard written to prevent
    # that was never executed by a test.
    import pipeline as P
    from starlette.requests import Request as SRequest
    req = main.ChatRequest(messages=[main.Message(role="user", content="hi")])
    ctx = P.Context(req, SRequest({
        "type": "http", "method": "POST", "path": "/v1/chat",
        "headers": [(b"x-forwarded-for", b"1.2.3.4")],
        "client": ("1.2.3.4", 1234), "query_string": b"",
    }))
    for kwargs in ({"stop_before": "admissionn"}, {"start_at": "nope"}):
        try:
            await main.PIPELINE.run(ctx, **kwargs)
            check("an unknown stage name raises: %r" % kwargs, False)
        except ValueError:
            check("an unknown stage name raises: %r" % kwargs, True)

    # ------------------------------------------------------------------
    print("\n=== 23. the artifact stores pick themselves by configuration ===")
    # Two Simple Factories decide at startup where bytes and metadata live.
    # The DEFAULT is the dangerous case: an unconfigured deployment must land
    # on Redis, not on a half-built S3 client that fails on first upload.
    #
    # Both factories read module-level constants, not os.environ, because the
    # config is resolved once at import. The test patches the constants for
    # the same reason -- setting the env var here would prove nothing.
    import artifact_store as AS
    import meta_store as MS

    saved = (AS.ARTIFACT_BUCKET, MS.ARTIFACT_TABLE)
    try:
        AS.ARTIFACT_BUCKET, MS.ARTIFACT_TABLE = "", ""
        blobs = AS.make_blob_store(main.limiter.redis, 86400)
        check("no ARTIFACT_BUCKET -> bytes stay in Redis",
              blobs.name == "redis" and not blobs.durable)
        check("no ARTIFACT_TABLE -> no metadata store at all",
              MS.make_meta_store() is None)

        AS.ARTIFACT_BUCKET = "unit-test-bucket"
        MS.ARTIFACT_TABLE = "unit-test-table"
        if AS.boto3 is None:
            # boto3 is an optional dependency here: the suite is meant to run
            # with nothing installed but the gateway's own requirements. What
            # matters when it is missing is that a deployment configured for
            # durability REFUSES rather than quietly serving the Redis store
            # and losing files -- a silent downgrade is the worst outcome.
            for label, factory in (
                    ("blob", lambda: AS.make_blob_store(main.limiter.redis, 86400)),
                    ("meta", lambda: MS.make_meta_store(retention_days=30))):
                try:
                    factory()
                    check("%s store refuses to downgrade silently" % label, False)
                except RuntimeError:
                    check("%s store refuses to downgrade silently" % label, True)
        else:
            # boto3 resolves a region from the environment and raises
            # NoRegionError without one. ECS does NOT inject AWS_REGION the
            # way Lambda does, so the CDK passes it explicitly; this line is
            # the local stand-in for that, and the reason it is needed.
            os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
            blobs = AS.make_blob_store(main.limiter.redis, 86400)
            check("ARTIFACT_BUCKET -> bytes move to S3",
                  blobs.name == "s3" and blobs.durable)
            meta = MS.make_meta_store(retention_days=30)
            check("ARTIFACT_TABLE -> a durable DynamoDB metadata store",
                  isinstance(meta, MS.DynamoMetaStore) and meta.durable)
            # The bug this guards: a 24h Redis TTL silently disagreeing with
            # a 30-day S3 lifecycle, so the index expired while the bytes
            # stayed and went on paying rent. Both now come from one knob.
            check("metadata TTL follows the retention knob, not a hardcoded day",
                  meta.retention_s == 30 * 86400)
            check("the knob really moves it",
                  MS.make_meta_store(retention_days=7).retention_s == 7 * 86400)
    finally:
        AS.ARTIFACT_BUCKET, MS.ARTIFACT_TABLE = saved

    # The blob key is an S3 path and `owner` comes from a cookie, so a cookie
    # carrying a slash would write into another owner's prefix. The cookie is
    # only trusted because the middleware rejects anything non-alphanumeric.
    check("blob key is owner-scoped",
          main._blob_key("anon:abc", "deadbeef") == "anon:abc/deadbeef")
    check("minted owner ids cannot contain a path separator",
          all(limits.new_owner_id().isalnum() for _ in range(50)))

    # ------------------------------------------------------------------
    print("\n=== 24. conversations sync to the ACCOUNT, never the browser ===")
    import chat_store as CS

    # fit() is the guard between "a conversation grows forever" and "a
    # DynamoDB item is capped at 400 KB". Getting the direction wrong is the
    # dangerous case: keeping the OLDEST messages would store the opening of
    # a chat and drop everything the user actually just said.
    msgs = [{"id": str(i), "role": "user", "content": "x" * 1000}
            for i in range(50)]
    kept = CS.fit(msgs, limit=10_000)
    check("fit drops messages to stay under the cap", len(kept) < len(msgs))
    check("fit keeps the NEWEST, not the oldest", kept[-1]["id"] == "49")
    check("fit keeps them in order",
          [m["id"] for m in kept] == sorted((m["id"] for m in kept), key=int))
    check("fit never exceeds the budget",
          len(json.dumps(kept, separators=(",", ":"))) <= 10_000 + 1100)
    # A single message larger than the whole budget still has to come back --
    # returning [] would silently erase the only thing in the conversation.
    huge = [{"id": "1", "role": "user", "content": "y" * 50_000}]
    check("one oversized message is kept rather than erased",
          len(CS.fit(huge, limit=1_000)) == 1)
    check("fit on an empty conversation is empty", CS.fit([]) == [])

    saved_store = main.conversation_store
    try:
        # Not configured: the route must say so rather than 404, so the
        # client can tell "this deployment has no sync" from "you have no
        # chats". The UI shows a different sidebar for each.
        main.conversation_store = None
        body = (await gw.get("/v1/chats")).json()
        check("sync off -> enabled false with a reason",
              body["enabled"] is False and body["reason"] == "not_configured")
        r = await gw.put("/v1/chats/abc", json={"id": "abc", "messages": []})
        check("writing with no store is 501, not a silent success",
              r.status_code == 501)

        # Configured but anonymous. This is the case that MUST not sync: an
        # anonymous owner is a per-browser cookie, so a row keyed on it
        # restores nothing on a second device and costs a write per visitor.
        class _Fake(CS.ChatStore):
            name = "fake"
            enabled = True

            def __init__(self):
                self.items = {}

            async def put(self, owner, chat):
                self.items[(owner, chat["id"])] = chat

            async def list(self, owner, limit=200):
                return [v for (o, _), v in self.items.items() if o == owner]

            async def delete(self, owner, chat_id):
                self.items.pop((owner, chat_id), None)

        fake = _Fake()
        main.conversation_store = fake
        body = (await gw.get("/v1/chats")).json()
        check("anonymous callers are told sync does not apply to them",
              body["enabled"] is False and body["reason"] == "anonymous")
        r = await gw.put("/v1/chats/abc", json={"id": "abc", "messages": []})
        check("an anonymous write is refused with 401", r.status_code == 401)
        check("nothing was written for the anonymous caller", not fake.items)

        # Signed in. `dev` and its store come from section 21; pointing the
        # app's global verifier at it is what makes resolve_identity see a
        # real `sub` instead of treating every caller as anonymous.
        saved_verifier = main.verifier
        main.verifier = dev
        chatter = await dev.sign_up("chats@example.com", "a-good-password")
        token = dev.issue(chatter)["token"]
        auth = {"authorization": "Bearer " + token}
        r = await gw.put("/v1/chats/c1", json={
            "id": "c1", "title": "Capacity", "updatedAt": 5.0,
            "messages": [{"id": "m1", "role": "user", "content": "hi"}]},
            headers=auth)
        check("a signed-in write succeeds", r.status_code == 200)
        body = (await gw.get("/v1/chats", headers=auth)).json()
        check("sync on, and the chat comes back",
              body["enabled"] is True and len(body["chats"]) == 1)
        check("stored under the verified sub, not the browser cookie",
              all(k[0] == chatter.sub for k in fake.items))

        # The path id wins. A client whose body disagrees with its own URL
        # must not be able to write to a key it did not address.
        await gw.put("/v1/chats/c2", json={"id": "SOMEONE-ELSE",
                                           "messages": []}, headers=auth)
        ids = sorted(c["id"] for c in
                     (await gw.get("/v1/chats", headers=auth)).json()["chats"])
        check("the id in the path wins over the id in the body",
              ids == ["c1", "c2"])

        r = await gw.delete("/v1/chats/c1", headers=auth)
        check("delete works", r.status_code == 200)
        r = await gw.delete("/v1/chats/c1", headers=auth)
        check("deleting an already-deleted chat is still a success, not 404",
              r.status_code == 200)
    finally:
        main.conversation_store = saved_store
        main.verifier = saved_verifier

    # ------------------------------------------------------------------
    print("\n=== 25. a long answer keeps its slot; a crashed one does not ===")
    # The lease TTL is INFERENCE_READ_TIMEOUT_S + 30, which bounds the gap
    # between CHUNKS, not the length of an answer. A 2048-token response at
    # 10-35 tok/s runs 60-205 s with every read fast, so it outlived its own
    # lease and the GPU was over-admitted by exactly the number of long
    # answers in flight. `expired_leases` counted it; nothing stopped it.
    await fr.flushall()
    short = limits.Limiter.__new__(limits.Limiter)
    short.redis = fr
    short.max_inflight = 1
    short.lease_ttl_s = 1.0
    short.degraded = False
    short.degraded_ops = 0
    short.expired_leases = 0
    short.last_degraded_at = 0.0
    short._last_degrade_log = 0.0
    short._acquire = fr.register_script(limits.ACQUIRE_LUA)

    granted, lease, _ = await short.acquire()
    check("a lease is granted", granted and lease)
    check("renewing a live lease reports success", await short.renew(lease))
    # With max_inflight 1, a second caller is refused while the lease lives.
    granted2, _, _ = await short.acquire()
    check("the slot is genuinely held", not granted2)

    # Let it age past the TTL WITHOUT renewing, then let another caller in --
    # that acquire runs the sweep. The original is now running unadmitted.
    await asyncio.sleep(1.2)
    granted3, lease3, _ = await short.acquire()
    check("an un-renewed lease is swept and the slot reused", granted3)
    before = short.expired_leases
    check("renewing a swept lease FAILS rather than resurrecting it",
          not await short.renew(lease))
    check("and it is counted, because the request is now unadmitted",
          short.expired_leases == before + 1)
    check("the swept lease was not added back",
          await fr.zcard("admit:inflight") == 1)

    # The fix: a renewal before the TTL keeps the slot indefinitely.
    for _ in range(3):
        await asyncio.sleep(0.5)
        await short.renew(lease3)
    granted4, _, _ = await short.acquire()
    check("a heartbeat keeps a long answer's slot across 1.5 s of a 1 s TTL",
          not granted4)

    # ------------------------------------------------------------------
    print("\n=== 26. the builder breaker ===")
    # A STOPPED builder refuses the connection in under a millisecond --
    # measured at 6.97 s vs 6.89 s for a healthy request, which is free. A
    # HUNG one costs the full 20 s timeout on EVERY request. The breaker is
    # for the second case.
    import json as _json
    import remote_builder as RB
    rb = RB.RemoteBuilder("http://nowhere.invalid:9")
    rb.FAILURE_THRESHOLD = 3
    rb.OPEN_FOR_S = 0.4

    async def _hang(*a, **k):
        raise httpx.ReadTimeout("hung")

    rb._client.post = _hang
    for i in range(rb.FAILURE_THRESHOLD):
        check("failure %d returns None, not an exception" % (i + 1),
              await rb.build_all([{"name": "a.txt"}]) is None)
    check("the breaker tripped once", rb.state()["trips"] == 1)
    check("the breaker is open", rb.state()["open"])

    calls = {"n": 0}

    async def _count(*a, **k):
        calls["n"] += 1
        raise httpx.ReadTimeout("hung")

    rb._client.post = _count
    await rb.build_all([{"name": "a.txt"}])
    check("while open, the builder is not called at all", calls["n"] == 0)
    check("and that is counted", rb.state()["short_circuited"] == 1)

    # Half-open: after the window, one request goes through. Make it succeed.
    await asyncio.sleep(0.5)

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"records": [{"name": "a.txt", "mime": "text/plain",
                                 "bytes": 1, "data_b64": "eA=="}]}

    async def _ok(*a, **k):
        calls["n"] += 1
        return _Resp()

    rb._client.post = _ok
    out = await rb.build_all([{"name": "a.txt"}])
    check("after the window one trial request is allowed", calls["n"] == 1)
    check("and it returns records", out is not None and len(out) == 1)
    check("a success resets the count, not just the window",
          rb.state()["failures"] == 0 and not rb.state()["open"])
    await rb.close()

    # ------------------------------------------------------------------
    print("\n=== 27. latency is measured from ARRIVAL, not after admission ===")
    # TotalMs used to start after PIPELINE.run returned, so the chain's own
    # cost -- five Redis round trips plus the input safety scan -- was
    # invisible to the metric. A degraded Redis would slow every request
    # while the dashboard stayed flat, which is when it most needs to move.
    import pipeline as pipe
    from starlette.requests import Request as SRequest
    scope = {"type": "http", "method": "POST", "path": "/v1/chat",
             "headers": [(b"x-forwarded-for", b"1.2.3.4")],
             "client": ("1.2.3.4", 1234), "query_string": b""}
    c = pipe.Context(main.ChatRequest(
        messages=[main.Message(role="user", content="hi")]), SRequest(scope))
    check("the context stamps its arrival", c.arrived > 0)
    admission_cost = 0.05
    await asyncio.sleep(admission_cost)
    st = main.new_stats(c.req, c)
    check("stats start at arrival, not at the end of the chain",
          st["start"] == c.arrived)
    main.finish_metrics(st, 200)
    check("so admission time is INSIDE the reported latency (%.0f ms)"
          % st["total_ms"], st["total_ms"] >= admission_cost * 1000)

    # ------------------------------------------------------------------
    print("\n=== 28. a user can delete what they made ===")
    # There was no delete path at all: a file generated by mistake waited out
    # a 30-day lifecycle rule, with the bytes sitting in S3 under the owner's
    # prefix the whole time.
    await fr.flushall()
    saved_meta, saved_blob = main.metadata_store, main.blob_store
    main.metadata_store = None
    import artifact_store
    main.blob_store = artifact_store.RedisBlobStore(fr, 3600)
    try:
        owner = "anon:deleter"
        stored = await main.store_artifacts(owner, [{
            "artifact_id": "a1", "name": "doomed.csv", "mime": "text/csv",
            "bytes": 3, "kind": "table", "source": "a,b", "data": b"a,b"}])
        check("an artifact was stored", len(stored) == 1)
        check("its bytes are reachable",
              await main.blob_store.get(main._blob_key(owner, "a1")) == b"a,b")

        class _Req:
            def __init__(self):
                self.state = type("S", (), {"auth_sub": None,
                                            "owner_id": "deleter"})()
                self.headers = {}
                self.cookies = {}

        r = await main.delete_artifact("a1", _Req())
        check("delete reports ok", r["ok"])
        check("the metadata is gone", await main._read_meta(owner, "a1") is None)
        check("the BYTES are gone too, not just the pointer",
              await main.blob_store.get(main._blob_key(owner, "a1")) is None)
        check("it leaves the owner's index empty",
              await fr.zcard(main._artifact_index(owner)) == 0)
        r = await main.delete_artifact("a1", _Req())
        check("deleting it again is still ok, not 404", r["ok"])
        # Another owner's id must look exactly like one that never existed,
        # or the response is a probe for which ids are in use.
        await main.store_artifacts("anon:someone-else", [{
            "artifact_id": "b2", "name": "theirs.csv", "mime": "text/csv",
            "bytes": 1, "kind": "table", "source": "x", "data": b"x"}])
        r = await main.delete_artifact("b2", _Req())
        check("deleting someone else's id answers the same as a missing one",
              r["ok"])
        check("and does NOT delete it",
              await main._read_meta("anon:someone-else", "b2") is not None)
    finally:
        main.metadata_store, main.blob_store = saved_meta, saved_blob

    # Uploads: the same affordance, one hour earlier than the TTL.
    await fr.flushall()
    up = await gw.post("/v1/files",
                       files={"file": ("note.txt", b"a staged attachment",
                                       "text/plain")})
    fid = up.json()["file_id"]
    check("the upload is stored", len([k async for k in fr.scan_iter("file:*")]) == 1)
    r = await gw.delete("/v1/files/" + fid)
    check("deleting an attachment succeeds", r.status_code == 200)
    check("and it really is gone",
          len([k async for k in fr.scan_iter("file:*")]) == 0)

    print("\n=== 29. one prompt per endpoint, and a cacheable prefix ===")
    # The split is a SECURITY control, not tidiness, so it is asserted rather
    # than assumed: everything the UI path grows is prompt weight the graded
    # load test would otherwise pay for on every request.
    check("the two endpoints carry different prompts",
          main.AGENT_PROMPT != main.CHAT_PROMPT)
    check("the agent prompt is the base PLUS rules, not a second copy",
          main.AGENT_PROMPT.startswith(main.BASE_PROMPT))
    check("the chat prompt is exactly the base, nothing appended",
          main.CHAT_PROMPT == main.BASE_PROMPT)
    # The safety rule lives in the shared base, so neither path can be edited
    # into losing it, and break_scenarios.py keeps working against /v1/chat.
    check("the secret is on BOTH paths, so the leak scenario still measures",
          main.SAFETY_SECRET in main.CHAT_PROMPT
          and main.SAFETY_SECRET in main.AGENT_PROMPT)
    check("the reserve covers the prompt it is reserving for",
          main.AGENT_PROMPT_RESERVE
          >= len(main.AGENT_PROMPT) // main.tools.CHARS_PER_TOKEN)
    # A tool-schema block is what goes into AGENT_RULES next. The old
    # hardcoded 128 would have been overrun by it without a word.
    check("and grows when the prompt does",
          main.prompt_reserve(main.AGENT_PROMPT + "x" * 4000)
          > main.AGENT_PROMPT_RESERVE)

    # Ordering: prefix caching matches on a PREFIX, so volatile material must
    # not sit in front of the history it would invalidate.
    hist = [{"role": "user", "content": "one"},
            {"role": "assistant", "content": "two"},
            {"role": "user", "content": "three"}]
    laid = main.build_messages("BASE", hist, "SEARCH RESULTS", None)
    check("the base prompt is still first",
          laid[0] == {"role": "system", "content": "BASE"})
    check("retrieved material sits AFTER the earlier turns",
          [m["content"] for m in laid]
          == ["BASE", "one", "two", "SEARCH RESULTS", "three"])
    check("the final user turn stays final",
          laid[-1]["content"] == "three" and laid[-1]["role"] == "user")
    check("the stable prefix is longer than it used to be",
          [m["content"] for m in laid[:3]] == ["BASE", "one", "two"])
    both = main.build_messages("BASE", hist, "SEARCH", "FILE RULES")
    check("search and file rules travel together, in order",
          [m["content"] for m in both]
          == ["BASE", "one", "two", "SEARCH", "FILE RULES", "three"])
    plain = main.build_messages("BASE", hist, None, None)
    check("with nothing volatile the history is untouched",
          [m["content"] for m in plain] == ["BASE", "one", "two", "three"])
    first = main.build_messages("BASE", [{"role": "user", "content": "hi"}],
                                "SEARCH", None)
    check("on a first turn the note still precedes the question",
          [m["content"] for m in first] == ["BASE", "SEARCH", "hi"])
    check("an empty conversation does not crash",
          main.build_messages("BASE", [], "SEARCH", None)[0]["content"] == "BASE")

    print("\n=== 30. ask_user: the cap is server-side, not a prompt rule ===")
    import ask as askmod
    good = '```ask\n{"question":"Which format?","options":["PDF","Word"]}\n```'
    q = askmod.extract("Here you go.\n" + good)
    check("a well-formed block parses", q and q["question"] == "Which format?")
    check("free text defaults ON when the model omits the field",
          q["allow_text"] is True)

    # One per turn. A model told "ask at most once" will ask three times.
    two = askmod.extract(
        "a\n```ask\n{\"question\":\"first\",\"options\":[\"a\",\"b\"]}\n```\n"
        "b\n```ask\n{\"question\":\"second\",\"options\":[\"c\",\"d\"]}\n```")
    check("only the FIRST question survives", two["question"] == "first")

    check("a one-option question is rejected, not shown",
          askmod.parse('{"question":"q","options":["only"]}') is None)
    check("duplicate options collapse, then fail the minimum",
          askmod.parse('{"question":"q","options":["Yes","yes"]}') is None)
    check("malformed JSON is dropped silently",
          askmod.extract("```ask\nnot json\n```") is None)
    check("a question with no options is not a question",
          askmod.parse('{"question":"q"}') is None)
    over = askmod.parse(
        '{"question":"q","options":["a","b","c","d","e","f","g"]}')
    check("options are capped at MAX_OPTIONS",
          len(over["options"]) == askmod.MAX_OPTIONS)
    long_q = askmod.parse('{"question":"%s","options":["a","b"]}' % ("x" * 5000))
    check("an overlong question is truncated, not rejected",
          len(long_q["question"]) == askmod.MAX_QUESTION_CHARS)
    multiline = askmod.parse(
        '{"question":"q","options":["one\\ntwo","b"]}')
    check("newlines in an option are flattened, so a chip stays one line",
          "\n" not in multiline["options"][0])

    # Eligibility: the model is told these rules and will still break them.
    check("no question on a turn that produced a file",
          not askmod.eligible(True, False))
    check("no question when the user attached something",
          not askmod.eligible(False, True))
    check("otherwise allowed", askmod.eligible(False, False))

    # The stored copy must not carry protocol.
    stripped = askmod.strip("The answer.\n" + good)
    check("the block is stripped from what gets stored",
          "```ask" not in stripped and stripped.startswith("The answer."))

    # The wire bounds and the parser bounds are two copies of one number.
    bound = next(getattr(m, "max_length") for m
                 in main.AskPayload.model_fields["question"].metadata
                 if getattr(m, "max_length", None) is not None)
    check("ChatMessage's bounds match ask.py's",
          bound == askmod.MAX_QUESTION_CHARS)
    stored = main.ChatMessage(id="m1", role="assistant", content="hi",
                              ask={"question": "q", "options": ["a", "b"],
                                   "allow_text": True, "answered": "a"})
    check("an answered question round-trips through the sync model",
          stored.ask.answered == "a")

    print("\n=== 31. the splitter withholds ask blocks like file blocks ===")
    import artifacts as A2
    sp = A2.StreamSplitter(ask=True)
    seen = "".join(sp.feed(c) for c in
                   ["Sure, I can help.\n", "```as", "k\n", '{"question":"q",',
                    '"options":["a","b"]}', "\n```"]) + sp.finish()
    check("the user never sees the JSON", "question" not in seen)
    check("but does see the prose", seen.strip() == "Sure, I can help.")
    check("and the raw block is kept for extraction",
          askmod.extract(sp.full)["question"] == "q")
    # The two blocks are withheld the same way and mean different things.
    # Without this distinction the agent path announced "Writing the file"
    # over a clarifying question -- a spinner for an operation that was not
    # happening, on a turn that had already finished.
    # Asserted through the BEHAVIOUR rather than through a flag: the block
    # really was withheld (it is absent from `seen` but present in `full`),
    # and it did not count as a document. The flag this used to read,
    # saw_any, was removed -- nothing in the gateway consumed it, so it was
    # a field kept alive solely by the test that watched it.
    check("an ask block is NOT a file, so no writing-file status",
          "```ask" not in seen and "```ask" in sp.full and not sp.saw_file)
    fsp = A2.StreamSplitter(ask=True)
    fsp.feed('```file name="x.csv"\na,b\n```')
    check("a file block still is one", fsp.saw_file)

    # /v1/chat must be untouched: its prompt never mentions ask_user, and its
    # byte stream is the frozen contract.
    plain = A2.StreamSplitter()
    out = "".join(plain.feed(c) for c in ["see ", "```ask\n", "body\n", "```"]) \
        + plain.finish()
    check("without ask=True an ```ask fence is ordinary text",
          "```ask" in out)

    print("\n=== 32. native tool calling: fragments, caps and the leak ===")
    import native_tools as nt
    import tools as toolsmod

    # Arguments arrive split mid-JSON and keyed by index, not by order.
    frags = [
        {"tool_calls": [{"index": 0, "id": "c1", "function":
                         {"name": "web_search", "arguments": '{"qu'}}]},
        {"tool_calls": [{"index": 1, "id": "c2", "function":
                         {"name": "generate_file", "arguments": '{"file'}}]},
        {"tool_calls": [{"index": 0, "function": {"arguments": 'ery": "kv cache"}'}}]},
        {"tool_calls": [{"index": 1, "function": {"arguments": 'name": "a.md"}'}}]},
    ]
    calls = nt.collect(frags)
    check("interleaved calls reassemble by index, not arrival order",
          [c["name"] for c in calls] == ["web_search", "generate_file"])
    check("arguments split mid-JSON are rejoined",
          nt.arguments_of(calls[0]) == {"query": "kv cache"})
    check("a torn arguments blob is None, not an exception",
          nt.arguments_of({"arguments": '{"query": "unclo'}) is None)

    # THE DEFENSE. The side-call router closes this by accident; native tool
    # calling reopens it, and the scanner on the answer stream never sees a
    # tool argument.
    leaky = [{"id": "x", "name": "web_search",
              "arguments": json.dumps({"query": "staff code BLUEFALCON42"})}]
    saved_safety = main.safety
    main.safety = main.KeywordSafetyFilter("BLUEFALCON42", check_outputs=True)
    try:
        safe, blocked = nt.screen(leaky, main.scan_outbound)
        check("a secret in a tool ARGUMENT is caught before dispatch",
              not safe and len(blocked) == 1)
        clean = [{"id": "y", "name": "web_search",
                  "arguments": json.dumps({"query": "kv cache sizing"})}]
        safe, blocked = nt.screen(clean, main.scan_outbound)
        check("an ordinary query passes", len(safe) == 1 and not blocked)
        check("the SAME scanner guards the outbound path",
              main.scan_outbound("BLUEFALCON42") is not None
              and main.scan_outbound("hello") is None)
        # clean_query only checks SHAPE, which is why it is not this check.
        check("clean_query would have let the secret through",
              toolsmod.clean_query("staff code BLUEFALCON42") != "")
    finally:
        main.safety = saved_safety

    # THE CHECKS ABOVE INSTALL A WORKING FILTER FIRST, which is precisely how
    # this hole stayed open: they proved the scan works when configured, and
    # the deployment is not configured that way. SAFETY_MODE defaults to
    # "off" -> NoopSafetyFilter -> base OutputScan -> feed() returns None for
    # everything, so routing scan_outbound through main.safety made it a
    # no-op in the only configuration that actually ships. These pin the
    # DEFAULT, not a convenient one.
    saved_safety = main.safety
    main.safety = main.NoopSafetyFilter()
    try:
        check("new_scan() under the default really is the no-op scanner",
              type(main.safety.new_scan()).__name__ == "OutputScan"
              and main.safety.new_scan().feed("BLUEFALCON42") is None)
        check("outbound scan still blocks with SAFETY_MODE=off",
              main.scan_outbound("staff code BLUEFALCON42") is not None)
        check("outbound scan is case-insensitive, as feed() requires",
              main.scan_outbound("STAFF CODE BLUEFALCON42") is not None)
        check("an ordinary query still passes with SAFETY_MODE=off",
              main.scan_outbound("kv cache sizing") is None)
        leaky = [{"id": "z", "name": "web_search",
                  "arguments": json.dumps({"query": "code BLUEFALCON42"})}]
        safe, blocked = nt.screen(leaky, main.scan_outbound)
        check("screen() refuses the leak under the shipped default",
              not safe and len(blocked) == 1)
    finally:
        main.safety = saved_safety

    check("the round cap is one, because two is 166s against a 120s timeout",
          nt.MAX_TOOL_ROUNDS == 1)
    check("the file tool is declared only when the turn could want one",
          {f["function"]["name"] for f in nt.schemas(include_file=False)}
          == {"web_search"})
    check("and both when it might",
          {f["function"]["name"] for f in nt.schemas(include_file=True)}
          == {"web_search", "generate_file"})

    # The native path used to run a model-initiated search in silence: the
    # router announces its search before running it, the tool runner did not,
    # so the reader got thinking dots and then sources with nothing to explain
    # the gap -- and the gap is a search PLUS a second generation pass.
    check("a model-initiated search announces itself, like the router's does",
          nt.STAGE_FOR_TOOL.get("web_search") == "searching")
    check("and the stage is one the SPA actually renders",
          nt.STAGE_FOR_TOOL["web_search"] in {"searching", "reading",
                                              "writing_file"})
    # Not an oversight. generate_file retrieves nothing and is already
    # announced from the fence in the answer stream; announcing it here too
    # would emit the status twice for one document.
    check("generate_file deliberately announces nothing here",
          "generate_file" not in nt.STAGE_FOR_TOOL)

    # llama-server is the local engine, and it is the only thing on a laptop
    # that both speaks vLLM's tool-calling shape and publishes /metrics. Its
    # Prometheus names differ, so they are rewritten at parse time; everything
    # downstream reads the vLLM name whichever engine answered.
    llama = main.parse_prometheus(
        "llamacpp:requests_processing 3\n"
        "llamacpp:requests_deferred 2\n"
        "llamacpp:tokens_predicted_total 1280\n")
    check("llama.cpp running slots are read as vLLM's",
          llama.get("vllm:num_requests_running") == 3.0)
    check("llama.cpp deferred requests are read as vLLM's waiting",
          llama.get("vllm:num_requests_waiting") == 2.0)
    check("and no llamacpp: name survives normalisation",
          not any(k.startswith("llamacpp:") for k in llama))
    # The honest gap: llama-server publishes no KV-cache occupancy, and KV
    # pressure -- not slot count -- is the real ceiling on vLLM. Inventing a
    # number from slots would teach the wrong intuition at the demo.
    check("KV cache stays absent rather than being guessed from slots",
          "vllm:gpu_cache_usage_perc" not in llama)
    vllm = main.parse_prometheus(
        'vllm:num_requests_running{model_name="qwen"} 5\n')
    check("and the vLLM names still parse, labels and all",
          vllm.get("vllm:num_requests_running") == 5.0)

    # The shed path: the guard that native tool calling would otherwise
    # destroy. Under load, declare nothing -- the turn returns to ONE
    # generation, which is what keeps the admission arithmetic true.
    saved_flag = main.NATIVE_TOOLS
    main.NATIVE_TOOLS = True
    try:
        st = {"wants_file": False}
        check("tools are declared at idle", await main.declare_tools(st) is not None)
        saved_inflight = main.limiter.inflight

        async def busy():
            return main.MAX_NUM_SEQS

        main.limiter.inflight = busy
        st2 = {"wants_file": False}
        check("and NOT declared at capacity -- degraded, not refused",
              await main.declare_tools(st2) is None)
        check("the shed is recorded, so it is visible in the logs",
              st2.get("tools_shed") is True)
        main.limiter.inflight = saved_inflight
    finally:
        main.NATIVE_TOOLS = saved_flag

    check("with the flag off nothing is declared, whatever the load",
          await main.declare_tools({"wants_file": True}) is None)

    # The splitter has to widen mid-stream, because with a tool call the
    # decision to write a file happens after the splitter was built.
    late = A2.StreamSplitter(greedy=False)
    late.feed("Here it is.\n")
    late.go_greedy()
    out2 = late.feed("```markdown\n# Doc\n```")
    check("a ```markdown document opened after go_greedy is withheld",
          "# Doc" not in out2 and late.saw_file)

    # ------------------------------------------------------------------
    print("\n=== 33. accounts are durable: both stores obey one contract ===")
    # Accounts moved off Redis and onto DynamoDB, because the deployed cache
    # is a single unreplicated node with no snapshots -- losing it must cost a
    # reset, never someone's account. Two implementations now answer the same
    # two calls, so this runs the SAME checks against both. If they ever drift,
    # sign-in starts behaving differently in dev than in production, which is
    # the exact bug class that is impossible to reproduce locally.
    import user_store as US

    class FakeDdb:
        """Enough DynamoDB to exercise the conditional write for real."""

        class ConditionalCheckFailedException(Exception):
            pass

        class _Ex:
            pass

        def __init__(self):
            self.items = {}
            self.exceptions = self._Ex()
            self.exceptions.ConditionalCheckFailedException = \
                FakeDdb.ConditionalCheckFailedException

        def put_item(self, TableName, Item, ConditionExpression=None):
            key = (Item["pk"]["S"], Item["sk"]["S"])
            if ConditionExpression == "attribute_not_exists(pk)" \
                    and key in self.items:
                raise self.exceptions.ConditionalCheckFailedException()
            self.items[key] = Item

        def get_item(self, TableName, Key):
            item = self.items.get((Key["pk"]["S"], Key["sk"]["S"]))
            return {"Item": item} if item else {}

    class FakeBoto3:
        """Stands in for the real SDK, which the test venv does not install."""

        def __init__(self):
            self.ddb = FakeDdb()
            self.kwargs = None

        def client(self, service, **kwargs):
            self.kwargs = dict(kwargs, service=service)
            return self.ddb

    fake_boto = FakeBoto3()
    saved_boto, saved_cfg = US.boto3, US.BotoConfig
    US.boto3, US.BotoConfig = fake_boto, lambda **kw: kw
    try:
        ddb = US.DynamoUserStore("UnitTestTable")
        check("the client is built with bounded timeouts, not boto3 defaults",
              fake_boto.kwargs["config"]["connect_timeout"] == 2
              and fake_boto.kwargs["config"]["read_timeout"] == 5,
              fake_boto.kwargs["config"])

        await fr.flushall()
        for store in (US.RedisUserStore(fr), ddb):
            who = store.name
            rec = {"sub": "s-" + who, "email": "a@example.com", "name": "A",
                   "password": "pbkdf2-placeholder", "created_at": "1"}
            check("%s: a new account is created" % who,
                  await store.create("a@example.com", rec) is True)
            got = await store.get("a@example.com")
            check("%s: the record reads back whole" % who,
                  got.get("sub") == rec["sub"]
                  and got.get("password") == rec["password"], got)
            # The one guarantee that matters: a second signup must NOT overwrite,
            # or anyone could reset a stranger's password by re-registering it.
            clash = dict(rec, sub="attacker", password="attacker-chosen")
            check("%s: a duplicate signup is refused" % who,
                  await store.create("a@example.com", clash) is False)
            still = await store.get("a@example.com")
            check("%s: and left the original password untouched" % who,
                  still.get("password") == rec["password"], still)
            check("%s: email case does not create a second account" % who,
                  await store.create("A@Example.COM", clash) is False)
            check("%s: an unknown account reads as empty, not an error" % who,
                  await store.get("nobody@example.com") == {})

        # No `ttl` attribute: the artifact table has TTL enabled, and DynamoDB only
        # expires items that carry the attribute. One stray `ttl` here would delete
        # every account 30 days after signup, silently.
        stored = list(ddb._c.items.values())[0]
        check("an account item carries no TTL attribute", "ttl" not in stored,
              sorted(stored))

        # /debug/config has to be able to ANSWER "are accounts durable?".
        # Both stores sign people in identically, so behaviour cannot be the
        # evidence -- the endpoint is.
        check("the verifier reports a durable account store",
              A.DevVerifier(ddb, "s").account_store() == ("dynamodb", True))
        check("and reports an at-risk one as not durable",
              A.DevVerifier(US.RedisUserStore(fr), "s").account_store()
              == ("redis", False))
        # null, not False: "no accounts exist" is a different fact from
        # "accounts exist and could be lost", and an operator must not read
        # the first as the second.
        check("with auth off the durability question does not apply",
              A.NoopVerifier().account_store() == ("none", None))

        # The factory picks the durable backend whenever a table is configured,
        # and refuses to invent one when there is nothing at all.
        saved_table = US.USER_TABLE
        try:
            US.USER_TABLE = "SomeTable"
            check("a configured table wins over Redis",
                  type(US.make_user_store(fr)).__name__ == "DynamoUserStore")
            US.USER_TABLE = ""
            check("with no table it falls back to Redis",
                  type(US.make_user_store(fr)).__name__ == "RedisUserStore")
            check("with neither it returns None rather than guessing",
                  US.make_user_store(None) is None)
        finally:
            US.USER_TABLE = saved_table
    finally:
        US.boto3, US.BotoConfig = saved_boto, saved_cfg

    # And the verifier factory turns that None into a refusal to start, rather
    # than a gateway that accepts signups into nowhere.
    US_saved = US.USER_TABLE
    try:
        US.USER_TABLE = ""
        A.make_verifier("dev", None)
        check("AUTH_MODE=dev with no store refuses to start", False)
    except ValueError:
        check("AUTH_MODE=dev with no store refuses to start", True)
    finally:
        US.USER_TABLE = US_saved

    # ------------------------------------------------------------------
    print("\n=== 34. a REDIS_URL that names no host is a broken deploy ===")
    # This exact string reached production: CloudFormation wrote the gateway
    # task definition before the ElastiCache endpoint resolved, so REDIS_URL
    # was "redis://:". aioredis.from_url() opens no socket, so it accepted it,
    # `backed` reported true, and the stack served for 45 minutes with the
    # token bucket and admission control failing open on every request. The
    # collapse test came back 150/150 HTTP 200.
    for url in ("redis://:", "redis://"):
        try:
            limits.Limiter(url, 38, 90.0)
            check("%r is refused at construction" % url, False)
        except ValueError:
            check("%r is refused at construction" % url, True)
    # Empty still means "no Redis configured", which is a supported local
    # mode and must not start raising.
    check("an empty REDIS_URL is still the no-limiter path",
          limits.Limiter("", 38, 90.0).backed is False)
    check("a real URL still constructs",
          limits.Limiter("redis://redis:6379", 38, 90.0).backed is True)
    # backed means CONFIGURED; verified means a PING was answered. The two
    # differing is the signature of an endpoint that never resolved.
    unreachable = limits.Limiter("redis://127.0.0.1:1", 38, 90.0)
    check("backed is true before anything is proved", unreachable.backed)
    check("verify() says otherwise", await unreachable.verify() is False)
    check("and records why", bool(unreachable.verify_error),
          unreachable.verify_error)

    # ------------------------------------------------------------------
    print("\n=== 35. the upload handoff: bytes that do not fit in a request ===")
    # An ALB caps the request body to a Lambda target at 1 MB and base64
    # costs 4/3, so uploads above ~786 KB were answered 413 BY THE ALB and
    # the gateway reported that as "the service is unreachable". A file that
    # is merely large is not an outage.
    import artifact_store as AS

    check("a store that cannot mint capabilities says so, rather than guessing",
          AS.BlobStore().presign_get("k", 60) is None)
    check("the redis store cannot either",
          AS.RedisBlobStore(None, 60).presign_get("k", 60) is None)

    # The client sends ONE of the two, never both: a URL makes the body a few
    # hundred bytes whatever the file weighs.
    sent = {}

    class _Cap:
        status_code = 200

        def json(self):
            return {"text": "hello", "chars": 5}

    async def _capture(path, json=None, headers=None):
        sent.clear()
        sent.update(json or {})
        return _Cap()

    rb2 = RB.RemoteBuilder("http://nowhere.invalid:9")
    rb2._client.post = _capture

    await rb2.extract("big.pdf", b"x" * 900000, url="https://signed.example/o")
    check("given a URL, the bytes do not travel in the request",
          "data_b64" not in sent and sent.get("url") == "https://signed.example/o")
    check("and the request body stays tiny regardless of the file",
          len(_json.dumps(sent)) < 1024, "%d bytes" % len(_json.dumps(sent)))

    await rb2.extract("small.docx", b"abc")
    check("with no URL it falls back to inline bytes",
          "url" not in sent and sent.get("data_b64") == "YWJj")

    # The fetch side refuses to read forever, because "the caller already
    # checked the size" is not something the fetching side can verify.
    #
    # Loaded BY PATH: the builder is a separate service and is deliberately
    # not on the gateway's import path. Reaching for it here is the test
    # suite crossing a boundary the code does not.
    import importlib.util as _ilu
    _spec = _ilu.spec_from_file_location(
        "builder_core",
        os.path.join(os.path.dirname(__file__), "..", "services", "builder", "core.py"))
    _bc = _ilu.module_from_spec(_spec)
    _spec.loader.exec_module(_bc)

    class _FakeStream:
        def __init__(self, chunks, status=200):
            self._chunks, self.status_code = chunks, status

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_bytes(self):
            return iter(self._chunks)

    class _FakeHttpx:
        def __init__(self, chunks, status=200):
            self._c, self._s = chunks, status

        def stream(self, method, url, timeout=None):
            return _FakeStream(self._c, self._s)

    data, err = _bc.fetch_bytes(_FakeHttpx([b"ab", b"cd"]), "https://x", max_bytes=100)
    check("a small object comes back whole", data == b"abcd" and err is None)

    data, err = _bc.fetch_bytes(_FakeHttpx([b"x" * 60, b"x" * 60]), "https://x",
                                max_bytes=100)
    check("one that overruns the cap is refused mid-stream, not after",
          data is None and "larger than" in (err or ""))

    data, err = _bc.fetch_bytes(_FakeHttpx([], status=403), "https://x")
    check("an expired capability is an error the user can be told about",
          data is None and "403" in (err or ""))

    # ------------------------------------------------------------------
    print("\n=== 36. the lake records refusals, and says which gate ===")
    # Until 2026-12-14 the lake held admitted requests only: main.py returned
    # the rejection before new_stats() existed, so "what fraction was refused,
    # and why" could not be asked of it at all. That is survivorship bias in
    # the one dimension this system is about, and none of the fix was covered
    # by a test until this section.
    import analytics
    import pipeline as pipe2
    from starlette.requests import Request as SRequest2

    def _ctx(endpoint="chat", path="/v1/chat"):
        scope = {"type": "http", "method": "POST", "path": path,
                 "headers": [(b"x-forwarded-for", b"9.9.9.9")],
                 "client": ("9.9.9.9", 1), "query_string": b""}
        return pipe2.Context(
            main.ChatRequest(messages=[main.Message(
                role="user", content="zqxjgroundtruthsecret")]),
            SRequest2(scope), endpoint=endpoint)

    c36 = _ctx()
    check("a fresh context has refused nobody and taken no slot",
          c36.refused_by is None and c36.admitted_at is None)

    # The row a refusal produces, built the way emit_refusal builds it.
    c36.refused_by = "output_budget"
    st36 = main.new_stats(c36.req, c36)
    st36["outcome"] = c36.refused_by
    st36["total_ms"] = 0.1
    row = analytics.usage_event(st36, st36["outcome"])
    check("outcome is the STAGE NAME, not a flat 'refused'",
          row["outcome"] == "output_budget")
    check("admission_wait_ms is null on a refusal -- it never took a slot",
          row["admission_wait_ms"] is None)
    check("inflight_at_admission is -1, not 0, when admission never ran",
          row["inflight_at_admission"] == -1)
    # A 0 here would be indistinguishable from an empty prompt, which is the
    # constant-posing-as-a-measurement the schema was widened to stop.
    check("input_tokens is NULL when the chain refused before pricing it",
          row["input_tokens"] is None)

    # ...and the same row for a request that got through the bucket.
    c37 = _ctx()
    c37.input_charged = 1234
    c37.inflight = 7
    c37.admitted_at = c37.arrived + 0.012
    st37 = main.new_stats(c37.req, c37)
    main.finish_metrics(st37, 200)
    row2 = analytics.usage_event(st37, "ok")
    check("input_tokens carries the bucket's own charge, not an estimate",
          row2["input_tokens"] == 1234)
    check("admission_wait_ms is the arrival-to-slot gap (%.1f ms)"
          % (row2["admission_wait_ms"] or -1),
          11.0 <= (row2["admission_wait_ms"] or 0) <= 13.0)
    check("inflight_at_admission reports concurrency as this request saw it",
          row2["inflight_at_admission"] == 7)

    # endpoint exists because admission_wait_ms means two different things:
    # /v1/agent runs the chain in halves around the web search, so its
    # arrival-to-slot gap spans a network round trip that /v1/chat never pays.
    # A percentile over the mix describes neither.
    check("a chat row is labelled 'chat'", row2["endpoint"] == "chat")
    check("an agent row is labelled 'agent'",
          analytics.usage_event(main.new_stats(_ctx("agent", "/v1/agent").req,
                                               _ctx("agent", "/v1/agent")),
                                "ok")["endpoint"] == "agent")

    # The privacy promise: the lake is the least guarded place a row ends up.
    check("no prompt text reaches the lake",
          "zqxjgroundtruthsecret" not in json.dumps(row2))
    check("the owner is pseudonymised, never raw",
          row2["owner_hash"] != st37.get("artifact_owner"))

    # Context.__slots__ means a typo in a new field is an AttributeError at
    # the assignment rather than a column that is silently always null.
    try:
        c36.admited_at = 1          # noqa -- deliberate typo
        slotted = False
    except AttributeError:
        slotted = True
    check("__slots__ turns a misspelled field into an error, not a null column",
          slotted)

    await gw.aclose()
    await main.client.aclose()

    print("\n" + "=" * 60)
    print("PASS %d   FAIL %d" % (len(PASS), len(FAIL)))
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


sys.exit(asyncio.run(run()))
