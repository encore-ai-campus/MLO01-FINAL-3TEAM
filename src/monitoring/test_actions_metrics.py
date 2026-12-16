import unittest
import actions_metrics as a


def run(conclusion):
    return dict(status='completed' if conclusion else 'in_progress', conclusion=conclusion,
                run_started_at='2026-12-16T01:00:00Z', updated_at='2026-12-16T01:02:10Z')


class MetricsTests(unittest.TestCase):
    def test_window(self):
        s = a.summarize(list(map(run, [None,'cancelled','failure','success','timed_out','skipped'])))
        self.assertEqual((s['runs'],s['failures'],s['pending']), (3,2,1))
        self.assertEqual(s['failure_ratio'],2/3)
        self.assertEqual(s['last_success'],0)
        self.assertEqual(s['last_duration_seconds'],130)

    def test_no_result(self):
        self.assertNotIn('failure_ratio',a.summarize([run(None),run('cancelled')]))

    def test_wire(self):
        self.assertEqual(a.varint(300),bytes([172,2]))
        self.assertIn(b'voc_actions_runs',a.encode([('runs','workflow','ci',24)],1234))

    def test_successful_build_and_failed_latest(self):
        from unittest.mock import patch
        cases = [dict(run('failure'),id=2),dict(run('success'),id=1)]
        jobs = [dict(run('success'),name='publish-'+arch+' / publish',
                     started_at='2026-12-16T01:00:00Z',completed_at='2026-12-16T01:01:00Z')
                for arch in ('amd64','arm64')]
        with patch.object(a,'fetch',side_effect=[{'workflow_runs':cases}]*2+[{'jobs':jobs}]) as api:
            result = a.collect()
            self.assertIn('/runs/1/jobs',api.call_args.args[0])
            self.assertIn(('last_success','workflow','ghcr',0),result)
            self.assertIn(('build_publish_seconds','arch','arm64',60),result)
            self.assertEqual(len(result),16)
