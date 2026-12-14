#!/bin/zsh
#
# Find a GPU this account can actually launch, before spending 40 minutes
# finding out it cannot.
#
# WHY THIS EXISTS. On 2026-12-14 a deploy sat at 111/114 for 40 minutes with
# no error. ECS reported "unable to place a task"; the ASG's activity history
# held the real message -- InsufficientInstanceCapacity, ten times, for
# g6.xlarge in both of that VPC's zones. Promoting g5.xlarge to the front of
# the mixed instances policy reproduced it exactly. Widening the VPC to four
# zones did not help either, because g6.xlarge had no capacity in ANY zone in
# us-east-1 that afternoon. See RUNBOOK section 8.1.
#
# HOW IT PROBES. There is no API that answers "is there capacity". The only
# honest question is to ask for an instance, and a capacity RESERVATION asks
# without starting anything: it fails in under a second when EC2 has nothing,
# and when it succeeds the capacity is held for you. So the probe and the
# guarantee are the same call, which is the whole point.
#
# A failed probe costs nothing. The FIRST success is kept and the script
# stops, so exactly one reservation is ever created -- but it BILLS AT THE
# INSTANCE RATE FROM CREATION whether or not anything launches into it.
# Cancel it when you tear down; the command is printed at the end.
#
# An OPEN reservation -- the default -- is consumed automatically by any
# launch matching its type, zone and platform. The ASG needs no configuration
# to use it. It does need to be allowed into that zone: check vpc_max_azs
# covers the one that wins, because CDK takes the FIRST N zones of the region.
#
# us-east-1e is deliberately absent. It is an older zone that offers few newer
# instance families, so probing it mostly measures the round trip.
#
# Usage:
#   scripts/probe_gpu_capacity.sh                  reserve until 4 hours from now
#   scripts/probe_gpu_capacity.sh 2026-12-17T19:00:00Z   until an explicit UTC time
#
set -u

END="${1:-$(python3 -c 'import datetime;print((datetime.datetime.now(datetime.timezone.utc)+datetime.timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ"))')}"

# Cheapest first. All three carry at least 24 GB, which is what a 14B AWQ
# model plus a KV cache needs, and all are 4 vCPU so any fits the 8 vCPU
# G-family quota with room for a replacement.
TYPES=(g6.xlarge g5.xlarge g6e.xlarge)
ZONES=(us-east-1a us-east-1b us-east-1c us-east-1d us-east-1f)

print -r -- "reserving until $END"
print -r -- ""

for T in $TYPES; do
  for Z in $ZONES; do
    OUT=$(aws ec2 create-capacity-reservation \
            --instance-type "$T" --instance-platform Linux/UNIX \
            --availability-zone "$Z" --instance-count 1 \
            --end-date-type limited --end-date "$END" 2>&1)
    if [ $? -eq 0 ]; then
      ID=$(print -r -- "$OUT" | python3 -c "import json,sys; print(json.load(sys.stdin)['CapacityReservation']['CapacityReservationId'])")
      print -r -- "RESERVED  $T  $Z  $ID"
      print -r -- ""
      print -r -- "Deploy into it:"
      print -r -- "  cdk deploy --all --require-approval never \\"
      print -r -- "    -c health_grace_s=1800 -c ops_admins=<you> \\"
      print -r -- "    -c inference_instance_type=$T"
      print -r -- ""
      print -r -- "Cancel it when you tear down, or it bills until $END:"
      print -r -- "  aws ec2 cancel-capacity-reservation --capacity-reservation-id $ID"
      exit 0
    fi
    print -r -- "no capacity  $T  $Z"
  done
done

print -r -- ""
print -r -- "NOTHING AVAILABLE for any of these families in any of these zones."
print -r -- "Options, worst last: wait and re-run; try another region; or"
print -r -- "present against the local stack and say why -- see RUNBOOK 8.1."
exit 1
