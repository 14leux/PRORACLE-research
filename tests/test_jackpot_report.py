"""The jackpot card check message: wording, what it echoes, budget handling and the refusals."""
import unittest

from proracle.jackpot_odds import plan
from proracle.jackpot_report import CardMatch, _chance, doubles_for_budget, report, slate_label
from tests.test_jackpot_odds import CARD


def matches(card=CARD):
    return [CardMatch(f"Home{i + 1}", f"Away{i + 1}", tuple(r)) for i, r in enumerate(card)]


class ChanceTextTests(unittest.TestCase):
    def test_percent_for_one_in_ten_or_better_else_one_in_n(self):
        self.assertEqual(_chance(0.134), "13%")
        self.assertEqual(_chance(0.05), "1 in 20")
        self.assertEqual(_chance(1 / 5123), "1 in 5,100")
        self.assertEqual(_chance(1 / 380000), "1 in 380,000")
        self.assertEqual(_chance(0.0), "never")


class BudgetTests(unittest.TestCase):
    def test_doubles_a_budget_pays_for(self):
        self.assertEqual(doubles_for_budget(50), -1)
        self.assertEqual(doubles_for_budget(99), 0)
        self.assertEqual(doubles_for_budget(791), 2)
        self.assertEqual(doubles_for_budget(792), 3)
        self.assertEqual(doubles_for_budget(12672), 7)
        self.assertEqual(doubles_for_budget(1_000_000), 7)

    def test_bad_budget_refused(self):
        for bad in (-1, 99.5, True, "99"):
            with self.assertRaises(ValueError):
                doubles_for_budget(bad)


class SlateLabelTests(unittest.TestCase):
    def test_labels(self):
        self.assertEqual(slate_label(0.15), "Stronger than typical")
        self.assertEqual(slate_label(0.07), "About typical")
        self.assertEqual(slate_label(0.03), "Weaker than typical")


class ReportTests(unittest.TestCase):
    def test_echoes_every_price_and_team(self):
        text = report(matches())
        for i, row in enumerate(CARD, 1):
            h, d, a = row
            self.assertIn(f"{i}. Home{i} v Away{i}: {h:g} / {d:g} / {a:g}", text)

    def test_shows_cost_lines_and_doubles_for_each_option(self):
        text = report(matches())
        for want in ("1 line, KSh 99 (0 doubles, favourites only)", "8 lines, KSh 792", "32 lines, KSh 3,168",
                     "128 lines, KSh 12,672"):
            self.assertIn(want, text)
        p = plan(CARD, 7)
        self.assertIn("doubles on " + ", ".join(str(i + 1) for i in p.doubles), text)

    def test_budget_limits_the_options(self):
        text = report(matches(), budget=3200)
        self.assertIn("32 lines", text)
        self.assertNotIn("128 lines", text)

    def test_odd_budget_adds_its_own_top_option(self):
        text = report(matches(), budget=1600)  # pays for 16 lines = 4 doubles
        self.assertIn("16 lines, KSh 1,584", text)
        self.assertNotIn("32 lines", text)

    def test_budget_too_small_says_so(self):
        text = report(matches(), budget=50)
        self.assertIn("does not cover one line", text)
        self.assertNotIn("128 lines", text)

    def test_states_limits_and_does_not_urge_a_play(self):
        text = report(matches())
        self.assertIn("Most weeks the stake is lost", text)
        self.assertIn("Prize amounts for 12 to 16 right are not included", text)
        for word in ("should play", "bet now", "guaranteed", "profit"):
            self.assertNotIn(word, text.lower())

    def test_fits_in_one_telegram_message(self):
        self.assertLess(len(report(matches())), 4096)

    def test_refuses_wrong_card_size_and_bad_input(self):
        with self.assertRaises(ValueError):
            report(matches()[:16])
        with self.assertRaises(ValueError):
            report("x" * 17)
        bad = matches()
        bad[3] = CardMatch("A", "B", (1.0, 3.0, 3.0))
        with self.assertRaises(ValueError):
            report(bad)
        blank = matches()
        blank[0] = CardMatch(" ", "B", (2.0, 3.0, 3.0))
        with self.assertRaises(ValueError):
            report(blank)
        notmatch = matches()
        notmatch[0] = ("A", "B", (2.0, 3.0, 3.0))
        with self.assertRaises(ValueError):
            report(notmatch)


if __name__ == "__main__":
    unittest.main()
