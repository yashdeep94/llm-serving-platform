"""Create the artifact bucket and the state table, locally.

Idempotent on purpose: `docker compose --profile durable up` twice is a
normal thing to do and must not be an error.

This script is the LOCAL mirror of what CDK creates on AWS, and the two have
to agree on one number -- see RETENTION_DAYS below. They disagreed once
already: artifact metadata expired from Valkey after 24 hours while the S3
lifecycle kept the bytes for 30 days, which left 29 days of objects that
nobody could reach and everybody paid for.
"""
import os
import boto3
from botocore.exceptions import ClientError

RETENTION_DAYS = int(os.environ.get("ARTIFACT_RETENTION_DAYS", "30"))
BUCKET = os.environ["ARTIFACT_BUCKET"]
TABLE = os.environ["ARTIFACT_TABLE"]

s3 = boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT_URL"])
try:
    s3.create_bucket(Bucket=BUCKET)
    print("created bucket", BUCKET)
except ClientError as exc:
    print("bucket:", exc.response["Error"]["Code"])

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
