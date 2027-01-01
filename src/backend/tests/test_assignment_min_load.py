from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from apps.assignment import services


def person(name, count=0, cap=3, mode="immediate"):
    return dict(staff_user_id=name, active_count=count, batch_size=cap, refill_mode=mode)


@override_settings(VOC_POC_RANDOM_ASSIGNMENT=False)
class MinLoadTests(SimpleTestCase):
    def allocate(self, staff, waiting):
        queue = list(range(waiting))
        result = []

        def lock(cur, cid, team, limit):
            selected = queue[:limit]
            del queue[:limit]
            return selected

        def save(cur, cid, tickets, owners):
            self.assertEqual(tickets, list(range(len(result), len(result) + len(owners))))
            result.extend(owners)

        with patch.object(services.repo, "team_policies", return_value=staff), patch.object(
            services.repo, "lock_waiting", side_effect=lock
        ), patch.object(services.repo, "assign_locked", side_effect=save):
            self.assertEqual(services.refill_team(None, 1, 2), len(result))
        return result

    def test_only_minima_enter_lottery(self):
        def last(tied):
            self.assertEqual([p["staff_user_id"] for p in tied], ["a", "b"])
            return tied[-1]

        with patch.object(services.random, "choice", side_effect=last) as draw:
            self.assertEqual(self.allocate([person("a"), person("b"), person("c", 1)], 2), ["b", "a"])
            self.assertEqual(draw.call_count, 1)

    def test_raw_count_and_full_or_over_limit(self):
        with patch.object(services.random, "choice", side_effect=AssertionError):
            self.assertEqual(self.allocate([person("a", 2, 3), person("b", 3, 10),
                                            person("c", 1, 1), person("d", 4, 3)], 1), ["a"])

    def test_after_all_starts_empty_and_refills_in_one_round(self):
        a, b = person("a", 1, 3, "after_all"), person("b", 0, 3, "after_all")
        self.assertEqual(self.allocate([a, b], 2), ["b", "b"])
        self.assertEqual(self.allocate([a, b], 2), [])
        a["active_count"] = 0
        self.assertEqual(self.allocate([a, b], 4), ["a"] * 3)

    def test_finite_and_unlimited_share_from_start(self):
        result = self.allocate([person("a", cap=5), person("b", cap=services.UNLIMITED)], 6)
        self.assertEqual(result.count("a"), 3)
        self.assertEqual(result.count("b"), 3)

    def test_carry_counts_across_sql_groups(self):
        people = [person(i, cap=100) for i in range(3)]
        self.assertEqual(len(self.allocate(people, 204)), 204)
        self.assertEqual([p["active_count"] for p in people], [68] * 3)

    def test_bounded_unlimited_and_empty(self):
        self.assertEqual(len(self.allocate([person("a", cap=services.UNLIMITED)], 80)), 50)
        self.assertEqual(self.allocate([], 1), [])
        self.assertEqual(self.allocate([person("a")], 0), [])
