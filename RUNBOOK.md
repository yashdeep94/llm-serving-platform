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
  -c ops_admins=you@example.com
```

Drop the `health_grace_s` override once the model is in S3.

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
EOF
source ../../info7375.env
echo $BASE_URL
echo $EDGE_URL
```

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
cdk deploy LlmServingStack -c ops_admins=you@example.com ...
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
| `ValueError: Set model_prefix...` at synth | `cdk.json` not edited | section 3 |
| Fetcher exits non-zero, `no_objects_found` | prefix wrong or upload incomplete | `aws s3 ls` the prefix |
| Engine task starts then dies immediately | no GPU visible | confirm the AMI is the GPU flavour and `inference_gpu_count` is set |
| Task never places, no error | instance root disk full on image pull | `inference_root_volume_gb` |
| `/debug/config` shows redis disconnected | SG or cache still creating | ElastiCache takes ~10 min; check the gateway SG ingress rule |
| Gateway 401s at random | shared secret not shared | same cause: no Redis |
| Asset build fails on `COPY ui/package.json` | wrong build context | already fixed; confirm you are on current `main` |
| Artillery sees 504s, not 429s | ALB idle timeout vs admission depth | the synth-time assertion in `stack.py` should have caught it — read what it prints |

---

## 9. The timing, for the 17th

| Phase | Minutes |
|---|---|
| Model upload (once, in advance) | 20–40 |
| `LlmServingStorageStack` (once, ever) | 2 |
| `LlmServingStack` | 20–30 |
| Engine cold start after the stack is up | 5–8 |
| Smoke test | 3 |

**Deploy the morning of, not before the session.** `design/13` section 18
says it twice and it is still the single best piece of advice here: never
`cdk deploy` live.
