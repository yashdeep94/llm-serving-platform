# RUNBOOK — deploying the LLM serving stack

`stack.py` has pointed at this file in two error messages since before it
existed. This is that file.

**Read the order, not just the commands.** Two things here are not reversible
on a useful timescale: the GPU quota, and the model upload. Everything else
is minutes.

---

## 0. What you are deploying

Two stacks, on purpose, with different lifetimes.

| Stack | Holds | Lifetime |
|---|---|---|
| `LlmServingStorageStack` | three S3 buckets (artifacts, models, usage) and the artifact DynamoDB table | Deploy once per cycle. Costs cents. |
| `LlmServingStack` | VPC, ALBs, ECS cluster, GPU ASG, gateway, ElastiCache, dashboard | **Torn down after every session.** Rents a GPU by the hour. |

They are deliberately **not** linked by a CDK dependency. The serving stack
takes the bucket and the table by name, so `cdk destroy LlmServingStack`
cannot reach them — whatever you type, destroying the expensive stack never
touches the store. That is structural.

**What happens when you destroy the STORAGE stack is a knob**, defaulting to
the demo cycle:

```
artifact_removal_policy=destroy    default, bucket and table go with it
artifact_removal_policy=retain     they survive, to be removed by hand
```

Under `destroy` an emptying Lambda is attached, because `RemovalPolicy.DESTROY`
alone does not delete a bucket with objects in it — S3 refuses and the
destroy fails partway with the stack in `DELETE_FAILED`.

---

## 0.5 Capturing the run

Every `.txt` in `evidence/` is captured terminal output, and the design
documents cite them by line. A step that is not captured did not happen as far
as the report is concerned, so set this up **before** §1 rather than
reconstructing it afterwards.

Pick a directory per deploy cycle. Do not write into an existing one — the
2026-12-13 set is the record of what was true on 2026-12-13, and overwriting
it loses the ability to say what changed:

```bash
export EV="$(git rev-parse --show-toplevel)/evidence/week-final-aws-rerun"
mkdir -p "$EV"
```

Then one helper, which writes the header this directory's files all share and
still prints to the screen so you can watch the deploy:

```zsh
cap() {
  local f="$EV/$1" title="$2"; shift 2
  local -a q; q=( "${(@q-)@}" )
  { printf '# %s\n# %s\n\n$ %s\n\n' \
      "$title" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${q[*]}"
    "$@" 2>&1
  } | tee "$f"
}
```

`${(@q-)@}` is zsh, and it is what makes the recorded `$ ...` line
re-pasteable: each argument is quoted as it was received, so a path with a
space or an embedded JSON body comes back out of the file exactly as it went
in. Under bash the whole function still runs, but drop to `"$*"` there and
accept that the header is a paraphrase.

Use it by putting the command after the title, unquoted:

```bash
cap 01-preflight.txt "Account, region and GPU quota before deploying" \
  aws sts get-caller-identity --query "[Account,Arn]" --output text
```

`cap` runs the command directly rather than through a shell, so a pipe or a
redirection inside it will not work. When you need one — most of the `curl`
checks pretty-print through `python3 -m json.tool` — hand it a shell on
purpose:

```bash
cap 07-smoke-test.txt "A real generation through the public ALB" \
  zsh -c 'curl -s $BASE_URL/v1/chat -H "content-type: application/json" -d "{\"messages\":[{\"role\":\"user\",\"content\":\"say hello\"}],\"stream\":false,\"max_tokens\":64}" | python3 -m json.tool'
```

**Number files in the order things happened, not the order you wish they
had.** A failed deploy, a bad measurement and the rerun that replaced it are
all evidence; `10-ROOT-CAUSE-limits-were-off.txt` is the most useful file in
the 12-13 directory and it exists because a green result was wrong. Keep the
failures, and head the superseded file so nobody quotes it — the 🔴 box in
`week-final-deploy/README.md` is the pattern.

**`cap` captures text. Screenshots are manual** — `ui-NN-what-it-shows.png`,
named for what the picture proves rather than when it was taken.

Write the directory's `README.md` at the end, not the start. It is the index
that says which files carry the argument and which exist only for the record,
and that is not knowable until the runs are done.

---

## 1. Prerequisites — check these before anything else

```bash
export AWS_PROFILE=info7375_project
export AWS_REGION=us-east-1
export AWS_DEFAULT_REGION=us-east-1
aws sts get-caller-identity
cdk --version
```

Account should be `558378327459`.

### The GPU quota

```bash
aws service-quotas get-service-quota --service-code ec2 --quota-code L-DB2E81BA --query 'Quota.Value'
```

**Granted: 8.** The unit is **vCPUs, not instances**:

| | vCPUs | Fits in 8? |
|---|---|---|
| `g6.xlarge` x1 — what the stack deploys | 4 | yes, 4 spare |
| `g6.xlarge` x2 | 8 | exactly |
| `g6.2xlarge` x1 — same single L4, more host CPU | 8 | exactly |
| `g6.4xlarge` x1 | 16 | **no** |

A refusal does not look like one. The ASG logs `VcpuLimitExceeded` into its
**activity history**; CloudFormation sees no event and waits on service
stabilization for roughly **three hours** before rolling back. If a deploy
appears to hang on the inference service, look there first:

```bash
aws autoscaling describe-scaling-activities \
  --auto-scaling-group-name $(aws autoscaling describe-auto-scaling-groups \
    --query "AutoScalingGroups[?contains(AutoScalingGroupName,'InferenceAsg')].AutoScalingGroupName" \
    --output text) \
  --max-items 5 --query 'Activities[].StatusMessage'
```

Quota is **permission**, not capacity. `InsufficientInstanceCapacity` is a
different failure — the region is full — which is why the ASG spans two AZs.

---

## 2. The model — nothing to do

vLLM loads a HuggingFace **directory**, not a single file, and the bucket for
it is created by `LlmServingStorageStack` (`names.py` derives the name from
the account and region). If the prefix is empty, the `ModelFetcher` init
container pulls the weights from HuggingFace — `model_repo` in `stack.py`'s `DEFAULTS` (`:152`; `cdk.json` carries only `model_prefix`),
default `Qwen/Qwen3-14B-AWQ` — and uploads them to S3, so every cold start
after the first is the ordinary fast path.

So step 2 is now step 0: there isn't one. The costs of letting it seed:

- the one pull crosses the **NAT**, not the free S3 gateway endpoint —
  roughly **45¢, once per bucket**
- it adds a ~10 GB download *and* a ~10 GB upload to the first task start.
  `health_grace_s` defaults to **900 s**, which was sized for the S3 path
  alone (`design/13` §4, measured at 5–8 min). **Pass
  `-c health_grace_s=1800` on the first deploy**, or ECS may start honouring
  health checks mid-download, kill the task, and start another that takes
  just as long.

To seed it by hand instead — faster, and it keeps the slow path out of your
first deploy:

```bash
export MODEL_BUCKET=$(aws cloudformation describe-stacks --stack-name LlmServingStorageStack \
  --query "Stacks[0].Outputs[?OutputKey=='ModelBucketName'].OutputValue" --output text)
pip install -U "huggingface_hub[cli]"
hf download Qwen/Qwen3-14B-AWQ --local-dir /tmp/qwen3-14b-awq
aws s3 sync /tmp/qwen3-14b-awq s3://$MODEL_BUCKET/models/Qwen3-14B-AWQ
```

`-c model_repo=none` turns the fallback off entirely, restoring the old
behaviour where an empty prefix is a hard error.

---

## 3. Deploy

One command. Both stacks, no arguments, nothing to copy between them:

```bash
cd "app/cdk"
source "../../../.design/bin/activate"
cdk deploy --all --require-approval never -c health_grace_s=1800 \
  -c ops_admins=$OPS_EMAIL \
  -c anon_burst_tokens=120000 -c anon_refill_tps=4000
```

Drop the `health_grace_s` override once the model is in S3.

**The two anonymous-bucket overrides are a presentation decision, and they are
in the command so they cannot be forgotten.** The shipped defaults are 10,000
tokens at 300 tok/s, and `design/13` argues for those; every number in
`evidence/` was measured against them. Raise them on any deploy an audience
touches, for two reasons.

*Anonymous callers are bucketed by IP, and behind CloudFront that is the wrong
IP.* `limits.py` `billing_identity` takes the LAST entry of `X-Forwarded-For`,
which is correct against a direct ALB client — every earlier entry is
client-supplied and forgeable — but a CDN adds a hop, so the chain reaching
the ALB reads `<viewer>, <cloudfront-pop>` and the last entry is the edge POP.
One room on one campus network is one POP, so every anonymous viewer shares a
single bucket. The real fix is the second-to-last entry, trusted only when the
last one is a CloudFront POP per the managed prefix list; that is not a change
to make days before a demo.

*A load test someone else wrote can exhaust the bucket before admission
fills.* Each request is charged `prompt + max_tokens`. `load-test.yml` charges
about 213 tokens and bottoms the default bucket out at roughly half — which is
why its measured `rate_limited` count is 0. At `max_tokens=1000` the charge is
about 1,013, the bucket empties in seconds, and the 429s come back as
`rate_limited` rather than `at_capacity` — the same status code telling a
different story than the one the system is being presented for. At 120,000 /
4,000 a 1,000-token test at 2.5 req/s drains 2,533 tok/s against 4,000 of
refill and never binds.

Neither override moves a measured number: throughput, μ, TTFT, p99 and the
admitted/shed split do not depend on the bucket so long as it never binds.
`/debug/config` will report the raised values, so note the override on any
screenshot that goes in the report.

**Hand out `$BASE_URL` for load tests and `$EDGE_URL` for browsing.** Artillery
against the ALB gets the caller's own IP and its own bucket; against CloudFront
it would share the room's. §11.1 of `design/13` keeps load tests off the CDN
for a separate reason — connection reuse at the edge would be measured instead
of admission control — and both reasons point the same way.

**Do not drop `ops_admins`.** It defaults to empty, which means *nobody*, and
the operations console then answers 404 to everyone including you. That is the
Protection Proxy behaving correctly — it returns 404 rather than 403 so a
prober cannot confirm the console exists — but it also means a forgotten flag
and a disabled console are indistinguishable from the outside. Set it to the
address you will sign in with at §6; the comparison is lowercased, and several
addresses are comma-separated.

**Why there is nothing to paste.** The two stacks derive all three store
names from the account and region (`names.py`), so the serving stack is never
told what the storage stack made. That keeps the decoupling that matters —
there is **no `Fn::ImportValue` between them**, so `cdk destroy
LlmServingStack` still cannot reach the bucket or the table — while removing
the four-command handoff that used to pay for it.

Overrides, when a store already exists under another name:

```bash
cdk deploy --all -c artifact_bucket=NAME -c artifact_table=NAME -c model_bucket=NAME
```

`-c artifact_bucket=none` opts out and falls back to Redis, which is a
laptop answer — see §6 on `artifacts_durable`.

Tearing down:

```bash
cdk destroy LlmServingStack              # the GPU, the bill stops
cdk destroy --all                        # everything, weights included
```

The first is what you run between demos. `artifact_removal_policy=retain`
makes the storage stack survive even `--all`.

---

**What the store holds.** `artifact_table` carries the artifact index *and*
**user accounts**, at `pk = USER#<email>`. One table, two item collections;
the gateway is the only service that owns data, so there is nothing for
database-per-service to separate. `-c user_table=NAME` splits them —
`user_store.py` reads `USER_TABLE` first and falls back to `ARTIFACT_TABLE`.

Opt out with `-c artifact_bucket=none` and the gateway still starts, writing
uploaded bytes into ElastiCache, where evicting a key refills the token
bucket it shares space with. That is the laptop answer. Synth **refuses**
`auth_mode=dev` with no table at all, because accounts would land on the
ElastiCache replication group, which has a replica but **no snapshots** — it
survives a node failure, not a teardown. For a load-test-only
deploy that needs no accounts, `-c auth_mode=off`.

**Expect 20–30 minutes.** ElastiCache alone is ~10, and the GPU instance then
pulls a ~15 GB CUDA image before the model sync begins.

---

## 4. Collect the outputs

```bash
get() { aws cloudformation describe-stacks --stack-name LlmServingStack \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }

cat > ../../info7375.env <<EOF
export ALB_DNS=$(get PublicAlbDns)
export BASE_URL=$(get PublicAlbUrl)
export EDGE_URL=$(get EdgeUrl)
export SPA_BUCKET=$(get SpaBucketName)
export CLUSTER=$(get ClusterName)
export GATEWAY_SERVICE=$(get GatewayServiceName)
export INFERENCE_SERVICE=$(get InferenceServiceName)
export DASHBOARD_URL="$(get DashboardUrl)"
export WORKER_SERVICE=$(get WorkerServiceName)
export USAGE_QUEUE_URL=$(get UsageQueueUrl)
export USAGE_DLQ_URL=$(get UsageDlqUrl)
export USAGE_BUCKET=$(aws cloudformation describe-stacks \
  --stack-name LlmServingStorageStack \
  --query "Stacks[0].Outputs[?OutputKey=='UsageBucketName'].OutputValue" \
  --output text)
EOF
source ../../info7375.env
echo $BASE_URL
echo $EDGE_URL
```

The last four are the analytics tail, and they come from **both** stacks —
`get` is pinned to `LlmServingStack`, so the lake bucket needs its own call.
Section 6.5 is the only thing that uses them.

---

## 5. Wait for the engine, correctly

The gateway is healthy in about a minute. **The engine is not**, and the
difference is the whole cold-start story: instance boot, CUDA image pull,
10 GB weight sync, then vLLM loading and profiling the KV cache. Health
check grace is 900 s for exactly this reason.

Watch it rather than guessing:

```bash
aws ecs describe-services --cluster $CLUSTER --services $INFERENCE_SERVICE \
  --query 'services[0].{running:runningCount,desired:desiredCount,status:status}'
```

The fetcher logs a `download_seconds` line when the sync finishes:

```bash
INF_LOG_GROUP=$(aws logs describe-log-groups \
  --log-group-name-prefix LlmServingStack-InferenceLogs \
  --query 'logGroups[0].logGroupName' --output text)
aws logs tail "$INF_LOG_GROUP" --follow --since 15m
```

---

## 6. Smoke test

`/health` needs no credentials:

```bash
curl -s $BASE_URL/health
```

**`/debug/*` does.** The stack now deploys `auth_mode=dev`, so `ops_allowed`
no longer short-circuits and every `/debug` route answers **404** — not 403,
which would confirm the console exists — to anyone who is not a listed
operator. Deploy with your own address:

```bash
cdk deploy LlmServingStack -c ops_admins=$OPS_EMAIL ...
```

then create that account once and keep the token for the session:

```bash
TOKEN=$(curl -s -X POST $BASE_URL/v1/auth/signup \
  -H 'content-type: application/json' \
  -d '{"email":"you@example.com","password":"<choose one>","name":"Your Name"}' \
  | python3 -c "import json,sys; print(json.load(sys.stdin)['token'])")

curl -s -H "Authorization: Bearer $TOKEN" $BASE_URL/debug/config | python3 -m json.tool
curl -s -H "Authorization: Bearer $TOKEN" $BASE_URL/debug/slots  | python3 -m json.tool
```

Use `/v1/auth/login` instead of `/v1/auth/signup` on later runs. An email that
is not in `ops_admins` gets a token that works for chat and still 404s on
`/debug` — worth demonstrating if anyone asks whether the gate is real.

> **The Artillery run needs none of this.** `resolve_identity` never rejects,
> so an unauthenticated load test is simply anonymous, which is a supported
> tier. Only `/debug` and the operations console are gated.

`/debug/config` is the one that matters. Check:

- `redis_backed` is **true** and `redis_degraded` is **false**. If Redis is
  not reachable, every limit is a no-op and the Artillery run proves nothing.
- `max_num_seqs` is **8** and matches what the engine was given.
- `artifacts_durable` is **true**. The backing stores are reported separately
  as `artifact_blob_store` and `artifact_meta_store`; on AWS both should name
  the S3/DynamoDB backends rather than the in-memory fallbacks.
- `accounts_durable` is **true** and `account_store` is **`dynamodb`**. If it
  says `redis`, accounts are in the cache node — they sign in identically
  right up until that node is replaced, and then they are gone. `null` for
  `accounts_durable` means `AUTH_MODE` keeps no accounts at all, which is a
  different fact from "accounts exist and are at risk".

Then a real request — no credentials needed, the same way Artillery calls it:

```bash
curl -s $BASE_URL/v1/chat -H 'content-type: application/json' \
  -d '{"messages":[{"role":"user","content":"say hello"}],"stream":false,"max_tokens":64}' \
  | python3 -m json.tool
```

Open the UI at **`$EDGE_URL`** — the CloudFront distribution, over `https://`.

> **CHANGED 2026-12-13. The old note here said "it is `http://`, not
> `https://`, and that is a decision, not an oversight."** That was true until
> the SPA moved to S3 behind CloudFront, which supplies a certificate on its
> own domain — so the browser now reaches the whole system over HTTPS with no
> domain purchase, no ACM request and no Route 53 entry. `design/15` §5 has
> the original arithmetic, and it is still worth reading for *why* buying a
> domain was refused; the conclusion it reaches is just no longer current.
>
> **`$BASE_URL` is still plain HTTP, and the load tests still use it.**
> That is deliberate, not a leftover: §11.1 of `design/13` explains why
> Artillery stays off the CDN — the numbers would measure CloudFront's
> connection reuse rather than the system's admission control.

---

## 6.5 The analytics tail

**Check this deliberately, because nothing will tell you.** The gateway
publishes each finished request to SNS and does not wait on it: a publish that
fails is counted into `analytics_dropped` and the answer streams anyway. A
worker that never started, a queue nobody is draining, and a lake filling
correctly all look identical from the UI. This is also the newest part of the
stack — SNS, SQS, the dead-letter queue, the worker service and the usage
bucket were all added on 2026-12-14 and have run nowhere but LocalStack.

Three ECS services now, not two:

```bash
aws ecs describe-services --cluster $CLUSTER \
  --services $GATEWAY_SERVICE $INFERENCE_SERVICE $WORKER_SERVICE \
  --query 'services[].{name:serviceName,running:runningCount,desired:desiredCount}' \
  --output table
```

The worker is Fargate and has no model to load, so it should be running within
a minute or two — long before the engine. If it is flapping, its logs are
under the `worker` stream prefix:

```bash
WRK_LOG_GROUP=$(aws logs describe-log-groups \
  --log-group-name-prefix LlmServingStack-WorkerLogs \
  --query 'logGroups[0].logGroupName' --output text)
aws logs tail "$WRK_LOG_GROUP" --since 15m
```

Then the gateway's own view of the sink, using the operator token from §6:

```bash
curl -s -H "Authorization: Bearer $TOKEN" $BASE_URL/debug/config \
  | python3 -c "import json,sys; d=json.load(sys.stdin); print({k: d[k] for k in ('analytics_sink','analytics_dropped')})"
```

- `analytics_sink` must be **`sns`**. If it reports `log` or `noop`, the topic
  ARN never reached the container and nothing is being recorded at all —
  `USAGE_TOPIC_ARN` is the variable to look for.
- `analytics_dropped` must be **0**. Anything else is a publish the gateway
  could not make. The counter is per task, so read it again after the load
  test, when there has been real pressure on it.

Send a few requests — the §6 smoke test is enough — then wait about 30
seconds. The worker flushes on 200 messages or 10 seconds, whichever comes
first. Confirm the queue drained rather than filled:

```bash
aws sqs get-queue-attributes --queue-url $USAGE_QUEUE_URL \
  --attribute-names ApproximateNumberOfMessagesVisible \
                    ApproximateNumberOfMessagesNotVisible \
  --query 'Attributes'

aws sqs get-queue-attributes --queue-url $USAGE_DLQ_URL \
  --attribute-names ApproximateNumberOfMessagesVisible --query 'Attributes'
```

Both counts on the live queue settle at **0**, and the dead-letter queue is
**0** and stays there. A visible count that climbs with every request means
the worker is receiving nothing. A non-empty DLQ means some message was
received three times without being deleted — which here would be the worker
failing on a body rather than the body being malformed, since the gateway is
the only publisher. `../evidence/local-break/13-sqs-dlq.txt` is what a
*deliberate* poison message looks like, for comparison.

Finally, read a row back out of the lake. Keys are
`usage/dt=YYYY-MM-DD/hh=HH/usage-HHMMSS-pid.jsonl`, partitioned in **UTC**, so
ask for the UTC date and not the local one:

```bash
aws s3 ls "s3://$USAGE_BUCKET/usage/dt=$(date -u +%F)/" --recursive

LATEST=$(aws s3api list-objects-v2 --bucket $USAGE_BUCKET \
  --prefix "usage/dt=$(date -u +%F)/" \
  --query 'reverse(sort_by(Contents,&LastModified))[0].Key' --output text)

aws s3 cp "s3://$USAGE_BUCKET/$LATEST" - | tail -1 | python3 -m json.tool
```

A row carries `endpoint`, `outcome`, `admission_wait_ms`, `input_tokens`,
`inflight_at_admission`, `total_ms`, `ttft_ms`, a pseudonymised `owner_hash`,
and **no prompt text**. `outcome` is `ok` on a served request and the name of
the gate on a refused one.

**Come back here after the Artillery run.** Refused requests are recorded too,
which is the whole reason the schema was widened, and a collapse run is the
only thing that produces them in quantity. The local proof is
`../evidence/local-break/16-schema-fixes-verified.txt`; nothing yet shows it
on AWS.

> **If the tail is broken, the demo is not.** Nothing user-facing depends on
> it and the load test does not touch it. It is worth knowing on a rehearsal
> rather than on the morning of the 17th, and worth capturing either way.

---

## 7. Teardown

Between sessions — the serving stack only. This is the one that costs money:
the GPU instance, the NAT gateway and the two ALBs.

```bash
cd "app/cdk" && source "../../../.design/bin/activate"
cdk destroy LlmServingStack
```

After the presentation, everything:

```bash
cdk destroy LlmServingStack
cdk destroy LlmServingStorageStack
```

On the default `destroy` policy the second command takes the bucket and the
table with it, emptying the bucket on the way. If you deployed the storage
stack with `-c artifact_removal_policy=retain`, that command leaves both
standing and you delete them by hand.

`--force` only skips the `y/n` prompt. It has no effect on removal policies:
a RETAINed resource survives it, and a DESTROY resource goes either way.

Verify the expensive things actually went:

```bash
aws ec2 describe-instances --filters "Name=instance-state-name,Values=running" \
  --query 'Reservations[].Instances[].InstanceType'
aws elasticache describe-cache-clusters --query 'CacheClusters[].CacheClusterId'
```

If destroy fails with concurrent-update errors on Lambda permissions, it is
transient — re-run it. `DELETE_FAILED` is a resumable state.

---

## 8. If something goes wrong

| Symptom | Cause | Fix |
|---|---|---|
| Deploy hangs on the inference service for ~3 h | `VcpuLimitExceeded` — quota | check ASG activity history (section 1) |
| Same hang, but the ASG says `InsufficientInstanceCapacity` | EC2 has no GPU to give **in your zones** | see §8.1 below — this has now happened twice |
| `ValueError: Set model_prefix...` at synth | `cdk.json` not edited | section 3 |
| Fetcher exits non-zero, `no_objects_found` | prefix wrong or upload incomplete | `aws s3 ls` the prefix |
| Engine task starts then dies immediately | no GPU visible | confirm the AMI is the GPU flavour and `inference_gpu_count` is set |
| Task never places, no error | instance root disk full on image pull | `inference_root_volume_gb` |
| `/debug/config` shows redis disconnected | SG or cache still creating | ElastiCache takes ~10 min; check the gateway SG ingress rule |
| Gateway 401s at random | shared secret not shared | same cause: no Redis |
| Asset build fails on `COPY ui/package.json` | wrong build context | already fixed; confirm you are on current `main` |
| Artillery sees 504s, not 429s | ALB idle timeout vs admission depth | the synth-time assertion in `stack.py` should have caught it — read what it prints |
| `cdk destroy` fails: capacity provider `in use` | ECS deletes the cluster before releasing the provider | §8.2 below |
| A captured `.txt` contains a JWT | the token was expanded into the command string | §8.3 below |

### 8.1 `InsufficientInstanceCapacity` — no GPU in your zones

The symptom is a deploy that sits at N-3 of N with no errors, and an ECS
service reporting `unable to place a task ... No Container Instances were
found in your capacity provider`. The ECS console shows a large and growing
"failed tasks" count. **Those are failed placements, not crashed containers**
— `aws ecs list-tasks --desired-status STOPPED` returns nothing, because
nothing ever started.

The real message is in the ASG, not in ECS:

```zsh
ASG=$(aws autoscaling describe-auto-scaling-groups \
  --query "AutoScalingGroups[0].AutoScalingGroupName" --output text)
aws autoscaling describe-scaling-activities --auto-scaling-group-name "$ASG" \
  --max-items 10 --query "Activities[].{start:StartTime,status:StatusCode,detail:StatusMessage}" \
  --output json
```

On 2026-12-14 that returned ten consecutive failures over 40 minutes:

```
InsufficientInstanceCapacity - We currently do not have sufficient g6.xlarge
capacity in the Availability Zone you requested (us-east-1a) ... You can
currently get g6.xlarge capacity by not specifying an Availability Zone in
your request or choosing us-east-1b, us-east-1c, us-east-1d, us-east-1f.
```

Promoting `g5.xlarge` to the front of the mixed instances policy produced the
identical failure in both zones. **Both families were out in both zones**, and
EC2 named 1c, 1d and 1f as having capacity for each — so the binding
constraint was the zone list, and no instance-type fallback could reach it.

**Why `vpc_max_azs` is the fix, and why the comment in `stack.py` used to say
otherwise.** That comment rejected widening the VPC because re-slicing the
CIDR cascades into replacing the NAT, both load balancers and the cache. True
when *updating* a live stack — and irrelevant here, because the VPC lives in
`LlmServingStack` and §7 destroys that between every session. Every deploy
builds the VPC from nothing, so there is nothing to replace. It is now a knob
defaulting to **4**.

**"Just don't specify an AZ" does not apply to an ASG.** That advice is for a
direct `run-instances` call. An ASG launches into the subnets it is given and
every subnet is in exactly one zone, so its zone list *is* its subnet list.
Spanning more zones is the only way to express it.

**`max_azs` is silently capped at 2 for an environment-agnostic stack**,
because CDK cannot know how many zones the region has. `app.py` sets `env`
from `CDK_DEFAULT_ACCOUNT`, so this works when deployed with credentials — but
a synth without them renders `Fn::GetAZs` placeholders and two subnets, which
looks like the setting being ignored. Check real zone names in the template
before concluding anything.

**Prevention, in order of how much it buys.**

*Reserve the capacity the night before.* This is the only thing that
**guarantees** an instance on demo day, and it doubles as a probe: if there is
no capacity, the call fails immediately instead of leaving you to discover it
from a stalled deploy.

```zsh
scripts/probe_gpu_capacity.sh 2026-12-17T19:00:00Z
```

That sweeps `g6.xlarge`, `g5.xlarge` and `g6e.xlarge` across five zones,
cheapest first, and stops at the first that exists. A failed probe costs
nothing; the one success is held for you. It prints the deploy command to use
and the cancel command to run afterwards.

An *open* reservation — the default — is consumed automatically by any
matching launch, so the ASG uses it with no stack change. You pay the instance
rate from the moment it is created whether or not you launch into it: about
**$1 an hour**, which is the cheapest insurance in this project. Reserve for
the window you need and cancel at teardown.

**Check the winning zone is one the VPC covers.** `vpc_max_azs` defaults to 4
and CDK takes the FIRST four zones of the region, so 1a–1d. A reservation in
us-east-1f is unreachable until that knob goes to 6.

**On 2026-12-14 this is what the sweep returned**, and it is why the probe
exists rather than a single hopeful call:

```
no capacity  g6.xlarge  us-east-1a | 1b | 1c | 1d | 1f
no capacity  g5.xlarge  us-east-1a | 1b
RESERVED     g5.xlarge  us-east-1c
```

`g6.xlarge` — the shipped default — had no capacity anywhere in us-east-1.
EC2's own error messages had been naming 1c, 1d and 1f as having capacity for
it; by the time they were read they were already stale. Do not plan against
that hint. Probe.

*Do not rely on the mixed instances policy.* It is configured correctly and it
did not save this deploy. Whether it never falls through, or fell through
every time and found nothing, cannot be told apart from the activity log: the
`StatusMessage` names only the top-priority override under either
configuration. Treat it as a bonus, not a plan.

*Deploy with slack.* §9 budgets 45 minutes. A capacity shortage costs more
than that on its own, and the only recovery is a teardown and redeploy.

### 8.2 Teardown stops at `DELETE_FAILED` on the capacity provider

```
DELETE_FAILED  AWS::ECS::ClusterCapacityProviderAssociations
"The specified capacity provider is in use and cannot be removed."
```

CloudFormation tries to remove the association while the cluster still
references the provider, and leaves the stack in `DELETE_FAILED`. Detach it by
hand, then retry — the delete resumes from where it stopped. Both flags take
empty lists, and the second terminates the first:

```zsh
CL=$(aws ecs list-clusters --query 'clusterArns[0]' --output text)
aws ecs describe-clusters --clusters "$CL" \
  --query 'clusters[0].{providers:capacityProviders,services:activeServicesCount,tasks:runningTasksCount}'

aws ecs put-cluster-capacity-providers --cluster "$CL" \
  --capacity-providers --default-capacity-provider-strategy

cdk destroy LlmServingStack --force
```

Check `activeServicesCount` is 0 first. If services remain they have to go
before the provider will let go. On 2026-12-14 this took the stack from
`DELETE_FAILED` to destroyed in seven minutes.

### 8.3 Keep the operator token out of the evidence

`cap` records the command **after** the shell has expanded it. Written the
obvious way, the JWT ends up in a file that gets committed:

```zsh
cap 20-debug-config.txt "..." \
  zsh -c 'curl -s -H "Authorization: Bearer $TOKEN" $BASE_URL/debug/config'
```

The `'"$TOKEN"'` dance expands in the OUTER shell, so the literal token is
what `cap` sees. **Export it and let the inner shell expand it instead**, so
the recorded line keeps the variable name:

```zsh
export TOKEN

cap 20-debug-config.txt "Gateway configuration as deployed" \
  zsh -c 'curl -s -H "Authorization: Bearer $TOKEN" $BASE_URL/debug/config | python3 -m json.tool'
```

The token is a bearer credential valid for 24 hours and its payload carries
the operator's email, so this is worth getting right before the first capture
rather than redacting afterwards. To check nothing slipped through:

```zsh
grep -rl 'eyJhbGciOi' evidence/
```

---

### 8.4 A redeploy reverts every flag you do not repeat

CDK context is not sticky. CloudFormation remembers the last *template* that
was synthesized, not the flags you typed to produce it, so a redeploy that
carries fewer `-c` options is not a partial change -- it is a full change in
which every omitted knob silently returns to its `DEFAULTS` entry in
`stack.py`.

This cost an hour on 2026-12-14. A redeploy intended only to raise the
anonymous bucket carried `-c anon_burst_tokens` and `-c anon_refill_tps` and
dropped the rest. Two things reverted:

| knob | was | reverted to | what it did |
|---|---|---|---|
| `ops_admins` | the operator email | `""` | `ops_allowed()` returns False for **everyone**, so every `/debug` route 404s |
| `health_grace_s` | `1800` | `900` | still above the measured cold start, so harmless this time |

The `ops_admins` revert is the one to understand, because of how it presents.
`require_ops` answers **404, not 403**, by design -- a 403 would confirm the
console exists. So the symptom of "the operator list is now empty" is
identical to the symptom of "that route was never deployed", and the first
twenty minutes went into looking for a missing route. `Ops.tsx` carries a
comment about having fallen into this exact hole once already. The Protection
Proxy is correct and should stay; just know that *you* cannot read it either.

Two defences, both cheap:

1. **Never assemble a deploy line.** Section 10 has it as one block. Paste the
   whole thing, every time, including for a change that touches one knob.
2. **Assert afterwards** -- section C.1 below. `/v1/capabilities` reports
   `ops` for the caller and publishes both tiers' limits without needing an
   operator token, so one unauthenticated call proves the flags landed.

`scripts/break_scenarios.py` has the same hazard built in: `cdk_command()`
builds `cdk deploy` from the scenario's overrides **only**, and `reset
--apply` deploys with no context at all. On a stack whose GPU is pinned to
`g5.xlarge` by `-c inference_instance_type`, that reverts the ASG to
`g6.xlarge` -- which on 2026-12-14 had no capacity in any of the five usable
zones. Run the scenarios by hand with the standing flags plus the scenario's
overrides, not through `deploy --apply`.

## 9. The timing, for the 17th

| Phase | Minutes |
|---|---|
| Model upload (once, in advance) | 20–40 |
| `LlmServingStorageStack` (once, ever) | 2 |
| `LlmServingStack`, everything but the engine | 20–30 |
| Engine cold start, **inside** the deploy | 5–8 |
| Smoke test | 3 |
| Analytics tail check (§6.5) | 5 |

**The engine cold start is not a phase after the deploy.** CloudFormation does
not mark `AWS::ECS::Service` complete until the service reaches steady state,
so the GPU task booting, pulling a ~15 GB image, syncing ~10 GB of weights and
loading vLLM all happen *while `cdk deploy` is still running*. Budget the two
rows together: **30–40 minutes before a smoke test is possible.**

**There is no circuit breaker on the inference service**, which is the synth
warning this stack has always printed. If the task cannot be placed,
CloudFormation waits up to **three hours** before failing. It will not rescue
you, so watch the ASG rather than the progress counter — §8.1.

**Deploy the morning of, not before the session.** `design/13` section 18
says it twice and it is still the single best piece of advice here: never
`cdk deploy` live.

**On the 17th, do §8.1's capacity reservation the night before.** A GPU
shortage costs more than the entire budget above, and it has now happened
twice.

---

## 10. The sheet

Everything above explains *why*. This is the flat copy-paste version for a
morning when there is no time to read. Run it top to bottom; every step
captures its own evidence file.

### The flags, once

| Flag | What it does | Why it is there |
|---|---|---|
| `--all` | deploys `LlmServingStorageStack` then `LlmServingStack` | the storage stack holds the usage bucket, which is newer than the last deploy |
| `--require-approval never` | skips the IAM / security-group confirmation prompt | the deploy is long and unattended; the changes were reviewed at synth |
| `-c health_grace_s=1800` | ECS ignores health checks on the inference task for 30 min | the engine pulls a ~15 GB image and ~10 GB of weights before `/health` can answer. Drop it once a run proves the model is cached |
| `-c ops_admins=<email>` | who may open `/debug/*` and the ops console | defaults to empty, which means **nobody** — every `/debug` route then 404s, including for you |
| `-c anon_burst_tokens=120000` | anonymous bucket depth, up from 10,000 | a room behind one CloudFront POP shares one bucket, and a load test with a large `max_tokens` can exhaust the default before admission fills |
| `-c anon_refill_tps=4000` | anonymous refill, up from 300 tok/s | same reason; together they keep every 429 an `at_capacity` rather than a `rate_limited` |
| `-c inference_instance_type=g5.xlarge` | pins the ASG's GPU instance type | `g6.xlarge` is the default and had **no capacity in any zone** on 2026-12-14; whatever `scripts/probe_gpu_capacity.sh` reserved the night before goes here |
| `-c inference_instance_fallbacks=g6e.xlarge,g6.xlarge` | the mixed-instances overrides behind it | a second and third choice if the first is gone by morning; treat it as a bonus, not a plan (8.1) |
| `--target http://$ALB_DNS` | points Artillery at the ALB, not CloudFront | the ALB gives each caller their own IP bucket, and §11.1 of `design/13` keeps load tests off the CDN so the numbers measure admission control rather than edge connection reuse |

### A. Shell

```zsh
export AWS_PROFILE=info7375_project
export AWS_REGION=us-east-1
export AWS_DEFAULT_REGION=us-east-1
export OPS_EMAIL=you@northeastern.edu

cd "$(git rev-parse --show-toplevel)/app/cdk"
source "../../../.design/bin/activate"

export EV="$(git rev-parse --show-toplevel)/evidence/week-final-aws-rerun"
mkdir -p "$EV"

cap() {
  local f="$EV/$1" title="$2"; shift 2
  local -a q; q=( "${(@q-)@}" )
  { printf '# %s\n# %s\n\n$ %s\n\n' \
      "$title" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "${q[*]}"
    "$@" 2>&1
  } | tee "$f"
}
```

### B. Preflight — 1 min

```zsh
cap 01-preflight.txt "Account, region and GPU quota before deploying" \
  zsh -c 'aws sts get-caller-identity --query "[Account,Arn]" --output text; cdk --version; aws service-quotas get-service-quota --service-code ec2 --quota-code L-DB2E81BA --query "Quota.Value" --output text'
```

Account must be `558378327459` and the quota `8.0`. The quota is in **vCPUs,
not instances** — one `g6.xlarge` is 4.

### B.5 Reserve a GPU — 10 seconds, and do it first

```zsh
scripts/probe_gpu_capacity.sh
```

Run from `app/`. It prints `RESERVED <type> <zone> <id>` and the deploy flags
to match. If the winning type is not `g6.xlarge`, add
`-c inference_instance_type=<type>` to §C — the mixed instances policy puts
`g6.xlarge` first and cannot be relied on to fall through. See §8.1.

Skipping this is how a deploy spends 40 minutes failing silently.

### C. Deploy — 30–40 min

```zsh
cap 02-cdk-deploy.txt "cdk deploy --all: both stacks, one command, no manual model upload" \
  cdk deploy --all --require-approval never \
    -c health_grace_s=1800 \
    -c ops_admins=$OPS_EMAIL \
    -c inference_instance_type=g5.xlarge \
    -c inference_instance_fallbacks=g6e.xlarge,g6.xlarge \
    -c anon_burst_tokens=120000 -c anon_refill_tps=4000
```

### C.1 Assert the flags landed — 10 s

```zsh
cap 02b-flags-landed.txt "Every knob that was asked for is the knob that is running" \
  zsh -c 'curl -s $BASE_URL/v1/capabilities | python3 -m json.tool'
```

No token needed: `/v1/capabilities` answers for the caller. `ops` must be
`false` here (you have not signed in yet) and `limits.anon_burst_tokens` must
be `120000`. If the bucket is 10000 the deploy dropped a flag -- see 8.4, and
redeploy with the whole block rather than the missing option.

### D. Outputs — 1 min

```zsh
cap 03-outputs.txt "Stack outputs, both stacks" \
  zsh -c 'aws cloudformation describe-stacks --stack-name LlmServingStack --query "Stacks[0].Outputs" --output table; aws cloudformation describe-stacks --stack-name LlmServingStorageStack --query "Stacks[0].Outputs" --output table'
```

Then load them into the shell — §4 has the `get` helper and the env file.
Everything below needs `$BASE_URL`, `$EDGE_URL`, `$CLUSTER`, `$ALB_DNS`,
`$WORKER_SERVICE`, `$USAGE_QUEUE_URL`, `$USAGE_DLQ_URL`, `$USAGE_BUCKET`.

### E. Wait for the engine — 5–8 min

```zsh
cap 04-services-up.txt "All three ECS services at desired count" \
  aws ecs describe-services --cluster "$CLUSTER" \
    --services "$GATEWAY_SERVICE" "$INFERENCE_SERVICE" "$WORKER_SERVICE" \
    --query 'services[].{name:serviceName,running:runningCount,desired:desiredCount}' \
    --output table
```

The gateway and the worker are up in a minute or two. The inference service is
the one worth watching — §5 has the log-tail command and the `download_seconds`
line that says the weight sync finished.

### F. The operator account — 1 min

Do this **before anything else touches the box**. `/v1/auth/signup` is open and
create-never-overwrite, so the first signup on that address owns the console.

```zsh
TOKEN=$(curl -s -X POST "$BASE_URL/v1/auth/signup" \
  -H 'content-type: application/json' \
  -d '{"email":"you@example.com","password":"<choose one>","name":"Your Name"}' \
  | python3 -c "import json,sys; print(json.load(sys.stdin)['token'])")
export TOKEN

cap 05-debug-config.txt "Gateway configuration as deployed" \
  zsh -c 'curl -s -H "Authorization: Bearer $TOKEN" $BASE_URL/debug/config | python3 -m json.tool'
```

Check `redis_backed` true, `redis_degraded` false, `accounts_durable` true,
`account_store` `dynamodb`, `analytics_sink` `sns`, `analytics_dropped` 0.

### G. Smoke test — 2 min

```zsh
cap 06-smoke-test.txt "A real generation through the public ALB, no credentials" \
  zsh -c 'curl -s $BASE_URL/v1/chat -H "content-type: application/json" -d "{\"messages\":[{\"role\":\"user\",\"content\":\"say hello\"}],\"stream\":false,\"max_tokens\":64}" | python3 -m json.tool'
```

Then open `$EDGE_URL` in a browser and take `ui-01-landing.png`.

### H. The analytics tail — 5 min

```zsh
cap 07-analytics-tail.txt "SNS to SQS to the lake: queue drained, DLQ empty" \
  zsh -c 'aws sqs get-queue-attributes --queue-url $USAGE_QUEUE_URL --attribute-names ApproximateNumberOfMessagesVisible ApproximateNumberOfMessagesNotVisible --query Attributes; aws sqs get-queue-attributes --queue-url $USAGE_DLQ_URL --attribute-names ApproximateNumberOfMessagesVisible --query Attributes'

cap 08-lake-row.txt "One usage row read back out of S3" \
  zsh -c 'aws s3 ls "s3://$USAGE_BUCKET/usage/dt=$(date -u +%F)/" --recursive; K=$(aws s3api list-objects-v2 --bucket $USAGE_BUCKET --prefix "usage/dt=$(date -u +%F)/" --query "reverse(sort_by(Contents,&LastModified))[0].Key" --output text); aws s3 cp "s3://$USAGE_BUCKET/$K" - | tail -1 | python3 -m json.tool'
```

Wait ~30 s after §G before running these — the worker flushes on 200 messages
or 10 seconds, whichever comes first.

### I. Capacity — 10 min

```zsh
cd ..

cap 09-measure-throughput.txt "Single-slot and 8-way throughput on our own L4" \
  .venv/bin/python scripts/measure_throughput.py --url "http://$ALB_DNS" --slots 8
```

This produces **μ**, and every Artillery prediction is calibrated against it.
If it differs from 1.09 req/s, the headers of both load-test files need
updating before they are quoted.

### J. Load tests — 15 min

**Not on demo day.** The TA runs Artillery during the presentation; running the
collapse phase yourself beforehand leaves the system draining for ~35 s. Run
these on the rehearsal only.

```zsh
cap 10-artillery-containment.txt "0.4 req/s, below capacity: nothing should be refused" \
  zsh -c 'curl -s -X POST -H "Authorization: Bearer $TOKEN" $BASE_URL/debug/counters/reset; artillery run --target http://$ALB_DNS load-test/load-test-containment.yml'

cap 11-artillery-collapse.txt "2.5 req/s, 2.3x capacity: it should refuse and say so" \
  zsh -c 'curl -s -X POST -H "Authorization: Bearer $TOKEN" $BASE_URL/debug/counters/reset; artillery run --target http://$ALB_DNS load-test/load-test.yml'

cap 12-slots-after-collapse.txt "Counters after the collapse run" \
  zsh -c 'curl -s -H "Authorization: Bearer $TOKEN" $BASE_URL/debug/slots | python3 -m json.tool'
```

Containment first, and wait out the ~35 s drain between them — poll
`/debug/slots` until `inflight` is 0. `admitted + shed` must equal the arrival
count exactly, and `rate_limited` must be **0**; a non-zero `rate_limited`
means the anonymous bucket bound and the 429s are telling the wrong story.

Then go back to §H and confirm the refused requests reached the lake with
`outcome` naming the gate. That is the one claim the local evidence cannot
make for AWS.

### K. Teardown — 10 min

```zsh
cd cdk

cap 13-teardown.txt "Destroy the serving stack, keep the store" \
  cdk destroy LlmServingStack --force
```

**Serving stack only.** The storage stack holds the model weights; destroying
it adds 20–40 minutes to the next deploy for no benefit.

### Demo day, in order

**A → B → C → D → E → F → G → H**, then stop and leave it running. Skip §I and
§J — the TA supplies the load. Allow 45 minutes and start no later than 11:00
for a 12:00 session.

If §C fails, §8 has the three failures that have actually happened. If it
fails in a way that is not there, you have the previous deploy's evidence
directory and a slide deck, which is a worse demo but still a presentation.
