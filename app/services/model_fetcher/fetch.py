"""Init container: copy the model from S3 to the shared task volume.

Runs once per task, exits 0 on success. The inference container starts only
after this one exits successfully (ECS container dependency condition SUCCESS).

CHANGED from the class stack: llama.cpp loads a single GGUF file, so the
original fetched one object. vLLM loads a HuggingFace model *directory*
(config.json, tokenizer files, and N safetensors shards), so this syncs a
whole S3 prefix instead.

What is deliberately kept:
  - the same init-container pattern and ContainerDependency: SUCCESS
  - the "already present" short circuit, so a task restart on the same
    instance does not re-download
  - the download_seconds log line, which Break Scenario E reads to measure
    cold start

Design question for the spec: this download is part of every cold start.
Compare it with baking the weights into the image (an 18 GB image) or
mounting them from EFS. See design/13_final-design.md section 13 for why a
free S3 Gateway Endpoint matters here: at ~10 GB per pull, NAT data charges
would cost more than the GPU the model runs on.

THE EMPTY-PREFIX FALLBACK
-------------------------
An empty prefix used to be a dead end: exit 1, the engine never starts, and
the operator is told to go and read step 2 of the runbook. That made getting
~10 GB of weights into S3 a MANUAL PREREQUISITE -- the one thing standing
between a fresh clone and a working `cdk deploy`.

So an empty prefix now means "seed it": pull the weights from HuggingFace,
then upload them to S3 so the next cold start is the ordinary fast path
again. Self-healing rather than self-documenting.

Three things this deliberately does NOT do:

  - It does not change the S3 path by one byte. If the prefix has objects,
    nothing below here runs. That path is the one the demo depends on, and
    it was working before this was written.
  - It does not make HuggingFace a dependency of a normal start. It is
    reachable exactly once per bucket, ever, and only when S3 is empty.
  - It does not import huggingface_hub at module scope. A missing or broken
    dependency must not be able to take down the S3 path it has nothing to
    do with.

What it COSTS, stated rather than buried: this one pull crosses the NAT
instead of the free S3 Gateway Endpoint, at roughly $0.045/GB -- about 45c,
once per bucket. Every fetch after it is free again, which is the whole
reason it uploads what it downloaded instead of just using it.
"""
import concurrent.futures
import json
import os
import sys
import time

import boto3
from boto3.s3.transfer import TransferConfig

BUCKET = os.environ["MODEL_BUCKET"]
PREFIX = os.environ["MODEL_PREFIX"].strip("/") + "/"
MODEL_DIR = os.environ.get("MODEL_DIR", "/models/model")
MAX_WORKERS = int(os.environ.get("FETCH_CONCURRENCY", "4"))

# The upstream to seed from when S3 is empty. Unset means the old behaviour:
# an empty prefix is an error. It is a REPO ID, not a URL, and it comes from
# the stack rather than being hardcoded, for the same reason model_prefix
# does -- the engine, the bucket and the fallback must all name one model.
MODEL_REPO = os.environ.get("MODEL_REPO", "").strip()

# What vLLM cannot start without. Checked after a seed because a silently
# incomplete download is the failure this whole file exists to prevent: a
# missing shard is otherwise not noticed until the engine is loading,
# minutes into a deploy, with the GPU already billing.
REQUIRED_FILE = "config.json"
REQUIRED_SUFFIX = ".safetensors"

TRANSFER = TransferConfig(multipart_chunksize=64 * 1024 * 1024, max_concurrency=8)


def log(**fields):
    fields["component"] = "model_fetcher"
    print(json.dumps(fields), flush=True)


def list_objects(s3):
    """Every object under the prefix, as (key, size, relative_path)."""
    out = []
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=BUCKET, Prefix=PREFIX):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key.endswith("/"):
                continue
            out.append((key, obj["Size"], key[len(PREFIX):]))
    return out


def needs_download(local_path: str, size: int) -> bool:
    return not (os.path.exists(local_path) and os.path.getsize(local_path) == size)


def download_one(s3, key: str, size: int, rel: str) -> int:
    local_path = os.path.join(MODEL_DIR, rel)
    os.makedirs(os.path.dirname(local_path), exist_ok=True)
    tmp_path = local_path + ".part"
    s3.download_file(BUCKET, key, tmp_path, Config=TRANSFER)
    os.replace(tmp_path, local_path)
    return size


def upload_one(s3, local_path: str, rel: str) -> int:
    size = os.path.getsize(local_path)
    s3.upload_file(local_path, BUCKET, PREFIX + rel, Config=TRANSFER)
    return size


def seedable_files(root: str):
    """(absolute path, S3-relative path) for everything worth keeping.

    Hidden entries are skipped at the DIRECTORY level, not just the file
    level. snapshot_download writes a .cache/huggingface tree of blobs and
    lock files beside the weights; uploading it would roughly double both
    the bytes and the object count for files the engine never opens.
    """
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            if name.startswith("."):
                continue
            full = os.path.join(dirpath, name)
            if os.path.islink(full):
                continue
            yield full, os.path.relpath(full, root)


def seed_from_upstream(s3) -> int:
    """Pull the model from HuggingFace, then push it to S3. Once, ever."""
    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        log(event="seed_unavailable", repo=MODEL_REPO,
            error="huggingface_hub is not installed in this image")
        return 1

    log(event="seed_start", repo=MODEL_REPO, bucket=BUCKET, prefix=PREFIX,
        reason="the S3 prefix is empty")
    start = time.time()
    snapshot_download(
        repo_id=MODEL_REPO,
        local_dir=MODEL_DIR,
        max_workers=MAX_WORKERS,
        # Weight formats vLLM will not read here, and the full-precision
        # `original/` tree some repos ship. Pulling either would cost gigabytes
        # over the NAT for files that are never loaded.
        ignore_patterns=["*.pth", "*.bin", "*.gguf", "original/*", "*.msgpack"],
    )
    pulled = time.time() - start

    files = sorted(seedable_files(MODEL_DIR))
    names = {rel for _, rel in files}
    shards = [rel for rel in names if rel.endswith(REQUIRED_SUFFIX)]
    if REQUIRED_FILE not in names or not shards:
        # Fail HERE rather than let the engine discover it. Returning 1 keeps
        # the broken download out of S3, so the next attempt starts clean
        # instead of inheriting a half-seeded prefix forever.
        log(event="seed_incomplete", repo=MODEL_REPO, files=len(files),
            has_config=REQUIRED_FILE in names, shards=len(shards))
        return 1

    log(event="seed_downloaded", repo=MODEL_REPO, files=len(files),
        shards=len(shards), seconds=round(pulled, 1))

    total = 0
    start = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [pool.submit(upload_one, s3, full, rel) for full, rel in files]
        for future in concurrent.futures.as_completed(futures):
            total += future.result()
    log(event="seed_complete", bucket=BUCKET, prefix=PREFIX, files=len(files),
        bytes=total, upload_seconds=round(time.time() - start, 1),
        note="later cold starts read S3 over the gateway endpoint, not the NAT")
    # The weights are already on the volume, in the directory the engine
    # mounts. Downloading back what we just uploaded would be theatre.
    return 0


def main() -> int:
    s3 = boto3.client("s3")
    objects = list_objects(s3)
    if not objects:
        if MODEL_REPO:
            return seed_from_upstream(s3)
        log(event="no_objects_found", bucket=BUCKET, prefix=PREFIX,
            hint="set MODEL_REPO to seed from HuggingFace, or see RUNBOOK step 2")
        return 1

    total_bytes = sum(size for _, size, _ in objects)
    pending = [
        (key, size, rel)
        for key, size, rel in objects
        if needs_download(os.path.join(MODEL_DIR, rel), size)
    ]

    if not pending:
        log(
            event="model_already_present",
            dir=MODEL_DIR,
            files=len(objects),
            bytes=total_bytes,
        )
        return 0

    pending_bytes = sum(size for _, size, _ in pending)
    log(
        event="download_start",
        bucket=BUCKET,
        prefix=PREFIX,
        files=len(pending),
        bytes=pending_bytes,
        already_present=len(objects) - len(pending),
    )

    start = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [pool.submit(download_one, s3, k, sz, rel) for k, sz, rel in pending]
        for future in concurrent.futures.as_completed(futures):
            future.result()  # re-raise inside the worker
    elapsed = time.time() - start

    # Break Scenario E reads download_seconds from this line.
    log(
        event="download_complete",
        files=len(pending),
        bytes=pending_bytes,
        download_seconds=round(elapsed, 1),
        mb_per_second=round(pending_bytes / 1e6 / max(elapsed, 0.001), 1),
    )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 - we want the message in the logs
        log(event="download_failed", error=repr(exc))
        sys.exit(1)
