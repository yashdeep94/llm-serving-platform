"""The names both stacks agree on, derived rather than discovered.

WHY THIS FILE EXISTS
--------------------
The two stacks are deliberately NOT linked by a CDK dependency -- see app.py
for why. That used to mean the serving stack learned the bucket and table
names from the storage stack's outputs, pasted in by hand:

    cdk deploy LlmServingStorageStack
    export ARTIFACT_TABLE=$(aws cloudformation describe-stacks ... )
    cdk deploy LlmServingStack -c artifact_table=$ARTIFACT_TABLE ...

Four commands, two of them shell plumbing, and a model upload before any of
it. The decoupling was right; the handoff was the price.

Deriving the names removes the price without paying back the decoupling.
Both stacks compute the same string from the account and region, so the
serving stack still takes the store BY NAME -- it just no longer has to be
told what the name is. `cdk deploy --all` works with no arguments, and
`cdk destroy LlmServingStack` still cannot reach the store, because nothing
about this file creates a CloudFormation reference between them.

WHY ACCOUNT AND REGION ARE IN THE NAME
--------------------------------------
S3 bucket names are globally unique across every AWS customer. A fixed name
like "info7375-models" would work exactly once, for whoever deployed first,
and fail for every teammate with an error that says nothing useful
(BucketAlreadyExists). Account plus region is the same scheme CDK's own
bootstrap uses -- cdk-hnb659fds-assets-<account>-<region> -- and it makes a
collision impossible rather than unlikely.

Override any of them with context (-c model_bucket=NAME) when a bucket
already exists under a different name.
"""

PREFIX = "info7375"


def model_bucket(account: str, region: str) -> str:
    """The weights. Written once, read on every cold start."""
    return "{}-models-{}-{}".format(PREFIX, account, region)


def artifact_bucket(account: str, region: str) -> str:
    """Generated file bytes."""
    return "{}-artifacts-{}-{}".format(PREFIX, account, region)


def usage_bucket(account: str, region: str) -> str:
    """The analytics lake -- one object per drained batch, hour-partitioned.

    Its own bucket rather than a prefix in the artifact one, because the two
    want opposite lifecycles: artifacts are deliberately short-lived (the
    retention rule in storage_stack.py expires them), and usage history is
    the thing you keep. Sharing a bucket would have meant one rule quietly
    deleting the other's data.
    """
    return "{}-usage-{}-{}".format(PREFIX, account, region)


def artifact_table(account: str, region: str) -> str:
    """Accounts, conversations and the artifact index -- one table.

    Region is in the name even though DynamoDB table names only have to be
    unique per account per region. Consistency with the buckets is worth
    more here than four saved characters: an operator reading the console
    should not have to remember which of the three has a different rule.
    """
    return "{}-state-{}-{}".format(PREFIX, account, region)
