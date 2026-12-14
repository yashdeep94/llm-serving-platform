# The teardown is a failure mode too

**Analysis, not a capture.** Measurements: `74-`, `75-`, `76-`.

Nobody designed the teardown, and it is the one operation that runs with the
monitoring already dismantled. It failed, and the way it failed is worse than
the failure.

## What happened

`cdk destroy LlmServingStack` returned DELETE_FAILED on
`AWS::ECS::ClusterCapacityProviderAssociations`:

> The specified capacity provider is in use and cannot be removed.

That is the symptom. The chain underneath it is three deep:

1. The GPU ASG still had `desired=1`, because CDK does not scale an ASG to
   zero before deleting the service that drains into it.
2. So the Inference service could not finish deleting -- it sat in `DRAINING`.
3. So the capacity provider stayed in use, and the association delete failed.

CloudFormation then stopped. **The VPC, both ALBs, the NAT gateway and Redis
were all still standing, and the g5.xlarge was still running and billing.**

## The part that costs money

Setting the ASG to `0/0/0` did not terminate the instance. It went to
`Terminating:Wait` and stayed there, held by:

```
ecs-managed-draining-termination-hook
  transition: autoscaling:EC2_INSTANCE_TERMINATING
  heartbeat:  3600 s
  default:    CONTINUE
```

The hook waits an hour for a signal, then continues anyway. The services that
would have signalled it had already been deleted by the failed destroy, so
nothing was ever going to answer. The instance would have terminated at the
timeout -- after **one hour of GPU billing spent waiting on a conversation
with a deleted component.**

`complete-lifecycle-action --lifecycle-action-result CONTINUE` released it,
and the instance moved to `shutting-down` within seconds. The retry then
destroyed the stack cleanly.

## Why this belongs in the report

Every other scenario in this directory was *induced*. This one arrived on its
own, during the most routine operation in the runbook, and it has the shape
the course keeps pointing at: a resource ordering constraint that only
appears under teardown, a failure whose error message names the symptom
rather than the cause, and a timeout that converts a stuck state into a
silent bill.

The operational lesson is small and worth stating plainly:

> A failed `cdk destroy` does not mean the expensive thing stopped. Check the
> instance state, not the stack status.

The stack status said DELETE_FAILED for 40 minutes while an A10G ran.

## The fix, if this were going further

Scale the ASG to zero and wait for the capacity provider to report no
instances BEFORE deleting the service -- an explicit dependency CDK does not
infer. A teardown runbook step would do it without touching the stack:

```
aws autoscaling update-auto-scaling-group --min-size 0 --max-size 0 \
  --desired-capacity 0 --auto-scaling-group-name <asg>
```

run first, then destroy.
