import unittest

from proracle.market_portfolio import build_portfolio, score_portfolio


class PortfolioTests(unittest.TestCase):
    def test_ranking_and_powerset(self):
        prices = [(2, 2.1, 8), (2, 5, 2.2), (2, 3, 8)] + [(2, 8, 9)] * 12
        result = build_portfolio(prices, {"D": 1, "U": 1, "R": 1}, "seed")
        self.assertEqual(result["blocks"], {"D": [1], "U": [2], "R": [3]})
        self.assertEqual(list(result["entries"]), ["Market", "D", "U", "D+U", "R", "D+R", "U+R", "D+U+R"])
        self.assertEqual(result["entries"]["D+U+R"][:3], "DAD")
        self.assertEqual(result, build_portfolio(prices, {"R": 1, "U": 1, "D": 1}, "seed"))
        for name in result["entries"]:
            self.assertEqual(sum(a != b for a, b in zip(result["entries"]["Market"], result["entries"][name])),
                             sum(a != b for a, b in zip(result["control"]["Market"], result["control"][name])))

    def test_exact_ties_and_partial_rules(self):
        result = build_portfolio([("2.0", "2.0", "2.0")] * 15, {"U": 2, "R": 1}, "x")
        self.assertEqual(result["blocks"], {"U": [1, 2], "R": [3]})
        self.assertEqual(list(result["entries"]), ["Market", "U", "R", "U+R"])
        self.assertEqual(result["entries"]["U+R"][:3], "AAD")
        self.assertEqual(list(build_portfolio([(2, 3, 4)] * 15, {}, "x")["entries"]), ["Market"])

    def test_validation(self):
        for prices in [[(2, 3, 4)] * 14, [(2, 3, 4)] * 20, [(2, 3, float("nan"))] * 15,
                       [(2, 1, 3)] * 15, [(2, 3)] * 15]:
            with self.assertRaises(ValueError):
                build_portfolio(prices, {}, "x")
        for rules in [{"X": 1}, {"D": 0}, {"D": True}, {"R": 6}]:
            with self.assertRaises(ValueError):
                build_portfolio([(2, 3, 4)] * 15, rules, "x")
        with self.assertRaises(ValueError):
            build_portfolio([(4, 2, 5)] * 15, {"D": 1}, "x")

    def test_draw_favourite_r_and_control_substitution(self):
        prices = [(2.01, 2, 9)] * 13 + [(2, 4, 5)] * 2
        result = build_portfolio(prices, {"D": 1, "U": 1, "R": 1}, "random-seed")
        self.assertEqual(result["blocks"], {"D": [14], "U": [15], "R": [1]})
        self.assertEqual(result["entries"]["R"][0], "H")
        control = result["control"]
        self.assertEqual(sum(a != b for a, b in zip(control["Market"], control["D+U+R"])), 3)
        self.assertEqual(result, build_portfolio(prices, {"D": 1, "U": 1, "R": 1}, "random-seed"))
        other = build_portfolio(prices, {"D": 1, "U": 1, "R": 1}, "another-seed")
        self.assertNotEqual(result["control"], other["control"])

    def test_reject_rational_price_and_different_control_baseline(self):
        with self.assertRaises(ValueError):
            build_portfolio([("4/2", 3, 4)] * 15, {}, "x")
        portfolio = build_portfolio([(2, 3, 4)] * 15, {}, "x")
        portfolio["control"]["Market"] = "A" * 15
        with self.assertRaises(ValueError):
            score_portfolio(portfolio, "H" * 15)

    def test_scoring_17_and_19_thresholds(self):
        for n in (17, 19):
            portfolio = build_portfolio([(2, 3, 4)] * n, {}, "x")
            threshold = (9 * n + 9) // 10
            self.assertTrue(score_portfolio(portfolio, "H" * threshold + "A" * (n - threshold))["hit90"])
            self.assertFalse(score_portfolio(portfolio, "H" * (threshold - 1) + "A" * (n - threshold + 1))["hit90"])
            self.assertTrue(score_portfolio(portfolio, "H" * (n - 4) + "A" * 4)["qualified"])
            self.assertFalse(score_portfolio(portfolio, "H" * (n - 5) + "A" * 5)["qualified"])

    def test_scoring_and_boundaries(self):
        portfolio = build_portfolio([(2, 3, 4)] * 15, {"D": 1}, "x")
        score = score_portfolio(portfolio, "H" * 13 + "DA")
        self.assertEqual(score["best"], 13)
        self.assertTrue(score["qualified"])
        self.assertFalse(score["hit90"])
        self.assertTrue(score_portfolio(portfolio, "H" * 14 + "D")["hit90"])
        for outcomes in ["H" * 14, "H" * 14 + "X"]:
            with self.assertRaises(ValueError):
                score_portfolio(portfolio, outcomes)
        portfolio["control"]["D"] = "H"
        with self.assertRaises(ValueError):
            score_portfolio(portfolio, "H" * 15)


if __name__ == "__main__":
    unittest.main()
