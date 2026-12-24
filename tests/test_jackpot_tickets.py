"""The 13, 16 and 17 match tickets: best choice of matches, doubles and triples, within the site's limits."""
import itertools
import math
import unittest

from proracle.jackpot_odds import chances
from proracle.jackpot_tickets import SIZES, build, check_text, odds
from tests.test_jackpot_odds import CARD

NAMES = [(f"Home {i}", f"Away {i}") for i in range(1, 18)]


def top(row, count):
    return sum(sorted(chances(row), reverse=True)[:count])


class TicketTests(unittest.TestCase):
    def test_one_row_leaves_out_the_least_certain_matches(self):
        t = build(CARD, 13, 1)
        ranked = sorted(range(17), key=lambda i: -top(CARD[i], 1))
        self.assertEqual(sorted(i for i in range(17) if t.covers[i]), sorted(ranked[:13]))
        self.assertAlmostEqual(t.chance_all, math.prod(top(CARD[i], 1) for i in ranked[:13]))
        self.assertEqual((t.rows, t.numbers(2), t.numbers(3)), (1, [], []))

    def test_matches_brute_force_at_eight_rows(self):
        best = 0.0
        for out in itertools.combinations(range(17), 1):
            kept = [i for i in range(17) if i not in out]
            for doubled in itertools.combinations(kept, 3):
                best = max(best, math.prod(top(CARD[i], 2 if i in doubled else 1) for i in kept))
            for tripled in itertools.combinations(kept, 1):
                for doubled in itertools.combinations([i for i in kept if i not in tripled], 1):
                    best = max(best, math.prod(top(CARD[i], 3 if i in tripled else 2 if i in doubled else 1) for i in kept))
        self.assertAlmostEqual(build(CARD, 16, 8).chance_all, best, places=12)

    def test_limits_hold_and_more_rows_never_hurt(self):
        for size in SIZES:
            last = 0.0
            for rows in (1, 8, 128, 7776):
                t = build(CARD, size, rows)
                self.assertLessEqual(t.rows, rows)
                self.assertLessEqual(len(t.numbers(2)), 10)
                self.assertLessEqual(len(t.numbers(3)), 5)
                self.assertLessEqual(len(t.numbers(2)) + len(t.numbers(3)), 10)
                self.assertEqual(sum(c > 0 for c in t.covers), size)
                self.assertGreaterEqual(t.chance_all, last)
                last = t.chance_all

    def test_picks_are_likeliest_first(self):
        t = build(CARD, 17, 128)
        for i, row in enumerate(CARD):
            c = chances(row)
            self.assertEqual(c["HDA".index(t.picks(i)[0])], max(c))
            self.assertEqual(len(t.picks(i)), t.covers[i])

    def test_wrong_card_size_is_refused(self):
        with self.assertRaises(ValueError):
            build(CARD[:16], 13, 1)


class TextTests(unittest.TestCase):
    def test_check_lists_matches_entries_and_coverage(self):
        text = check_text(NAMES, CARD, 14)
        self.assertIn("1. Home 1 v Away 1: 1.5 / 4.3 / 6.5  H (D)", text)
        for size in SIZES:
            self.assertIn(f"{size} matches, all {size} must be right:", text)
        self.assertIn("128 rows, KSh 12,672", text)
        self.assertIn("leave out", text)
        self.assertIn("Results I can follow automatically: 14 of 17; the others will show as unknown.", text)
        self.assertIn("Most weeks the stake is lost", text)
        self.assertLess(len(text), 3800)

    def test_odds_wording(self):
        self.assertEqual(odds(1 / 173660), "1 in 170,000")
        self.assertEqual(odds(0.25), "1 in 4")
        self.assertEqual(odds(0), "never")


if __name__ == "__main__":
    unittest.main()
