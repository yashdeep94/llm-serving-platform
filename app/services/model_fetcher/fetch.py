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


def main() -> int:
    s3 = boto3.client("s3")
    objects = list_objects(s3)
    if not objects:
        log(event="no_objects_found", bucket=BUCKET, prefix=PREFIX)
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
