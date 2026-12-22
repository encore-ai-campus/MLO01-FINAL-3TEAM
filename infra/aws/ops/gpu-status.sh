#!/usr/bin/env bash
# Local read-only check. Do not print IDs, target payloads or role ARNs.
set -euo pipefail
export AWS_REGION=ap-northeast-2 AWS_PAGER=""
[[ "${TF_VAR_account:-}" =~ ^[0-9]{12}$ && "${TF_VAR_environment:-}" =~ ^[a-z][a-z0-9]{0,14}$ ]] || exit 2
[[ "${TF_VAR_project:-}" =~ ^[a-zA-Z0-9_-]{1,64}$ && "${GPU_ID:-}" =~ ^i-[a-f0-9]{17}$ ]] || exit 2
[[ "$(aws sts get-caller-identity --query Account --output text)" == "$TF_VAR_account" ]] || exit 1
name="vip-$TF_VAR_environment-gpu"
state=$(aws ec2 describe-instances --instance-ids "$GPU_ID" \
  --filters "Name=tag:Name,Values=$name" "Name=tag:Project,Values=$TF_VAR_project" \
  --query 'Reservations[0].Instances[0].State.Name' --output text)
[[ -n "$state" && "$state" != None ]] || exit 1
printf 'GPU %s\n' "$state"
for action in start stop; do
  printf '%s ' "$action"
  aws scheduler get-schedule --group-name "$name" --name "$name-$action" \
    --query '[State,ScheduleExpressionTimezone,ScheduleExpression]' --output text
done
