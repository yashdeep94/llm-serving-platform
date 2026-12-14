"""Durable artifact storage: the S3 bucket and the DynamoDB table.

WHY THIS IS A SEPARATE STACK, and not six more lines in stack.py.

Its lifetime is not the serving stack's. The serving stack rents a GPU by
the hour, so it is torn down between sessions -- several times a week. The
store does not have to be, and separating them means `cdk destroy
LlmServingStack` CANNOT touch the bucket or the table, whatever anyone
types. That separation is structural and holds regardless of the knob below.

WHAT THE KNOB CHOOSES is only what happens when you destroy the STORAGE
stack, which is a thing you do on purpose:

    artifact_removal_policy=destroy  (default)  bucket and table go with it
    artifact_removal_policy=retain              they survive, removed by hand

Destroy is the default because that is the real usage: deploy, demo,
destroy. A RETAINed store on that cycle is not safety, it is a pile of
orphaned buckets nobody remembers creating, each one still billing. Flip to
retain the moment a file in there belongs to someone who would miss it.

WHAT IT REPLACES. With ARTIFACT_BUCKET unset the gateway falls back to
RedisBlobStore, which writes the file BYTES into the cache with SETEX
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

THE MODEL BUCKET LIVES HERE TOO, for the same reason and a sharper one. Its
lifetime is emphatically not the GPU's: it holds ~10 GB of weights that take
an hour to replace, and `cdk destroy LlmServingStack` must not be able to
reach them. It is governed by the same knob as the artifact store, so there
is one answer to "what does destroy take with it" rather than two.

It has NO expiration lifecycle rule, deliberately. The artifact bucket
expires objects after artifact_retention_days; the same rule here would
silently delete the model thirty days after upload, and the failure would
appear as a cold start that downloads 10 GB again for no visible reason.

Deploy:
    cdk deploy --all

That is the whole thing. Both stacks name their resources from the account
and region (names.py), so the serving stack no longer has to be told what
the storage stack created.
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

import names

# SPEC: the single retention number. Overridable, and read by the serving
# stack from the same default so the two cannot disagree. This is the
# per-ITEM lifetime -- how long one artifact lives. Not to be confused with
# artifact_removal_policy below, which is the lifetime of the STORE.
DEFAULT_RETENTION_DAYS = "30"

# SPEC: what `cdk destroy` does to the bucket and the table.
#
#   destroy (default) -- they go with the stack. Right for this project:
#                        the whole cycle is deploy, demo, destroy, and a
#                        RETAINed store just leaves orphans to find and
#                        delete by hand later.
#   retain            -- they survive `cdk destroy`, to be removed
#                        deliberately. Right the moment anyone other than
#                        us puts a file in.
#
# Flip it with: cdk deploy LlmServingStorageStack -c artifact_removal_policy=retain
DEFAULT_REMOVAL_POLICY = "destroy"


class ArtifactStorageStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        retention_days = int(
            self.node.try_get_context("artifact_retention_days")
            or DEFAULT_RETENTION_DAYS
        )

        policy_name = str(
            self.node.try_get_context("artifact_removal_policy")
            or DEFAULT_REMOVAL_POLICY
        ).strip().lower()
        if policy_name not in ("destroy", "retain"):
            raise ValueError(
                "artifact_removal_policy must be 'destroy' or 'retain', "
                "got {!r}.".format(policy_name))
        destroying = policy_name == "destroy"
        removal_policy = RemovalPolicy.DESTROY if destroying else RemovalPolicy.RETAIN

        bucket = s3.Bucket(
            self,
            "ArtifactBucket",
            # Named rather than left to CDK, so the serving stack can derive
            # it instead of being handed it. See names.py.
            bucket_name=names.artifact_bucket(self.account, self.region),
            removal_policy=removal_policy,
            # NOT independent of the line above, which is the trap here.
            #
            # RemovalPolicy.DESTROY on its own does NOT delete a bucket that
            # has objects in it -- S3 refuses, CloudFormation reports
            # "The bucket you tried to delete is not empty", and the whole
            # destroy fails partway with the stack in DELETE_FAILED. Since
            # the point of destroy mode is not having to tidy up by hand,
            # the emptying Lambda has to come with it.
            #
            # Under retain it must be absent: it would be a Lambda whose only
            # job is to delete exactly what retain exists to keep.
            auto_delete_objects=destroying,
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
                # Uploads staged for the document service to fetch. They
                # live for the length of ONE parse -- the gateway deletes
                # each one in a finally block, and the presigned URL it
                # hands out expires in 60 seconds either way.
                #
                # So this rule is purely the backstop for a gateway that
                # died between the PUT and the DELETE. One day rather than
                # the artifact retention, because nothing should ever read
                # one of these a second time and a bucket that quietly
                # accumulates other people's documents is the kind of thing
                # that is discovered in an audit.
                s3.LifecycleRule(
                    id="expire-staged-uploads",
                    enabled=True,
                    prefix="artifacts/uploads/",
                    expiration=Duration.days(1),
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

        model_bucket = s3.Bucket(
            self,
            "ModelBucket",
            bucket_name=names.model_bucket(self.account, self.region),
            removal_policy=removal_policy,
            auto_delete_objects=destroying,
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=False,
            # NO expiration rule. See the module docstring: an expiry here
            # deletes the model, and the symptom is a cold start that pulls
            # 10 GB from HuggingFace again with nothing to explain why.
            lifecycle_rules=[
                # A failed 10 GB multipart upload is invisible in the console
                # and billed forever. This bucket is the one most likely to
                # produce one, because the fetcher seeds it with parallel
                # multipart uploads over a NAT.
                s3.LifecycleRule(
                    id="abort-incomplete",
                    enabled=True,
                    abort_incomplete_multipart_upload_after=Duration.days(1),
                ),
            ],
        )

        # ADDED: the analytics lake. The worker service in stack.py drains the
        # usage stream into here, one whole-object PUT per batch, partitioned
        # dt=YYYY-MM-DD/hh=HH so Athena can skip days rather than scan them.
        #
        # SEPARATE from the artifact bucket on purpose -- see names.usage_bucket.
        # Artifacts are meant to expire; usage history is meant to survive, and
        # one bucket cannot hold both rules without one of them being wrong.
        usage_bucket = s3.Bucket(
            self,
            "UsageBucket",
            bucket_name=names.usage_bucket(self.account, self.region),
            removal_policy=removal_policy,
            auto_delete_objects=destroying,
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            versioned=False,
            lifecycle_rules=[
                s3.LifecycleRule(
                    id="abort-incomplete",
                    enabled=True,
                    abort_incomplete_multipart_upload_after=Duration.days(1),
                ),
                # The batches are small and numerous, which is exactly the
                # shape Glacier's per-object overhead punishes. Keep them in
                # Standard; at this volume the whole lake is cents.
            ],
        )

        table = dynamodb.Table(
            self,
            "ArtifactTable",
            table_name=names.artifact_table(self.account, self.region),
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
            # Tied to the same knob on purpose. Point-in-time recovery is
            # the ability to restore the table to any second in the last 35
            # days -- which is worth paying for only if the table is meant
            # to outlive a demo. On a table that is destroyed with its stack
            # it is a continuous backup of something already agreed to be
            # disposable.
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=not destroying),
            removal_policy=removal_policy,
        )

        CfnOutput(self, "ArtifactBucketName", value=bucket.bucket_name)
        CfnOutput(self, "ArtifactTableName", value=table.table_name)
        CfnOutput(self, "ModelBucketName", value=model_bucket.bucket_name)
        CfnOutput(self, "UsageBucketName", value=usage_bucket.bucket_name)
        CfnOutput(
            self,
            "DeployHint",
            # These names are DERIVED, not discovered, so there is nothing to
            # copy any more. The output stays because it is the fastest way to
            # confirm the two stacks agree.
            value="cdk deploy --all  (serving stack derives all three names)",
        )
