# GHCR web pilot (no production cutover)

This initial phase covers only the web image; the existing Mac CD and all
on-premises model services and RunPod Gemma 4 are unchanged.

- PR validation builds ARM64 and AMD64 on free standard public-repository
  runners, tests the actual image offline, and does not publish.
- Publishing is disabled unless the repository variable
  VIP_GHCR_PUBLISH_ENABLED is explicitly set to true. A develop push must
  belong to a merged PR and the exact Develop local release CI must pass.
  The pilot refuses a private GitHub repository and stale develop head.
- Candidate package: ghcr.io/encore-ai-campus/mlo01-final-3team/vip-web.
  Use the project-scoped name to avoid collisions with other teams.
  First publication depends on organization permission; initial GHCR
  visibility is private. Check visibility before and after publishing.
- Only native Linux/AMD64 and Linux/ARM64 standard runners are used.
  No artifact upload, Actions cache, paid builder, RunPod provision,
  local deployment, or image garbage collection is invoked.
- The two native images are tested before push. Run-specific SHA tags
  avoid overwriting prior candidates. The combined index is inspected
  for exactly the two tested platform digests and revision labels.
  The job summary records verified digests; it is not a production
  release manifest or a CD trigger.
- Production cutover requires a separate authorized read-only pull test,
  baseline restoration verification, a release manifest, and rollback
  testing. Organization budget settings remain unverified; monitor the
  current free GHCR policy before enabling publication.

## Web and softening image layer reuse

The publish gate uses the previous develop push SHA to resolve an already verified
private web publication. A missing, expired or invalid release record leaves the
cache input empty. There is a 90-second limit on this optional lookup. The gate
for the current commit is mandatory. Each native publisher imports only its own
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
run attempt and four successful jobs, private visibility, and tested child/index
digests. It refuses stale attempts, malformed logs and foreign repositories.
No Actions artifacts or caches are used. Missing/expired logs fail closed.
Store the candidate locally; it does not claim production deployment.

    python3 src/infra/registry/release_manifest.py validate --sha FULL_SHA --manifest /local/state/web-candidate.json

After a separately configured read-only GHCR Docker login, re-resolve the successful CI evidence and compare the stored candidate, then check the remote
index and both platform manifests/config labels without updating production:

    python3 src/infra/registry/release_manifest.py verify-registry --sha FULL_SHA --manifest /local/state/web-candidate.json

A valid candidate is not a full-system manifest. Registry Pull, isolated runtime
smoke, exact local image identity and deployment/rollback gates are still
required before switching the Mac CD. No token or operating environment
values are stored in the manifest.

## Read-only retention audit for the Mac CD host

Run `python3 src/infra/registry/web_retention.py` from the repository root.
Use `--save` for an atomic report under the local CD state directory.
Run `python3 src/infra/registry/install_web_audit.py` once to install the
user LaunchAgent. It runs at login and daily at 10:15 local time. It does
not start CI, push images, delete versions or modify registry permissions.

The audit derives the expected two-platform web index from successful develop
push runs, reads the raw registry index using Docker and checks the running
deployment against the local deployment evidence. It protects all running
digest references, the last three verified deployments, the five most recent
successful publications and everything younger than 14 days. A publication
includes its index and both native manifests. Overlapping or extra versions,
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
owned by this project. The oldest eligible index and its two native versions
are selected as one unit. Each registry version must also be at least 14 days
old. Check for external consumers before authorizing a removal. The Mac cannot
observe digest pins on other hosts.

Only the separate cleanup tool accepts `--apply REVIEWED_INDEX_DIGEST` with
the full reviewed SHA-256 index digest. This requires package deletion access.
It takes the deployment lock and repeats the inventory before mutation. It
rechecks each version ID, tag and digest, deletes the index first, then the
two child versions, recording each completed request. These requests are
not atomic. If a .pending file exists in web-retired, stop and reconcile all
three registry versions with the journal before any retry. Preserve completed
.jsonl receipts with the local deployment state so retired workflow runs can
be distinguished from unexplained missing manifests. Never schedule --apply
with the read-only LaunchAgent.
