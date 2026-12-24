"""The jackpot check on a stored read: what counts as a card, and the ticket-step wiring."""
import io
import unittest
from contextlib import redirect_stderr

from proracle.jackpot_check import card_from_rows, check_message
from proracle.ticket_mode import _send_jackpot_check
from tests.test_jackpot_odds import CARD


def records(n=17, fixtures=True, kickoff="2026-12-26T15:00:00Z", prefix="f"):
    return [
        {"position": i + 1, "home_team": f"H{i}", "away_team": f"A{i}", "kickoff_at": kickoff,
         "home_odds": r[0], "draw_odds": r[1], "away_odds": r[2],
         "matched_fixture_id": f"{prefix}{i}" if fixtures else None}
        for i, r in enumerate(CARD[:n] if n <= 17 else CARD + CARD[: n - 17])
    ]


class Store:
    def __init__(self, rows):
        self.rows = rows

    def intake_rows(self, _):
        return self.rows


class CardTests(unittest.TestCase):
    def test_only_a_fully_priced_17_row_read_is_a_card(self):
        self.assertEqual(len(card_from_rows(records())[0]), 17)
        self.assertIsNone(card_from_rows(records(16)))
        self.assertIsNone(card_from_rows(records(18)))
        broken = records()
        broken[4]["draw_odds"] = None
        self.assertIsNone(card_from_rows(broken))

    def test_rows_are_put_in_position_order(self):
        names, _ = card_from_rows(list(reversed(records())))
        self.assertEqual([h for h, _a in names][:3], ["H0", "H1", "H2"])

    def test_message_counts_followed_matches(self):
        text = check_message(Store(records(fixtures=False)), "x")
        self.assertIn("Jackpot check (17 matches)", text)
        self.assertIn("Results I can follow automatically: 0 of 17", text)


class WiringTests(unittest.TestCase):
    def test_sends_one_message_and_says_so(self):
        out = []
        self.assertTrue(_send_jackpot_check(Store(records()), "x", out.append))
        self.assertEqual(len(out), 1)

    def test_not_a_card_or_no_reply_sends_nothing(self):
        out = []
        self.assertFalse(_send_jackpot_check(Store(records(16)), "x", out.append))
        self.assertFalse(_send_jackpot_check(Store(records()), "x", None))
        self.assertEqual(out, [])

    def test_a_failure_never_escapes(self):
        class Broken:
            def intake_rows(self, _):
                raise RuntimeError("db down")
        out, err = [], io.StringIO()
        with redirect_stderr(err):
            self.assertFalse(_send_jackpot_check(Broken(), "x", out.append))
        self.assertEqual(out, [])
        self.assertIn("jackpot check failed", err.getvalue())


if __name__ == "__main__":
    unittest.main()
