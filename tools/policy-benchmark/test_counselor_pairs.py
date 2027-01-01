import unittest

from counselor_pairs import COUNTS, DURATIONS, compare


def row(arm, **values):
    base = dict(study="route", case="A", repeat=0, arm=arm, supported=True,
                answered=True, passed=True, error=False)
    base.update(dict.fromkeys((*COUNTS, *DURATIONS), 0))
    return {**base, **values}


class PairedAudit(unittest.TestCase):
    def test_reversed_arms_and_repeats(self):
        result = compare([row("on", ms=20), row("off", ms=15, passed=False),
                          row("off", ms=35, repeat=1), row("on", ms=14, repeat=1,
                                                         answered=False, passed=False)])["route"]
        self.assertEqual(result["off"]["p95_ms"], 35)
        self.assertEqual(result["on"]["withheld_supported"], 1)
        self.assertEqual(result["median_delta_ms"], -8)
        self.assertEqual((result["gained"], result["lost"]), (1, 1))
        self.assertEqual((result["on"]["cases"], result["on"]["runs"]), (1, 2))

    def test_unsupported_is_not_an_overrefusal(self):
        result = compare([row("off", supported=False, passed=False),
                          row("on", supported=False, answered=False)])["route"]
        self.assertEqual(result["off"]["answered_unsupported"], 1)
        self.assertEqual(result["on"]["withheld_supported"], 0)

    def test_corrupted_pairs_are_never_silently_excluded(self):
        for rows in [[], [row("on")], [row("on"), row("on")],
                     [row("on"), row("off", supported=False)],
                     [row("on"), row("off", case="B")],
                     [row("on"), row("off", error=True)],
                     [row("on"), row("off", ms=float("nan"))],
                     [row("on"), row("off", calls=-1)],
                     [row("on"), row("off", passed="false")]]:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                compare(rows)
