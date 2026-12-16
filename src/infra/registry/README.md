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
