#!/usr/bin/env bash
# Validate a temporary snapshot without production inputs or remote state.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
if [[ -n "$(git ls-files --cached --ignored --exclude-standard -- .)" ]]; then
  echo "Ignored infrastructure files are tracked. Check the Git index." >&2
  exit 1
fi
mkdir -p "$tmp/infra/aws" "$tmp/.github/workflows"
git ls-files -z --cached --others --exclude-standard -- . | while IFS= read -r -d '' path; do
  [[ -f "$path" && ! -L "$path" ]] || exit 1
  case "$path" in
    */.terraform.lock.hcl|*.tf|*.tfvars.example|*.tftest.hcl|*.md|*.sh|*.py|ops/test_workflows.rb|*.template|*.tftpl|*.timer|*.service|.gitignore) ;;
    *) echo "Unexpected file type in infra/aws. Review the file list." >&2; exit 1 ;;
  esac
  mkdir -p "$tmp/infra/aws/$(dirname "$path")"
  cp "$path" "$tmp/infra/aws/$path"
done
for workflow in develop-local ghcr-web-pilot infra-validate; do
  path="../../.github/workflows/$workflow.yml"
  [[ -f "$path" && ! -L "$path" ]] || exit 1
  cp "$path" "$tmp/.github/workflows/"
done
cd "$tmp/infra/aws"
gitleaks dir --no-banner --redact=100 "$tmp"
for script in ops/*.sh gpu/*.sh ticket-gpu/runtime/*.sh web/proxy.sh.tftpl; do bash -n "$script"; done
ruby ops/test_workflows.rb
python3 -B ops/test_contract.py
(cd gpu && python3 -B -m unittest test_model_compat)

# Forward only the optional provider mirror configuration and the executable path.
offline_terraform() {
  env -i PATH="$PATH" HOME="$tmp" CHECKPOINT_DISABLE=1 AWS_EC2_METADATA_DISABLED=true \
    AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null \
    TF_CLI_CONFIG_FILE="${TF_CLI_CONFIG_FILE:-/dev/null}" terraform "$@"
}
offline_terraform fmt -check -recursive
for stack in bootstrap web edge gpu ticket-gpu policy-upload; do
  offline_terraform fmt -check - < "$stack/inputs.tfvars.example"
  offline_terraform -chdir="$stack" init -backend=false -input=false -lockfile=readonly -no-color
  offline_terraform -chdir="$stack" validate -no-color
  offline_terraform -chdir="$stack" test -var-file=inputs.tfvars.example -no-color
done
