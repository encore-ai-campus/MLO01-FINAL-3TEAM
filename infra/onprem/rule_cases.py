"""Generate deterministic promtool tests for the added alert rules."""
import json
from add_rules import extend


def cases():
    metrics = {
        'vip_cpu{kind="windows",node="A"}': 80, 'vip_cpu{kind="windows",node="B"}': 95,
        'vip_latency_sample_seconds': '0+15', 'vip_queue_sample_seconds': '0+15',
        'vip_latency_cloud_read_seconds': '0+15', 'vip_latency_cloud_state': 1,
        'vip_cluster_seconds': '0+15', 'vip_component_ready{component="PG operator"}': 0,
        'vip_latency_alb_healthy': 0, 'vip_latency_alb_5xx': 1,
        'vip_queue_failed_15m{stage="standardize"}': 1, 'vip_queue_oldest_seconds{stage="classification"}': 130,
        'vip_latency_path{proxy="a"}': 1, 'vip_latency_path{proxy="b"}': 0,
        'vip_latency_rtt_seconds{proxy="a"}': 0.15, 'vip_latency_http_success{route="ready"}': 0,
        'vip_latency_http_seconds{route="login"}': 2,
    }
    rules = extend({'groups': []})['groups'][0]['rules']
    missing = {'QueueCollectorDown', 'LatencyCollectorDown', 'CloudWatchUnavailable'}

    def test(data, names):
        checks = []
        for r in rules:
            name = r['alert']
            board = r['labels']['dashboard']
            expr = 'count(ALERTS{alertname="%s",dashboard="%s",alertstate="firing"})' % (name, board)
            checks.append(dict(expr=expr, eval_time='6m',
                               exp_samples=[dict(labels='{}', value=1)] if name in names else []))
        return dict(interval='15s', input_series=[dict(series=k, values=f'{v}x28') for k,v in data.items()],
                    promql_expr_test=checks)

    tests = [test(metrics, {r['alert'] for r in rules} - missing - {'AlbDegraded'}), test({}, missing)]
    healthy = {k: v for k,v in metrics.items() if v == '0+15'}
    healthy.update(vip_latency_cloud_state=1, vip_latency_alb_healthy=1)
    tests.append(test(healthy, {'AlbDegraded'}))
    healthy['vip_latency_alb_healthy'] = 2
    tests.append(test(healthy, set()))
    return dict(rule_files=['/etc/prometheus/rules.yml'], evaluation_interval='15s', tests=tests)


if __name__ == '__main__':
    print(json.dumps(cases()))
