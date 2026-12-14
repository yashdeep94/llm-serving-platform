#!/usr/bin/env python3
"""Summarise the usage lake for one UTC day.

The lake exists so questions about what the system DID are answered from
records rather than from memory. This is the reader for it.

It was written to answer a specific one. On 2026-12-14 the /debug counters
showed 303 admitted against an Artillery run of 270 arrivals, and the extra
150 had to be either a counter bug or a second person driving the same stack.
Counters are a single running total and cannot tell you; the lake can, because
every row carries a timestamp and a pseudonymised owner.

Usage:
  export USAGE_BUCKET=...            from RUNBOOK section 4
  scripts/lake_report.py             today, UTC
  scripts/lake_report.py 2026-12-14  a given day
  scripts/lake_report.py 2026-12-14 21   one hour, which is usually what you want

Needs only the aws CLI and the standard library.
"""
import collections
import datetime
import json
import os
import subprocess
import sys
import tempfile
import pathlib


def main() -> int:
    bucket = os.environ.get("USAGE_BUCKET", "").strip()
    if not bucket:
        print("set USAGE_BUCKET (RUNBOOK section 4)", file=sys.stderr)
        return 2

    day = sys.argv[1] if len(sys.argv) > 1 else datetime.datetime.now(
        datetime.timezone.utc).strftime("%Y-%m-%d")
    hour = sys.argv[2] if len(sys.argv) > 2 else None
    prefix = f"usage/dt={day}/" + (f"hh={hour}/" if hour else "")

    with tempfile.TemporaryDirectory() as tmp:
        src = f"s3://{bucket}/{prefix}"
        print(f"reading {src}\n")
        r = subprocess.run(["aws", "s3", "sync", src, tmp, "--quiet"])
        if r.returncode != 0:
            return r.returncode

        rows = []
        for f in sorted(pathlib.Path(tmp).rglob("*.jsonl")):
            for line in f.read_text().splitlines():
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        print(f"  unparseable line in {f.name}", file=sys.stderr)

    if not rows:
        print("no rows. The worker flushes every 10 s or 200 messages -- if a "
              "run just finished, wait and retry.")
        return 1

    rows.sort(key=lambda r: r.get("ts", 0))
    print(f"{len(rows)} rows\n")

    def table(title, key, extra=None):
        print(title)
        counts = collections.Counter(key(r) for r in rows)
        width = max(len(str(k)) for k in counts) if counts else 10
        for k, n in counts.most_common():
            line = f"  {str(k):<{width}}  {n:>5}"
            if extra:
                line += "   " + extra(k)
            print(line)
        print()

    table("by outcome", lambda r: r.get("outcome"))
    table("by endpoint", lambda r: r.get("endpoint"))

    # The point of the exercise: one owner per source IP, so a second person
    # driving the same stack shows up as a second hash.
    print("by owner, with when they were active (UTC)")
    byowner = collections.defaultdict(list)
    for r in rows:
        byowner[r.get("owner_hash", "?")].append(r)
    for owner, rs in sorted(byowner.items(), key=lambda kv: -len(kv[1])):
        t0 = datetime.datetime.fromtimestamp(rs[0]["ts"], datetime.timezone.utc)
        t1 = datetime.datetime.fromtimestamp(rs[-1]["ts"], datetime.timezone.utc)
        outs = collections.Counter(r.get("outcome") for r in rs)
        print(f"  {owner}  {len(rs):>5} rows  "
              f"{t0:%H:%M:%S} -> {t1:%H:%M:%S}  "
              + " ".join(f"{k}={v}" for k, v in outs.most_common()))
    print()

    print("per minute (UTC), rows by outcome")
    permin = collections.defaultdict(collections.Counter)
    for r in rows:
        m = datetime.datetime.fromtimestamp(
            r.get("ts", 0), datetime.timezone.utc).strftime("%H:%M")
        permin[m][r.get("outcome")] += 1
    for m in sorted(permin):
        c = permin[m]
        print(f"  {m}  {sum(c.values()):>5}   "
              + " ".join(f"{k}={v}" for k, v in c.most_common()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
