"""INFO7375 capstone: LLM serving stack ("Design Claude" core).

Architecture:
  Internet -> public ALB :80 -> Gateway (FastAPI, Fargate) -> internal ALB :8080
           -> Inference (llama.cpp llama-server, Fargate, CPU only)

The model file (GGUF) lives in an S3 bucket that is NOT managed by this stack,
so it survives cdk destroy and you do not re-upload ~1.3 GB every session.
An init container (ModelFetcher) copies the model from S3 into a task-local
volume before llama-server starts.

Every value marked SPEC: is a design decision. Override any of them at deploy
time without editing this file, for example:
  cdk deploy -c inference_slots=1 -c alb_idle_timeout_s=15
"""
import os

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    aws_cloudwatch as cw,
    aws_ec2 as ec2,
    aws_ecr_assets as ecr_assets,
    aws_ecs as ecs,
    aws_elasticloadbalancingv2 as elbv2,
    aws_iam as iam,
    aws_logs as logs,
    aws_s3 as s3,
)
from constructs import Construct

# Explicit mapping: CDK construct name -> services/ directory.
# Do not derive directory names with string manipulation (see Week 4 notes).
SERVICE_DIRS = {
    "Gateway": "gateway",
    "Inference": "inference",
    "ModelFetcher": "model_fetcher",
}
SERVICES_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "services")

METRIC_NAMESPACE = "INFO7375/LLM"

# SPEC defaults. Each one can be overridden with -c name=value.
DEFAULTS = {
    # Inference tier sizing
    "inference_cpu": "4096",          # SPEC: Fargate vCPU units (4096 = 4 vCPU)
    "inference_memory": "8192",       # SPEC: MiB. Model + KV cache must fit.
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
    # Gateway tier sizing and behavior
    "gateway_cpu": "512",             # SPEC
    "gateway_memory": "1024",         # SPEC
    "gateway_count": "2",             # SPEC: CHANGED from 1. At 1 a deploy is
                                      # an outage and a crash is an outage.
                                      #
                                      # ⚠️ 2 IS ONLY SAFE ONCE REDIS_URL IS SET.
                                      # The code shares the dev auth secret
                                      # through Valkey (auth.resolve_dev_secret,
                                      # SETNX) -- but THIS STACK PROVISIONS NO
                                      # VALKEY AND SETS NO REDIS_URL, so
                                      # resolve_dev_secret falls back to a
                                      # per-process secret and a user who signs
                                      # in via task A gets 401s from task B.
                                      # The same gap turns the token bucket and
                                      # admission control OFF entirely
                                      # (limits.Limiter.redis is None), so two
                                      # tasks admit twice the intended load.
                                      # Add ElastiCache + REDIS_URL before
                                      # deploying this, or set -c gateway_count=1.
    # Artifact storage. ONE retention number drives BOTH the S3 lifecycle
    # rule and the DynamoDB item TTL, and dev/provision.py reads the same
    # default so local and AWS cannot drift. They drifted once already:
    # metadata expired from Valkey at 24 h while the bytes lived 30 days,
    # leaving 29 days of objects nobody could reach and everybody paid for.
    "artifact_retention_days": "30",  # SPEC
    "artifact_bucket": "",            # SPEC: empty = bytes stay in Valkey,
                                      # which is the eviction path that can
                                      # silently reset the token bucket.
                                      # Set this before any real deploy.
    "artifact_table": "",             # SPEC: empty = metadata stays in
                                      # Valkey. Must be set together with
                                      # artifact_bucket -- the gateway
                                      # refuses to start with only one.
    "inference_read_timeout_s": "60", # SPEC: max silence between upstream chunks
    "safety_mode": "off",             # SPEC: off | input | input_output
    "enable_thinking": "false",       # SPEC: Qwen3.5 thinking mode (Break bonus)
    "ops_admins": "",                 # SPEC: emails that may open /debug and the
                                      # operations console. Empty = nobody, which
                                      # is the right default on a public ALB:
                                      # occupancy and shed counts are operator
                                      # data. Set with -c ops_admins=a@b.com
    # Admission arithmetic. These three are ONE calculation -- see the
    # assertion below, which refuses to synth if they stop agreeing.
    "max_num_seqs": "8",              # SPEC: vLLM --max-num-seqs, the running
                                      # batch. 8 is the concurrency the ~166
                                      # tok/s aggregate in design/13 was
                                      # MEASURED at, so capacity and admission
                                      # are derived from the same number.
                                      # Passed to BOTH the engine and the
                                      # gateway from here, because a gateway
                                      # that thinks the batch is 32 while the
                                      # engine runs 8 admits four times the
                                      # work the GPU can take.
    "queue_depth_max": "30",          # SPEC: how many may WAIT behind the
                                      # batch. Derived in design/13 §4, not
                                      # picked: beyond this, 429 + Retry-After.
    "max_sustainable_rps": "0.83",    # SPEC: measured drain rate, req/s. Only
                                      # used to check the arithmetic below.
    "generation_time_s": "9.6",       # SPEC: 200 output tokens at the measured
                                      # per-request rate. The part of the ALB
                                      # budget that is NOT queueing.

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
    "health_grace_s": "240",          # SPEC: seconds before ECS trusts health checks
}


class LlmServingStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        def ctx(name: str) -> str:
            value = self.node.try_get_context(name)
            return str(value) if value is not None else DEFAULTS[name]

        def ctx_int(name: str) -> int:
            return int(ctx(name))

        model_bucket_name = self.node.try_get_context("model_bucket")
        model_key = self.node.try_get_context("model_key")
        if not model_bucket_name or model_bucket_name.startswith("REPLACE"):
            raise ValueError(
                "Set model_bucket in cdk.json or pass -c model_bucket=NAME. "
                "See RUNBOOK.md step 2."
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
        max_inflight = ctx_int("max_num_seqs") + ctx_int("queue_depth_max")
        worst_wait_s = max_inflight / float(ctx("max_sustainable_rps"))
        worst_total_s = worst_wait_s + float(ctx("generation_time_s"))
        if worst_total_s >= ctx_int("alb_idle_timeout_s"):
            raise ValueError(
                "Admission would let a request wait longer than the ALB will "
                "hold the connection.\n"
                "  max_inflight      = {} (max_num_seqs {} + queue_depth_max {})\n"
                "  worst queued wait = {:.0f}s at {} req/s\n"
                "  + generation      = {:.0f}s total\n"
                "  alb_idle_timeout  = {}s\n"
                "The deepest admitted requests become 504s instead of being "
                "shed as 429s. Lower queue_depth_max, or raise "
                "alb_idle_timeout_s.".format(
                    max_inflight, ctx("max_num_seqs"), ctx("queue_depth_max"),
                    worst_wait_s, ctx("max_sustainable_rps"), worst_total_s,
                    ctx_int("alb_idle_timeout_s")))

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
        vpc = ec2.Vpc(self, "Vpc", max_azs=2, nat_gateways=1)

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

        cluster = ecs.Cluster(self, "Cluster", vpc=vpc, container_insights=True)

        x86 = ecs.RuntimePlatform(
            cpu_architecture=ecs.CpuArchitecture.X86_64,
            operating_system_family=ecs.OperatingSystemFamily.LINUX,
        )

        def image_for(service: str) -> ecs.ContainerImage:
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

        inf_task = ecs.FargateTaskDefinition(
            self,
            "InferenceTask",
            cpu=ctx_int("inference_cpu"),
            memory_limit_mib=ctx_int("inference_memory"),
            runtime_platform=x86,
        )
        # Task-local scratch volume (Fargate ephemeral storage, 20 GiB default).
        inf_task.add_volume(name="models")
        model_bucket.grant_read(inf_task.task_role)

        inf_logs = log_group("Inference")

        fetcher = inf_task.add_container(
            "ModelFetcher",
            image=image_for("ModelFetcher"),
            essential=False,
            environment={
                "MODEL_BUCKET": model_bucket_name,
                "MODEL_KEY": model_key,
                "MODEL_PATH": "/models/model.gguf",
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
        inf_service = ecs.FargateService(
            self,
            "InferenceService",
            cluster=cluster,
            task_definition=inf_task,
            desired_count=ctx_int("inference_count"),
            security_groups=[inf_sg],
            enable_execute_command=True,
            health_check_grace_period=Duration.seconds(ctx_int("health_grace_s")),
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
            deregistration_delay=Duration.seconds(30),
        )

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
                "SAFETY_MODE": ctx("safety_mode"),
                "ENABLE_THINKING": ctx("enable_thinking"),
                "METRIC_NAMESPACE": METRIC_NAMESPACE,
                "EXPOSE_DEBUG": "true",
                "ARTIFACT_BUCKET": ctx("artifact_bucket"),
                "ARTIFACT_TABLE": ctx("artifact_table"),
                "ARTIFACT_RETENTION_DAYS": ctx("artifact_retention_days"),
                # SPEC: boto3 resolves no region on its own and raises
                # NoRegionError at client construction. Lambda injects
                # AWS_REGION; ECS does NOT, so without this line the gateway
                # dies on startup the moment artifact_bucket is set. Caught by
                # running the test suite inside the task image.
                "AWS_DEFAULT_REGION": self.region,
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
        # Valkey path and should carry no S3 or DynamoDB rights at all.
        if ctx("artifact_bucket"):
            bucket_arn = "arn:aws:s3:::{}".format(ctx("artifact_bucket"))
            gw_task.task_role.add_to_policy(iam.PolicyStatement(
                actions=["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                # Object actions take the object ARN; the bucket ARN alone
                # silently matches nothing and every call 403s.
                resources=[bucket_arn + "/*"],
            ))
        if ctx("artifact_table"):
            gw_task.task_role.add_to_policy(iam.PolicyStatement(
                actions=["dynamodb:PutItem", "dynamodb:GetItem",
                         "dynamodb:DeleteItem", "dynamodb:Query"],
                # No Scan: every read path is keyed by owner. Leaving Scan out
                # means a bug cannot turn into a full-table read of everyone
                # else's metadata.
                resources=["arn:aws:dynamodb:{}:{}:table/{}".format(
                    self.region, self.account, ctx("artifact_table"))],
            ))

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
            health_check_grace_period=Duration.seconds(60),
        )
        internal_alb.connections.allow_from(
            gw_sg, ec2.Port.tcp(8080), "Gateway to internal ALB"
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
            health_check=elbv2.HealthCheck(path="/health", interval=Duration.seconds(15)),
            deregistration_delay=Duration.seconds(30),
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
                    llm_metric("RequestsQueued", "Maximum", "requests queued in llama-server"),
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
                title="Rejections and errors",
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
        CfnOutput(self, "PublicAlbDns", value=public_alb.load_balancer_dns_name)
        CfnOutput(self, "ClusterName", value=cluster.cluster_name)
        CfnOutput(self, "GatewayServiceName", value=gw_service.service_name)
        CfnOutput(self, "InferenceServiceName", value=inf_service.service_name)
        CfnOutput(
            self,
            "DashboardUrl",
            value="https://{}.console.aws.amazon.com/cloudwatch/home?region={}#dashboards:name=info7375-llm-serving".format(
                self.region, self.region
            ),
        )
