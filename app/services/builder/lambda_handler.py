"""The builder as a Lambda behind the same ALB.

WHY THIS EXISTS AT ALL -- THE ARITHMETIC
----------------------------------------
The Fargate builder runs continuously and does 22.2 ms of work on the
minority of turns that ask for a file. Always-on billing for bursty work:

    builder on Fargate (0.5 vCPU, 1 GB)     $0.0247/hr   $18.02/month
    1,000 builds/month on Lambda                         $0.005
    10,000 builds/month on Lambda                        $0.052

Break-even is about 3.5 MILLION builds a month. There is no volume this
project could reach where Fargate is the cheaper shape, and the work is
exactly what Lambda is for: bursty, stateless, nothing to keep warm between
calls, no connections to pool.

WHY IT IS AN ALB TARGET AND NOT A FUNCTION URL
----------------------------------------------
remote_builder.py speaks HTTP to BUILDER_URL. Pointing that at an ALB
listener whose target is a Lambda means the gateway's code does not change at
all -- not the client, not the failure handling, not the trace propagation.
The runtime stayed a deployment choice rather than an application one, which
is what made the Fargate/Lambda comparison honest -- one program, measured
twice. It is also why the gateway kept working unchanged when the Fargate
deployment was deleted.

A Function URL would lift the response ceiling (Lambda's own sync limit is
6 MB, and response streaming reaches 200 MB) but it needs SigV4 from inside
the VPC and a different client path in the gateway -- so adopting it would
mean changing the caller to suit the callee's hosting, which is the coupling
this whole split exists to avoid.

THE CONSTRAINT THIS RUNTIME ADDS
--------------------------------
ALB caps a Lambda response at a documented 1 MB, on the SUM of all files in
one call, and it is not in Service Quotas so it cannot be raised. core.py
owns the budget and degrades through the `too_large` record that already
exists. See its docstring.

WHAT IS DELIBERATELY NOT HERE
-----------------------------
No S3 client, no bucket, no table, no identity -- the same emptiness the
Fargate task definition has, and for the same reason. Handing the builder a
bucket to write large artifacts into would lift the 1 MB ceiling and hand the
document parsers a credential, which is half of why this service was
extracted. The cheaper answer is a response budget that almost never fires: a
realistic four-file call is 73 KB against a 900 KB budget.

COLD START IS THE REAL RISK, AND IT IS MEASURED, NOT ASSUMED
------------------------------------------------------------
This image carries python-docx, pypdf, python-pptx and a PDF engine. That is
not small, and a cold start lands on a user who has already waited ~7 s for
the model. The import cost is paid once per container, so it is hoisted to
module scope below rather than hidden inside the handler, where it would be
invisible to Lambda's own Init Duration metric.
"""
import http
import json
import os
import sys
import time

# Module scope on purpose. Lambda reports time spent here as Init Duration,
# billed separately and visible in the logs; importing inside the handler
# would move the same seconds into the first invocation's Duration and make
# cold start look like a slow build. Measure the thing where it happens.
_IMPORT_STARTED = time.perf_counter()

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import httpx  # noqa: E402
import artifacts as artifactmod  # noqa: E402
import core  # noqa: E402
import readers as readersmod  # noqa: E402
import tracing  # noqa: E402

IMPORT_MS = round((time.perf_counter() - _IMPORT_STARTED) * 1000.0, 1)

MAX_SPECS = core.max_specs_from_env()
# Non-zero here and zero on Fargate: the budget is a property of the ALB
# ->Lambda path, not of the builder.
MAX_RESPONSE_BYTES = core.max_response_bytes_from_env() or core.DEFAULT_MAX_RESPONSE_BYTES

_COLD = True


def log(**fields):
    fields["component"] = "builder"
    fields["runtime"] = "lambda"
    fields.update(tracing.log_fields())
    fields["ts"] = round(time.time(), 3)
    print(json.dumps(fields), flush=True)


def _status_line(status: int) -> str:
    """"200" -> "200 OK". Unknown codes still get a non-empty reason."""
    try:
        return "%d %s" % (status, http.HTTPStatus(status).phrase)
    except ValueError:
        return "%d Status" % status


def _response(status, body, trace_value=None):
    headers = {"content-type": "application/json"}
    if trace_value:
        headers[tracing.TRACE_HEADER] = trace_value
    return {
        "statusCode": status,
        # A full status LINE, not the code. The ALB parses this to build the
        # response it sends on, and "200" alone fails that parse -- it answers
        # the caller with its own HTML 502 while the lambda logs a clean
        # success, so the failure looks like a network problem and is not one.
        "statusDescription": _status_line(status),
        "headers": headers,
        "body": json.dumps(body),
        "isBase64Encoded": False,
    }


def handler(event, context):
    """ALB target protocol: one event in, one response dict out."""
    global _COLD
    cold = _COLD
    _COLD = False

    headers = event.get("headers") or {}
    # ALB lowercases header names; the gateway sends the trace header in
    # whatever case tracing.py chose, so look for both rather than assume.
    incoming = headers.get(tracing.TRACE_HEADER.lower()) or headers.get(tracing.TRACE_HEADER)
    tracing.begin(incoming)
    trace_value = tracing.header_value()

    path = event.get("path", "/")
    method = (event.get("httpMethod") or "GET").upper()

    if path == "/health":
        return _response(200, {
            "status": "ok",
            "formats": artifactmod.supported(),
            "runtime": "lambda",
            # Surfaced so the comparison against Fargate has the number in
            # the response rather than only in CloudWatch.
            "import_ms": IMPORT_MS,
            "cold": cold,
        }, trace_value)

    if path == "/extract" and method == "POST":
        raw = event.get("body") or "{}"
        if event.get("isBase64Encoded"):
            import base64 as _b64
            raw = _b64.b64decode(raw).decode("utf-8")
        try:
            body = json.loads(raw)
        except ValueError:
            return _response(400, {"error": "bad_json"}, trace_value)
        # TWO WAYS IN, and the URL is the one production uses.
        #
        # An ALB caps the request body to a Lambda target at 1 MB, and
        # base64-in-JSON inflates by 4/3 -- so inline bytes put the real
        # ceiling at ~786 KB against a documented 8 MB upload. A presigned
        # URL is a few hundred bytes whatever the file weighs.
        #
        # Inline is kept because the gateway cannot always presign: with no
        # S3 blob store (local development, the monolith the experiments
        # compare against) there is nothing to sign against, and a laptop
        # should not need LocalStack to parse a .docx.
        import base64 as _b64
        url = body.get("url")
        fetch_ms = 0.0
        if url:
            t0 = time.perf_counter()
            data, err = core.fetch_bytes(httpx, url)
            fetch_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            if err:
                log(event="extract_fetch_failed", filename=body.get("filename"),
                    ms=fetch_ms, cold=cold, error=err)
                return _response(400, {"error": err, "cold": cold}, trace_value)
        else:
            try:
                data = _b64.b64decode(body.get("data_b64") or "")
            except Exception:
                return _response(400, {"error": "bad_base64"}, trace_value)
        payload, ms = core.extract_payload(
            readersmod, body.get("filename") or "upload", data)
        log(event="extracted", filename=body.get("filename"), ms=ms,
            via="url" if url else "inline", fetch_ms=fetch_ms, bytes=len(data),
            cold=cold, chars=payload.get("chars"), error=payload.get("error"))
        payload["cold"] = cold
        # 400 for an unreadable file, so the gateway can pass the sentence
        # straight through without inspecting the body.
        return _response(400 if "error" in payload else 200, payload, trace_value)

    if path != "/build" or method != "POST":
        return _response(404, {"error": "not_found"}, trace_value)

    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        import base64 as _b64
        raw = _b64.b64decode(raw).decode("utf-8")
    try:
        body = json.loads(raw)
    except ValueError:
        return _response(400, {"error": "bad_json"}, trace_value)

    specs = body.get("specs") or []
    bundle = bool(body.get("bundle", True))

    # No thread offload here, unlike main.py. That is not an oversight: a
    # Lambda invocation serves exactly one request, so there is no event loop
    # with other callers on it to block. The reason the Fargate builder needs
    # a thread is the reason this one does not.
    payload, elapsed, dropped = core.build_payload(
        artifactmod, specs, bundle=bundle,
        max_specs=MAX_SPECS, max_response_bytes=MAX_RESPONSE_BYTES)

    log(event="built", count=len(payload["records"]), ms=elapsed,
        cold=cold, dropped_for_size=dropped,
        names=[r.get("name") for r in payload["records"]])

    payload["cold"] = cold
    payload["import_ms"] = IMPORT_MS
    return _response(200, payload, trace_value)
