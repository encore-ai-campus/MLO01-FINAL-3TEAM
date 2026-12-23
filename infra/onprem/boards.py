"""Update the existing file-provisioned dashboards, preserving panel IDs."""
import copy
import json
from pathlib import Path
import sys


def update(dashboard):
    uid = dashboard['uid']
    if uid == 'vip-infra':
        for panel in dashboard['panels']:
            for target in panel.get('targets', []):
                if 'expr' in target:
                    target['expr'] = target['expr'].replace(
                        'ALERTS{alertstate="firing"}', 'ALERTS{alertstate="firing",dashboard="vip-infra"}')
    if uid == 'vip-latency':
        dashboard['timezone'] = 'Asia/Seoul'
        dashboard['refresh'] = '15s'
        blocks = [p for p in dashboard['panels'] if p['id'] in range(31, 37)]
        if len(blocks) != 6:
            raise ValueError('Unexpected latency board')
        if not any(p.get('title') == '측정 시각 · KST' for p in dashboard['panels']):
            stamp = copy.deepcopy(next(p for p in blocks if p['id'] == 36))
            stamp.update(id=max(p['id'] for p in dashboard['panels'])+1, title='측정 시각 · KST',
                         description='Mac에서 공개 경로 및 VPN을 수집한 시각입니다. 같은 시각의 표본끼리 비교하세요.')
            stamp['targets'][0]['expr'] = 'vip_latency_sample_seconds * 1000'
            stamp['fieldConfig']['defaults'].update(unit='time:HH:mm:ss', color={'mode':'fixed','fixedColor':'blue'})
            blocks.append(stamp)
            dashboard['panels'].insert(dashboard['panels'].index(blocks[-2])+1, stamp)
            x = 0
            for p, w in zip(blocks, [3, 4, 3, 4, 3, 3, 4]):
                p['gridPos'].update(x=x, w=w)
                x += w
    return dashboard


if __name__ == '__main__':
    for path in Path(sys.argv[1]).glob('*.json'):
        doc = json.loads(path.read_text())
        if doc.get('uid') in ('vip-infra', 'vip-latency'):
            path.write_text(json.dumps(update(doc), ensure_ascii=False, indent=2)+'\n')
