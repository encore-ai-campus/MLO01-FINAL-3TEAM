# Intel 1 development Feature Store (not a production HA deployment)

Apply only to a dedicated Intel development cluster. The manifests do not create credentials, publish databases or alter existing production model routes. Single-node Scylla RF=1 and local-path PVCs require a separate production backup/availability design.

Prerequisites:
- local-path storage class; locally imported AMD64 image tagged voc-feature-store:scylladb (or override the image in Kustomize).
- namespace voc-feature-store-dev, independently provisioned Secrets feature-store-dev-postgres (POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB) and feature-store-dev-api (FEATURE_STORE_DATABASE_URL, FEATURE_STORE_TOKEN). No credentials belong in Git.
- Scylla datacenter1. The bootstrap init container creates a missing keyspace with tablets disabled, never deletes an existing keyspace. Existing deployments must verify LWT support before rollout.
- For an existing installation, render and compare the resources and image tags before applying. Never delete its namespace, StatefulSets or PVCs.
- Use a restricted ingress/relay to expose only the API, not either database.

Training: WorkflowTemplate voc-training accepts feature-store-mode=body-v1 (default legacy). Only the prepare step receives the optional separate Secret voc-training-feature-store, containing FEATURE_STORE_URL, FEATURE_STORE_TOKEN and FEATURE_STORE_RELEASE_ID=body-v1. Explicit body-v1 mode fails closed if the configuration is absent or the recorded Offline key/identity/time does not match. Do not activate until actual recorded body-v1 data and a compatible starting model/evaluation dataset exist.

Classification: use the existing Helm featureStoreSecret only after all possible sentiment lanes, including Intel pilot and Mac fallback, support feature_key and do not require customer history. Category remains on its existing contract. Never activate the old customer-history Canary with body-v1.

Monitoring: the API exposes aggregate request/latency telemetry on /metrics (no feature keys, request IDs, or customer bodies). Scrape only via the restricted API path. The sample scrape configuration below is installation-specific, not a default public listener. The Grafana Model Training and Quality dashboard's detail row displays actual API measurements and the read-only operational Job aggregates. Absence of a series is not proof of zero calls. Feast zero is established by instrumented integration tests, not by a synthetic dashboard counter.

Production cutover gates: authenticated Mac↔Intel integration, real intake/Kafka/Flink replay, model/fallback contract tests, retry/failure recovery, representative evaluation, durable backups, rollout/rollback and CD persistence. No production cutover is implied by this directory.

Intel inference chart: set featureStoreSecret only after the production credential is provisioned in voc-inference. It references exactly FEATURE_STORE_URL, FEATURE_STORE_TOKEN and FEATURE_STORE_RELEASE_ID; rendering fails if the Canary still requires customer history. Keep the default empty until the separate production store, all fallback routes, model identity pins, and rollback have been verified. Updating a Stable Deployment changes its real ReplicaSet identity; the existing preview synchronizer intentionally blocks Stable drift. Drain Intel intake and prove the new Gateway pins before reopening traffic. Preserve an independently loadable old checkpoint before replacing any Registry model.
