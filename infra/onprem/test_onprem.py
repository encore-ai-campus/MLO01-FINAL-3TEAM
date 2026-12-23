import unittest
from copy import deepcopy
from pathlib import Path

import add_rules
from boards import update
from queue_metrics import metrics


class RecoveryTests(unittest.TestCase):
    def test_legacy_groups_and_idempotent_merge(self):
        doc = {'groups': [{'name': 'base', 'rules': [
            {'alert': name, 'expr': 'vip_component_ready == 0'}
            for name in ('ComponentNotReady', 'WebSlow', 'PgHaWal', 'DbVolume', 'LowMemory')
        ]}]}
        merged = add_rules.extend(doc)
        self.assertEqual(merged, add_rules.extend(deepcopy(merged)))
        rows = merged['groups'][0]['rules']
        self.assertEqual([r['labels']['dashboard'] for r in rows],
                         ['vip-infra', 'vip-latency', 'vip-pg-ha', 'vip-pg-ha', 'vip-infra'])
        self.assertIn('component!~', rows[0]['expr'])

    def test_queue_samples_fail_closed(self):
        sample = 'standardize|0|0|0\nclassification|1|9.8|0\nembedding|1|7|0'
        self.assertIn('vip_queue_oldest_seconds{stage="classification"} 9.8', metrics(sample))
        for invalid in ('', sample.splitlines()[0], sample+'\nembedding|0|0|0',
                        sample.replace('9.8', 'NaN'), sample.replace('9.8', '-2')):
            with self.assertRaises(ValueError):
                metrics(invalid)

    def test_measurement_time_fits_grid(self):
        doc = {'uid': 'vip-latency', 'panels': [
            {'id': i, 'gridPos': {'y': 24}, 'targets': [{}], 'fieldConfig': {'defaults': {}}}
            for i in range(31, 37)
        ]}
        once = update(doc)
        self.assertEqual(once, update(deepcopy(once)))
        self.assertEqual(sum(p['gridPos']['w'] for p in once['panels']), 24)
        self.assertIn('vip_latency_sample_seconds', once['panels'][-1]['targets'][0]['expr'])

    def test_infra_alarm_count(self):
        doc = {'uid': 'vip-infra', 'panels': [
            {'targets': [{'expr': 'count(ALERTS{alertstate="firing"}) or vector(0)'}]}
        ]}
        self.assertIn('dashboard="vip-infra"', update(doc)['panels'][0]['targets'][0]['expr'])


if __name__ == '__main__':
    unittest.main()
