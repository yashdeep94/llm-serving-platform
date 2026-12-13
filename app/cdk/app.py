#!/usr/bin/env python3
"""CDK entry point for the INFO7375 capstone LLM serving stack."""
import os

import aws_cdk as cdk

from stack import LlmServingStack
from storage_stack import ArtifactStorageStack

app = cdk.App()
env = cdk.Environment(
    account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
    region=os.environ.get("CDK_DEFAULT_REGION", "us-east-1"),
)

# Two stacks, two lifetimes. The serving stack rents a GPU by the hour and is
# torn down between demos; the storage stack holds what users uploaded and
# must survive that. Deploy the storage stack ONCE, then pass its two outputs
# to the serving stack -- see storage_stack.py for why it is not one stack
# with a RETAIN policy on two resources.
#
# No CloudFormation reference is declared between them on purpose. A shared
# export would make `cdk destroy LlmServingStack` reason about the storage
# stack, and the whole point is that it cannot touch it. The serving stack
# takes the bucket and table by NAME -- derived from the account and region
# in names.py, so neither stack has to be told what the other made -- which
# is also why it does the IAM statements by hand.
storage = ArtifactStorageStack(app, "LlmServingStorageStack", env=env)
serving = LlmServingStack(app, "LlmServingStack", env=env)

# ORDERING ONLY, and the distinction matters. add_dependency makes `cdk
# deploy --all` build the store before the thing that writes to it; it does
# NOT create a CloudFormation reference, because the serving stack still
# takes all three names by value from names.py rather than from an export.
#
# So the paragraph above still holds: `cdk destroy LlmServingStack` tears
# down only the serving stack. CloudFormation has no edge to follow, and the
# bucket and table are not reachable from it. What this line buys is that a
# single `cdk deploy --all` on an empty account cannot race.
serving.add_dependency(storage)

app.synth()
