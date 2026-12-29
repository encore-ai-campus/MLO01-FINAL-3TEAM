#!/usr/bin/env bash
# Local operator only. Never create, migrate or copy state.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
[[ $# == 1 ]] || exit 2
case "$1" in bootstrap|web|edge|gpu|policy-upload) ;; *) exit 2;; esac
[[ -z "${CI:-}" && -z "${TF_CLI_ARGS:-}" && -z "${TF_CLI_ARGS_init:-}" && -z "${TF_DATA_DIR:-}" ]] || exit 2
[[ "${TF_WORKSPACE:-default}" == default ]] || exit 2
for path in "$1/.terraform" "$1/terraform.tfstate" "$1/terraform.tfstate.d"; do
  if [[ -e "$path" || -L "$path" ]]; then
    echo "Use a clean checkout without local state." >&2
    exit 2
  fi
done
[[ "${TF_VAR_account:-}" =~ ^[0-9]{12}$ && "$TF_VAR_account" != 000000000000 ]] || exit 2
[[ "${TF_VAR_bucket:-}" =~ ^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$ && "$TF_VAR_bucket" != example-state-bucket ]] || exit 2
export AWS_REGION=ap-northeast-2 AWS_PAGER="" TF_WORKSPACE=default
key="$1/terraform.tfstate"
[[ "$(aws sts get-caller-identity --query Account --output text)" == "$TF_VAR_account" ]] || exit 1
size=$(aws s3api head-object --bucket "$TF_VAR_bucket" --key "$key" \
  --expected-bucket-owner "$TF_VAR_account" --query ContentLength --output text)
[[ "$size" =~ ^[1-9][0-9]*$ ]] || exit 1
# The S3 backend accepts allowed_account_ids. Owner verification is done by head-object above.
if [[ "$1" == "policy-upload" ]]; then
  terraform -chdir="$1" init -input=false -lockfile=readonly \
    -backend-config="bucket=$TF_VAR_bucket" -backend-config="key=$key" \
    -backend-config="allowed_account_ids=[\"$TF_VAR_account\"]"
  exit
fi
terraform -chdir="$1" init -input=false -lockfile=readonly \
  -backend-config="bucket=$TF_VAR_bucket" -backend-config="key=$key" \
  -backend-config="expected_bucket_owner=$TF_VAR_account" \
  -backend-config="allowed_account_ids=[\"$TF_VAR_account\"]"
