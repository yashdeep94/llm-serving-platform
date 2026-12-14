"""INFO7375 capstone: LLM serving stack ("Design Claude" core).

Architecture:
  Internet -> public ALB :80 -> Gateway (FastAPI, Fargate, autoscaled)
           -> internal ALB :8080
           -> Inference (vLLM, ECS on EC2, one NVIDIA L4)

  Gateway  -> ElastiCache  (token bucket, admission counter, dev user store)
  Inference -> S3 via a gateway endpoint (model weights, off the NAT path)

Two tiers, two compute models, for one reason: Fargate has no GPU. The
gateway is a small async Python process and belongs on serverless capacity;
the engine needs a card, so it runs as an ECS EC2 service on an Auto Scaling
group joined to the same cluster through a capacity provider.

The model is a HuggingFace DIRECTORY (config, tokenizer, safetensors shards),
not the single GGUF file the llama.cpp stack loaded. It lives in an S3 bucket
this stack does NOT manage, so it survives cdk destroy and ~10 GB is not
re-uploaded every session. An init container (ModelFetcher) syncs that prefix
onto a shared volume and exits; the engine container starts only on its
success.

Every value marked SPEC: is a design decision. Override any of them at deploy
time without editing this file, for example:
  cdk deploy -c inference_slots=1 -c alb_idle_timeout_s=15
"""
import os

from aws_cdk import (
    BundlingOptions,
    CfnOutput,
    DockerImage,
    Duration,
    RemovalPolicy,
    Stack,
    aws_autoscaling as autoscaling,
    aws_cloudfront as cloudfront,
    aws_cloudfront_origins as origins,
    aws_cloudwatch as cw,
    aws_ec2 as ec2,
    aws_ecr_assets as ecr_assets,
    aws_ecs as ecs,
    aws_elasticache as elasticache,
    aws_elasticloadbalancingv2 as elbv2,
    aws_elasticloadbalancingv2_targets as elbv2_targets,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_logs as logs,
    aws_s3 as s3,
    aws_s3_deployment as s3_deploy,
    aws_sns as sns,
    aws_sns_subscriptions as sns_subs,
    aws_sqs as sqs,
)
from constructs import Construct

import names

# Explicit mapping: CDK construct name -> services/ directory.
# Do not derive directory names with string manipulation (see Week 4 notes).
SERVICE_DIRS = {
    "Gateway": "gateway",
    "Inference": "inference",
    "ModelFetcher": "model_fetcher",
    "Builder": "builder",
    "Worker": "worker",
}
APP_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SERVICES_ROOT = os.path.join(APP_ROOT, "services")

METRIC_NAMESPACE = "INFO7375/LLM"

# SPEC defaults. Each one can be overridden with -c name=value.
DEFAULTS = {
    # Inference tier sizing
    #
    # THE TIER MOVED OFF FARGATE. Fargate has no GPU -- not "no good GPU",
    # none, it is not an option you can pay for -- and the engine is now vLLM
    # on CUDA. So inference runs as an ECS *EC2* service on an Auto Scaling
    # group of GPU instances, joined to the same cluster through a capacity
    # provider. Everything else about the tier is unchanged: same container
    # pair, same awsvpc networking, same security group, same internal ALB.
    # Tried IN ORDER until one has capacity. See the ASG for why this is a
    # list rather than a string.
    "inference_instance_fallbacks": "g5.xlarge,g6e.xlarge",
    "vpc_max_azs": "4",               # SPEC: how many Availability Zones the
                                      # VPC spans, and therefore how many the
                                      # GPU ASG may launch into. RAISED from 2
                                      # on 2026-12-14, after a deploy spent 40
                                      # minutes unable to place the inference
                                      # task: g6.xlarge AND g5.xlarge were both
                                      # out of capacity in us-east-1a and
                                      # us-east-1b, the only two zones a
                                      # max_azs=2 VPC has. EC2 named 1c, 1d and
                                      # 1f as having capacity for both -- so
                                      # the binding constraint was the zone
                                      # list, not the instance type, and no
                                      # amount of instance fallback could
                                      # reach it. Evidence:
                                      # evidence/week-final-aws-rerun/07 and 10.
                                      # NOT 6: that adds us-east-1e, an older
                                      # zone that offers few newer instance
                                      # families, so the ASG would spend retry
                                      # cycles in a zone that has never had a
                                      # GPU to give it.
    "inference_instance_type": "g6.xlarge",  # SPEC: 1x NVIDIA L4 (24 GB), 4
                                      # vCPU, 16 GiB. design/13 PREDICTED
                                      # ~166 tok/s at 8-way on this card from
                                      # a third-party benchmark; we then
                                      # MEASURED 217.6 on our own (evidence/
                                      # week-final-deploy/08).
                                      #
                                      # CONSTRAINED BY QUOTA, not by taste.
                                      # L-DB2E81BA (On-Demand G/VT) was
                                      # granted at 8 vCPUs, and the unit is
                                      # vCPUs, not instances. One g6.xlarge
                                      # spends 4 of those 8. That is the
                                      # whole budget worth knowing:
                                      #   g6.xlarge  x1 = 4  -> fits, 4 spare
                                      #   g6.xlarge  x2 = 8  -> fits exactly
                                      #   g6.2xlarge x1 = 8  -> fits exactly,
                                      #                         same ONE L4,
                                      #                         more host CPU
                                      #   g6.4xlarge x1 = 16 -> REFUSED
                                      # A refusal does not look like a
                                      # refusal: the ASG logs
                                      # VcpuLimitExceeded in its activity
                                      # history, CloudFormation sees no
                                      # event at all and waits on service
                                      # stabilization for ~3 hours before
                                      # rolling back. Check the quota before
                                      # changing this line, not after.
    "inference_gpu_count": "1",       # SPEC: cards given to the engine
                                      # container. The task is placed only on
                                      # an instance that has this many free.
    "inference_root_volume_gb": "200",  # SPEC: instance root EBS. NOT
                                      # incidental: the vLLM CUDA image is
                                      # ~15 GB and the AWQ weights another
                                      # ~10 GB, both landing on this disk.
                                      # The ECS AMI's 30 GB default fills
                                      # during the image pull and the failure
                                      # reads as a mysterious task-launch
                                      # error, not "out of space".
    "inference_cpu": "4096",          # SUPERSEDED by inference_instance_type.
                                      # A Fargate sizing unit; on EC2 the
                                      # instance type decides. Left unset on
                                      # the container on purpose, so the
                                      # engine may use all four vCPUs for
                                      # tokenization and the sampler.
    "inference_memory": "12288",      # SPEC: MiB of HOST memory for the
                                      # engine container. RAISED from 8192
                                      # and now a real placement constraint:
                                      # ECS will not start a task asking for
                                      # more than the instance has free, so
                                      # this plus the fetcher's reservation
                                      # must stay under g6.xlarge's ~15.3 GiB
                                      # usable. Weights live in VRAM; this is
                                      # for loading and the Python process.
    "inference_count": "1",           # SPEC: number of inference tasks
    "inference_slots": "4",           # SUPERSEDED by max_num_seqs below. Kept
                                      # so the -c flag in the header comment
                                      # and any saved deploy script do not
                                      # break; nothing reads it.
    "inference_ctx": "8192",          # SPEC: vLLM --max-model-len. NOT split
                                      # across slots the way llama.cpp's
                                      # --ctx-size was: PagedAttention shares
                                      # one block pool, so this is the per-
                                      # request ceiling, not a total.
    "inference_threads": "4",         # SUPERSEDED. A CPU knob from the
                                      # llama.cpp stack; vLLM on a GPU has no
                                      # use for it.
    "served_model_name": "qwen3-14b-awq",  # SPEC: must match what the gateway
                                      # sends as "model", or vLLM 404s the
                                      # request.
    "model_repo": "Qwen/Qwen3-14B-AWQ",  # SPEC: ADDED. The HuggingFace repo
                                      # the fetcher seeds from when the S3
                                      # prefix is EMPTY, so a fresh clone can
                                      # `cdk deploy` with no manual upload
                                      # step. Set to "" to disable and restore
                                      # the old behaviour, where an empty
                                      # prefix is a hard error.
                                      #
                                      # It changes NOTHING when the prefix has
                                      # objects, which on any bucket that has
                                      # been used once is always. The one pull
                                      # it does crosses the NAT rather than the
                                      # free S3 gateway endpoint -- ~45c, once
                                      # per bucket -- and then uploads what it
                                      # fetched, so every later start is back
                                      # on the free path.
                                      #
                                      # MUST name the same model as
                                      # model_prefix and served_model_name. A
                                      # disagreement here seeds one model into
                                      # a prefix named for another, and the
                                      # mismatch is invisible until the engine
                                      # answers in the wrong voice.
    "model_label": "Qwen3-14B",       # SPEC: what a PERSON is shown. Separate
                                      # from served_model_name because that one
                                      # is a routing identifier vLLM matches
                                      # exactly; this one is prose on the
                                      # welcome screen. The UI used to hardcode
                                      # it, so changing the model left the
                                      # interface naming the old one.
    # Builder tier -- document assembly, extracted from the gateway.
    #
    # WHY IT IS EXTRACTED, and why the reason is NOT throughput.
    #
    # experiments/README.md Result 5 measured the split against a mock engine
    # with the GPU delay removed: chat p99 -37%, rps +25%, gateway CPU down
    # from 135-143% to 72%. Real numbers, and they do not transfer to THIS
    # deployment. One build costs 22.2 ms of CPU (measured: .docx 11.8,
    # .pdf 4.8, .xlsx 5.3). At the deployed ceiling of mu = 1.09 req/s split
    # over two tasks, building four files on EVERY request would cost 1.2% of
    # a core. The benchmark saw contention at ~360 rps; the L4 gates arrivals
    # 330x below that. On throughput alone this split is a no-op here.
    #
    # It is deployed for the two reasons that survive the arithmetic:
    #
    # 1. BLAST RADIUS. build_all() already catches per-file exceptions, so a
    #    BUG is contained in-process. Memory is not. A pathological document
    #    can take the whole 1024 MiB gateway task down with it, and that is
    #    the one failure a try/except cannot hold. Verified: with the builder
    #    stopped the answer is still delivered in full (1571 chars, 229
    #    tokens, 6.98s vs 7.09s) and the gateway logs builder_unavailable.
    #
    # 2. CREDENTIALS. This is where untrusted model-generated content meets
    #    python-docx, pypdf, python-pptx and zipfile -- XML entity expansion
    #    inside OOXML, zip bombs, PDF parser bugs. That surface now runs in a
    #    task holding no REDIS_URL, no bucket, no table and no identity. Note
    #    what this is NOT: artifacts.py executes nothing, so model-written
    #    code was never run anywhere. The protocol removed the RCE; the split
    #    removed the parser's access to credentials.
    #
    # Lambda is the better shape -- bursty, stateless, scale-to-zero, and an
    # ALB can target one directly so remote_builder.py would not change.
    #
    # It is blocked on one documented number. The ELB docs say: "The maximum
    # size of the response JSON that the Lambda function can send is 1 MB."
    # MAX_ARTIFACT_BYTES is 2 MB, so the ceiling is HALF what a single
    # artifact is already allowed to be. The limit does not appear in Service
    # Quotas at all -- no quota code, no increase path -- so treat it as
    # architectural rather than adjustable.
    #
    # Two things NOT to claim, both of which an earlier version of this note
    # got wrong:
    #   * AWS does not document whether the 1 MB is measured before or after
    #     base64. The wording is "response JSON", which implies the encoded
    #     body as it appears in the envelope, so assume encoded size counts --
    #     but that is an engineering assumption, not a cited figure. Do not
    #     quote a derived "~750 KB" as documented.
    #   * The 1.33 MB figure that turns up in search results is Lambda@Edge,
    #     a different service, and does not transfer.
    # The conclusion survives either reading: 1 MB < 2 MB.
    #
    # Lambda's OWN synchronous payload ceiling is 6 MB, so it is the ALB that
    # binds, 6x tighter. Response streaming raises Lambda to 200 MB but ALB
    # does not support it, so it does not rescue this path. The fix is for the
    # builder to write to S3 and return keys -- a protocol change to
    # remote_builder.py. Fargate until then.
    "max_specs_per_call": "8",        # a bound on how much one turn can ask
                                      # the builder to do. The model decides
                                      # how many files it writes, so without
                                      # this an answer emitting 200 fences is
                                      # 200 builds on one request.
    "trace_sample_rate": "1.0",       # one trace id spans the hop, which is
                                      # the only way a two-service request is
                                      # debuggable at all. Cheap at mu = 1.09.
    "builder_lambda_memory": "1024",  # The builder runs on Lambda. The
                                      # Fargate alternative was built, de-
                                      # ployed and measured before it was
                                      # deleted; see the builder tier for the
                                      # numbers and builder_cpu/memory/count
                                      # in git history for what it cost.
                                      #
                                      # 1024 MB measures 60-65 MB of actual
                                      # use, so this is NOT sized for memory.
                                      # Lambda scales CPU with memory, and the
                                      # work here is a python-docx parse --
                                      # CPU-bound, single-threaded, and the
                                      # thing that sets both cold start and
                                      # warm latency. Dropping to 512 MB would
                                      # halve the core share to save a tenth
                                      # of a cent per thousand builds.

    # Gateway tier sizing and behavior
    # ADDED: the analytics worker. One small task is enough and more would be
    # wrong -- SQS hands each message to one receiver, so a second worker
    # halves each one's share of a queue that already runs at single-digit
    # events per second. It exists to be correct and to be demonstrable, not
    # to scale.
    "worker_cpu": "256",
    "worker_memory": "512",
    "worker_count": "1",
    "usage_dlq_max_receives": "3",    # SPEC: deliveries before SQS redrives a
                                      # message to the dead-letter queue. 3,
                                      # not 1: a transient S3 error must get
                                      # another try, and a message that fails
                                      # three times is not transient.
    "usage_visibility_s": "60",       # SPEC: how long a received message is
                                      # hidden from other consumers. Must
                                      # exceed the worst batch flush, or a
                                      # slow write means the SAME message is
                                      # handed to a second worker and the row
                                      # lands in the lake twice.
    "usage_retention_days": "14",     # SPEC: SQS maximum, and the whole point
                                      # of the move off a capped Redis stream.
    "gateway_cpu": "512",             # SPEC
    "gateway_memory": "1024",         # SPEC
    "gateway_count": "2",             # SPEC: CHANGED from 1. It buys
                                      # AVAILABILITY, NOT CAPACITY, and the
                                      # distinction is the whole point.
                                      #
                                      # Not capacity: admission is a single
                                      # Redis key (limits.py, admit:inflight),
                                      # so N tasks still draw from one counter
                                      # of max_inflight. Scaling the gateway
                                      # does not raise mu by one request. mu is
                                      # set by the one L4 downstream. The CPU
                                      # policy below exists for latency under
                                      # burst, not for throughput.
                                      #
                                      # What it buys: a crashed task is
                                      # degraded rather than down, and the two
                                      # tasks land in different AZs.
                                      #
                                      # And it is the only count that EXERCISES
                                      # the shared state. At 1 task, holding the
                                      # dev signing secret in a module global
                                      # and the inflight count in a Python int
                                      # would pass every test in the suite. Two
                                      # is what makes the design falsifiable.
                                      #
                                      # CORRECTED: an earlier note here said 2
                                      # was unsafe because the stack provisioned
                                      # no Redis and set no REDIS_URL. It does
                                      # both now -- see the ElastiCache block
                                      # and REDIS_URL below. That note also said
                                      # a deploy at 1 task was an outage; it was,
                                      # under CDK's default minHealthyPercent=50
                                      # (floor(0.5 x 1) = 0 tasks required).
                                      # min_healthy_percent=100 on the service
                                      # fixed that, so only the crash half of
                                      # the argument still stands.
    # Artifact storage. ONE retention number drives BOTH the S3 lifecycle
    # rule and the DynamoDB item TTL, and dev/provision.py reads the same
    # default so local and AWS cannot drift. They drifted once already:
    # metadata expired from Redis at 24 h while the bytes lived 30 days,
    # leaving 29 days of objects nobody could reach and everybody paid for.
    "artifact_retention_days": "30",  # SPEC
    "artifact_bucket": "",            # SPEC: empty = bytes stay in Redis,
                                      # which is the eviction path that can
                                      # silently reset the token bucket.
                                      # Set this before any real deploy.
    "artifact_table": "",             # SPEC: empty = metadata stays in
                                      # Redis. Must be set together with
                                      # artifact_bucket -- the gateway
                                      # refuses to start with only one.
    "user_table": "",                 # SPEC: ADDED. Where accounts live.
                                      # Empty = they share artifact_table,
                                      # which is the ordinary single-table
                                      # shape: ONE data-owning service, two
                                      # item collections (USER# and OWNER#).
                                      # Database-per-service has nothing to
                                      # separate here -- the inference service
                                      # owns no data at all.
                                      #
                                      # This knob exists so that stops being a
                                      # one-way door. Set it and accounts move
                                      # to their own table with no code change:
                                      # user_store.py reads USER_TABLE first
                                      # and falls back to ARTIFACT_TABLE. The
                                      # split is an env var, not a rewrite.
                                      #
                                      # With BOTH empty, accounts fall back to
                                      # Redis -- and the node below is one
                                      # cache.t4g.micro with no replica and no
                                      # snapshots, chosen that way BECAUSE
                                      # nothing durable was supposed to be in
                                      # it. Synth refuses that combination; see
                                      # the account-durability check.
    "inference_read_timeout_s": "60", # SPEC: max silence between upstream chunks
    "safety_mode": "input",           # SPEC: off | input | input_output.
                                      # CHANGED from the given default of
                                      # "off". The gateway's system prompt
                                      # carries a planted secret -- that is
                                      # Break Scenario D's target and it has
                                      # to stay -- and shipping the filter OFF
                                      # leaves the honeypot open to anyone who
                                      # types the obvious thing during the
                                      # peer vote. Nothing depended on the old
                                      # default: Scenario D supplies its own
                                      # -c safety_mode=input_output, and the
                                      # leak demonstration supplies
                                      # -c safety_mode=off deliberately. So
                                      # the baseline is now protected and both
                                      # halves of the Break phase are an
                                      # explicit choice rather than a state we
                                      # happened to be left in.
    "enable_thinking": "false",       # SPEC: Qwen3.5 thinking mode (Break bonus)
    "auth_mode": "dev",               # SPEC: off | dev | cognito. CHANGED from
                                      # unset, which meant the gateway fell to
                                      # its own default of "off" -- and with
                                      # AUTH_MODE=off, ops_allowed() short-
                                      # circuits to True (main.py), so every
                                      # /debug route and the operations
                                      # console were reachable by anyone who
                                      # had the ALB address. Occupancy and
                                      # shed counts are operator data.
                                      #
                                      # "dev" is the local-password verifier:
                                      # real sign-up, real tokens, real
                                      # OPS_ADMINS gating.
                                      #
                                      # CORRECTED: this used to call it "the
                                      # Redis-backed verifier", which was
                                      # true when it was written and is not
                                      # now. ACCOUNTS LIVE IN DYNAMODB --
                                      # user_store.py reads USER_TABLE and
                                      # falls back to ARTIFACT_TABLE, both of
                                      # which this stack sets. Redis is not
                                      # where accounts are kept.
                                      #
                                      # REDIS_URL is still required, for a
                                      # different thing: auth:dev:secret, the
                                      # HS256 signing key the gateway tasks
                                      # claim with SETNX so a token minted by
                                      # one verifies on the other. Losing it
                                      # signs everyone out; it does not lose
                                      # their account. That distinction is
                                      # the entire point of the move.
                                      #
                                      # "cognito" works in the gateway
                                      # (auth.py CognitoVerifier is complete)
                                      # but THIS STACK PROVISIONS NO USER
                                      # POOL, so setting it here would fail at
                                      # startup. Provision one first.
                                      #
                                      # The graded load test is unaffected:
                                      # resolve_identity never rejects, so an
                                      # Artillery run with no credentials is
                                      # anonymous, which is a supported tier.
    "ops_admins": "",                 # SPEC: emails that may open /debug and the
                                      # operations console. Empty = nobody, which
                                      # is the right default on a public ALB:
                                      # occupancy and shed counts are operator
                                      # data. Set with -c ops_admins=a@b.com
    # Admission arithmetic. These three are ONE calculation -- see the
    # assertion below, which refuses to synth if they stop agreeing.
    "max_num_seqs": "8",              # SPEC: vLLM --max-num-seqs, the running
                                      # batch. 8 is the concurrency both the
                                      # ~166 tok/s prediction and the 217.6
                                      # measurement are quoted at, so capacity
                                      # and admission
                                      # are derived from the same number.
                                      # Passed to BOTH the engine and the
                                      # gateway from here, because a gateway
                                      # that thinks the batch is 32 while the
                                      # engine runs 8 admits four times the
                                      # work the GPU can take.
    "queue_depth_max": "30",          # SPEC: how many may WAIT behind the
                                      # batch. Derived in design/13 §4, not
                                      # picked: beyond this, 429 + Retry-After.
    "max_sustainable_rps": "0.83",    # SPEC: drain rate, req/s. Only used to
                                      # check the arithmetic below.
                                      #
                                      # NOT measured, despite what this said
                                      # until 2026-12-13. 0.83 is the
                                      # PREDICTION from the 166 tok/s
                                      # third-party benchmark. Measured mu is
                                      # 1.09 req/s (design/13 section 4;
                                      # evidence/week-final-deploy/08), which
                                      # is what stack.py:1959 and the two
                                      # load-test headers quote.
                                      #
                                      # The prediction is KEPT here on
                                      # purpose: it is the conservative one,
                                      # and this knob only ever makes the
                                      # synth assertion stricter. Raising it
                                      # to 1.09 would widen the timeout budget
                                      # the assertion checks against, which is
                                      # the wrong direction for a value whose
                                      # whole job is to fail early.

    # Token-bucket tiers. The gateway has had a two-tier bucket since the
    # limiter was written -- anonymous keyed by source IP, signed-in keyed by
    # a verified `sub` -- but these four were never passed, so on AWS the
    # buckets ran on limits.py's module defaults and design/13 section 11.2a
    # described `-c` knobs that did not exist. Charged in TOKENS, not
    # requests. The floor check in limits.py refuses to start below
    # max_input + max_context + max_output (9,644 at the defaults), so
    # lowering these is safe to get wrong and raising them is safe outright:
    # admission control is a separate, global cap and is what bounds the GPU.
    "anon_refill_tps": "300",         # SPEC: anonymous bucket refill, tok/s.
    "anon_burst_tokens": "10000",     # SPEC: anonymous bucket depth.
    "user_refill_tps": "1000",        # SPEC: signed-in refill. Higher because
                                      # a verified sub is not forgeable and
                                      # the cost is attributable to an account.
    "user_burst_tokens": "20000",     # SPEC: signed-in bucket depth.
    "generations_per_turn": "1",      # SPEC: how many times the engine runs
                                      # per admitted request. 1 today: the
                                      # search router is a SEPARATE call that
                                      # holds no lease and is shed under
                                      # load, so it is not part of this
                                      # budget. Set to 2 with native tool
                                      # calling, where the tool decision
                                      # moves inside the leased generation
                                      # and the answer needs a second pass
                                      # over a conversation that now
                                      # includes the tool result. See the
                                      # assertion below: changing this and
                                      # nothing else is designed to FAIL the
                                      # synth rather than fail under load.
    "generation_time_s": "9.6",       # SPEC: 200 output tokens at the
                                      # PREDICTED per-request rate (166/8 =
                                      # 20.8 tok/s). The part of the ALB
                                      # budget that is NOT queueing.
                                      # Measured single-slot is 29.2 tok/s ->
                                      # 6.8 s; 9.6 is kept for the same reason
                                      # as max_sustainable_rps above.

    # Network / lifecycle
    "alb_idle_timeout_s": "120",      # SPEC: applies to BOTH ALBs.
                                      # RAISED from 60. Two reasons, and the
                                      # second is a bug the first was hiding.
                                      #
                                      # 1. For stream:false -- which is what
                                      # the graded Artillery run sends -- the
                                      # gateway emits ZERO bytes until
                                      # generation finishes, so the idle
                                      # timeout bounds the WHOLE request, not
                                      # the gap between chunks. At 60 the
                                      # worst admitted request had no margin.
                                      #
                                      # 2. It was EQUAL to
                                      # inference_read_timeout_s (60), so the
                                      # two raced. When the ALB won, the
                                      # client got a 504 the gateway never
                                      # logged and never counted. Ours must
                                      # fire first, always, so a timeout is
                                      # OUR error with OUR reason attached.
    "health_grace_s": "900",          # SPEC: seconds before ECS trusts health
                                      # checks on the INFERENCE service.
                                      # RAISED from 240, which could not work.
                                      # A cold start here is: instance boot,
                                      # then a ~15 GB CUDA image pull, then a
                                      # ~10 GB weight sync from S3, then vLLM
                                      # loading and profiling the KV cache.
                                      # design/13 section 4 measures that at
                                      # 5-8 minutes. At 240 s ECS begins
                                      # honouring an unhealthy target while
                                      # the model is still loading, kills the
                                      # task, and starts a fresh one that
                                      # takes just as long -- a loop that
                                      # never converges and never reports a
                                      # cause. 900 s leaves headroom over the
                                      # measured worst case.
    "gateway_health_grace_s": "60",   # SPEC: the gateway starts in seconds.
                                      # Separate knob, because sharing one
                                      # number with the engine would mean
                                      # waiting 15 minutes to find out a
                                      # Python import was broken.
    "dereg_delay_s": "30",            # SPEC: ONE source of truth. It was
                                      # written out twice, once per target
                                      # group, which is how the two drift:
                                      # the next person tunes the one they
                                      # are looking at. See design/13
                                      # section 2b for why it is 30 and not
                                      # the AWS default 300 -- a deploy must
                                      # not hold a draining task for five
                                      # minutes when the longest in-flight
                                      # request is bounded by the ALB idle
                                      # timeout above.
    "gateway_max_count": "4",         # SPEC: ceiling for gateway autoscaling.

    # Shared state. The single largest correctness gap in the deployed stack:
    # every limiter, the admission counter and the dev user store are written
    # as if this exists, and it did not.
    "cache_replicas": "1",            # read replicas behind the primary
                                      # endpoint. 0 reproduces the original
                                      # single node; 1 enables automatic
                                      # failover and Multi-AZ. See the long
                                      # note at the Cache resource for why
                                      # this stopped being optional.
    "cache_node_type": "cache.t4g.micro",  # SPEC: smallest Graviton node.
                                      # The workload is counters and short
                                      # TTL keys, not a dataset -- 0.5 GiB is
                                      # already more than this needs.
    "cache_engine": "redis",          # SPEC: "redis" or "valkey". Valkey is
                                      # ~20% cheaper here, but engine
                                      # availability varies by region and a
                                      # rejected CreateCacheCluster five days
                                      # before a presentation is not a trade
                                      # worth making. The wire protocol is
                                      # the same either way and redis-py does
                                      # not know the difference -- NOTHING in
                                      # services/ branches on this, and this
                                      # file reads it exactly once, below.
                                      #
                                      # WHY THE TWO ENGINES EXIST AT ALL.
                                      # Redis relicensed at 7.4 to RSALv2 +
                                      # SSPLv1, neither of which is an OSI
                                      # open-source licence; Valkey forked
                                      # from Redis 7.2.4 in March 2024 under
                                      # the Linux Foundation, BSD-3-Clause.
                                      # Compose ran Valkey so a public repo
                                      # did not ship a non-open-source image
                                      # to anyone who cloned it. Local moved
                                      # to Redis on 2026-12-14 to match this
                                      # default: one engine end to end beats
                                      # a licence argument nobody asked about,
                                      # and the evidence suite was re-run to
                                      # keep its stated environment true.
}


class LlmServingStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        def ctx(name: str) -> str:
            value = self.node.try_get_context(name)
            return str(value) if value is not None else DEFAULTS[name]

        def ctx_int(name: str) -> int:
            return int(ctx(name))

        # DERIVED, not demanded. All three store names come from the account
        # and region, computed by the same names.py the storage stack uses,
        # so `cdk deploy --all` needs no arguments and no copied outputs.
        # Context still wins, for a bucket that already exists elsewhere.
        def store_name(key: str, derive) -> str:
            given = self.node.try_get_context(key)
            # ABSENT FIRST. str(None) is "None", which lowercases to the very
            # sentinel below -- so testing the sentinel first turned "no
            # context set" into "deliberately disabled" and silently sent
            # every store back to Redis. Caught by the account-durability
            # check refusing to synth, which is what it is for.
            if given is None:
                return derive(self.account, self.region)
            # "none" is the explicit opt-out, and it has to be a word rather
            # than "" -- an empty context value is indistinguishable from an
            # absent one, so "" could never have meant "deliberately off".
            if str(given).strip().lower() == "none":
                return ""
            if str(given) and not str(given).startswith("REPLACE"):
                return str(given)
            return derive(self.account, self.region)

        model_bucket_name = store_name("model_bucket", names.model_bucket)
        artifact_bucket_name = store_name("artifact_bucket", names.artifact_bucket)
        usage_bucket_name = store_name("usage_bucket", names.usage_bucket)
        artifact_table_name = store_name("artifact_table", names.artifact_table)
        user_table_name = (self.node.try_get_context("user_table")
                           or artifact_table_name)
        # CORRECTED: this was model_key, a single-object name left over from
        # the llama.cpp stack, where the model WAS one GGUF file. vLLM loads a
        # HuggingFace model DIRECTORY, so fetch.py syncs a prefix and reads
        # MODEL_PREFIX -- with os.environ[...], not .get(), so the old name did
        # not degrade: the init container died with a KeyError on every task
        # start and the engine container, which depends on it with condition
        # SUCCESS, never ran at all. The service would have sat at 0 healthy
        # tasks with the real reason three log streams away.
        model_prefix = self.node.try_get_context("model_prefix")
        # Checked here rather than discovered in CloudWatch 8 minutes into a
        # deploy. An empty prefix would also "work" as a sync of the whole
        # bucket, which is worse than failing.
        if not model_prefix or model_prefix.startswith("REPLACE"):
            raise ValueError(
                "Set model_prefix in cdk.json or pass -c model_prefix=PATH "
                "(the S3 prefix holding config.json, the tokenizer and the "
                "safetensors shards, e.g. models/Qwen3-14B-AWQ)."
            )

        # ------------------------------------------------------------------
        # The admission arithmetic, checked here so it cannot drift
        # ------------------------------------------------------------------
        # design/13 §4 states the rule:
        #
        #     queued_wait + generation_time  <  alb_idle_timeout
        #
        # It was prose. Prose does not fail a build, and these four knobs had
        # already drifted apart: the gateway defaulted max_inflight to
        # MAX_NUM_SEQS(32) + QUEUE_DEPTH_MAX(30) = 62, against a measured
        # drain of 0.83 req/s. That is 75 s of queue in front of a 60 s idle
        # timeout -- so the deepest admitted requests were killed by the ALB
        # as 504s, which is exactly the failure admission control exists to
        # convert into a 429. The load test saw timeouts, not shedding.
        #
        # Now it is an assertion. If the numbers stop agreeing, `cdk synth`
        # says so and names the slack, before anything is deployed.
        # NATIVE TOOL CALLING CHANGES THE UNIT OF THIS CALCULATION, and this
        # is the finding worth presenting -- not "we added tool calling",
        # which anyone can do.
        #
        # A tool-calling turn is TWO generations, not one: prefill and decode
        # the tool call, run the tool, then prefill the whole conversation
        # again with the result appended and decode the answer. Every number
        # below assumed one.
        #
        # Worse, the SHEDDING GUARD DISAPPEARS. Today the search router is a
        # side call that is skipped when inflight >= MAX_NUM_SEQS, so the
        # extra GPU work only ever happens at idle (main.py). With native
        # tool calling the decision sits inside the generation whose lease is
        # already held, and cannot be declined under load. An OPTIONAL cost
        # becomes a MANDATORY one, exactly when the system can least afford
        # it.
        #
        # So the multiplier is a deploy-time knob, and the assertion is
        # computed from it. Turning tools on without re-deriving admission
        # now fails `cdk synth` instead of failing as 504s under the TAs'
        # load test.
        gens = float(ctx("generations_per_turn"))
        max_inflight = ctx_int("max_num_seqs") + ctx_int("queue_depth_max")
        # The drain rate falls in proportion: the GPU does `gens` times the
        # work per request, so it finishes 1/gens as many per second.
        effective_rps = float(ctx("max_sustainable_rps")) / gens
        worst_wait_s = max_inflight / effective_rps
        worst_total_s = worst_wait_s + float(ctx("generation_time_s")) * gens
        if worst_total_s >= ctx_int("alb_idle_timeout_s"):
            raise ValueError(
                "Admission would let a request wait longer than the ALB will "
                "hold the connection.\n"
                "  generations/turn  = {} {}\n"
                "  max_inflight      = {} (max_num_seqs {} + queue_depth_max {})\n"
                "  effective drain   = {:.2f} req/s (measured {} / {})\n"
                "  worst queued wait = {:.0f}s\n"
                "  + generation      = {:.0f}s total\n"
                "  alb_idle_timeout  = {}s\n"
                "The deepest admitted requests become 504s instead of being "
                "shed as 429s. Lower queue_depth_max, raise "
                "alb_idle_timeout_s, or leave native tool calling off."
                .format(
                    gens,
                    "(native tool calling)" if gens > 1 else "(single pass)",
                    max_inflight, ctx("max_num_seqs"), ctx("queue_depth_max"),
                    effective_rps, ctx("max_sustainable_rps"), gens,
                    worst_wait_s, worst_total_s,
                    ctx_int("alb_idle_timeout_s")))

        # THE ALB IS NOT THE TIGHTEST BOUND, and treating it as the only one
        # is how the assertion above could pass while the system still 504s.
        #
        # The gateway always asks the engine for `stream: True`, whatever the
        # client asked for (main.py). So INFERENCE_READ_TIMEOUT_S -- the
        # longest permitted silence between chunks -- bounds the wait for the
        # FIRST chunk, and the wait for the first chunk is precisely
        # worst_wait_s: the time a request spends queued inside vLLM before it
        # is scheduled. Nothing is emitted while it waits.
        #
        # The admission lease does NOT need its own term here. Its TTL is
        # read_timeout + 30, and LeaseHeartbeat renews it from the token loop
        # -- so it is unrenewed for exactly the queued wait, which the check
        # below already bounds by the smaller of the two numbers.
        #
        # At the shipped defaults this is the binding constraint and it is
        # close: 38 / 0.83 = 45.8 s against 60 s. The ALB check above shows
        # 2.2x of headroom; the real figure is 1.31x. And at
        # generations_per_turn=2 the wait is 91.6 s -- which the ALB check
        # PASSES at 110.8 < 120 while blowing this one by 31 s. The guard that
        # exists to stop tool calling being enabled without re-deriving
        # admission was letting exactly that through.
        read_timeout_s = ctx_int("inference_read_timeout_s")
        if worst_wait_s >= read_timeout_s:
            raise ValueError(
                "The deepest admitted request waits longer than the gateway "
                "will wait for the engine's first token.\n"
                "  generations/turn    = {} {}\n"
                "  max_inflight        = {} (max_num_seqs {} + queue_depth_max {})\n"
                "  effective drain     = {:.2f} req/s\n"
                "  worst queued wait   = {:.0f}s\n"
                "  inference_read_timeout_s = {}s\n"
                "The gateway streams from the engine, so this timeout bounds "
                "the wait for the FIRST chunk, which is the queued wait "
                "above. Past it httpx raises and the gateway returns 504 -- "
                "the failure admission control exists to convert into a 429, "
                "and load-test.yml calls a 504 a bug rather than a result. "
                "Raising alb_idle_timeout_s does NOT help. Lower "
                "queue_depth_max, raise inference_read_timeout_s (keeping it "
                "under alb_idle_timeout_s), or leave native tool calling off."
                .format(
                    gens,
                    "(native tool calling)" if gens > 1 else "(single pass)",
                    max_inflight, ctx("max_num_seqs"), ctx("queue_depth_max"),
                    effective_rps, worst_wait_s, read_timeout_s))

        # Accounts must land somewhere that survives the cache node. Checked
        # at synth rather than discovered when ElastiCache is replaced during
        # maintenance and every account in the demo is gone -- a failure with
        # no error, no log line and no way to tell it from "nobody signed up".
        if ctx("auth_mode") == "dev" and not (user_table_name
                                              or artifact_table_name):
            raise ValueError(
                "auth_mode=dev creates real accounts, but no table is "
                "configured, so they would be written to the ElastiCache "
                "replication group -- which has a replica but no snapshots, "
                "so it survives a node failure and not a teardown. "
                "Losing it would take every account with it.\n"
                "  You have to have asked for this: the table name is "
                "DERIVED from the account and region unless something turns "
                "it off, so reaching here means -c artifact_table=none (or "
                "the same for user_table). Drop that flag.\n"
                "  Or, for a load-test-only deploy that needs no accounts at "
                "all: -c auth_mode=off.")

        # auth_mode=cognito is a real, finished verifier (services/gateway/
        # auth.py CognitoVerifier: RS256 against the pool's JWKS, with the
        # issuer, expiry and client id all checked) behind the same
        # TokenVerifier interface as the other two. What this STACK does not
        # do is create a user pool, and the SPA has no hosted-UI redirect --
        # /v1/auth/login and /v1/auth/signup are served only when the
        # verifier is a DevVerifier, so flipping this flag alone does not
        # fail, it just 404s every sign-in and the dialog reads "That didn't
        # work. Try again." forever. Refuse at synth instead, and name what
        # is missing, so the swap-in stays an honest roadmap item rather than
        # a trap for whoever tries the flag.
        if ctx("auth_mode") == "cognito":
            raise ValueError(
                "auth_mode=cognito selects a verifier that is implemented "
                "and correct, but this stack provisions no Cognito user "
                "pool and the SPA has no hosted-UI redirect.\n"
                "  Deploying it needs: a UserPool and UserPoolClient in this "
                "file, COGNITO_REGION / COGNITO_USER_POOL_ID / "
                "COGNITO_CLIENT_ID on the gateway container, a callback "
                "route in the SPA, and a CloudFront behaviour for it.\n"
                "  Until then the shipped mode is -c auth_mode=dev, which "
                "produces the same verified `sub` the rate limiter bills "
                "against -- see design/13 section 11.5.")

        # Our own timeout must fire BEFORE the ALB's, or a slow upstream is a
        # 504 we never logged and never counted. They used to be equal.
        if ctx_int("inference_read_timeout_s") >= ctx_int("alb_idle_timeout_s"):
            raise ValueError(
                "inference_read_timeout_s ({}) must be less than "
                "alb_idle_timeout_s ({}), or the ALB kills the connection "
                "first and the gateway never sees the failure it caused."
                .format(ctx("inference_read_timeout_s"),
                        ctx("alb_idle_timeout_s")))

        # ------------------------------------------------------------------
        # Network
        # ------------------------------------------------------------------
        # Two AZs, one NAT. The default subnet layout that gives:
        #   public  x2  -- the internet-facing ALB, the NAT, the IGW
        #   private x2  -- BOTH ECS services and the internal ALB
        # Nothing has a public IP; everything outbound leaves through the NAT.
        # max_azs is a knob because capacity is not uniform across zones and
        # this stack has already been held hostage by that once -- see the
        # DEFAULTS entry. nat_gateways stays at 1: the extra zones exist to
        # give the ASG somewhere to land, not to survive a zone outage, and a
        # NAT per zone would triple a standing cost for resilience this
        # deployment does not claim.
        vpc = ec2.Vpc(self, "Vpc", max_azs=ctx_int("vpc_max_azs"),
                      nat_gateways=1)

        # S3 reached WITHOUT leaving the VPC.
        #
        # A gateway endpoint is a route table entry, not an ENI: no hourly
        # charge, no per-GB charge, nothing to scale. Without it the model
        # download -- which is the single largest transfer this stack ever
        # makes, an entire quantised 14B -- went out through the NAT gateway
        # and was billed per gigabyte on the way in. It also means the one
        # dependency the inference tier has on the internet is no longer a
        # dependency on the internet at all, which is what makes moving that
        # tier to an isolated subnet a small change later rather than a large
        # one. See ARCHITECTURE.md for what else that move would need.
        vpc.add_gateway_endpoint(
            "S3Endpoint", service=ec2.GatewayVpcEndpointAwsService.S3)

        # container_insights=True is deprecated; ENABLED is the same thing
        # under the new name. Not ENHANCED, which adds per-container metrics
        # at a per-observation price -- the dashboard below reads ALB and our
        # own namespace, so nothing here would use them.
        cluster = ecs.Cluster(
            self, "Cluster", vpc=vpc,
            container_insights_v2=ecs.ContainerInsights.ENABLED,
        )

        # ------------------------------------------------------------------
        # GPU capacity for the inference tier
        # ------------------------------------------------------------------
        # The gateway stays on Fargate -- it is a small async Python process
        # and serverless capacity is exactly right for it. Only the engine
        # needs hardware Fargate does not rent.
        #
        # AmiHardwareType.GPU is doing more work than its name suggests: that
        # AMI ships the NVIDIA driver and the nvidia-container-runtime hook
        # already wired into Docker. On a plain ECS AMI the task places, the
        # container starts, and vLLM exits because it cannot see a device --
        # a failure that looks like a vLLM bug and is not.
        #
        # AL2023, not AL2: Amazon Linux 2 left standard support in June 2025,
        # and the newer L4 (Ada, sm_89) wants a driver recent enough for the
        # awq_marlin kernels entrypoint.sh relies on.
        gpu_asg = autoscaling.AutoScalingGroup(
            self,
            "InferenceAsg",
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
            instance_type=ec2.InstanceType(ctx("inference_instance_type")),
            machine_image=ecs.EcsOptimizedImage.amazon_linux2023(ecs.AmiHardwareType.GPU),
            # max == desired, deliberately. At max 1 the ASG replaces an
            # unhealthy instance by terminating first and launching second,
            # so it never holds two at once -- which is a brief outage, and
            # is also what keeps the tier inside an 8 vCPU quota without
            # having to reason about overlap during a replacement.
            min_capacity=0,
            max_capacity=ctx_int("inference_count"),
            desired_capacity=ctx_int("inference_count"),
            block_devices=[
                autoscaling.BlockDevice(
                    device_name="/dev/xvda",
                    volume=autoscaling.BlockDeviceVolume.ebs(
                        ctx_int("inference_root_volume_gb"),
                        volume_type=autoscaling.EbsDeviceVolumeType.GP3,
                        delete_on_termination=True,
                        encrypted=True,
                    ),
                )
            ],
            # SPEC: IMDSv2 only. The instance role can read S3 and write logs,
            # and IMDSv1 hands those credentials to anything that can make an
            # unauthenticated GET from the host -- including, in a stack whose
            # whole point is running model output, a request the model talked
            # something into making. design/15 section 6 rejects code
            # execution partly on this ground; requiring a PUT for a session
            # token is the cheap half of that argument, so it is on.
            require_imdsv2=True,
        )

        # CAPACITY IS NOT GUARANTEED, and this stack found that out the hard
        # way. A deploy on 2026-12-13 sat unable to place the inference task
        # because EC2 had no g6.xlarge in EITHER of this VPC's zones:
        #
        #   "We currently do not have sufficient g6.xlarge capacity in the
        #    Availability Zone you requested (us-east-1a) ... you can
        #    currently get g6.xlarge capacity by ... choosing us-east-1b,
        #    us-east-1c, us-east-1d, us-east-1f"
        #
        # max_azs=2 means there was nowhere else to go. Widening the VPC is
        # not the cheap fix it sounds like: CDK slices the VPC CIDR across
        # max_azs, so 2 -> 3 re-slices every subnet and cascades into
        # replacing the NAT, both load balancers, the cache and everything
        # attached.
        #
        # A mixed instances policy is the cheap fix: the ASG tries these in
        # order and takes the first with capacity, so a shortage in one
        # instance family stops being an outage.
        #
        #   g6.xlarge   L4    24 GB  $0.8048/hr   <- first, because cheapest
        #   g5.xlarge   A10G  24 GB  $1.0060/hr   +25%
        #   g6e.xlarge  L40S  48 GB  more again
        #
        # This buys AVAILABILITY, not a cheaper bill. All three carry at
        # least 24 GB, which is what a 14B AWQ model (~10 GB of weights plus
        # a KV cache) needs, so the fallback changes the bill and not the
        # behaviour. All are 4 vCPU, so any fits the 8 vCPU G-family quota
        # with room for a replacement.
        #
        # WHY AN ESCAPE HATCH AND NOT autoscaling.MixedInstancesPolicy:
        # the L2 requires its own ec2.LaunchTemplate, which would mean
        # rebuilding the instance role, the ECS user data and the capacity
        # provider wiring by hand -- replacing working, security-reviewed
        # configuration (IMDSv2 below among it) to add three strings. The
        # escape hatch moves the launch template CDK already built into the
        # mixed policy and leaves everything else alone.
        #
        # No spot, deliberately: prioritized with OnDemandBaseCapacity 1. A
        # spot interruption mid-generation drops every in-flight stream, and
        # this system is one GPU with nothing to fail over to.
        _cfn_asg = gpu_asg.node.default_child
        _lt = gpu_asg.node.find_child("LaunchTemplate").node.default_child
        _instance_types = [ctx("inference_instance_type")] + [
            x.strip() for x in ctx("inference_instance_fallbacks").split(",")
            if x.strip()
        ]
        _cfn_asg.add_property_override(
            "MixedInstancesPolicy",
            {
                "LaunchTemplate": {
                    # The SAME launch template, moved rather than rebuilt --
                    # but spelled out by hand, because a property override
                    # bypasses CDK's key mapper. Passing _cfn_asg.launch_template
                    # straight through rendered {"version":..., "launchTemplateId":...}
                    # in CDK's internal camelCase, which CloudFormation does
                    # not accept. Caught by reading the synthesised template;
                    # synth itself was perfectly happy.
                    "LaunchTemplateSpecification": {
                        "LaunchTemplateId": _lt.ref,
                        "Version": _lt.attr_latest_version_number,
                    },
                    "Overrides": [{"InstanceType": t} for t in _instance_types],
                },
                "InstancesDistribution": {
                    "OnDemandAllocationStrategy": "prioritized",
                    "OnDemandBaseCapacity": 1,
                    "OnDemandPercentageAboveBaseCapacity": 100,
                },
            },
        )
        # CloudFormation rejects an ASG carrying BOTH, so the one CDK set at
        # the top level has to go now that it lives inside the policy.
        _cfn_asg.add_property_deletion_override("LaunchTemplate")

        capacity_provider = ecs.AsgCapacityProvider(
            self,
            "GpuCapacityProvider",
            auto_scaling_group=gpu_asg,
            # SPEC: both OFF, deliberately.
            #
            # Managed scaling lets ECS drive the ASG from task demand. With
            # one pinned task it has nothing to decide, and it brings managed
            # termination protection with it -- which protects the instance
            # from being terminated while a task runs. That is correct in
            # production and actively hostile to a demo: `cdk destroy` then
            # blocks on an ASG it is not allowed to scale in, and the stack
            # sits in DELETE_IN_PROGRESS until the protection is cleared by
            # hand. Off here; say why if asked rather than pretending it is
            # the production default.
            enable_managed_scaling=False,
            enable_managed_termination_protection=False,
        )
        cluster.add_asg_capacity_provider(capacity_provider)

        x86 = ecs.RuntimePlatform(
            cpu_architecture=ecs.CpuArchitecture.X86_64,
            operating_system_family=ecs.OperatingSystemFamily.LINUX,
        )

        def image_for(service: str) -> ecs.ContainerImage:
            """Build context per service.

            CORRECTED. Every service used to be built with its own directory
            as the context, which is right for two of the three and silently
            fatal for the Gateway: its Dockerfile is multi-stage and its first
            stage does `COPY ui/package.json`, because the SPA is baked into
            the same image (design/13 section 9, Option D). `ui/` lives at
            app/, one level ABOVE services/gateway/, and Docker cannot copy
            from outside its context -- so `cdk deploy` failed at asset build
            with a COPY error, before CloudFormation was ever called.

            docker-compose.yml had this right all along (context: `.`,
            dockerfile: services/gateway/Dockerfile) and the Dockerfile's own
            header says so in capitals. Only CDK disagreed, which is why local
            builds passed and the deploy did not.
            """
            # Builder joins Gateway on this branch for the same reason, one
            # level down: services/builder/Dockerfile does
            # `COPY services/gateway/requirements.txt` and
            # `COPY services/gateway/artifacts.py`, because the extracted
            # service runs the gateway's OWN builders rather than a second
            # copy of them. Build it with services/builder/ as the context and
            # both COPYs reach outside it and the asset build fails.
            # Worker joins them: services/worker/Dockerfile does
            # `COPY services/worker/main.py`, which reaches outside
            # services/worker/ exactly as the other two do.
            if service in ("Gateway", "Builder", "Worker"):
                return ecs.ContainerImage.from_asset(
                    APP_ROOT,
                    file=os.path.join("services", SERVICE_DIRS[service], "Dockerfile"),
                    platform=ecr_assets.Platform.LINUX_AMD64,
                )
            return ecs.ContainerImage.from_asset(
                os.path.join(SERVICES_ROOT, SERVICE_DIRS[service]),
                platform=ecr_assets.Platform.LINUX_AMD64,
            )

        def log_group(name: str) -> logs.LogGroup:
            return logs.LogGroup(
                self,
                name + "Logs",
                retention=logs.RetentionDays.ONE_WEEK,
                removal_policy=RemovalPolicy.DESTROY,
            )

        idle_timeout = Duration.seconds(ctx_int("alb_idle_timeout_s"))

        # ------------------------------------------------------------------
        # Inference tier: ModelFetcher (init) + llama-server
        # ------------------------------------------------------------------
        model_bucket = s3.Bucket.from_bucket_name(self, "ModelBucket", model_bucket_name)

        # EC2, not Fargate -- see the capacity provider above.
        #
        # network_mode is pinned to AWS_VPC so nothing downstream changes: the
        # task keeps its own ENI and its own security group, and the internal
        # ALB keeps targeting it by IP. The EC2 default (BRIDGE) would have
        # meant host port mapping and an instance-level security group, and
        # the ALB wiring below would have had to be rewritten.
        #
        # Note there is no task-level cpu/memory here. On EC2 those are set
        # per container, and the instance type is the real budget.
        inf_task = ecs.Ec2TaskDefinition(
            self,
            "InferenceTask",
            network_mode=ecs.NetworkMode.AWS_VPC,
        )
        # Shared scratch volume for the weights. On EC2 this is a Docker
        # volume on the instance root disk -- which is why that disk was
        # sized above. It also outlives the task, so fetch.py's "already
        # present" short circuit now genuinely skips a 10 GB download when a
        # task restarts on the same instance; under Fargate it never could.
        inf_task.add_volume(name="models")
        model_bucket.grant_read(inf_task.task_role)
        # WRITE, only so the fetcher can seed an empty prefix from HuggingFace
        # and leave S3 populated for every cold start after it. Without this
        # the fallback downloads 10 GB over the NAT on EVERY start, because it
        # could never record the result -- which is worse than not having it.
        # PutObject ONLY, written out rather than using grant_write, which
        # also hands over s3:DeleteObject*. Seeding adds objects; nothing in
        # this container ever removes one, and the weights are the single
        # artifact in this system that takes ~10 GB and an hour to replace.
        if ctx("model_repo"):
            inf_task.task_role.add_to_policy(iam.PolicyStatement(
                actions=["s3:PutObject", "s3:AbortMultipartUpload"],
                resources=[model_bucket.arn_for_objects(model_prefix + "/*")],
            ))

        inf_logs = log_group("Inference")

        fetcher = inf_task.add_container(
            "ModelFetcher",
            image=image_for("ModelFetcher"),
            essential=False,
            # SOFT limit. ECS adds every container's reservation when it looks
            # for an instance with room, including this one, which exits
            # before the engine starts. A hard limit here would permanently
            # subtract its size from what the engine may ask for.
            memory_reservation_mib=512,
            # These three names are fetch.py's contract. MODEL_PATH was a
            # fourth that nothing has ever read.
            environment={
                "MODEL_BUCKET": model_bucket_name,
                "MODEL_PREFIX": model_prefix,
                "MODEL_DIR": "/models/model",
                # Empty disables the fallback and restores the old behaviour:
                # an empty prefix is an error. Set, it is the repo to seed
                # from. Same model as model_prefix names, which is why both
                # live in cdk.json rather than one being hardcoded.
                "MODEL_REPO": ctx("model_repo"),
            },
            logging=ecs.LogDrivers.aws_logs(stream_prefix="fetcher", log_group=inf_logs),
        )
        fetcher.add_mount_points(
            ecs.MountPoint(container_path="/models", source_volume="models", read_only=False)
        )

        server = inf_task.add_container(
            "Inference",
            image=image_for("Inference"),
            essential=True,
            # SPEC: the cards. ECS places this task only on an instance with
            # this many GPUs unclaimed, and the agent passes them through to
            # the container. Without it the task places on the GPU instance
            # and still cannot see a device.
            gpu_count=ctx_int("inference_gpu_count"),
            memory_limit_mib=ctx_int("inference_memory"),
            # CORRECTED. Every one of these used to be an LLAMA_* name
            # inherited from the llama.cpp stack, and entrypoint.sh -- which
            # has run vLLM since the engine swap -- reads NONE of them. The
            # engine therefore came up on its own defaults, including
            # --max-num-seqs 32, while the gateway's admission arithmetic and
            # the measured 0.83 req/s both assumed 8. Dead configuration that
            # looks live is worse than no configuration: the console showed
            # the intent and the process ignored it.
            environment={
                "MODEL_DIR": "/models/model",
                "SERVED_MODEL_NAME": ctx("served_model_name"),
                # THE number. The gateway is given the same one below, so the
                # batch size the engine runs and the batch size admission
                # believes in cannot disagree.
                "MAX_NUM_SEQS": ctx("max_num_seqs"),
                "MAX_MODEL_LEN": ctx("inference_ctx"),
                "VLLM_PORT": "8080",
            },
            port_mappings=[ecs.PortMapping(container_port=8080)],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="inference", log_group=inf_logs),
        )
        server.add_mount_points(
            ecs.MountPoint(container_path="/models", source_volume="models", read_only=True)
        )
        server.add_container_dependencies(
            ecs.ContainerDependency(
                container=fetcher,
                condition=ecs.ContainerDependencyCondition.SUCCESS,
            )
        )

        inf_sg = ec2.SecurityGroup(
            self, "InferenceSg", vpc=vpc, description="Inference tasks", allow_all_outbound=True
        )
        inf_service = ecs.Ec2Service(
            self,
            "InferenceService",
            cluster=cluster,
            task_definition=inf_task,
            desired_count=ctx_int("inference_count"),
            security_groups=[inf_sg],
            enable_execute_command=True,
            health_check_grace_period=Duration.seconds(ctx_int("health_grace_s")),
            capacity_provider_strategies=[
                ecs.CapacityProviderStrategy(
                    capacity_provider=capacity_provider.capacity_provider_name,
                    weight=1,
                )
            ],
            # SPEC: no circuit breaker on THIS service, unlike the gateway.
            # A rollback needs a previous task definition that was known good,
            # and the thing most likely to fail here is the first deploy --
            # where there is nothing to roll back to, and where a rollback
            # would destroy the logs that say why. The engine is one task on
            # one instance; read the log and redeploy.
            min_healthy_percent=0,
            max_healthy_percent=100,
        )

        internal_alb = elbv2.ApplicationLoadBalancer(
            self,
            "InternalAlb",
            vpc=vpc,
            internet_facing=False,
            idle_timeout=idle_timeout,
        )
        inf_listener = internal_alb.add_listener(
            "InferenceListener",
            port=8080,
            protocol=elbv2.ApplicationProtocol.HTTP,  # explicit: non-standard port
            open=False,
        )
        inf_listener.add_targets(
            "InferenceTargets",
            port=8080,
            protocol=elbv2.ApplicationProtocol.HTTP,
            targets=[
                inf_service.load_balancer_target(
                    container_name="Inference", container_port=8080
                )
            ],
            health_check=elbv2.HealthCheck(
                path="/health",  # llama-server returns 503 while the model loads
                interval=Duration.seconds(15),
                timeout=Duration.seconds(5),
                healthy_threshold_count=2,
                unhealthy_threshold_count=3,
            ),
            deregistration_delay=Duration.seconds(ctx_int("dereg_delay_s")),
        )

        # ------------------------------------------------------------------
        # Shared state: ElastiCache
        # ------------------------------------------------------------------
        # WHY THIS IS NOT OPTIONAL, even at one task.
        #
        # limits.py reads REDIS_URL at import. Unset, `Limiter.redis` is None
        # and every limit becomes a no-op -- the token bucket, the admission
        # counter, the output budget. The process does not warn and does not
        # fail; it serves every request it is given. So the stack as deployed
        # had NONE of the three features this project is actually graded on,
        # while the same code passed every local test against compose's
        # redis. That is the worst shape a defect can have: correct in
        # development, silently absent in production.
        #
        # At gateway_count=2 it is worse than absent. auth.resolve_dev_secret
        # shares the dev signing secret through SETNX, so without a shared
        # store each task mints its own: sign in through task A, get a 401
        # from task B, at random, forever.
        cache_sg = ec2.SecurityGroup(
            self, "CacheSg", vpc=vpc,
            description="ElastiCache, reachable only from the gateway tasks",
            allow_all_outbound=False,
        )
        cache_subnets = elasticache.CfnSubnetGroup(
            self,
            "CacheSubnets",
            description="Private subnets for the gateway's shared state",
            subnet_ids=vpc.select_subnets(
                subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS).subnet_ids,
        )
        # REPLICATION GROUP, not CfnCacheCluster, even at zero replicas.
        #
        # One resource type for both shapes, so cache_replicas is a number
        # rather than a branch, and the replicated and unreplicated stacks are
        # the SAME code path. A knob that selects between two constructs is
        # two things to keep correct and makes the comparison worthless.
        cache_replicas = ctx_int("cache_replicas")
        cache_ha = cache_replicas > 0
        cache = elasticache.CfnReplicationGroup(
            self,
            "Cache",
            replication_group_description="Gateway shared state: limits, leases, sessions",
            engine=ctx("cache_engine"),
            cache_node_type=ctx("cache_node_type"),
            num_cache_clusters=1 + cache_replicas,
            # Both of these REQUIRE a replica, so they track the knob.
            automatic_failover_enabled=cache_ha,
            multi_az_enabled=cache_ha,
            # SPEC, AMENDED BELOW: one node, no replica, no automatic failover. Everything
            # kept here is derivable or short lived -- rate-limit windows,
            # in-flight counts, a dev signing secret. A replication group
            # would roughly double the bill to protect state whose whole
            # purpose is to be transient.
            #
            # That sentence was briefly FALSE and is worth recording. When
            # auth_mode began defaulting to "dev", this node also started
            # holding user accounts at user:<email> -- sub, email, display
            # name, a PBKDF2-SHA256 hash with a per-user salt. Neither
            # derivable nor transient, in a store with no snapshots. Accounts
            # now live in DynamoDB (see user_table in DEFAULTS and
            # user_store.py), which is what makes the first paragraph true
            # again rather than aspirational.
            #
            # What is STILL here and still has no TTL is auth:dev:secret.
            # Losing it signs every user out, because their JWTs stop
            # verifying -- but the accounts survive, so they sign back in.
            # A session, not data. That is the whole difference the move
            # bought, and it is why one node is still the right answer.
            #
            # Two things would change this. artifact_bucket left empty, which
            # puts the artifact BYTES here too -- called out in the
            # artifact_bucket SPEC note above. And anything that had to keep
            # state until tomorrow, which nothing in this stack now does.
            #
            # AMENDMENT -- and it is the same change that caused it.
            #
            # The argument above is about DURABILITY, and it is still right:
            # nothing here needs to survive to tomorrow. But f082b0e changed
            # what a cache outage COSTS, and that is a different axis:
            #
            #   before: Redis dies -> every task fails open, limits silently
            #           off, system keeps serving. Wrong, but serving.
            #   after:  Redis dies -> running tasks still fail open
            #           mid-flight (deliberate), but any task that RESTARTS
            #           refuses to start. The circuit breaker rolls the
            #           deployment back, and the service drifts toward zero
            #           healthy tasks.
            #
            # So the single node stopped being "a cache we can lose" and
            # became a hard startup dependency for the whole gateway tier.
            # That was not traded for deliberately; it arrived as a
            # consequence of fixing something else, which is the usual way
            # availability is lost.
            #
            # A replica is cache.t4g.micro at $0.0128/hr -- about 25 cents
            # across a full demo day -- to remove a single point of failure
            # from the tier that admits every request. Compare the GPU at
            # $0.8048/hr, which is 63x more and buys no redundancy at all.
            #
            # It is a KNOB rather than a constant because the claim "this
            # survives losing the primary" is testable: `aws elasticache
            # test-failover` promotes the replica while load is running, and
            # the gateway should keep answering. An untested HA claim is
            # worth less than an honest single node.
            # security_group_ids, not vpc_security_group_ids: the replication
            # group spells this differently from CfnCacheCluster.
            security_group_ids=[cache_sg.security_group_id],
            cache_subnet_group_name=cache_subnets.ref,
        )
        # No explicit dependency needed: cache_subnet_group_name above is a
        # Ref, and CloudFormation orders on references.
        # Fn::GetAtt on the cache endpoint. This SHOULD imply a dependency,
        # and for the CfnOutput below it behaved: that resolved to the real
        # address. The gateway task definition, built from the very same
        # string and emitting a byte-identical Fn::Join, got "redis://:".
        #
        # CloudFormation evaluates an Output at the end of the stack
        # operation and a resource property when that resource is created, so
        # the attribute was still empty at task-definition time. The explicit
        # dependency below is the belt; limits.py refusing to start on a
        # host-less URL is the braces, and the braces are what actually
        # protects you, because this is an AWS-side ordering behaviour rather
        # than something the template can promise.
        # NOTE THE ATTRIBUTE NAMES. CfnCacheCluster exposes
        # RedisEndpoint.Address; a replication group exposes
        # PrimaryEndPoint.Address instead -- and it is the primary endpoint
        # that matters, because that is the name ElastiCache repoints at the
        # replica during a failover. Using a node address here would survive
        # synth, deploy, and every test except the one failover this exists
        # for.
        #
        # This is also the exact Fn::GetAtt path that produced "redis://:".
        # The difference now is that limits.py refuses to start on a
        # host-less URL, so getting this wrong fails the deploy loudly
        # instead of serving for 45 minutes with every limit off.
        redis_url = "redis://{}:{}".format(
            cache.attr_primary_end_point_address, cache.attr_primary_end_point_port)

        # ------------------------------------------------------------------
        # Builder tier: document assembly, off the gateway's process
        # ------------------------------------------------------------------
        # See the builder_* entries in DEFAULTS for why this is extracted at
        # all -- the short version is blast radius and credentials, not
        # throughput.
        # Why it is a FUNCTION and not a task was a separate question from
        # why it is extracted at all, and it was settled by measurement on
        # AWS, 2026-12-13, running one fixture through both:
        #
        #                     first call   warm       billed
        #   Fargate task       0.254 s     0.143 s    $18.02/month, always
        #   Lambda function    2.165 s     0.192 s    $0.005 per 1,000 builds
        #
        # Break-even is ~3.5 MILLION builds a month. This system does single
        # digits a minute at its measured peak, so the always-on task spent
        # 720 hours a month to do roughly 20 seconds of work.
        #
        # Two things the cost line hides, both real:
        #
        #   Lambda is SLOWER warm at the client -- 192 ms against 143 ms --
        #   while being FASTER inside it, 11.2 ms against 15.6. The ~60 ms
        #   gap is ALB->Lambda invoke overhead, charged on every call rather
        #   than once per idle period.
        #
        #   A burst of N uploads pays N cold starts here, where one warm
        #   container would have serialized them. Cold start is 656.75 ms,
        #   measured twice 13 ms apart, and it lands on a turn already
        #   waiting ~7 s for the model.
        #
        # The Fargate branch that produced the left-hand column was deleted
        # once the choice was made, rather than kept as a knob nobody would
        # run again. It is still in git history, and the server it shared
        # code with is still services/builder/main.py, which docker-compose
        # runs for local development. Both import core.py -- which is why the
        # two columns above compare two deployments of ONE program rather
        # than two programs that happen to agree.
        #
        # NOT IN THE VPC, deliberately. An ALB reaches a Lambda target
        # through the Lambda service API rather than through the VPC, so
        # there is no ENI to attach -- which also means none of the
        # cold-start cost that VPC attachment used to carry. The function
        # needs no VPC access of its own: it takes specs and returns bytes.
        builder_fn = lambda_.DockerImageFunction(
            self,
            "BuilderFunction",
            code=lambda_.DockerImageCode.from_image_asset(
                APP_ROOT,
                file=os.path.join("services", "builder", "Dockerfile.lambda"),
                platform=ecr_assets.Platform.LINUX_AMD64,
            ),
            memory_size=ctx_int("builder_lambda_memory"),
            # Generous against a build measured at 22-73 ms, because the
            # number that matters here is COLD START, not steady state, and a
            # timeout that fired during init would be diagnosed as a build
            # failure.
            timeout=Duration.seconds(30),
            environment={
                "MAX_SPECS_PER_CALL": ctx("max_specs_per_call"),
                "TRACE_SAMPLE_RATE": ctx("trace_sample_rate"),
            },
            log_retention=logs.RetentionDays.ONE_WEEK,
            # NOTE what is absent, because it is the point: no REDIS_URL, no
            # ARTIFACT_BUCKET, no ARTIFACT_TABLE, no USER_TABLE, no AUTH_MODE,
            # and an execution role left at its CDK default -- CloudWatch Logs
            # and nothing else. The builder takes specs and returns bytes. It
            # cannot read a user's artifacts because it does not know they
            # exist. A compromised document parser gets a sandbox and no
            # credentials.
        )

        # A second listener on the ALB the gateway already talks to, rather
        # than a second load balancer. Port 8090 because 8080 is the engine.
        builder_listener = internal_alb.add_listener(
            "BuilderListener",
            port=8090,
            protocol=elbv2.ApplicationProtocol.HTTP,  # explicit: non-standard port
            open=False,
        )
        builder_listener.add_targets(
            "BuilderTargets",
            targets=[elbv2_targets.LambdaTarget(builder_fn)],
            # ALB health checks against a Lambda target are OFF by default,
            # and left off. A health check would invoke the function every
            # 15 s forever -- a paid keep-warm dressed as monitoring. On a
            # function billed per invocation that is the one habit that could
            # make this cost more than the task it replaced: 172,800 idle
            # invocations a month to answer a question nothing asked.
            health_check=elbv2.HealthCheck(enabled=False),
        )
        builder_url = "http://{}:8090".format(internal_alb.load_balancer_dns_name)

        # ------------------------------------------------------------------
        # The usage event bus: SNS -> SQS, with a dead-letter queue.
        #
        # Declared HERE, before the gateway, because the gateway is the
        # publisher and needs the topic ARN in its environment. The consumer
        # is the analytics worker further down.
        # ------------------------------------------------------------------
        usage_dlq = sqs.Queue(
            self,
            "UsageDlq",
            retention_period=Duration.days(ctx_int("usage_retention_days")),
            enforce_ssl=True,
        )
        usage_queue = sqs.Queue(
            self,
            "UsageQueue",
            visibility_timeout=Duration.seconds(ctx_int("usage_visibility_s")),
            retention_period=Duration.days(ctx_int("usage_retention_days")),
            enforce_ssl=True,
            # The thing the Redis stream could not do. After this many
            # deliveries SQS moves the message here instead of redelivering
            # forever, so one unparseable row cannot block the queue behind
            # it -- and it is still READABLE, which "dropped by MAXLEN" was
            # not.
            dead_letter_queue=sqs.DeadLetterQueue(
                max_receive_count=ctx_int("usage_dlq_max_receives"),
                queue=usage_dlq,
            ),
        )
        usage_topic = sns.Topic(
            self, "UsageTopic", display_name="INFO7375 usage events")
        # raw_message_delivery: without it SQS receives the SNS envelope and
        # every consumer has to unwrap Message from a JSON wrapper. With it
        # the body IS the published JSON, which is what the worker parses.
        usage_topic.add_subscription(
            sns_subs.SqsSubscription(usage_queue, raw_message_delivery=True))

        # ------------------------------------------------------------------
        # Gateway tier
        # ------------------------------------------------------------------
        gw_task = ecs.FargateTaskDefinition(
            self,
            "GatewayTask",
            cpu=ctx_int("gateway_cpu"),
            memory_limit_mib=ctx_int("gateway_memory"),
            runtime_platform=x86,
        )
        gw_task.add_container(
            "Gateway",
            image=image_for("Gateway"),
            essential=True,
            environment={
                "INFERENCE_URL": "http://{}:8080".format(internal_alb.load_balancer_dns_name),
                # Set, so remote_builder.py's RemoteBuilder is selected over
                # the in-process path. Unset, this same image is the monolith
                # -- one variable, so the two shapes stay comparable in AWS
                # exactly as they are in docker-compose.
                "BUILDER_URL": builder_url,
                "INFERENCE_READ_TIMEOUT_S": ctx("inference_read_timeout_s"),
                # The same two numbers the assertion at the top of this stack
                # checked, and the same MAX_NUM_SEQS the engine was given.
                # Neither was passed at all before, so the gateway fell back
                # to its own defaults (32 + 30 = 62 in flight) against an
                # engine running 8 -- admission permitting four times the
                # work the GPU could take, and a queue deeper than the ALB
                # would wait.
                "MAX_NUM_SEQS": ctx("max_num_seqs"),
                "QUEUE_DEPTH_MAX": ctx("queue_depth_max"),
                # The two-tier token bucket. Same omission as the pair above:
                # built, tested, and never passed, so both tiers ran on the
                # module defaults and could not be moved for a demo.
                "ANON_REFILL_TPS": ctx("anon_refill_tps"),
                "ANON_BURST_TOKENS": ctx("anon_burst_tokens"),
                "USER_REFILL_TPS": ctx("user_refill_tps"),
                "USER_BURST_TOKENS": ctx("user_burst_tokens"),
                # The line that turns the limiters on. See the ElastiCache
                # block above for what its absence did.
                "REDIS_URL": redis_url,
                # ADDED. The async tail is the deployed path now, not a local
                # experiment: SnsSink publishes each usage event to the topic
                # above, SQS holds it, and the worker service below drains it
                # to S3. Previously unset, so this defaulted to LogSink and
                # the tail half of the design in design/13 section 2 was
                # drawn but never executed. Replaced a Redis stream read with
                # XREADGROUP on 2026-12-14; see the bus block above.
                #
                # Fire and forget -- see analytics.SnsSink. make_sink falls
                # back to LogSink on its own when USAGE_TOPIC_ARN is missing
                # (NOT on a missing Redis, which it no longer touches), so
                # this cannot be the thing that breaks a request.
                "ANALYTICS_MODE": "sns",
                "USAGE_TOPIC_ARN": usage_topic.topic_arn,
                "MODEL_LABEL": ctx("model_label"),
                "SAFETY_MODE": ctx("safety_mode"),
                "ENABLE_THINKING": ctx("enable_thinking"),
                "METRIC_NAMESPACE": METRIC_NAMESPACE,
                "EXPOSE_DEBUG": "true",
                "ARTIFACT_BUCKET": artifact_bucket_name,
                "ARTIFACT_TABLE": artifact_table_name,
                "USER_TABLE": self.node.try_get_context("user_table") or "",
                "ARTIFACT_RETENTION_DAYS": ctx("artifact_retention_days"),
                # SPEC: boto3 resolves no region on its own and raises
                # NoRegionError at client construction. Lambda injects
                # AWS_REGION; ECS does NOT, so without this line the gateway
                # dies on startup the moment artifact_bucket is set. Caught by
                # running the test suite inside the task image.
                "AWS_DEFAULT_REGION": self.region,
                "AUTH_MODE": ctx("auth_mode"),
                "OPS_ADMINS": ctx("ops_admins"),
            },
            port_mappings=[ecs.PortMapping(container_port=8000)],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="gateway", log_group=log_group("Gateway")),
        )
        # Artifact storage permissions.
        #
        # The bucket and table are passed in by NAME rather than created here,
        # because their lifetime is not the stack's: tearing the stack down
        # between demos must not take a user's files with it. That means no
        # construct to call .grant_read_write() on, so the statements are
        # written out -- and scoped to the two ARNs, not to a wildcard.
        #
        # SPEC: both blocks are conditional. An unconfigured deploy keeps the
        # Redis path and should carry no S3 or DynamoDB rights at all.
        # Publish only. The gateway can put an event on the topic and can do
        # nothing else with it -- not subscribe, not read the queue, not
        # delete. A producer that can consume its own events is a producer
        # that can be made to loop.
        usage_topic.grant_publish(gw_task.task_role)

        if artifact_bucket_name:
            bucket_arn = "arn:aws:s3:::{}".format(artifact_bucket_name)
            gw_task.task_role.add_to_policy(iam.PolicyStatement(
                actions=["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                # Object actions take the object ARN; the bucket ARN alone
                # silently matches nothing and every call 403s.
                resources=[bucket_arn + "/*"],
            ))
        if artifact_table_name:
            gw_task.task_role.add_to_policy(iam.PolicyStatement(
                actions=["dynamodb:PutItem", "dynamodb:GetItem",
                         "dynamodb:DeleteItem", "dynamodb:Query"],
                # No Scan: every read path is keyed by owner. Leaving Scan out
                # means a bug cannot turn into a full-table read of everyone
                # else's metadata.
                resources=["arn:aws:dynamodb:{}:{}:table/{}".format(
                    self.region, self.account, artifact_table_name)],
            ))
        # Accounts, when they are NOT in the artifact table. Two actions, no
        # more: sign-up puts, sign-in gets. No DeleteItem, because nothing in
        # the service deletes an account -- granting it would widen what a bug
        # can do for a feature that does not exist. No Query either: every
        # account read is a GetItem on a key the caller already supplied.
        if user_table_name and user_table_name != artifact_table_name:
            gw_task.task_role.add_to_policy(iam.PolicyStatement(
                actions=["dynamodb:PutItem", "dynamodb:GetItem"],
                resources=["arn:aws:dynamodb:{}:{}:table/{}".format(
                    self.region, self.account, user_table_name)],
            ))

        # See the redis_url note above: the implicit GetAtt dependency was not
        # enough to stop the task definition being written before the cache
        # had an endpoint.
        gw_task.node.add_dependency(cache)

        gw_sg = ec2.SecurityGroup(
            self, "GatewaySg", vpc=vpc, description="Gateway tasks", allow_all_outbound=True
        )
        gw_service = ecs.FargateService(
            self,
            "GatewayService",
            cluster=cluster,
            task_definition=gw_task,
            desired_count=ctx_int("gateway_count"),
            security_groups=[gw_sg],
            enable_execute_command=True,
            # SPEC: ADDED. Unset, CDK emits 50, so a rolling deploy of a
            # two-task service is allowed to drop to ONE running task -- the
            # single point of failure that gateway_count=2 exists to remove.
            # The floor was being enforced at steady state and abandoned
            # during exactly the window when a deploy is most likely to go
            # wrong. At 100 ECS starts the replacement before draining the
            # old one; max_healthy_percent defaults to 200, which leaves room
            # for it to do so.
            min_healthy_percent=100,
            health_check_grace_period=Duration.seconds(ctx_int("gateway_health_grace_s")),
            # SPEC: a bad image stops at one task instead of becoming the
            # whole service. ECS watches the deployment, and if the new tasks
            # never reach steady state it rolls the service back to the last
            # one that did -- on its own, without someone noticing first.
            # Without this, a gateway that crashes on import is deployed,
            # fails, is retried forever, and the service sits at zero healthy
            # tasks for as long as nobody is looking.
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
        )
        internal_alb.connections.allow_from(
            gw_sg, ec2.Port.tcp(8080), "Gateway to internal ALB"
        )
        internal_alb.connections.allow_from(
            gw_sg, ec2.Port.tcp(8090), "Gateway to builder, same ALB"
        )
        cache_sg.add_ingress_rule(
            gw_sg, ec2.Port.tcp(6379), "Gateway to ElastiCache"
        )

        # ------------------------------------------------------------------
        # The analytics worker -- the async tail, deployed.
        #
        # design/13 section 2 has always drawn a fan-out off the request path:
        # gateway -> stream -> consumer -> lake. The producer half shipped; the
        # consumer half ran only under `docker compose --profile events`, so
        # the deployed system emitted one log line per turn and the diagram
        # described something that was never running. This service closes that.
        #
        # NO LOAD BALANCER, NO INBOUND. It is a consumer, not a server: it
        # reaches SQS and S3 and nothing reaches it. That is also why it
        # carries its own security group rather than borrowing the gateway's,
        # which has ingress from the ALB that this must never have.
        #
        # TRANSPORT, CHANGED 2026-12-14: SNS -> SQS, replacing a Redis Stream
        # with a consumer group. The stream was defensible while Redis was
        # already in the stack, and it was wrong for three specific reasons:
        # the replication group has NO snapshots, so a teardown took the
        # backlog; the stream was capped at MAXLEN and dropped the OLDEST
        # entries first, which is the history a lake exists to keep; and a
        # poison message had nowhere to go. SQS answers all three, and the
        # DLQ below is the third one.
        #
        # WHY A TOPIC IN FRONT OF THE QUEUE. One extra resource buys the
        # Observer seam: a second subscriber -- billing, Firehose, an alerting
        # Lambda -- is a subscription, not a change to the gateway and not a
        # redeploy of the request path.
        #
        # WHY A SERVICE AND NOT A LAMBDA. A Lambda per message is the obvious
        # alternative and would work. It batches worse: this worker holds a
        # batch across receives and writes ONE object per flush, where a
        # Lambda would either write one object per invocation (small-object
        # sprawl, and Athena charges for that) or need its own buffer. The
        # honest managed answer is Firehose, which is this container's job
        # description with no container.
        # ------------------------------------------------------------------
        worker_sg = ec2.SecurityGroup(
            self,
            "WorkerSg",
            vpc=vpc,
            description="Analytics worker -- egress only, nothing targets it",
            allow_all_outbound=True,
        )
        worker_task = ecs.FargateTaskDefinition(
            self,
            "WorkerTask",
            cpu=ctx_int("worker_cpu"),
            memory_limit_mib=ctx_int("worker_memory"),
            runtime_platform=x86,
        )
        worker_task.add_container(
            "Worker",
            image=image_for("Worker"),
            essential=True,
            environment={
                "USAGE_QUEUE_URL": usage_queue.queue_url,
                "LAKE_BUCKET": usage_bucket_name,
                "LAKE_PREFIX": "usage",
                # No REDIS_URL. The worker stopped touching Redis when the
                # transport became SQS; leaving the variable would be a
                # credential-shaped hint at a dependency that is gone.
                #
                # S3_ENDPOINT_URL and AWS_ENDPOINT_URL deliberately unset:
                # those are the localstack overrides, and in AWS boto3 must
                # resolve the real endpoints.
            },
            logging=ecs.LogDrivers.aws_logs(
                stream_prefix="worker", log_group=log_group("Worker")),
        )
        # PutObject only. The worker writes batches and never reads them back,
        # so GetObject would be a right it has no code to use -- and the lake
        # is the one store holding every user's usage history.
        if usage_bucket_name:
            worker_task.task_role.add_to_policy(iam.PolicyStatement(
                actions=["s3:PutObject"],
                resources=["arn:aws:s3:::{}/*".format(usage_bucket_name)],
            ))
        # Receive and delete, nothing else. No SendMessage: the worker is a
        # consumer, and a consumer that can publish to its own queue is one
        # bug away from an infinite loop that bills by the message.
        usage_queue.grant_consume_messages(worker_task.task_role)
        worker_service = ecs.FargateService(
            self,
            "AnalyticsWorker",
            cluster=cluster,
            task_definition=worker_task,
            desired_count=ctx_int("worker_count"),
            security_groups=[worker_sg],
            enable_execute_command=True,
            # At one task a rolling deploy must be allowed to stop the old one
            # before the new one is healthy; 100 would deadlock the deployment.
            # Safe here in a way it is not for the gateway: SQS buffers while
            # nothing is draining it, and an in-flight message becomes visible
            # again when its visibility timeout expires, so the replacement
            # task picks up exactly what the old one did not finish.
            min_healthy_percent=0,
            circuit_breaker=ecs.DeploymentCircuitBreaker(rollback=True),
        )

        public_alb = elbv2.ApplicationLoadBalancer(
            self,
            "PublicAlb",
            vpc=vpc,
            internet_facing=True,
            idle_timeout=idle_timeout,
        )
        public_listener = public_alb.add_listener(
            "PublicListener", port=80, protocol=elbv2.ApplicationProtocol.HTTP, open=True
        )
        public_listener.add_targets(
            "GatewayTargets",
            port=8000,
            protocol=elbv2.ApplicationProtocol.HTTP,
            targets=[gw_service.load_balancer_target(container_name="Gateway", container_port=8000)],
            health_check=elbv2.HealthCheck(
                path="/health",
                interval=Duration.seconds(15),
                # SPEC: ADDED. Without it ELB's default of 5 applies, so a new
                # gateway task spent 5 x 15 = 75 s passing health checks before
                # it served anything -- on the tier whose whole justification
                # is fast replacement, while the inference tier, which loads a
                # model for minutes, was already set to 2. That was backwards,
                # and it made design/13's "~45 s time to healthy" roughly half
                # the real figure: 45 s is time to RUNNING, not time to
                # serving.
                healthy_threshold_count=2,
            ),
            deregistration_delay=Duration.seconds(ctx_int("dereg_delay_s")),
        )

        # ------------------------------------------------------------------
        # Edge: CloudFront, and the SPA moved out of the gateway image
        # ------------------------------------------------------------------
        # THREE things this buys, only one of which is "a CDN".
        #
        # 1. HTTPS. The ALB is plain HTTP on an amazonaws.com name, so there
        #    is nowhere to put a certificate without owning a domain.
        #    CloudFront supplies both: a *.cloudfront.net name and a managed
        #    cert, free. Until now every token of every conversation, and
        #    every Authorization header, crossed the public internet in
        #    cleartext.
        #
        # 2. RESPONSIBILITY SEPARATION, in the sense the course means it.
        #    Serving static assets has nothing to do with admitting requests
        #    to a GPU, and the two had been fused because the SPA was COPYed
        #    into the gateway image (design/13 section 9, Option D). That
        #    coupling cost a full backend image build and an ECS rollout for
        #    a CSS change, and it meant a gateway outage took the UI with it.
        #    Now the SPA survives the backend being down -- the user gets an
        #    interface that says the service is unreachable, rather than a
        #    connection error from the browser.
        #
        # 3. It is genuinely serverless. S3 plus CloudFront has no instance,
        #    no scaling policy and no idle cost, which is the right shape for
        #    content that is identical for every viewer.
        #
        # WHAT IS DELIBERATELY NOT DONE: the SPA is still baked into the
        # gateway image as well. It costs nothing, and it means the ALB URL
        # continues to serve the whole application if anything about the
        # distribution misbehaves during the presentation. Two ways in, one
        # of which is known-good.
        spa_bucket = s3.Bucket(
            self,
            "SpaBucket",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
        )

        # CachingDisabled + AllViewerExceptHost on the API behaviours is the
        # pair that makes this work at all, and getting either wrong is the
        # usual way this setup fails:
        #   * caching a POST /v1/chat response, or a per-user GET /v1/quota,
        #     would serve one user another user's data.
        #   * the default origin request policy STRIPS Authorization, so
        #     every signed-in request would arrive anonymous. ExceptHost is
        #     required rather than AllViewer because the ALB must see its own
        #     Host header to route.
        api_behavior = cloudfront.BehaviorOptions(
            origin=origins.LoadBalancerV2Origin(
                public_alb,
                protocol_policy=cloudfront.OriginProtocolPolicy.HTTP_ONLY,
                # The ALB has no certificate, so this hop is HTTP. Viewer to
                # CloudFront is HTTPS; CloudFront to the origin crosses the
                # AWS backbone in cleartext. Honest limitation: closing it
                # needs a domain and an ACM cert on the ALB.
                #
                # 120s, which is the documented maximum before a support
                # case -- the CloudFront quotas page gives "Response timeout
                # per origin: 1-120 seconds". An earlier version of this
                # comment, and design/13 section 11.1 before it, both said
                # 60s was the ceiling. That was wrong, and it was not a free
                # error: the default is 30s and a stream:false request under
                # load runs to 30.6s max (evidence/week-final-deploy/
                # 15-artillery-collapse-rerun.txt). An earlier 56.3s came
                # from the run later found to have limits disabled, so the
                # real margin is larger, not smaller. 120s leaves 89.4s.
                #
                # The timeout is time to FIRST byte, which is why streaming
                # traffic never approaches it: TTFT is 46ms single-stream,
                # 138ms at 8-way, both measured. This matters only for the
                # non-streaming path.
                read_timeout=Duration.seconds(120),
                keepalive_timeout=Duration.seconds(60),
            ),
            viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
            cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
            origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
            # OFF, deliberately. CloudFront buffers a response it is
            # compressing, and buffering an SSE stream converts token-by-token
            # delivery into one block at the end -- which would destroy the
            # 46ms TTFT that is the product's whole feel, while every
            # aggregate number stayed green.
            compress=False,
        )

        distribution = cloudfront.Distribution(
            self,
            "Edge",
            comment="INFO7375 LLM serving -- SPA from S3, API to the ALB",
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(spa_bucket),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED,
                compress=True,
            ),
            additional_behaviors={
                "/v1/*": api_behavior,
                # The ops console reads these. They are behind require_ops,
                # which 404s rather than 403s for anyone else, so exposing the
                # path at the edge reveals nothing -- but caching it would be
                # a disaster, hence the shared no-cache behaviour.
                "/debug/*": api_behavior,
                "/health": api_behavior,
            },
            default_root_object="index.html",
            # A client-side router owns the URL space. S3 answers 403 for a
            # key that does not exist (403 not 404, because the bucket is
            # private), so without this a refresh on /chat/abc returns an
            # S3 error page instead of the app.
            error_responses=[
                cloudfront.ErrorResponse(
                    http_status=403,
                    response_http_status=200,
                    response_page_path="/index.html",
                    ttl=Duration.minutes(5),
                ),
                cloudfront.ErrorResponse(
                    http_status=404,
                    response_http_status=200,
                    response_page_path="/index.html",
                    ttl=Duration.minutes(5),
                ),
            ],
            # NORTH AMERICA AND EUROPE. The default (ALL) adds edges whose
            # per-request price is several times higher, for an audience that
            # is one classroom in Boston.
            price_class=cloudfront.PriceClass.PRICE_CLASS_100,
        )

        # The SPA is built the same way the gateway image builds it -- node 22
        # alpine, npm ci, npm run build -- rather than from whatever happens
        # to be sitting in ui/dist on the machine running cdk. A deployment
        # that silently ships a stale local build is the exact failure this
        # avoids.
        s3_deploy.BucketDeployment(
            self,
            "SpaDeployment",
            sources=[
                s3_deploy.Source.asset(
                    os.path.join(APP_ROOT, "ui"),
                    # node_modules and dist are excluded for two reasons. The
                    # asset hash is taken over this content, so a local `npm
                    # install` would otherwise change the hash and trigger a
                    # deploy that ships nothing new. And they are large.
                    exclude=["node_modules", "dist", ".vite"],
                    bundling=BundlingOptions(
                        image=DockerImage.from_registry("node:22-alpine"),
                        # CDK runs the container as the HOST uid so that files
                        # written to /asset-output are owned by the developer.
                        # That uid has no passwd entry inside the image, so
                        # HOME is unset and npm falls back to /.npm, which it
                        # cannot create. Both must point somewhere writable or
                        # `npm ci` fails before it fetches anything.
                        environment={
                            "HOME": "/tmp",
                            "npm_config_cache": "/tmp/.npm",
                        },
                        # COPY OUT OF THE MOUNT BEFORE BUILDING. /asset-input
                        # is a read-write bind mount of app/ui, so running
                        # `npm ci` with it as the working directory has the
                        # container rewrite the developer's own node_modules
                        # -- which it does badly, from a different platform,
                        # leaving a half-deleted tree behind. Build on a copy
                        # inside the container and the source directory is
                        # never touched.
                        command=[
                            "sh", "-c",
                            "cp -r /asset-input /tmp/build && cd /tmp/build && "
                            "npm ci && npm run build && cp -r dist/. /asset-output/",
                        ],
                    ),
                )
            ],
            destination_bucket=spa_bucket,
            distribution=distribution,
            # Without this the edge keeps serving the previous index.html for
            # up to the cache TTL after a deploy -- the classic "I deployed
            # and nothing changed".
            distribution_paths=["/*"],
            prune=True,
        )

        # ------------------------------------------------------------------
        # Gateway autoscaling
        # ------------------------------------------------------------------
        # SPEC, and worth being honest about in the presentation: this does
        # NOT add serving capacity. The GPU is the bottleneck and there is
        # exactly one of it; more gateway tasks admit the same work through a
        # wider door. What it buys is that the gateway stops being a SECOND
        # bottleneck -- one task is a single uvicorn worker, and under the
        # Artillery run it is the thing doing TLS, JSON and SSE fan-out for
        # every connection at once.
        #
        # It is also why the limiters had to move to ElastiCache first.
        # Autoscaling a service whose counters are per process multiplies the
        # limit by the number of tasks: scaling out would have quietly raised
        # the rate limit it exists to enforce.
        gw_scaling = gw_service.auto_scale_task_count(
            min_capacity=ctx_int("gateway_count"),
            max_capacity=ctx_int("gateway_max_count"),
        )
        gw_scaling.scale_on_cpu_utilization(
            "GatewayCpuScaling",
            target_utilization_percent=60,
            # Out fast, in slow. Scaling in during a lull that is really a gap
            # between Artillery phases costs a cold start at the worst moment.
            scale_out_cooldown=Duration.seconds(60),
            scale_in_cooldown=Duration.seconds(300),
        )

        # ------------------------------------------------------------------
        # Dashboard
        # ------------------------------------------------------------------
        def alb_metric(alb, name, stat, label):
            return cw.Metric(
                namespace="AWS/ApplicationELB",
                metric_name=name,
                dimensions_map={"LoadBalancer": alb.load_balancer_full_name},
                statistic=stat,
                period=Duration.minutes(1),
                label=label,
            )

        def llm_metric(name, stat, label):
            return cw.Metric(
                namespace=METRIC_NAMESPACE,
                metric_name=name,
                dimensions_map={"Service": "gateway"},
                statistic=stat,
                period=Duration.minutes(1),
                label=label,
            )

        dashboard = cw.Dashboard(self, "Dashboard", dashboard_name="info7375-llm-serving")
        dashboard.add_widgets(
            cw.GraphWidget(
                title="Slots: busy vs queued (primary instrument)",
                left=[
                    llm_metric("SlotsBusy", "Maximum", "slots busy"),
                    llm_metric("RequestsQueued", "Maximum", "requests queued in vLLM"),
                ],
                width=12,
            ),
            cw.GraphWidget(
                title="Time to first token (ms)",
                left=[
                    llm_metric("TTFTms", "p50", "TTFT p50"),
                    llm_metric("TTFTms", "p99", "TTFT p99"),
                ],
                width=12,
            ),
        )
        dashboard.add_widgets(
            cw.GraphWidget(
                title="Output tokens/s per request (avg) and inference CPU",
                left=[llm_metric("OutputTokensPerSecond", "Average", "tok/s per request")],
                right=[inf_service.metric_cpu_utilization(period=Duration.minutes(1))],
                width=12,
            ),
            cw.GraphWidget(
                title="Other rejections and errors",
                left=[
                    llm_metric("SafetyBlocks", "Sum", "safety blocks"),
                    llm_metric("UpstreamErrors", "Sum", "upstream errors"),
                    alb_metric(public_alb, "HTTPCode_ELB_504_Count", "Sum", "public ALB 504"),
                    alb_metric(public_alb, "HTTPCode_ELB_502_Count", "Sum", "public ALB 502"),
                ],
                width=12,
            ),
        )
        dashboard.add_widgets(
            cw.GraphWidget(
                # THE MISSING INSTRUMENT. Shed and RateLimited have been
                # emitted since the limiters were written and appeared on no
                # widget, so the dashboard could not show the one behaviour
                # this system is built to demonstrate. During the first
                # Artillery run the answer to "is admission control working?"
                # had to be read out of raw log lines after the fact.
                #
                # Sum, not Average: these are counters. An average over a
                # period with no rejections is not 0, it is no datapoint,
                # and the line simply vanishes -- which reads as "fine".
                title="Admission control: the 429s (shed vs rate limited)",
                left=[
                    llm_metric("Shed", "Sum", "shed -- at_capacity, 429"),
                    llm_metric("RateLimited", "Sum", "rate limited -- token bucket, 429"),
                ],
                # InFlight on the right axis because it is a LEVEL against two
                # counters. It is also the canary for the defect that made the
                # first collapse run meaningless: with Redis unreachable the
                # limiter failed open and InFlight pinned at -1.0, which is
                # visible here at a glance and was not visible anywhere before.
                right=[llm_metric("InFlight", "Maximum", "in flight (max_inflight = 38)")],
                width=12,
            ),
            cw.GraphWidget(
                # Lambda against mu, which is the whole argument of the load
                # tests. RE-MEASURED 2026-12-14 on the g5.xlarge (A10G) that
                # replaced the L4: mu = 1.96 req/s, twice, 1.5% apart
                # (evidence/week-final-aws-rerun/23 and 25). The arrival
                # counts moved with it -- the collapse test drives 4.5 req/s
                # (2.3x capacity) and the containment test 0.725 req/s (37%),
                # holding the same ratios against the new ceiling.
                #
                # The title carried 1.09 until then, which is the figure a TA
                # reading this dashboard would have taken as the capacity of
                # the system they were about to load-test. Note this is NOT
                # max_sustainable_rps, which stays at its conservative 0.83
                # on purpose -- see its DEFAULTS entry. Without arrival rate
                # on the dashboard the rejection counters above have no
                # denominator.
                title="Arrival rate: requests/s reaching the ALB (mu = 1.96)",
                left=[
                    alb_metric(public_alb, "RequestCount", "Sum", "requests (sum per period)"),
                ],
                width=12,
            ),
        )
        dashboard.add_widgets(
            cw.GraphWidget(
                title="ALB target response time p99 (s)",
                left=[
                    alb_metric(public_alb, "TargetResponseTime", "p99", "public ALB (gateway)"),
                    alb_metric(internal_alb, "TargetResponseTime", "p99", "internal ALB (inference)"),
                ],
                width=24,
            ),
        )

        # ------------------------------------------------------------------
        # Outputs
        # ------------------------------------------------------------------
        CfnOutput(self, "EdgeUrl", value="https://" + distribution.distribution_domain_name)
        CfnOutput(self, "SpaBucketName", value=spa_bucket.bucket_name)
        CfnOutput(self, "PublicAlbDns", value=public_alb.load_balancer_dns_name)
        CfnOutput(self, "PublicAlbUrl", value="http://" + public_alb.load_balancer_dns_name)
        CfnOutput(self, "CacheEndpoint", value=redis_url)
        CfnOutput(self, "ClusterName", value=cluster.cluster_name)
        CfnOutput(self, "GatewayServiceName", value=gw_service.service_name)
        CfnOutput(self, "InferenceServiceName", value=inf_service.service_name)
        # ADDED: the analytics tail, for RUNBOOK section 6.5. A tail that has
        # stopped draining looks exactly like one that is working: the gateway
        # publishes to SNS, counts a failure into `analytics_dropped`, and
        # serves the request anyway. Nothing user-facing changes when this
        # breaks, so it has to be checked on purpose -- and these three are
        # what checking it needs.
        CfnOutput(self, "WorkerServiceName", value=worker_service.service_name)
        CfnOutput(self, "UsageQueueUrl", value=usage_queue.queue_url)
        CfnOutput(self, "UsageDlqUrl", value=usage_dlq.queue_url)
        CfnOutput(
            self,
            "DashboardUrl",
            value="https://{}.console.aws.amazon.com/cloudwatch/home?region={}#dashboards:name=info7375-llm-serving".format(
                self.region, self.region
            ),
        )
