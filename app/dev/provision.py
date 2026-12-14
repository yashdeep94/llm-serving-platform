"""Create the artifact bucket and the state table, locally.

Idempotent on purpose: `docker compose --profile durable up` twice is a
normal thing to do and must not be an error.

This script is the LOCAL mirror of what CDK creates on AWS, and the two have
to agree on one number -- see RETENTION_DAYS below. They disagreed once
already: artifact metadata expired from Redis after 24 hours while the S3
lifecycle kept the bytes for 30 days, which left 29 days of objects that
nobody could reach and everybody paid for.
"""
import json
import os
import boto3
from botocore.exceptions import ClientError

RETENTION_DAYS = int(os.environ.get("ARTIFACT_RETENTION_DAYS", "30"))
BUCKET = os.environ["ARTIFACT_BUCKET"]
TABLE = os.environ["ARTIFACT_TABLE"]
# ADDED. The analytics lake. Its own bucket for the same reason it is its own
# bucket on AWS: the artifact rules above EXPIRE things, and usage history is
# what you keep. See cdk/names.py usage_bucket.
LAKE_BUCKET = os.environ.get("LAKE_BUCKET", "").strip()

s3 = boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT_URL"])
try:
    s3.create_bucket(Bucket=BUCKET)
    print("created bucket", BUCKET)
except ClientError as exc:
    print("bucket:", exc.response["Error"]["Code"])

if LAKE_BUCKET:
    try:
        s3.create_bucket(Bucket=LAKE_BUCKET)
        print("created bucket", LAKE_BUCKET)
    except ClientError as exc:
        print("lake bucket:", exc.response["Error"]["Code"])

# The lifecycle rule is a COST control, not an access control -- it runs
# roughly once a day, so it is not a promise of deletion at an instant. The
# metadata TTL is what the read path trusts.
try:
    s3.put_bucket_lifecycle_configuration(
        Bucket=BUCKET,
        LifecycleConfiguration={"Rules": [
            {"ID": "expire-artifacts", "Status": "Enabled",
             "Filter": {"Prefix": "artifacts/"},
             "Expiration": {"Days": RETENTION_DAYS}},
            # Mirrors the CDK rule: uploads staged for the document service
            # to fetch, backstopping a gateway that died mid-parse.
            {"ID": "expire-staged-uploads", "Status": "Enabled",
             "Filter": {"Prefix": "artifacts/uploads/"},
             "Expiration": {"Days": 1}},
            {"ID": "abort-incomplete", "Status": "Enabled",
             "Filter": {"Prefix": ""},
             "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1}},
        ]},
    )
    print("lifecycle set: artifacts/ expire after", RETENTION_DAYS, "days")
except ClientError as exc:
    print("lifecycle:", exc.response["Error"]["Code"])

ddb = boto3.client("dynamodb", endpoint_url=os.environ["DDB_ENDPOINT_URL"])
try:
    ddb.create_table(
        TableName=TABLE,
        # Single table. PK is the owner, SK sorts the item kinds within one
        # owner, so "list my artifacts" is one Query on a single partition
        # and never a Scan.
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"},
                   {"AttributeName": "sk", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"},
                              {"AttributeName": "sk", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    print("created table", TABLE)
except ClientError as exc:
    print("table:", exc.response["Error"]["Code"])

try:
    ddb.update_time_to_live(
        TableName=TABLE,
        TimeToLiveSpecification={"Enabled": True, "AttributeName": "ttl"})
    print("ttl enabled on 'ttl'")
except ClientError as exc:
    print("ttl:", exc.response["Error"]["Code"])
print("provision done")


# ---------------------------------------------------------------------------
# The usage event bus: SNS -> SQS with a dead-letter queue.
#
# The LOCAL mirror of the block in cdk/stack.py, and it has to stay a mirror
# in the three numbers that change behaviour: maxReceiveCount, the visibility
# timeout, and raw message delivery. If the DLQ redrives after 3 here and 5
# on AWS, the poison-message behaviour demonstrated locally is not the one
# that ships.
#
# Idempotent: SNS CreateTopic and SQS CreateQueue both return the existing
# resource rather than failing, and Subscribe on an existing pair is a no-op.
# ---------------------------------------------------------------------------
USAGE_TOPIC_NAME = os.environ.get("USAGE_TOPIC_NAME", "capstone-usage").strip()
USAGE_QUEUE_NAME = os.environ.get("USAGE_QUEUE_NAME",
                                  "capstone-usage-events").strip()
USAGE_DLQ_NAME = os.environ.get("USAGE_DLQ_NAME",
                                "capstone-usage-events-dlq").strip()
DLQ_MAX_RECEIVES = os.environ.get("USAGE_DLQ_MAX_RECEIVES", "3")
VISIBILITY_S = os.environ.get("USAGE_VISIBILITY_S", "60")
AWS_ENDPOINT_URL = os.environ.get("AWS_ENDPOINT_URL",
                                  os.environ.get("S3_ENDPOINT_URL", "")).strip()

if USAGE_TOPIC_NAME and AWS_ENDPOINT_URL:
    sns = boto3.client("sns", endpoint_url=AWS_ENDPOINT_URL)
    sqs = boto3.client("sqs", endpoint_url=AWS_ENDPOINT_URL)

    dlq_url = sqs.create_queue(QueueName=USAGE_DLQ_NAME)["QueueUrl"]
    dlq_arn = sqs.get_queue_attributes(
        QueueUrl=dlq_url, AttributeNames=["QueueArn"]
    )["Attributes"]["QueueArn"]
    print("dlq", dlq_url)

    queue_url = sqs.create_queue(
        QueueName=USAGE_QUEUE_NAME,
        Attributes={
            "VisibilityTimeout": VISIBILITY_S,
            # Same shape as the CDK DeadLetterQueue above.
            "RedrivePolicy": json.dumps({
                "deadLetterTargetArn": dlq_arn,
                "maxReceiveCount": int(DLQ_MAX_RECEIVES),
            }),
        },
    )["QueueUrl"]
    queue_arn = sqs.get_queue_attributes(
        QueueUrl=queue_url, AttributeNames=["QueueArn"]
    )["Attributes"]["QueueArn"]
    print("queue", queue_url)

    topic_arn = sns.create_topic(Name=USAGE_TOPIC_NAME)["TopicArn"]
    sns.subscribe(
        TopicArn=topic_arn,
        Protocol="sqs",
        Endpoint=queue_arn,
        # Without this the body is an SNS envelope and the worker would have
        # to unwrap Message from a JSON wrapper. Matches raw_message_delivery
        # in cdk/stack.py.
        Attributes={"RawMessageDelivery": "true"},
    )
    print("topic", topic_arn, "-> subscribed")
