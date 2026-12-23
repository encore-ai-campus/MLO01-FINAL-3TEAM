"""Export only aggregate queue health. No customer fields or credentials cross SSH."""
import math
import os
from pathlib import Path
import shlex
import subprocess
import time

SQL = """
BEGIN READ ONLY;
SET LOCAL statement_timeout='3s';
SET LOCAL lock_timeout='500ms';
WITH stages(stage, queued, failed) AS (
    SELECT 'standardize', queued_at, queue_failed_at
    FROM voc.standardize_outbox WHERE queue_completed_at IS NULL
    UNION ALL
    SELECT 'classification', queued_at,
           CASE WHEN state='failed' THEN coalesce(finished_at,queued_at) END
    FROM voc.classification_job WHERE state IN ('failed','pending','running')
    UNION ALL
    SELECT 'embedding', queued_at, NULL FROM voc.ticket_analysis_outbox
    WHERE analysis_kind='embedding' AND published_at IS NULL
)
SELECT k.stage, count(s.queued) FILTER (WHERE failed IS NULL),
       greatest(0,extract(epoch FROM now()-min(s.queued) FILTER (WHERE failed IS NULL))),
       count(*) FILTER (WHERE failed >= now()-interval '15 minutes')
FROM (VALUES ('standardize'),('classification'),('embedding')) k(stage)
LEFT JOIN stages s USING(stage) GROUP BY k.stage ORDER BY k.stage;
COMMIT;
"""
ROOT = Path(__file__).resolve().parent


def metrics(rows):
    result = []
    seen = set()
    for row in rows.splitlines():
        stage, *values = row.split('|')
        if stage in seen or len(values) != 3:
            raise ValueError('invalid queue row')
        seen.add(stage)
        for key, value in zip(('pending', 'oldest_seconds', 'failed_15m'), values):
            number = float(value)
            if not math.isfinite(number) or number < 0:
                raise ValueError('bad queue count')
            result.append(f'vip_queue_{key}{{stage="{stage}"}} {number}')
    if seen != {'standardize', 'embedding', 'classification'}:
        raise ValueError('incomplete queue sample')
    return '\n'.join(result) + f'\nvip_queue_sample_seconds {time.time()}\n'


def sample(gateway):
    # Resolve the current primary after every switchover. Never use a stale standby.
    remote = """set -eu
pod=$(sudo -n k3s kubectl -n database get pods -l cluster-name=vip-voc,spilo-role=master -o name)
case "$pod" in pod/vip-voc-[012]) ;; *) exit 1;; esac
exec sudo -n k3s kubectl -n database exec -i "$pod" -c postgres -- psql -XqAt -v ON_ERROR_STOP=1 -U postgres -d voc
"""
    args = ['/usr/bin/ssh', '-F', str(ROOT/'observe.ssh'), '-T', '-oClearAllForwardings=yes',
            '-oBatchMode=yes', '-oStrictHostKeyChecking=yes', gateway, 'sh -c '+shlex.quote(remote)]
    return metrics(subprocess.run(args, input=SQL, text=True, capture_output=True,
                                  check=True, timeout=18).stdout)


def main():
    while True:
        for gateway in ('vip-k3s-01', 'vip-k3s-02'):
            try:
                data = sample(gateway)
                tmp = ROOT/'samples/queue.tmp'
                tmp.write_text(data)
                tmp.chmod(0o644)
                os.replace(tmp, ROOT/'samples/queue.prom')
                break
            except (OSError, ValueError, subprocess.SubprocessError) as err:
                print(gateway, type(err).__name__, flush=True)
        time.sleep(45)


if __name__ == '__main__':
    main()
