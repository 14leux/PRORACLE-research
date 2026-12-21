"""Track record: matches the best line was right on, against what the prices expected."""
import unittest

from proracle.jackpot_score import MIN_CARDS, SettledCard, score_card, track_record
from tests.test_jackpot_odds import CARD

PRICES = tuple(tuple(r) for r in CARD)


def favourites_result():
    """Every match goes to its favourite (the shortest price)."""
    return "".join("HDA"[min(range(3), key=lambda j: row[j])] for row in PRICES)


class ScoreCardTests(unittest.TestCase):
    def test_all_favourites_is_17_on_both_lines(self):
        s = score_card(SettledCard(PRICES, favourites_result()))
        self.assertEqual((s.right_0, s.right_7, s.hit13_7), (17, 17, True))

    def test_a_double_rescues_a_second_choice_result(self):
        base = favourites_result()
        s0 = score_card(SettledCard(PRICES, base))
        # find a match the 7 doubles cover where the second choice wins: it counts for the double line only
        from proracle.jackpot_odds import chances, double_positions
        rows = [chances(p) for p in PRICES]
        i = double_positions(rows, 7)[0]
        second = sorted(range(3), key=lambda j: -rows[i][j])[1]
        changed = base[:i] + "HDA"[second] + base[i + 1:]
        s = score_card(SettledCard(PRICES, changed))
        self.assertEqual((s.right_0, s.right_7), (16, 17))
        self.assertEqual(s0.expected_right_7, s.expected_right_7)

    def test_expected_right_is_between_zero_and_17_and_doubles_expect_more(self):
        s = score_card(SettledCard(PRICES, favourites_result()))
        self.assertTrue(0 < s.expected_right_0 < s.expected_right_7 < 17)
        self.assertTrue(0 < s.p13_7 < 1)

    def test_bad_cards_refused(self):
        for bad in (SettledCard(PRICES[:16], "H" * 16), SettledCard(PRICES, "H" * 16), SettledCard(PRICES, "H" * 16 + "X")):
            with self.assertRaises(ValueError):
                score_card(bad)


class TrackRecordTests(unittest.TestCase):
    def test_empty_gives_nothing(self):
        self.assertEqual(track_record([]), "")

    def test_few_cards_say_too_early(self):
        text = track_record([SettledCard(PRICES, favourites_result())])
        self.assertIn("1 settled card so far", text)
        self.assertIn("actual 17.0", text)
        self.assertIn("Too early to tell", text)

    def test_enough_cards_drop_the_caveat(self):
        text = track_record([SettledCard(PRICES, favourites_result())] * MIN_CARDS)
        self.assertNotIn("Too early to tell", text)
        self.assertIn(f"actual {MIN_CARDS}", text)


if __name__ == "__main__":
    unittest.main()
