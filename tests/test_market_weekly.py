"""The weekly message for the research portfolios: exact wording, the week a ticket belongs to, and the send rules."""
import unittest
from datetime import date, datetime, timedelta, timezone

from proracle.longticket_score import LegResult
from proracle.longticket_weekly import WeeklyReviewError
from proracle.market_portfolio import build_portfolio
from proracle.market_weekly import WeekTicket, assess, run_market_weekly, weekly_message

LINES = ("Market", "D", "U", "R", "D+U", "D+R", "U+R", "D+U+R")
EAT = timezone(timedelta(hours=3))
MONDAY = datetime(2026, 12, 21, 8, 0, tzinfo=EAT)  # the week due is 14-20 December


def tally(n, settled, entries, control, original=None):
    return {"n": n, "settled": settled, "pending": n - settled,
            "entries": dict(zip(LINES, entries)), "control": dict(zip(LINES, control)), "original": original}


def ticket(*args, **kwargs):
    return WeekTicket(kwargs.pop("full", False), tally(*args, **kwargs), datetime(2026, 12, 18, tzinfo=timezone.utc))


class WordingTests(unittest.TestCase):
    def test_a_week_of_certain_misses_with_one_open_ticket(self):
        week = [
            ticket(19, 19, (12, 14, 10, 11, 12, 13, 9, 11), (12, 12, 12, 10, 12, 10, 10, 10)),
            ticket(32, 31, (20, 19, 18, 18, 17, 17, 16, 15), (20, 18, 18, 18, 16, 16, 16, 14)),
            ticket(17, 15, (7, 8, 6, 6, 7, 7, 5, 6), (7, 8, 6, 8, 7, 9, 7, 8), original=7, full=True),
            ticket(34, 31, (17, 18, 15, 17, 16, 18, 15, 16), (17, 14, 17, 14, 14, 14, 17, 14)),
        ]
        self.assertEqual(weekly_message(date(2026, 12, 14), week, pending=1, settled_full=0), "\n".join([
            "Weekly ticket review · 14–20 December",
            "This week: 5 tickets · Reached N-4: 0 · Missed: 4 · Pending: 1",
            "Reached N-4 by: Best line 0/4 · Market favourites 0/4 · Original 0/1 · Control 0/4",
            "Fewest wrong: 5 (D, 19 matches)",
            "Best line this week: D (59 vs Market favourites 56 over 96 matches, 4 tickets)",
            "Experiment to date: 0/30 settled",
            "Reading: Early results; too few tickets to choose a winner."]))

    def test_a_reached_ticket_and_the_market_line_on_top(self):
        week = [ticket(15, 15, (11, 9, 8, 8, 8, 8, 8, 8), (9, 9, 9, 9, 9, 9, 9, 9), original=9, full=True)]
        text = weekly_message(date(2026, 12, 14), week, pending=0, settled_full=1)
        self.assertIn("This week: 1 ticket · Reached N-4: 1 · Missed: 0 · Pending: 0", text)
        self.assertIn("Reached N-4 by: Best line 1/1 · Market favourites 1/1 · Original 0/1 · Control 0/1", text)
        self.assertIn("Best line this week: Market favourites (no rule beat it; 11 over 15 matches, 1 ticket)", text)
        self.assertIn("Experiment to date: 1/30 settled", text)

    def test_the_closing_reading_changes_at_thirty(self):
        week = [ticket(15, 15, (11, 9, 8, 8, 8, 8, 8, 8), (9,) * 8)]
        self.assertIn("30 or more tickets settled", weekly_message(date(2026, 12, 14), week, 0, 30))


def card(ticket_id="t"):
    return {"ticket_id": ticket_id, "intake_id": ticket_id, "config_id": "c", "original_count": 30,
            "frozen_at": datetime(2026, 12, 16, tzinfo=timezone.utc).isoformat(),
            "fixture_ids": [str(i) for i in range(15)],
            "portfolio": build_portfolio([[2, 3, 4]] * 15, {"D": 1}, "seed")}


def final(i, when, outcome="DRAW"):
    return LegResult(str(i), "FINAL", outcome, i, when, datetime(2026, 12, 17, tzinfo=timezone.utc))


def open_leg(i):
    return LegResult(str(i), "NONE", kickoff_at=datetime(2026, 12, 17, tzinfo=timezone.utc))


END = datetime(2026, 12, 20, 21, 0, tzinfo=timezone.utc)  # Sunday midnight EAT
NOW = datetime(2026, 12, 21, 5, 0, tzinfo=timezone.utc)


class WeekTests(unittest.TestCase):
    def legs_ten_draws_then_open(self):
        # Ten draws known on 18 Dec: every line has at least nine wrong, so the miss is certain; five matches still open.
        return [final(i, datetime(2026, 12, 18, 10, i, tzinfo=timezone.utc)) for i in range(10)] + [open_leg(i) for i in range(10, 15)]

    def test_a_certain_miss_belongs_to_the_week_it_became_certain(self):
        t = assess(card(), self.legs_ten_draws_then_open(), None, END, NOW, full=True)
        self.assertEqual(t.tally["pending"], 5)
        # The miss is certain as soon as five matches are in: the fifth draw is the first moment every line has five wrong.
        self.assertTrue(datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc) <= t.decided_at <= datetime(2026, 12, 18, 10, 9, tzinfo=timezone.utc))

    def test_a_result_after_the_week_ended_counts_as_pending_for_that_week(self):
        legs = [final(i, datetime(2026, 12, 22, 10, i, tzinfo=timezone.utc)) for i in range(10)] + [open_leg(i) for i in range(10, 15)]
        t = assess(card(), legs, None, END, NOW, full=True)
        self.assertEqual((t.tally["settled"], t.decided_at), (0, None))

    def test_excluded_or_unfrozen_tickets_are_skipped(self):
        cancelled = self.legs_ten_draws_then_open()
        cancelled[12] = LegResult("12", "NONFINAL", status="CANCELLED", kickoff_at=datetime(2026, 12, 17, tzinfo=timezone.utc))
        self.assertIsNone(assess(card(), cancelled, None, END, NOW, full=True))
        late = card()
        late["frozen_at"] = datetime(2026, 12, 21, tzinfo=timezone.utc).isoformat()
        self.assertIsNone(assess(late, self.legs_ten_draws_then_open(), None, END, NOW, full=True))
        self.assertIsNone(assess(card(), self.legs_ten_draws_then_open(), None, END, NOW + timedelta(days=20), full=True))


class Store:
    def __init__(self, legs):
        self.legs, self.states, self.sent_states = legs, set(), []
        self.cards = [card()]
    def market_portfolios(self): return self.cards
    def partial_market_portfolios(self): return []
    def experiment_leg_results(self, ids): return {str(i): leg for i, leg in zip(ids, self.legs)}
    def experiment_weekly_states(self, week_start): return set(self.states)
    def record_experiment_weekly_state(self, week_start, state):
        self.sent_states.append((week_start, state))
        self.states.add(state)
        return True


class RunTests(unittest.TestCase):
    def legs(self):
        return WeekTests().legs_ten_draws_then_open()

    def test_sent_once_with_claim_then_confirm(self):
        store, sent = Store(self.legs()), []
        summary = run_market_weekly(store, now=MONDAY, send=sent.append, dry_run=False, sleep=lambda s: None)
        self.assertEqual(summary["weekly_sent"], 1)
        self.assertEqual(len(sent), 1)
        self.assertTrue(sent[0].startswith("Weekly ticket review · 14–20 December\nThis week: 1 ticket · Reached N-4: 0 · Missed: 1 · Pending: 0"))
        self.assertEqual([s for _, s in store.sent_states], ["SENDING", "SENT"])
        self.assertEqual(run_market_weekly(store, now=MONDAY, send=sent.append, dry_run=False)["weekly_already_sent"], 1)
        self.assertEqual(len(sent), 1)

    def test_a_week_with_nothing_decided_is_quiet(self):
        legs = [open_leg(i) for i in range(15)]
        store, sent = Store(legs), []
        self.assertEqual(run_market_weekly(store, now=MONDAY, send=sent.append, dry_run=False)["weekly_quiet"], 1)
        self.assertFalse(sent or store.sent_states)

    def test_not_due_before_monday_seven_am_eat(self):
        early = datetime(2026, 12, 21, 6, 0, tzinfo=EAT)  # the due week is then 7-13 December: nothing decided in it
        store, sent = Store(self.legs()), []
        self.assertEqual(run_market_weekly(store, now=early, send=sent.append, dry_run=False)["weekly_quiet"], 1)

    def test_dry_run_shows_and_records_nothing(self):
        store, shown = Store(self.legs()), []
        run_market_weekly(store, now=MONDAY, send=None, dry_run=True, show=shown.append)
        self.assertEqual(len(shown), 1)
        self.assertFalse(store.sent_states)

    def test_a_claim_without_confirmation_is_never_sent_again(self):
        store, sent = Store(self.legs()), []
        store.states.add("SENDING")
        with self.assertRaises(WeeklyReviewError):
            run_market_weekly(store, now=MONDAY, send=sent.append, dry_run=False)
        self.assertEqual(store.sent_states[-1][1], "ALERTED")
        self.assertFalse(sent)
        self.assertEqual(run_market_weekly(store, now=MONDAY, send=sent.append, dry_run=False)["weekly_stuck_reported"], 1)

    def test_a_failed_send_is_claimed_alerted_and_not_retried_later(self):
        store = Store(self.legs())

        def boom(_):
            raise RuntimeError("secret")
        with self.assertRaises(WeeklyReviewError):
            run_market_weekly(store, now=MONDAY, send=boom, dry_run=False, send_attempts=1, sleep=lambda s: None)
        self.assertEqual([s for _, s in store.sent_states], ["SENDING", "ALERTED"])

    def test_a_store_without_the_portfolio_tables_is_not_deployed(self):
        class Bare:
            def experiment_weekly_states(self, week_start): return set()
        self.assertEqual(run_market_weekly(Bare(), now=MONDAY, send=None, dry_run=True)["weekly_not_deployed"], 1)


if __name__ == "__main__":
    unittest.main()
