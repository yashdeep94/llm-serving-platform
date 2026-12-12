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
# No dependency is declared between them on purpose. A dependency would make
# `cdk destroy LlmServingStack` reason about the storage stack, and the whole
# point is that it cannot touch it. The serving stack takes the bucket and
# table by NAME, which is also why it does the IAM statements by hand.
ArtifactStorageStack(app, "LlmServingStorageStack", env=env)
LlmServingStack(app, "LlmServingStack", env=env)

app.synth()
