"""The build itself, shared by both front doors.

WHY THIS FILE EXISTS
--------------------
The builder has two entry points -- a Lambda handler, which is what AWS runs,
and a FastAPI app, which is what docker-compose runs for local development.
They must produce byte-identical responses, for two reasons that outlived the
one it was written for.

It was written so the Fargate/Lambda comparison measured two RUNTIMES rather
than two programs; a bake-off between two implementations proves nothing about
either. That comparison is settled and the Fargate deployment is gone. What
remains is the reason it still matters: local development is only worth
anything if the thing you debug on your laptop behaves like the thing in
production. The day those diverge, every local reproduction becomes a guess.

So the transport lives in main.py and lambda_handler.py, and everything that
decides WHAT COMES BACK lives here. Same reason this service imports the
gateway's artifacts.py rather than carrying a copy: one place to be correct.

THE RESPONSE BUDGET, AND WHY ONLY ONE RUNTIME NEEDS IT
------------------------------------------------------
Run locally the response is an ordinary HTTP body and the only ceiling is
MAX_ARTIFACT_BYTES per file (2 MB). Behind an ALB, Lambda has a documented
hard limit:

    "The maximum size of the response JSON that the Lambda function can
     send is 1 MB."

It appears nowhere in Service Quotas -- no quota code, no increase path -- so
it is architectural, not adjustable. And it binds on the SUM, not per file:
one call carries up to MAX_SPECS files plus a zip bundle in a single JSON
response. Eight 2 MB files would be 16 MB, sixteen times over.

AWS does not document whether that 1 MB is measured before or after base64.
The wording is "response JSON", which implies the encoded body as it appears
in the envelope, so this assumes encoded size counts. That is an engineering
assumption rather than a cited figure, which is exactly why the default
leaves headroom rather than sitting at 1048576.

WHAT IT DOES WHEN THE BUDGET IS HIT, AND WHY IT IS NOT A NEW FAILURE MODE
-------------------------------------------------------------------------
It reuses the path that already exists. artifacts.build_all already emits
{"name": ..., "error": "too_large"} for a single file over
MAX_ARTIFACT_BYTES, the gateway already renders that, and the user already
sees one file fail while the answer and the other files arrive. Overflowing
the response budget produces the same record for the same reason, so nothing
downstream needs to learn a new shape.

Files are kept in the order the model asked for them, and the first ones that
fit win. Not largest-first: the model's order is the order it will refer to
them in its own prose, so dropping the last one leaves an answer that is
wrong about its final file rather than wrong about an arbitrary middle one.

In practice this almost never fires. A realistic four-file call measured 73 KB
in total -- the .docx itself 37 KB -- against a 900 KB default. The budget is
a guard rail, not a working constraint.
"""
import base64
import os
import time


# Deliberately under the documented 1 MB, not at it. The envelope, the
# headers, the per-record metadata and the JSON punctuation all count against
# the same ceiling, and the measurement point for base64 is undocumented.
# Spending 148 KB to never find out which way AWS rounds is a good trade.
DEFAULT_MAX_RESPONSE_BYTES = 900_000

# Roughly what one record costs beyond its payload: artifact_id, name, mime,
# bytes, kind, ext, and the source markdown. The source is the expensive one
# -- it is the whole document again as text -- so this is a floor, and the
# accounting below measures the real serialized record rather than trusting
# this number. It exists only to reject a budget so small nothing could fit.
_RECORD_OVERHEAD_FLOOR = 512


def build_payload(artifactmod, specs, bundle=True, max_specs=8,
                  max_response_bytes=0):
    """Specs in, the JSON-ready response dict out.

    artifactmod is passed in rather than imported so the two entry points
    resolve it the way their own runtime does -- /app/gateway on Fargate, the
    task root under Lambda -- without this module caring which.

    max_response_bytes of 0 means no budget, which is the Fargate path.
    """
    started = time.perf_counter()
    specs = list(specs)[:max_specs]

    records = artifactmod.build_all(specs)
    if bundle:
        zipped = artifactmod.bundle(records)
        if zipped:
            records.append(zipped)

    out = []
    used = 0
    dropped = 0
    for record in records:
        item = {k: v for k, v in record.items() if k != "data"}
        if "data" in record:
            item["data_b64"] = base64.b64encode(record["data"]).decode("ascii")

        if max_response_bytes:
            # Measure the real cost of this record, encoded, rather than
            # estimating from the raw byte count. base64 is 4/3 but the
            # source markdown and the metadata are not, and they are carried
            # in the same envelope.
            cost = _record_cost(item)
            if used + cost > max_response_bytes:
                # Same shape build_all already produces for an oversized
                # single file, so the gateway and the UI need no new case.
                out.append({"name": record.get("name"), "error": "too_large"})
                dropped += 1
                continue
            used += cost
        out.append(item)

    elapsed = (time.perf_counter() - started) * 1000.0
    payload = {"records": out, "build_ms": round(elapsed, 1)}
    if dropped:
        # Surfaced rather than silent: a response that quietly contains fewer
        # files than were asked for is the kind of thing that gets diagnosed
        # six months later.
        payload["dropped_for_size"] = dropped
    return payload, round(elapsed, 1), dropped


def _record_cost(item):
    """Serialized size of one record, as it will appear in the response."""
    import json
    try:
        return len(json.dumps(item))
    except (TypeError, ValueError):
        return _RECORD_OVERHEAD_FLOOR + len(item.get("data_b64", ""))


def max_response_bytes_from_env():
    return int(os.environ.get("MAX_RESPONSE_BYTES", "0"))


def max_specs_from_env():
    return int(os.environ.get("MAX_SPECS_PER_CALL", "8"))


# ---------------------------------------------------------------------------
# The inbound half: text OUT of an upload.
#
# This is the same service for the same reason the libraries are the same
# one. python-docx, pypdf, python-pptx and openpyxl are already installed
# here for the writing side, and the whole argument for extracting this
# service was keeping those parsers away from credentials. Reading hostile
# uploads in the gateway while writing safe documents out here would have the
# isolation exactly backwards.
#
# Note what does NOT come back: a file, a key, or anything the caller has to
# fetch. Text in, text out. The service still stores nothing and still needs
# no bucket.
MAX_EXTRACT_CHARS = int(os.environ.get("MAX_EXTRACT_CHARS", "14000"))


#: Ceiling on a fetched upload, matching the gateway's own MAX_FILE_BYTES.
#: The gateway already enforces this before presigning, so this is the
#: service refusing to trust that it did -- the presigned URL names an object
#: in a bucket the gateway writes, and "the caller already checked" is not a
#: property this side can verify.
MAX_FETCH_BYTES = 8 * 1024 * 1024


def fetch_bytes(httpxmod, url, max_bytes=MAX_FETCH_BYTES, timeout_s=10.0):
    """Pull an upload from a presigned URL. Returns (data, error_message).

    STREAMED AND COUNTED, not `resp.content`. Content-Length is a claim made
    by the server, and while S3 is not the threat here, the shape of the code
    is: this function exists to read a URL handed to it, and one that reads
    until the socket closes is a memory exhaustion bug waiting for someone to
    point it at something else.
    """
    try:
        with httpxmod.stream("GET", url, timeout=timeout_s) as resp:
            if resp.status_code != 200:
                return None, "Could not fetch the upload (HTTP %d)" % resp.status_code
            chunks, total = [], 0
            for chunk in resp.iter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    return None, "That file is larger than %d MB" % (max_bytes // (1024 * 1024))
                chunks.append(chunk)
        return b"".join(chunks), None
    except Exception as exc:
        return None, "Could not fetch the upload: {}".format(type(exc).__name__)


def extract_payload(readersmod, filename, data, max_context_chars=0):
    """One upload in, its text out. Returns (payload_dict, ms).

    Errors are returned as data rather than raised, because the transport on
    both sides turns them into a 400 with the same sentence, and a parser
    that raises through two different web frameworks is two behaviours to
    keep identical.
    """
    started = time.perf_counter()
    budget = max_context_chars or MAX_EXTRACT_CHARS
    try:
        text = readersmod.extract_text(filename, data, budget)
    except readersmod.ReadError as exc:
        return {"error": exc.message}, round((time.perf_counter() - started) * 1000.0, 1)
    except Exception as exc:
        # A parser that fails in a way its own module did not anticipate is
        # exactly the case this service exists to contain. It must not become
        # a 500 that looks like the gateway broke.
        return ({"error": "Could not read that file: {}".format(type(exc).__name__)},
                round((time.perf_counter() - started) * 1000.0, 1))
    return {"text": text, "chars": len(text)}, round((time.perf_counter() - started) * 1000.0, 1)
