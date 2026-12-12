"""The measurement instrument for the architecture bake-off.

WHY NOT dev/load.py
-------------------
That one tallies outcomes, which is the right thing to look at when the
question is "does admission control shed by choice or by accident". It does
not record latency, so it cannot answer "what did this architectural change
cost", which is the question here.

WHAT IT MEASURES, AND WHAT IT DELIBERATELY DOES NOT
---------------------------------------------------
Wall-clock latency per request, from just before the send to just after the
last byte, plus the outcome. Percentiles are computed from the raw samples
rather than from a running estimate: the sample count here is in the
thousands, so an exact sort costs nothing and a t-digest would only add a
source of doubt to a number the whole comparison rests on.

It does NOT measure the model. Every variant talks to the same mock engine
with the same settings, so engine time is a constant added to both sides of
every comparison -- which is exactly why the suite runs each variant twice:

  --profile overhead   engine made as fast as it will go. Engine time shrinks
                       toward zero, so what is left IS the gateway path. This
                       is where an added network hop becomes visible.

  --profile realistic  engine at its normal 400 ms TTFT and 40 tok/s. This is
                       where you find out whether the overhead profile's
                       finding actually matters to a user.

Reporting only the first is how you talk yourself into a rewrite. Reporting
only the second is how you miss a regression that will matter at 10x. The
pair is the point.

CLOSED LOOP, NOT OPEN LOOP
--------------------------
Requests are driven by a fixed number of concurrent workers, each sending the
next request as soon as its previous one returns. That is a closed loop, and
it is the right model for this system: a saturated server slows the client
down, the way a real browser would wait. An open loop -- firing at a fixed
rate regardless -- would queue work on the CLIENT when the server saturates
and report the client's own backlog as server latency, which is the classic
way to produce a latency graph that means nothing. (This is coordinated
omission, in the other direction.)

    python experiments/bench.py --url http://localhost:8000 --workers 8 \
        --requests 200 --label monolith --out results/monolith.json
"""
import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from collections import Counter

try:
    import httpx
except ImportError:  # pragma: no cover
    sys.exit("pip install httpx")


PROMPTS = [
    "What happens when more requests arrive than the GPU can serve?",
    "Explain how a token bucket differs from a request rate limit.",
    "Why does a queue need a maximum depth?",
    "What is a KV cache, and why does it set the capacity limit?",
]

# Prompts that make the gateway BUILD something: python-docx, a CSV writer and
# a zip, per request. This is the CPU-heavy, off-hot-path work that is the one
# real candidate for extraction -- running it alongside plain chat is how you
# find out what a noisy neighbour inside one process actually costs.
ARTIFACT_PROMPTS = [
    "Write up the capacity review as a document, with the numbers in a "
    "spreadsheet file.",
    "Give me that analysis as a document and a downloadable spreadsheet.",
]


def percentile(sorted_values, q: float) -> float:
    """Nearest-rank percentile.

    Nearest-rank rather than interpolated on purpose: every value it can
    return is a latency that actually happened. An interpolated p99 of 1,847
    ms when no request took that long is a number nobody can go and find in a
    log, and the first question anyone asks about a percentile is which
    request it was.
    """
    if not sorted_values:
        return 0.0
    k = max(1, min(len(sorted_values), int(round(q / 100.0 * len(sorted_values)))))
    return sorted_values[k - 1]


async def one(client: httpx.AsyncClient, url: str, prompt: str, max_tokens: int):
    """One request. Returns (outcome, elapsed_ms)."""
    started = time.perf_counter()
    try:
        resp = await client.post(
            url + "/v1/chat",
            json={
                "messages": [{"role": "user", "content": prompt}],
                "max_tokens": max_tokens,
            },
            timeout=120.0,
        )
        elapsed = (time.perf_counter() - started) * 1000.0
        if resp.status_code == 200:
            return "ok", elapsed
        # The SHAPE of a failure is the interesting part. A shed is a design
        # working; a 504 is not.
        try:
            reason = resp.json().get("error", "http_%d" % resp.status_code)
        except Exception:
            reason = "http_%d" % resp.status_code
        return reason, elapsed
    except Exception as exc:
        # The message, not just the class. "ConnectError" on its own sent me
        # looking at the server for something that turned out to be the
        # client's own socket limit -- a benchmark that cannot tell you WHY
        # it failed will cost you more time than it saves.
        detail = str(exc).strip() or "-"
        return "%s: %s" % (type(exc).__name__, detail[:80]), (
            time.perf_counter() - started) * 1000.0


async def worker(client, url, budget, results, max_tokens, prompts=None):
    prompts = prompts or PROMPTS
    while True:
        async with budget["lock"]:
            if budget["left"] <= 0:
                return
            budget["left"] -= 1
            index = budget["sent"]
            budget["sent"] += 1
        outcome, ms = await one(client, url, prompts[index % len(prompts)], max_tokens)
        results.append((outcome, ms))


async def run(url: str, workers: int, requests: int, warmup: int,
              max_tokens: int, prompts=None):
    # Warm-up is not politeness. The first request through a fresh process
    # pays for connection setup, the Lua script being loaded into Valkey, and
    # Python importing whatever it imports lazily -- costs a real deployment
    # pays once and this benchmark would otherwise charge to whichever variant
    # happened to run first.
    # max_keepalive must not exceed max_connections. httpx defaults keepalive
    # to 20, so a pool sized for 8 workers was an invalid pair and every
    # request failed with ConnectError at 3,400 "rps" -- a throughput number
    # produced entirely by failing fast. Both are set explicitly now.
    pool = max(workers * 2, 16)
    async with httpx.AsyncClient(
        limits=httpx.Limits(max_connections=pool, max_keepalive_connections=pool)
    ) as client:
        # SERIALLY. Opening the whole warm-up at once meant N brand-new TCP
        # connections in the same instant, and on Docker Desktop for macOS
        # that reliably came back as "All connection attempts failed" for
        # every one of them -- the port forwarder, not the gateway, and not
        # something either architecture should be charged for. The measured
        # phase never does this, because its connections are already open by
        # then, which is exactly what the warm-up is for.
        warm = prompts or PROMPTS
        for i in range(warmup):
            await one(client, url, warm[i % len(warm)], max_tokens)
        results: list = []
        budget = {"left": requests, "sent": 0, "lock": asyncio.Lock()}
        started = time.perf_counter()
        await asyncio.gather(
            *[worker(client, url, budget, results, max_tokens, prompts)
              for _ in range(workers)]
        )
        wall = time.perf_counter() - started
    return results, wall


def summarise(label: str, results, wall: float, meta: dict) -> dict:
    outcomes = Counter(o for o, _ in results)
    ok = sorted(ms for o, ms in results if o == "ok")
    return {
        "label": label,
        "meta": meta,
        "requests": len(results),
        "wall_s": round(wall, 3),
        "throughput_rps": round(len(results) / wall, 2) if wall else 0,
        "ok": len(ok),
        "outcomes": dict(outcomes),
        "latency_ms": {
            "p50": round(percentile(ok, 50), 1),
            "p90": round(percentile(ok, 90), 1),
            "p95": round(percentile(ok, 95), 1),
            "p99": round(percentile(ok, 99), 1),
            "max": round(ok[-1], 1) if ok else 0,
            "mean": round(statistics.fmean(ok), 1) if ok else 0,
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8000")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--requests", type=int, default=200)
    ap.add_argument("--warmup", type=int, default=8)
    ap.add_argument("--max-tokens", type=int, default=96)
    ap.add_argument("--label", default="unlabelled")
    ap.add_argument("--artifacts", action="store_true",
                    help="send file-generating prompts instead of plain chat")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    results, wall = asyncio.run(
        run(args.url, args.workers, args.requests, args.warmup, args.max_tokens,
            ARTIFACT_PROMPTS if args.artifacts else PROMPTS)
    )
    summary = summarise(
        args.label, results, wall,
        {"url": args.url, "workers": args.workers, "max_tokens": args.max_tokens},
    )
    print(json.dumps(summary, indent=2))
    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        with open(args.out, "w") as fh:
            json.dump(summary, fh, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
