"""Jackpot card odds: chances from prices, where doubles go, and the count of matches right on the best line."""
import itertools
import unittest

from proracle.jackpot_odds import (MAX_DOUBLES, chances, count_distribution, double_positions,
                                   expected_return, one_in, plan)

CARD = [  # invented prices, not from any real card
    [1.50, 4.30, 6.50], [1.75, 3.90, 4.60], [2.30, 3.30, 3.20], [5.00, 4.10, 1.55], [2.80, 3.40, 2.30],
    [2.10, 3.10, 3.20], [2.40, 3.20, 2.60], [2.30, 3.30, 2.70], [2.70, 2.90, 2.55], [1.65, 3.60, 4.70],
    [2.05, 3.00, 3.40], [3.70, 3.20, 1.90], [1.80, 3.20, 4.10], [1.85, 3.30, 3.80], [3.10, 3.30, 2.10],
    [2.00, 3.10, 3.50], [1.40, 4.40, 6.00],
]


def brute_force(card, doubles, matches):
    """Enumerate every set of results and count matches right on the best line, by hand."""
    rows = [chances(r) for r in card]
    dist = [0.0] * (matches + 1)
    for outcome in itertools.product(range(3), repeat=matches):
        weight = 1.0
        right = 0
        for i, (o, row) in enumerate(zip(outcome, rows)):
            weight *= row[o]
            order = sorted(range(3), key=lambda j: -row[j])
            covered = order[:2] if i in doubles else order[:1]
            right += o in covered
        dist[right] += weight
    return dist


class ChanceTests(unittest.TestCase):
    def test_margin_removed_and_sums_to_one(self):
        c = chances([2.0, 4.0, 4.0])
        self.assertAlmostEqual(sum(c), 1.0)
        self.assertAlmostEqual(c[0], 0.5)

    def test_bad_prices_are_refused(self):
        for bad in ([1.0, 3, 3], [0.5, 3, 3], [2, 3], "abc", [True, 3, 3], [2, 3, float("inf")], [2, 3, "x"]):
            with self.assertRaises(ValueError):
                chances(bad)

    def test_card_must_have_the_right_number_of_matches(self):
        with self.assertRaises(ValueError):
            plan(CARD[:16])


class DistributionTests(unittest.TestCase):
    def test_distribution_sums_to_one(self):
        self.assertAlmostEqual(sum(count_distribution([0.3, 0.5, 0.9, 0.1])), 1.0)

    def test_two_coin_flips(self):
        self.assertEqual(count_distribution([0.5, 0.5]), [0.25, 0.5, 0.25])


class PlanTests(unittest.TestCase):
    def test_matches_brute_force_with_and_without_doubles(self):
        small = CARD[:6]
        for doubles in (0, 2, 4):
            p = plan(small, doubles=doubles, matches=6)
            expected = brute_force(small, set(p.doubles), 6)
            for got, want in zip(p.distribution, expected):
                self.assertAlmostEqual(got, want, places=12)

    def test_doubles_go_where_the_second_pick_adds_most(self):
        rows = [chances(r) for r in CARD]
        where = double_positions(rows, 7)
        factor = lambda i: sorted(rows[i], reverse=True)[1] / sorted(rows[i], reverse=True)[0]
        chosen = min(factor(i) for i in where)
        other = max(factor(i) for i in range(17) if i not in where)
        self.assertGreaterEqual(chosen, other)

    def test_doubles_choice_beats_any_other_for_all_correct(self):
        rows = [chances(r) for r in CARD[:8]]
        best = plan(CARD[:8], doubles=3, matches=8).exactly(8)
        for combo in itertools.combinations(range(8), 3):
            hits = []
            for i, r in enumerate(rows):
                p = sorted(r, reverse=True)
                hits.append(p[0] + p[1] if i in combo else p[0])
            prod = 1.0
            for h in hits:
                prod *= h
            self.assertLessEqual(prod, best + 1e-15)

    def test_lines_and_cost(self):
        self.assertEqual((plan(CARD, doubles=0).lines, plan(CARD, doubles=0).cost), (1, 99))
        self.assertEqual((plan(CARD, doubles=3).lines, plan(CARD, doubles=3).cost), (8, 792))
        p = plan(CARD, doubles=7)
        self.assertEqual((p.lines, p.cost), (128, 12672))
        self.assertEqual(len(p.doubles), 7)

    def test_more_doubles_never_hurt(self):
        last = 0.0
        for d in range(MAX_DOUBLES + 1):
            now = plan(CARD, doubles=d).at_least(13)
            self.assertGreaterEqual(now, last)
            last = now

    def test_too_many_doubles_refused(self):
        with self.assertRaises(ValueError):
            plan(CARD, doubles=MAX_DOUBLES + 1)

    def test_at_least_is_cumulative(self):
        p = plan(CARD, doubles=7)
        self.assertAlmostEqual(p.at_least(0), 1.0)
        self.assertAlmostEqual(p.at_least(16), p.exactly(16) + p.exactly(17))
        self.assertGreater(p.at_least(13), p.at_least(15))

    def test_the_clear_favourite_card_is_better_than_a_balanced_one(self):
        balanced = [[2.6, 3.3, 2.7]] * 17
        self.assertGreater(plan(CARD).exactly(17), 5 * plan(balanced).exactly(17))


class MoneyTests(unittest.TestCase):
    def test_expected_return(self):
        p = plan(CARD, doubles=7)
        self.assertAlmostEqual(expected_return(p, {17: 1000.0}), p.exactly(17) * 1000.0)
        self.assertEqual(expected_return(p, {}), 0.0)

    def test_one_in(self):
        self.assertEqual(one_in(0.25), 4.0)
        self.assertEqual(one_in(0), float("inf"))


if __name__ == "__main__":
    unittest.main()
