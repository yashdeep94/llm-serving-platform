"""Document building, extracted. The split the measurements argued FOR.

WHY THIS ONE AND NOT THE LIMITER
--------------------------------
Both are clean modules and both are extractable, and the benchmarks say to
treat them oppositely. The rule that separates them:

    extract what is heavy and whose failure is loud;
    keep what is hot and whose failure is silent.

The limiter is hot -- five calls per request -- and its failure is silent: the
gateway fails open, keeps answering, keeps reporting healthy, and quietly
stops enforcing capacity. Extracting it bought a new way to lose the system's
most important safety property and nothing else.

This is the mirror image. Building a .docx is CPU-bound work that only runs on
the minority of turns that ask for a file, and when it fails the blast radius
is one download: the user sees that file fail, the conversation is untouched.
Measured, with artifact load running alongside chat in one process:

    chat alone                     p50 23.2 ms   340 rps    0 shed
    chat + building, same process  p50 51.7 ms   162 rps   28 shed
    chat + building, separate      p50 24.5 ms   336 rps   13 shed

+123% p50 and 28 rejected chat requests, for work that has nothing to do with
chat. Moving it out gives chat its baseline back.

WHY IT IMPORTS artifacts.py
---------------------------
Same reason services/limiter/ imports limits.py: the builders, the markdown
reader and the zip are the gateway's own code, and a second implementation
would be a second thing to keep correct. This file is transport and nothing
else.

WHY IT IS STATELESS, AND WHY THAT MATTERS BEYOND TIDINESS
----------------------------------------------------------
It takes specs and returns bytes. It does not touch Valkey, does not know who
the owner is, and does not store anything -- the gateway still owns storage,
eviction and the TTL. That keeps the security boundary where it already was
(one service decides what a caller may read) and it is also what makes this
the natural Lambda: no connections to pool, no warm state worth keeping, and
scale-to-zero between file requests costs nothing because there is nothing to
re-establish.
"""
import base64
import os
import sys
import time

from fastapi import FastAPI, Request
from pydantic import BaseModel

sys.path.insert(0, "/app/gateway")

import artifacts as artifactmod  # noqa: E402
import tracing  # noqa: E402


MAX_SPECS = int(os.environ.get("MAX_SPECS_PER_CALL", "8"))

app = FastAPI(title="builder-service")


def log(**fields):
    import json
    fields["component"] = "builder"
    fields.update(tracing.log_fields())
    fields["ts"] = round(time.time(), 3)
    print(json.dumps(fields), flush=True)


class BuildRequest(BaseModel):
    # Exactly what artifacts.extract produces: name, ext, body.
    specs: list
    bundle: bool = True


@app.middleware("http")
async def trace(request: Request, call_next):
    # Continues the gateway's trace rather than starting a new one, so one
    # request's lines in both services share a root. That is the entire point
    # of having done this before the split rather than after it.
    tracing.begin(request.headers.get(tracing.TRACE_HEADER))
    response = await call_next(request)
    value = tracing.header_value()
    if value:
        response.headers[tracing.TRACE_HEADER] = value
    return response


@app.get("/health")
async def health():
    return {"status": "ok", "formats": artifactmod.supported()}


@app.post("/build")
async def build(body: BuildRequest):
    """Specs in, built files out.

    Bytes are base64 in JSON. That is a 33% transfer overhead and it is the
    right trade here: these are kilobytes, they cross a VPC-local hop, and the
    alternative -- multipart, or a side channel through S3 -- would add a
    protocol and a failure mode to save a few KB on a path that already spent
    40 ms in python-docx.
    """
    started = time.perf_counter()
    specs = body.specs[:MAX_SPECS]

    # The build itself is synchronous CPU work in a C extension. It is in a
    # thread for the same reason it was in the gateway: this service also
    # serves concurrent callers, and a 40 ms build on the event loop blocks
    # every one of them. Extraction moved the problem to its own box; it did
    # not repeal it.
    import asyncio
    records = await asyncio.to_thread(artifactmod.build_all, specs)
    if body.bundle:
        zipped = artifactmod.bundle(records)
        if zipped:
            records.append(zipped)

    out = []
    for record in records:
        item = {k: v for k, v in record.items() if k != "data"}
        if "data" in record:
            item["data_b64"] = base64.b64encode(record["data"]).decode("ascii")
        out.append(item)

    elapsed = (time.perf_counter() - started) * 1000.0
    log(event="built", count=len(out), ms=round(elapsed, 1),
        names=[r.get("name") for r in out])
    return {"records": out, "build_ms": round(elapsed, 1)}
