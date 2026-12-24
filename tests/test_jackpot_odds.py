"""Jackpot card odds: chances from prices, and the count of matches covered."""
import unittest

from proracle.jackpot_odds import chances, count_distribution, one_in

CARD = [  # invented prices, not from any real card
    [1.50, 4.30, 6.50], [1.75, 3.90, 4.60], [2.30, 3.30, 3.20], [5.00, 4.10, 1.55], [2.80, 3.40, 2.30],
    [2.10, 3.10, 3.20], [2.40, 3.20, 2.60], [2.30, 3.30, 2.70], [2.70, 2.90, 2.55], [1.65, 3.60, 4.70],
    [2.05, 3.00, 3.40], [3.70, 3.20, 1.90], [1.80, 3.20, 4.10], [1.85, 3.30, 3.80], [3.10, 3.30, 2.10],
    [2.00, 3.10, 3.50], [1.40, 4.40, 6.00],
]


class ChanceTests(unittest.TestCase):
    def test_margin_removed_and_sums_to_one(self):
        c = chances([2.0, 4.0, 4.0])
        self.assertAlmostEqual(sum(c), 1.0)
        self.assertAlmostEqual(c[0], 0.5)

    def test_bad_prices_are_refused(self):
        for bad in ([1.0, 3, 3], [0.5, 3, 3], [2, 3], "abc", [True, 3, 3], [2, 3, float("inf")], [2, 3, "x"]):
            with self.assertRaises(ValueError):
                chances(bad)


class DistributionTests(unittest.TestCase):
    def test_distribution_sums_to_one(self):
        self.assertAlmostEqual(sum(count_distribution([0.3, 0.5, 0.9, 0.1])), 1.0)

    def test_two_coin_flips(self):
        self.assertEqual(count_distribution([0.5, 0.5]), [0.25, 0.5, 0.25])


class OneInTests(unittest.TestCase):
    def test_one_in(self):
        self.assertEqual(one_in(0.25), 4.0)
        self.assertEqual(one_in(0), float("inf"))


if __name__ == "__main__":
    unittest.main()
