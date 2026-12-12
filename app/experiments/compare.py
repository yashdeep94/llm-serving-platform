"""Run every architecture variant under the same load and print the table.

    docker compose --profile micro up -d --build
    docker compose run --rm bench

WHAT THIS IS FOR
----------------
"Should this be microservices?" is usually settled by taste. It does not have
to be. Both shapes exist in this repo, they differ by one environment
variable, and this runs them back to back against the same engine with the
same load so the answer is a number.

HOW IT AVOIDS LYING
-------------------
  * Interleaved, not sequential. A/B/A/B rather than AAA/BBB, so a laptop that
    gets slower partway through -- thermal throttling, a backup kicking off --
    damages both variants equally instead of whichever ran second.
  * Repeated. Each variant runs REPEATS times and the table reports the median
    of the per-run medians, so one unlucky run cannot decide an architecture.
  * Warmed. Every variant pays its connection setup and Lua-script load before
    anything is recorded.
  * Health-gated. Nothing is measured until every target answers /health,
    because a benchmark against a container that is still booting measures
    uvicorn's startup and calls it architecture.

READ THE RESULT HONESTLY
------------------------
The overhead profile makes the engine nearly free so the gateway path is
visible. That is a magnifying glass, not a simulation: a difference that only
shows up there is a difference your users will never feel. The realistic
profile is the one that answers "does it matter", and both are printed for
exactly that reason.
"""
import asyncio
import json
import os
import statistics
import sys
import time

import httpx

import bench


REPEATS = int(os.environ.get("REPEATS", "3"))
WORKERS = int(os.environ.get("WORKERS", "8"))
REQUESTS = int(os.environ.get("REQUESTS", "300"))
WARMUP = int(os.environ.get("WARMUP", "20"))
MAX_TOKENS = int(os.environ.get("MAX_TOKENS", "96"))
OUT_DIR = os.environ.get("OUT_DIR", "/results")

# label -> base url. A variant whose container is not running is skipped with
# a line saying so, rather than reported as infinitely slow.
VARIANTS = [
    ("monolith", os.environ.get("MONOLITH_URL", "http://gateway:8000")),
    ("microservice", os.environ.get("MICRO_URL", "http://gateway-micro:8000")),
]


async def wait_healthy(url: str, seconds: float = 45.0) -> bool:
    deadline = time.time() + seconds
    async with httpx.AsyncClient(timeout=3.0) as client:
        while time.time() < deadline:
            try:
                resp = await client.get(url + "/health")
                if resp.status_code == 200:
                    return True
            except Exception:
                pass
            await asyncio.sleep(1.0)
    return False


async def main() -> int:
    live = []
    for label, url in VARIANTS:
        if await wait_healthy(url, 20.0):
            live.append((label, url))
            print("ready   %-13s %s" % (label, url))
        else:
            print("SKIPPED %-13s %s (not running)" % (label, url))
    if not live:
        print("\nNothing to measure. Start a stack first:\n"
              "  docker compose --profile micro up -d --build")
        return 1

    print("\n%d repeats x %d requests, %d workers, max_tokens=%d"
          % (REPEATS, REQUESTS, WORKERS, MAX_TOKENS))
    print("engine profile is whatever MOCK_TTFT_MS / MOCK_TOKENS_PER_SEC say "
          "on the inference container\n")

    runs: dict = {label: [] for label, _ in live}
    for repeat in range(REPEATS):
        # Interleaved on purpose -- see the module docstring.
        for label, url in live:
            results, wall = await bench.run(
                url, WORKERS, REQUESTS, WARMUP, MAX_TOKENS)
            summary = bench.summarise(
                label, results, wall,
                {"url": url, "workers": WORKERS, "repeat": repeat + 1})
            runs[label].append(summary)
            l = summary["latency_ms"]
            print("  run %d  %-13s p50=%7.2f  p95=%7.2f  p99=%7.2f  "
                  "rps=%8.1f  %s"
                  % (repeat + 1, label, l["p50"], l["p95"], l["p99"],
                     summary["throughput_rps"], summary["outcomes"]))

    def med(label, key):
        return statistics.median(r["latency_ms"][key] for r in runs[label])

    def med_rps(label):
        return statistics.median(r["throughput_rps"] for r in runs[label])

    print("\n" + "=" * 78)
    print("%-14s %9s %9s %9s %9s %11s" % (
        "variant", "p50 ms", "p90 ms", "p95 ms", "p99 ms", "rps"))
    print("-" * 78)
    for label, _ in live:
        print("%-14s %9.2f %9.2f %9.2f %9.2f %11.1f" % (
            label, med(label, "p50"), med(label, "p90"),
            med(label, "p95"), med(label, "p99"), med_rps(label)))

    if len(live) == 2:
        base, other = live[0][0], live[1][0]
        for key in ("p50", "p95", "p99"):
            a, b = med(base, key), med(other, key)
            if a > 0:
                print("  %s: %-13s %+.2f ms (%+.1f%%) vs %s"
                      % (key, other, b - a, (b - a) / a * 100.0, base))
        ra, rb = med_rps(base), med_rps(other)
        if ra > 0:
            print("  throughput: %-6s %+.1f rps (%+.1f%%) vs %s"
                  % (other, rb - ra, (rb - ra) / ra * 100.0, base))
    print("=" * 78)

    try:
        os.makedirs(OUT_DIR, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        with open(os.path.join(OUT_DIR, "compare-%s.json" % stamp), "w") as fh:
            json.dump(runs, fh, indent=2)
        print("\nraw runs -> %s/compare-%s.json" % (OUT_DIR, stamp))
    except Exception as exc:
        print("\n(could not write results: %s)" % exc)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
