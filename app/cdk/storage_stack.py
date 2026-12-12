"""Durable artifact storage: the S3 bucket and the DynamoDB table.

WHY THIS IS A SEPARATE STACK, and not six more lines in stack.py.

Its lifetime is not the serving stack's. The serving stack is torn down
between demos -- it rents a GPU by the hour, so leaving it up is a real bill
-- and a user's generated documents must not go with it. Two stacks is the
only way to say that in CloudFormation: `cdk destroy LlmServingStack` cannot
reach a resource it does not own.

RemovalPolicy.RETAIN says the rest. Destroying even THIS stack leaves the
bucket and the table standing, to be removed by hand. That is deliberate
asymmetry: the cost of an accidental `cdk destroy` is two orphaned resources
costing cents, against losing everything anyone has uploaded.

WHAT IT REPLACES. With ARTIFACT_BUCKET unset the gateway falls back to
ValkeyBlobStore, which writes the file BYTES into the cache with SETEX
(artifact_store.py line 40 and line 120). That is not merely the wrong tier
for blobs. The cache also holds the token bucket, and TAKE_LUA reads

    if tokens == nil then tokens = burst

so a key evicted under memory pressure comes back FULL. Uploading something
large enough to push other keys out therefore resets rate limits -- a
quota bypass reachable by any user, with no error anywhere. The fallback is
correct for a laptop and wrong everywhere else.

ONE RETENTION NUMBER drives both the S3 lifecycle rule and the DynamoDB item
TTL, exactly as dev/provision.py does for LocalStack. They drifted once
already: metadata expired at 24 h while the bytes lived 30 days, leaving 29
days of objects nobody could reach and everybody paid for.

Deploy:
    cdk deploy LlmServingStorageStack
    cdk deploy LlmServingStack \
      -c artifact_bucket=<BucketName output> \
      -c artifact_table=<TableName output>
"""
import os

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    aws_dynamodb as dynamodb,
    aws_s3 as s3,
)
from constructs import Construct

# SPEC: the single retention number. Overridable, and read by the serving
# stack from the same default so the two cannot disagree.
DEFAULT_RETENTION_DAYS = "30"


class ArtifactStorageStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        retention_days = int(
            self.node.try_get_context("artifact_retention_days")
            or DEFAULT_RETENTION_DAYS
        )

        bucket = s3.Bucket(
            self,
            "ArtifactBucket",
            # SPEC: RETAIN, and auto_delete_objects deliberately NOT set.
            # auto_delete_objects attaches a Lambda that empties the bucket on
            # stack deletion, which is precisely the behaviour this stack
            # exists to prevent.
            removal_policy=RemovalPolicy.RETAIN,
            encryption=s3.BucketEncryption.S3_MANAGED,
            # SPEC: no public access, ever. These files are one user's
            # uploads and one user's generated documents. The gateway reads
            # and writes them with its task role; nothing else should be able
            # to name an object and get it.
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=False,
            lifecycle_rules=[
                # Mirrors dev/provision.py rule for rule.
                #
                # This is a COST control, not an access control: S3 runs it
                # roughly daily, so it is not a promise of deletion at an
                # instant. The metadata TTL below is what the read path
                # actually trusts -- meta_store.get re-checks expiry itself
                # rather than believing the store.
                s3.LifecycleRule(
                    id="expire-artifacts",
                    enabled=True,
                    prefix="artifacts/",
                    expiration=Duration.days(retention_days),
                ),
                # A multipart upload that never completed is invisible in the
                # console and billed forever. One day is generous for files
                # this size.
                s3.LifecycleRule(
                    id="abort-incomplete",
                    enabled=True,
                    abort_incomplete_multipart_upload_after=Duration.days(1),
                ),
            ],
        )

        table = dynamodb.Table(
            self,
            "ArtifactTable",
            # pk = OWNER#<owner>, sk = ART#<artifact_id> -- meta_store.py
            # lines 129-134. Every access pattern this service has is "for
            # this one owner", so the partition key IS the owner and listing
            # is a Query with begins_with on the sort key. No GSI, no Scan,
            # and the serving stack's IAM policy grants no Scan either: a bug
            # cannot become a full-table read of everyone else's metadata.
            partition_key=dynamodb.Attribute(
                name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(
                name="sk", type=dynamodb.AttributeType.STRING),
            # SPEC: on demand. The load is bursty and tiny, and provisioned
            # capacity would mean picking an RCU number for a workload whose
            # whole shape is "whatever the demo does".
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            # DynamoDB deletes expired items within ~48 h, NOT at the instant
            # the TTL passes. meta_store.get and .list both re-check `ttl`
            # against the clock before returning an item, so the lag is
            # invisible to a caller. Worth saying out loud, because "TTL
            # means gone" is the usual assumption and it is wrong.
            time_to_live_attribute="ttl",
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True),
            removal_policy=RemovalPolicy.RETAIN,
        )

        CfnOutput(self, "ArtifactBucketName", value=bucket.bucket_name)
        CfnOutput(self, "ArtifactTableName", value=table.table_name)
        CfnOutput(
            self,
            "DeployHint",
            value="cdk deploy LlmServingStack -c artifact_bucket={} -c artifact_table={}".format(
                bucket.bucket_name, table.table_name),
        )
