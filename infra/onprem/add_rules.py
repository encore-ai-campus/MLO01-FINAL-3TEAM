"""Merge scoped alerts into an existing JSON-compatible Prometheus rules file."""
import json
from pathlib import Path
import sys

INFRA, PG, NETWORK = 'vip-infra', 'vip-pg-ha', 'vip-latency'
GROUP = 'vip-observe-extensions'


def board(name):
    if name.startswith('Pg') or name == 'DbVolume':
        return PG
    if name in {'ProbeFailed', 'WebSlow', 'TlsRenewal'}:
        return NETWORK
    return INFRA


def extend(doc):
    groups = [g for g in doc['groups'] if g['name'] != GROUP]
    for group in groups:
        for rule in group['rules']:
            if 'alert' in rule:
                rule.setdefault('labels', {}).setdefault('dashboard', board(rule['alert']))
                if rule['alert'] == 'ComponentNotReady':
                    rule['expr'] = rule['expr'].replace(
                        'vip_component_ready ==', 'vip_component_ready{component!~"WAL stream|PG operator"} ==')
    rules = []

    def add(name, expr, duration, summary, severity='warning', target=NETWORK):
        rules.append(dict(alert=name, expr=expr, **{'for': duration},
                          labels=dict(severity=severity, dashboard=target),
                          annotations=dict(summary=summary)))

    add('PgComponentNotReady', 'vip_component_ready{component=~"WAL stream|PG operator"} == 0 and on(instance) (time()-vip_cluster_seconds < 100)',
        '45s', '{{ $labels.component }} 준비된 Pod 없음', 'critical', PG)
    add('HostCpuHigh', 'vip_cpu{kind="windows"} >= 75 and vip_cpu{kind="windows"} < 90',
        '5m', '{{ $labels.node }} CPU 사용률 75% 이상', target=INFRA)
    add('HostCpuCritical', 'vip_cpu{kind="windows"} >= 90', '2m',
        '{{ $labels.node }} CPU 사용률 90% 이상', 'critical', INFRA)
    add('QueueCollectorDown', 'absent(vip_queue_sample_seconds) or time()-vip_queue_sample_seconds > 150',
        '1m', '티켓 큐 수집 중단', 'critical', INFRA)
    fresh = ' and on(job,instance) (time()-vip_queue_sample_seconds < 150)'
    add('TicketQueueFailure', '(vip_queue_failed_15m > 0)' + fresh, '15s',
        '{{ $labels.stage }} 단계에서 최근 15분 내 실패한 작업이 있습니다', 'critical', INFRA)
    add('TicketQueueBacklog', '(vip_queue_pending >= 20 or vip_queue_oldest_seconds > 120)' + fresh,
        '1m', '{{ $labels.stage }} 대기 20건 이상 또는 2분 초과', target=INFRA)
    add('LatencyCollectorDown', 'absent(vip_latency_sample_seconds) or time()-vip_latency_sample_seconds > 80',
        '1m', '네트워크 지연시간 수집 중단', 'critical')
    net = ' and on(job,instance) (time()-vip_latency_sample_seconds < 80)'
    cloud = net + ' and on(job,instance) (vip_latency_cloud_state == 1) and on(job,instance) (time()-vip_latency_cloud_read_seconds < 330)'
    add('AlbServerErrors', '(vip_latency_alb_5xx >= 1)' + cloud, '30s', 'ALB 또는 대상 5xx 발생')
    add('AlbNoTargets', '(vip_latency_alb_healthy == 0)' + cloud, '30s', 'ALB 정상 대상 없음', 'critical')
    add('AlbDegraded', '(vip_latency_alb_healthy == 1)' + cloud, '2m', 'ALB 정상 대상 1대')
    add('CloudWatchUnavailable', '(vip_latency_cloud_state != 1 or time()-vip_latency_cloud_read_seconds > 330 or absent(vip_latency_cloud_state))',
        '2m', 'CloudWatch 지표 조회 실패 또는 갱신 지연')
    add('VpnRelay', '(vip_latency_path == 1)' + net, '2m', 'Tailscale 릴레이 경유')
    add('VpnUnavailable', '(vip_latency_path <= 0)' + net, '1m', 'VPN 연결 또는 측정 실패', 'critical')
    add('VpnSlow', '(vip_latency_rtt_seconds > 0.1)' + net, '2m', 'VPN 왕복 지연 100ms 초과')
    add('PublicProbeFailed', '(vip_latency_http_success == 0)' + net, '1m',
        '{{ $labels.route }} 공개 경로 점검 실패', 'critical')
    add('LoginP95High', '(quantile_over_time(0.95,vip_latency_http_seconds{route="login"}[10m]) > 1.5)' + net,
        '3m', '로그인 10분 P95 응답시간 1.5초 초과')
    return {'groups': groups + [dict(name=GROUP, rules=rules)]}


if __name__ == '__main__':
    print(json.dumps(extend(json.loads(Path(sys.argv[1]).read_text())), ensure_ascii=False))
