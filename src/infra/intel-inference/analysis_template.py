"""Render the Intel preview gate. Missing telemetry returns the inconclusive sentinel."""

import argparse
import json

NAME = "vip-intel-preview-health-gate"


def sel(metric, labels):
    return metric + "{" + ",".join(k + '="' + v + '"' for k, v in labels.items()) + "}"


def AND(*v):
    return "(" + " and on() ".join("(" + x + ")" for x in v) + ")"


def OR(*v):
    return "(" + " or on() ".join("(" + x + ")" for x in v) + ")"


def ge(x, y):
    return f"({x}) >= ({y})"


def le(x, y):
    return f"({x}) <= ({y})"


def gt(x, y):
    return f"({x}) > ({y})"


def rate(m):
    return f"sum(increase({m}[5m]))"


def total(m):
    return f"sum({m})"


def recent(m):
    return AND(f"(time() - max(timestamp({m}))) < 45", f"count({m}) == 1")


def p95(m):
    return f"histogram_quantile(0.95,sum by (le) (rate({m}[5m])))"


def data(lane):
    m = {"job": "vip-intel-model", "namespace": "voc-inference", "lane": lane}
    pinned = {
        **m,
        "replica_set": "{{args." + lane + "-hash}}",
        "model_version": "{{args." + lane + "-version}}",
    }
    t = {
        "job": "voc-sentiment-traefik",
        "namespace": "voc-live-ml",
        "service": "voc-live-ml-vip-intel-identity-preview-"
        + lane
        + "-8080@kubernetescrd",
        "method": "POST",
    }
    up = sel("up", m)
    ready = sel("voc_model_ready", m)
    count = sel("voc_model_canary_prediction_seconds_count", pinned)
    pred = sel("voc_model_canary_predictions_total", pinned)
    pred_err = sel("voc_model_canary_predictions_total", {**pinned, "outcome": "error"})
    http = sel("traefik_service_requests_total", t)
    http_err = (
        "traefik_service_requests_total{"
        + ",".join(k + '="' + v + '"' for k, v in t.items())
        + ',code=~"[45].."}'
    )
    hc = rate(http)
    mc = rate(count)
    pc = rate(pred)
    he = f"({OR(rate(http_err), '0 * (' + hc + ')')}) / ({hc})"
    me = f"({rate(pred_err)}) / ({pc})"
    hp = p95(sel("traefik_service_request_duration_seconds_bucket", t))
    mp = p95(sel("voc_model_canary_prediction_seconds_bucket", pinned))
    health = AND(recent(up), f"min({up}) == 1", recent(ready), f"min({ready}) == 1")
    bad = OR(
        AND(recent(up), f"min({up}) == 0"), AND(recent(ready), f"min({ready}) == 0")
    )
    suff = AND(
        ge(hc, "30"),
        ge(mc, "30"),
        ge(pc, "30"),
        recent(count),
        ge(hp, "0"),
        ge(mp, "0"),
        ge(he, "0"),
        ge(me, "0"),
    )
    return dict(
        health=health,
        bad=bad,
        suff=suff,
        hc=hc,
        mc=mc,
        pc=pc,
        he=he,
        me=me,
        hp=hp,
        mp=mp,
    )


def build(address):
    s = data("stable")
    c = data("canary")
    traefik_up = sel("up", {"job": "voc-sentiment-traefik", "namespace": "voc-live-ml"})
    baseline = AND(
        s["health"],
        s["suff"],
        recent(traefik_up),
        f"min({traefik_up}) == 1",
        le(s["he"], "0.05"),
        le(s["me"], "0.05"),
        le(s["hp"], "8"),
        le(s["mp"], "5"),
    )
    # A known unhealthy candidate can abort if Stable is healthy; a stale/missing signal
    # is not considered healthy or failed. For ratios require sufficient samples.
    complete = AND(baseline, c["health"], c["suff"])
    violations = OR(
        gt(c["he"], "0.05"),
        gt(c["me"], "0.05"),
        gt(c["hp"], "{{args.max-http-p95}}"),
        gt(c["mp"], "5"),
        gt(c["hp"], f"1.5 * ({s['hp']})"),
        gt(c["mp"], f"1.5 * ({s['mp']})"),
    )
    pass_ = AND(
        complete,
        le(c["he"], "0.05"),
        le(c["me"], "0.05"),
        le(c["hp"], "{{args.max-http-p95}}"),
        le(c["mp"], "5"),
        le(c["hp"], f"1.5 * ({s['hp']})"),
        le(c["mp"], f"1.5 * ({s['mp']})"),
    )
    fail = OR(
        AND(s["health"], recent(traefik_up), f"min({traefik_up}) == 1", c["bad"]),
        AND(complete, violations),
    )
    query = OR(AND("vector(0)", fail), AND("vector(1)", pass_), "vector(2)")
    args = [
        {"name": x}
        for x in ("stable-hash", "stable-version", "canary-hash", "canary-version")
    ] + [{"name": "max-http-p95", "value": "8"}]
    metric = {
        "name": "intel-health-gate",
        "count": 3,
        "interval": "30s",
        "consecutiveSuccessLimit": 3,
        "failureLimit": 0,
        "inconclusiveLimit": 0,
        "consecutiveErrorLimit": 2,
        "successCondition": "len(result) == 1 && result[0] == 1",
        "failureCondition": "len(result) == 1 && result[0] == 0",
        "provider": {"prometheus": {"address": address, "query": query}},
    }
    return {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "AnalysisTemplate",
        "metadata": {
            "name": NAME,
            "namespace": "voc-live-ml",
            "labels": {"app.kubernetes.io/managed-by": "vip-intel-migration"},
        },
        "spec": {"args": args, "metrics": [metric]},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--prometheus-url", required=True)
    print(json.dumps(build(parser.parse_args().prometheus_url), indent=2))
