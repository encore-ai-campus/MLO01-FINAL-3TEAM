# Develop Actions monitoring

On the Mac CD host, run `python3 install_actions_metrics.py` once from this directory.
Requires the existing private CD read token, GitHub CLI, and the local Prometheus
remote-write receiver listening on loopback port 19090. The agent runs every
120 seconds in the logged-in user session. No workflow dispatches or image pulls.
Inspect with `launchctl print gui/$(id -u)/local.voc.actions-metrics`.
Stop with `launchctl bootout gui/$(id -u)/local.voc.actions-metrics` and move the
corresponding plist out of ~/Library/LaunchAgents to disable on future logins.

Grafana provisions voc-cicd from grafana/dashboards/cicd.json using voc-prometheus.
Regenerate with `python3 build_dashboards.py`. The main view hides stale Actions data
after 180 seconds and only uses samples from the latest successful batch.
Each workflow is sampled independently from its latest 30 develop push runs.
Cancelled, skipped and pending runs do not count as passes or failures.
Failures include timeouts, startup failures and action-required conclusions.
The last result refers to the newest eligible run by creation order.
Platform job durations include publishing and checks in the latest successful
GHCR run. The total workflow duration includes CI gate waiting. Neither measures
billed minutes. Short-lived states may occur between polls.
Collection errors publish collector_up=0. A stopped agent ages out of Prometheus.
Use `python3 -m unittest test_actions_metrics` for offline checks.
