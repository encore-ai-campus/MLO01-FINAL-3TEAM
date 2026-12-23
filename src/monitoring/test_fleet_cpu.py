import ast
from pathlib import Path
import tempfile
import unittest

if __package__:
    from .fleet_cpu import CpuWait, FIELDS, pressure, scheduler
    from .install_fleet_cpu import install, render
else:
    from fleet_cpu import CpuWait, FIELDS, pressure, scheduler
    from install_fleet_cpu import install, render


def sched(w, n):
    return (f"version 15\ntimestamp 123\ncpu0 0 0 0 0 0 0 9 {w} {n}\n"
            f"domain0 1 2\ncpu1 0 0 0 0 0 0 8 {w * 2} {n * 2}\n")


class WaitTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "pressure").mkdir()
        self.psi = self.root / "pressure/cpu"
        self.psi.write_text("some avg10=12.25 avg60=4 avg300=3 total=2500000\nfull avg10=0 total=0")
        self.probe = CpuWait()

    def tick(self, t, data):
        (self.root / "schedstat").write_text(data)
        return self.probe.sample(t, self.root)

    def test_seconds_and_milliseconds(self):
        first = self.tick(17, sched(100, 10))
        self.assertNotIn("schedstat_wait_seconds_per_second", first)
        row = self.tick(19, sched(1_000_000_100, 210))
        self.assertEqual(set(row), set(FIELDS))
        self.assertEqual(row["schedstat_wait_seconds_per_second"], 1.5)
        self.assertEqual(row["schedstat_wait_per_slice_milliseconds"], 5.0)
        self.assertEqual(row["cpu_pressure_some_seconds_total"], 2.5)
        self.assertEqual(row["cpu_pressure_some_avg10_percent"], 12.25)
        self.assertEqual(row["schedstat_timeslices_total"], 630)

    def test_bad_sources_are_independent(self):
        self.psi.unlink()
        row = self.tick(1, sched(100, 1))
        self.assertEqual(row["cpu_pressure_available"], 0)
        self.assertNotIn("cpu_pressure_some_seconds_total", row)
        self.assertEqual(row["schedstat_available"], 1)
        self.psi.write_text("some avg10=5.5 total=1")
        row = self.tick(2, "version 15\ncpu0 0 0")
        self.assertEqual(row["cpu_pressure_available"], 1)
        self.assertEqual(row["schedstat_available"], 0)
        self.assertNotIn("schedstat_wait_seconds_total", row)
        self.assertNotIn("schedstat_wait_seconds_per_second", self.tick(3, sched(200, 2)))

    def test_reset_gap_hotplug_and_zero_divisor(self):
        self.tick(1, sched(100, 20))
        self.assertNotIn("schedstat_wait_per_slice_milliseconds", self.tick(2, sched(120, 20)))
        for t, raw in [(3, sched(10, 1)), (50, sched(20, 2)),
                       (51, sched(30, 3).replace("cpu1", "cpu2"))]:
            self.assertNotIn("schedstat_wait_seconds_per_second", self.tick(t, raw))

    def test_reject_invalid_inputs(self):
        for text in ("some avg10=nan total=0", "some avg10=103 total=0", "some avg10=12 total=-1"):
            with self.assertRaises(ValueError):
                pressure(text)
        for text in ("version 15", "version 19", sched(-1, 1), sched(8, 4).replace("cpu1", "cpu0")):
            with self.assertRaises(ValueError):
                scheduler(text)

    def test_patch_backup_and_guard(self):
        path = self.root / "collector.py"
        original = '''linux=r"""import time,json
a,b=cpu()
while True:
 r={}
 print(json.dumps(r),flush=True)
"""
if key in ('cpu','csum') and math.isfinite(v): pass
'''
        path.write_text(original)
        install(path)
        self.assertEqual(path.read_text(), original)
        install(path, apply=True)
        self.assertEqual(next(self.root.glob("collector.py.before-*")).read_text(), original)
        patched = path.read_text()
        self.assertEqual(ast.literal_eval(ast.parse(patched).body[0].value).count("waits.sample("), 1)
        for field in FIELDS:
            self.assertIn(repr(field), patched)
        for source in (patched, original.replace("a,b=cpu()", "x,y=other()")):
            with self.assertRaises(ValueError):
                render(source)
