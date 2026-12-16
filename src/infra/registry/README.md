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
