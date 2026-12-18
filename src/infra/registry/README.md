# AMD64 image delivery

The web UI and the softening worker share one verified Linux/AMD64 image.
Training and inference run as parallel AMD64 jobs. Training publishes its own
vip-training package. Its image contains no model weights.

- PR validation runs on standard Ubuntu x86-64 runners without publishing.
- VIP_GHCR_PUBLISH_ENABLED gates publication of the private vip-web package.
  VIP_CLASSIFIER_GHCR_ENABLED controls the ML packages. The exact develop
  commit must be a merged PR, pass CI and remain the current develop head.
- The web publisher verifies the pushed digest, source label and architecture.
  The release tag is an index with exactly one AMD64 child. Schema 2 requires
  matching structured publication evidence. Schema 1 remains readable for
  previously published dual-platform releases. Keep the rollback digests.
- VIP_WEB_AUTO_PROMOTE updates the web GitOps target. With
  VIP_SOFTENING_AUTO_PROMOTE enabled the worker uses the same AMD64 child.
  Check both running image IDs and Argo CD health after promotion.
- The former Mac ARM64 deployment tool cannot run new releases natively.
  Keep that retired workflow disabled. No registry cleanup runs on publication.

## Web and softening image layer reuse

The publish gate uses the previous develop push SHA to resolve an already verified
private web publication. A missing, expired or invalid release record leaves the
cache input empty. There is a 90-second limit on this optional lookup. The gate
for the current commit is mandatory. The publisher imports only the AMD64
child digest from the fixed web repository. PR builds do not log into GHCR or
import private cache metadata. Inline metadata travels with the tested image
and does not require a separate cache tag or Actions cache.

The first publication after this change seeds the cache. In the same ISO week
(UTC), code-only changes can reuse OS and Python layers. Changes to requirements
rebuild Python dependencies. An updated base image, OS installation instruction
or a new weekly build argument refreshes both layers. The weekly refresh takes
place on the next build. A new or evicted node still needs the full image.

## Resolve a verified web release candidate

From a trusted checkout with authenticated GitHub CLI (repository/actions read),
resolve a completed successful publication for an exact merged develop SHA:

    python3 src/infra/registry/release_manifest.py resolve --sha FULL_SHA --manifest /local/state/web-candidate.json

The resolver verifies the latest exact push CI and publication run, the exact
run attempt and all required jobs (two for schema 2, four for schema 1), private visibility, and tested child/index
digests. It refuses stale attempts, malformed logs and foreign repositories.
No Actions artifacts or caches are used. Missing/expired logs fail closed.
Store the candidate locally; it does not claim production deployment.

    python3 src/infra/registry/release_manifest.py validate --sha FULL_SHA --manifest /local/state/web-candidate.json

After a separately configured read-only GHCR Docker login, re-resolve the successful CI evidence and compare the stored candidate, then check the remote
index and all published platform manifests and config labels without updating production:

    python3 src/infra/registry/release_manifest.py verify-registry --sha FULL_SHA --manifest /local/state/web-candidate.json

A valid candidate is not a full-system manifest. Registry Pull, isolated runtime
smoke, exact local image identity and deployment/rollback gates are still
required before switching a deployment. No token or operating environment
values are stored in the manifest.

## Read-only retention audit for the Mac CD host

Run `python3 src/infra/registry/web_retention.py` from the repository root.
Use `--save` for an atomic report under the local CD state directory.
Run `python3 src/infra/registry/install_web_audit.py` once to install the
user LaunchAgent. It runs at login and daily at 10:15 local time. It does
not start CI, push images, delete versions or modify registry permissions.

The audit derives the expected web release index from successful develop
push runs, reads the raw registry index using Docker and checks the running
deployment against the local deployment evidence. It protects all running
digest references, the last three verified deployments, the five most recent
successful publications and everything younger than 14 days. A publication
includes its index and all published platform manifests. Overlapping or extra versions,
unrecognized tags, missing package list access or incomplete records prevent
any review recommendation. Docker pull access and GitHub package inventory
access are independent. Do not infer complete registry coverage from pull access.

Check `~/.local/share/voc-develop-cd/web-retention.json` for checked_at and
inventory_complete before using the report. A failed audit leaves the last
successful snapshot intact. Review the LaunchAgent exit status and
`web-audit/errors.log` before relying on an older snapshot. Review candidates
require separate live verification before any destructive action.
To unload, run `launchctl bootout gui/$(id -u)/local.voc.web-retention-audit`
and move the corresponding plist out of ~/Library/LaunchAgents.

## Web cleanup preview and guarded execution

The read-only daily audit now records `preview_blocked` and `preview_versions`.
A blocked preview is not evidence that there are no old versions. Inspect
`checked_at`, `inventory_complete` and the agent exit status first. To refresh
an existing Mac installation, deploy the reviewed web_retention.py beside
ghcr_pilot.py in the installed web-audit directory. Leave the scheduled command
unchanged. It has no deletion code or package write requirement.

Run `python3 src/infra/registry/web_cleanup.py` from the repository root for
a fresh dry run. The tool requires a complete inventory, matching running
services, no pending publication or partial cleanup and a private web package
owned by this project. The oldest eligible index and its platform versions
are selected as one unit. Each registry version must also be at least 14 days
old. Check for external consumers before authorizing a removal. The Mac cannot
observe digest pins on other hosts.

Only the separate cleanup tool accepts `--apply REVIEWED_INDEX_DIGEST` with
the full reviewed SHA-256 index digest. This requires package deletion access.
It takes the deployment lock and repeats the inventory before mutation. It
rechecks each version ID, tag and digest, deletes the index first, then the
child versions, recording each completed request. These requests are
not atomic. If a .pending file exists in web-retired, stop and reconcile all
registry versions with the journal before any retry. Preserve completed
.jsonl receipts with the local deployment state so retired workflow runs can
be distinguished from unexplained missing manifests. Never schedule --apply
with the read-only LaunchAgent.
