"""The approved Telegram wording, checked character for character (message spec, 2026-12-21)."""
import unittest
from datetime import datetime, timedelta, timezone

from proracle import ticket_messages as msg
from proracle.longticket_score import LegResult
from proracle.market_portfolio import build_portfolio
from proracle.market_review import run_market_review
from proracle.partial_review import run_partial_review

NOW = datetime(2026, 1, 20, tzinfo=timezone.utc)
LINES = ("Market", "D", "U", "R", "D+U", "D+R", "U+R", "D+U+R")


def tally(n, settled, entries, control, original=None):
    return {"n": n, "settled": settled, "pending": n - settled,
            "entries": dict(zip(LINES, entries)), "control": dict(zip(LINES, control)), "original": original}


class WordingTests(unittest.TestCase):
    def test_full_card_missed_early_with_original(self):
        # Ticket 06c595e7: 17 matches, 15 settled, best line D with 7 wrong already.
        t = tally(17, 15, (7, 8, 6, 6, 7, 7, 5, 6), (7, 8, 6, 8, 7, 9, 7, 8), original=7)
        self.assertEqual(msg.review_message(t, experiment_settled=3), "\n".join([
            "Ticket review · 17 matches (15 settled, 2 pending)",
            "N-4: need 13+ of 17 (max 4 wrong)",
            "Result: Missed N-4 (no line can reach it)",
            "Best line: D 8/15",
            "Market favourites: 7/15",
            "Original: 7/15",
            "Control: 8/15",
            "Lines that reached N-4: 0 of 8",
            "Best line vs Market favourites: +1 · vs Control: 0",
            "Experiment: 3/30 tickets settled",
            "Details: /market details"]))

    def test_partial_card_missed_has_subset_line_and_no_original(self):
        # Ticket fea7d9c5: 19 processed and settled, best line D with 5 wrong.
        t = tally(19, 19, (12, 14, 10, 11, 12, 13, 9, 11), (12, 12, 12, 10, 12, 10, 10, 10))
        self.assertEqual(msg.review_message(t, original_count=30, details="/ticket details fea7d9c5"), "\n".join([
            "Ticket review · 30 uploaded, 19 processed (19 settled, 0 pending)",
            "N-4 (on the 19 processed): need 15+ of 19 (max 4 wrong)",
            "Result: Missed N-4 (no line can reach it)",
            "Best line: D 14/19",
            "Market favourites: 12/19",
            "Control: 12/19",
            "Lines that reached N-4: 0 of 8",
            "Best line vs Market favourites: +2 · vs Control: +2",
            "Subset only. Not a result for the 30-match card.",
            "Details: /ticket details fea7d9c5"]))

    def test_reached_only_after_every_result(self):
        t = tally(15, 15, (9, 11, 8, 9, 10, 10, 9, 10), (9, 10, 8, 9, 9, 10, 8, 9), original=9)
        text = msg.review_message(t, experiment_settled=1)
        self.assertIn("Result: Reached N-4", text)
        self.assertIn("Best line: D 11/15", text)
        self.assertIn("Lines that reached N-4: 1 of 8", text)
        self.assertIn("Best line vs Market favourites: +2 · vs Control: +1", text)
        pending = tally(15, 14, (9, 11, 8, 9, 10, 10, 9, 10), (9, 10, 8, 9, 9, 10, 8, 9))
        self.assertFalse(msg.reached(pending))
        with self.assertRaises(ValueError):
            msg.review_message(pending)  # undecided: a message is only sent once the result is certain

    def test_a_line_that_can_still_reach_keeps_the_ticket_open(self):
        # 15 matches, 12 settled: D has 4 wrong so far and can still finish at N-4 or worse; the rest are out.
        t = tally(15, 12, (5, 8, 5, 5, 5, 5, 5, 5), (5, 5, 5, 5, 5, 5, 5, 5))
        self.assertFalse(msg.missed(t))
        # Once D also has five wrong, the ticket is a certain miss.
        t["entries"]["D"] = 7
        self.assertTrue(msg.missed(t))

    def test_freeze_message(self):
        self.assertEqual(msg.freeze_message(18, 11, "/ticket details 1a2b3c4d"), "\n".join([
            "Ticket processed · frozen",
            "Original card: 18 matches",
            "Analysed: 11 · Unmatched: 7",
            "The 7 unmatched matches are not included.",
            "Results come after the games. Full-ticket result: not known.",
            "Details: /ticket details 1a2b3c4d"]))
        self.assertNotIn("unmatched matches are not included", msg.freeze_message(18, 18, "/x"))

    def test_tally_counts_settled_matches_only(self):
        portfolio = {"entries": {"Market": "HHAD", "D": "HDAD"}, "control": {"Market": "HHAD", "D": "HHAA"}}
        t = msg.tally(portfolio, "HD??", original="HHAA")
        self.assertEqual((t["n"], t["settled"], t["pending"]), (4, 2, 2))
        self.assertEqual(t["entries"], {"Market": 1, "D": 2})
        self.assertEqual(t["control"], {"Market": 1, "D": 1})
        self.assertEqual(t["original"], 1)
        with self.assertRaises(ValueError):
            msg.tally(portfolio, "HD?X")

    def test_best_line_tie_goes_to_the_earlier_line(self):
        self.assertEqual(msg.best_line(tally(15, 15, (8, 8, 1, 1, 1, 1, 1, 1), (0,) * 8)), "Market")

    def test_wording_uses_the_agreed_names(self):
        text = msg.review_message(tally(17, 15, (7, 8, 6, 6, 7, 7, 5, 6), (7, 8, 6, 8, 7, 9, 7, 8), original=7))
        for banned in ("fixtures", "Matched control", "Portfolio", "N−4", "tier"):
            self.assertNotIn(banned, text)


class Store:
    def __init__(self, partial=False):
        self.partial = partial
        self.ids = [str(i) for i in range(15)]
        portfolio = build_portfolio([[2, 3, 4]] * 15, {"D": 1}, "seed")
        self.cards = [{"ticket_id": "t", "intake_id": "t", "config_id": "c", "frozen_at": (NOW - timedelta(days=3)).isoformat(),
                       "fixture_ids": self.ids, "portfolio": portfolio, "original_count": 30}]
        # Ten finished draws: every line already has at least nine wrong, five matches still to play.
        self.legs = {i: LegResult(i, "FINAL", "DRAW", i, NOW - timedelta(days=1), NOW - timedelta(days=2))
                     for i in self.ids[:10]}
        self.legs.update({i: LegResult(i, "NONE", kickoff_at=NOW - timedelta(days=2)) for i in self.ids[10:]})
        self.settlements, self.messages = [], []

    def experiment_leg_results(self, ids): return self.legs
    def market_portfolios(self): return self.cards
    def market_settlements(self): return self.settlements[:]
    def market_messages(self): return self.messages[:]
    def partial_market_portfolios(self): return self.cards
    def partial_market_settlements(self): return self.settlements[:]
    def partial_market_messages(self): return self.messages[:]

    def _append(self, ticket_id, revision, result_key, summary):
        self.settlements.append(dict(ticket_id=ticket_id, revision=revision, result_key=result_key, summary=summary))
        return True

    def _record(self, ticket_id, revision, state):
        self.messages.append(dict(ticket_id=ticket_id, revision=revision, state=state))
        return True

    append_market_settlement = append_partial_market_settlement = _append
    record_market_message = record_partial_market_message = _record


class EarlyMissTests(unittest.TestCase):
    def finish(self, store):
        for i in store.ids[10:]:
            store.legs[i] = LegResult(i, "FINAL", "DRAW", i, NOW - timedelta(days=1), NOW - timedelta(days=2))

    def check(self, run):
        store, sent = Store(), []
        counts = run(store, now=NOW, send=sent.append, dry_run=False)
        self.assertEqual(len(sent), 1)
        self.assertIn("(10 settled, 5 pending)", sent[0])
        self.assertIn("Result: Missed N-4 (no line can reach it)", sent[0])
        self.assertEqual(counts["market_early_missed"], 1)
        self.assertEqual([m["revision"] for m in store.messages], [1, 1])  # SENDING, SENT
        self.assertFalse(store.settlements)  # a certain miss is reported, not settled
        run(store, now=NOW, send=sent.append, dry_run=False)
        self.assertEqual(len(sent), 1)  # not repeated
        self.finish(store)
        run(store, now=NOW, send=sent.append, dry_run=False)
        self.assertEqual(len(store.settlements), 1)
        self.assertEqual(len(sent), 1)  # the final result does not send a second message for the same miss

    def test_full_card_early_miss_is_sent_once(self):
        self.check(run_market_review)

    def test_partial_card_early_miss_is_sent_once(self):
        self.check(run_partial_review)

    def test_dry_run_shows_but_never_records(self):
        store, shown = Store(), []
        run_market_review(store, now=NOW, send=None, dry_run=True, show=shown.append)
        self.assertEqual(len(shown), 1)
        self.assertFalse(store.messages or store.settlements)

    def test_open_ticket_is_not_reported(self):
        store, sent = Store(), []
        for i in store.ids[:10]:  # the ten finished matches go the market's way, so the ticket is still alive
            store.legs[i] = LegResult(i, "FINAL", "HOME_WIN", i, NOW - timedelta(days=1), NOW - timedelta(days=2))
        counts = run_market_review(store, now=NOW, send=sent.append, dry_run=False)
        self.assertFalse(sent)
        self.assertEqual(counts["market_pending"], 1)


if __name__ == "__main__":
    unittest.main()
