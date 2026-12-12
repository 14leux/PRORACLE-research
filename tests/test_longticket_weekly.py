"""The weekly long-ticket message: the week, the counts, the exact text, the send states and the adapter. Synthetic data only."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

from proracle import longticket_weekly as wk
from proracle import review as legacy_review
from proracle.supabase_adapter import SupabaseStoreError
from tests import test_longticket_review as rv

UTC = timezone.utc
EAT = timezone(timedelta(hours=3))
MON = date(2026, 12, 7)  # the week 7 to 13 December 2026
START = datetime(2026, 12, 7, tzinfo=EAT).astimezone(UTC)  # 2026-12-06 21:00 UTC
END = START + timedelta(days=7)
NOW = datetime(2026, 12, 14, 7, 30, tzinfo=EAT).astimezone(UTC)  # Monday 07:30 EAT, the message for 7 to 13 December is due


def slate(n, original, draws, underdogs, *, settled=START + timedelta(days=2), informative=None, qualified=None, p=0.0, status="SETTLED"):
    cut = n - 4
    inf = informative if informative is not None else (original < cut and cut - original <= 3)
    won = qualified if qualified is not None else (original < cut and max(draws, underdogs) >= cut)
    hits = {"DRAWS": draws, "UNDERDOGS": underdogs, "ORIGINAL": original} if status == "SETTLED" else {}
    return wk.WeekSlate(n, status, hits, inf if status == "SETTLED" else False, won if status == "SETTLED" else False, p, settled)


def day(k):
    return START + timedelta(days=k, hours=1)


def sample_week():
    return [
        slate(15, 12, 12, 11, settled=day(0)),                        # the original qualified; best finish 12/15
        slate(15, 8, 11, 8, settled=day(1), p=0.15),                  # a draw change rescued it; close
        slate(15, 8, 10, 9, settled=day(2), p=0.25),                  # missed by one; close
        slate(15, 5, 7, 6, settled=day(3)),                           # far from the cutoff
        slate(12, 4, 5, 5, settled=day(4)),                           # missed by three, not close
    ]


def everything_for(week):
    older = slate(15, 10, 10, 10, settled=START - timedelta(days=3))
    return [*week, older, slate(10, 0, 0, 0, status="PENDING", settled=None), slate(10, 0, 0, 0, status="PENDING", settled=None), slate(10, 0, 0, 0, status="EXCLUDED", settled=None)]


class WeekTests(unittest.TestCase):
    def test_the_message_for_a_week_is_due_from_monday_0700_eat(self) -> None:
        for now_eat, expected_start in (
            (datetime(2026, 12, 14, 7, 0, tzinfo=EAT), date(2026, 12, 7)),
            (datetime(2026, 12, 14, 6, 59, tzinfo=EAT), date(2026, 11, 30)),
            (datetime(2026, 12, 13, 23, 59, tzinfo=EAT), date(2026, 11, 30)),
            (datetime(2026, 12, 17, 12, 0, tzinfo=EAT), date(2026, 12, 7)),
            (datetime(2026, 12, 20, 12, 0, tzinfo=EAT), date(2026, 12, 7)),
        ):
            with self.subTest(now_eat=now_eat):
                start, _, _ = wk.target_week(now_eat.astimezone(UTC))
                self.assertEqual(start, expected_start)

    def test_the_week_runs_monday_to_sunday_in_eat_and_is_always_seven_days(self) -> None:
        start, start_utc, end_utc = wk.target_week(NOW)
        self.assertEqual((start, start_utc, end_utc - start_utc), (MON, START, timedelta(days=7)))
        self.assertEqual(start_utc.astimezone(EAT).weekday(), 0)

    def test_only_the_latest_due_week_is_ever_chosen_so_a_gap_never_sends_old_weeks(self) -> None:
        start, _, _ = wk.target_week(NOW + timedelta(days=20))
        self.assertEqual(start, date(2026, 12, 21))

    def test_the_label(self) -> None:
        self.assertEqual(wk.week_label(date(2026, 12, 7)), "7–13 December")
        self.assertEqual(wk.week_label(date(2026, 11, 30)), "30 November – 6 December")
        self.assertEqual(wk.week_label(date(2026, 12, 28)), "28 December – 3 January")

    def test_a_slate_belongs_to_the_week_its_last_result_arrived(self) -> None:
        s = slate(15, 8, 9, 9, settled=START)
        self.assertTrue(wk.in_week(s, START, END))
        self.assertFalse(wk.in_week(slate(15, 8, 9, 9, settled=END), START, END))
        self.assertFalse(wk.in_week(slate(15, 8, 9, 9, settled=START - timedelta(seconds=1)), START, END))

    def test_a_slate_that_is_not_settled_is_in_no_week(self) -> None:
        self.assertFalse(wk.in_week(slate(15, 0, 0, 0, status="PENDING", settled=START), START, END))
        self.assertFalse(wk.in_week(slate(15, 0, 0, 0, status="EXCLUDED", settled=START), START, END))
        self.assertFalse(wk.in_week(slate(15, 8, 9, 9, settled=None), START, END))


class RowTests(unittest.TestCase):
    def row(self, **kw):
        base = {
            "original_count": 15, "latest_status": "SETTLED", "latest_scores": {"DRAWS": 11, "UNDERDOGS": 8, "ORIGINAL": 8},
            "latest_informative": True, "latest_portfolio_qualified": True, "latest_p_random": "0.1500000000",
            "first_settled_at": "2026-12-08T10:00:00.000000Z",
        }
        return {**base, **kw}

    def test_a_settled_row_becomes_a_slate_with_its_scores_and_probability(self) -> None:
        (s,) = wk.slates_from_rows([self.row()])
        self.assertEqual((s.n, s.status, dict(s.hits), s.informative, s.portfolio_qualified, s.p_random), (15, "SETTLED", {"DRAWS": 11, "UNDERDOGS": 8, "ORIGINAL": 8}, True, True, 0.15))
        self.assertEqual(s.settled_at, datetime(2026, 12, 8, 10, 0, tzinfo=UTC))

    def test_a_slate_with_no_revision_is_pending(self) -> None:
        (s,) = wk.slates_from_rows([self.row(latest_status=None, latest_scores=None, first_settled_at=None)])
        self.assertEqual((s.status, dict(s.hits), s.settled_at), ("PENDING", {}, None))

    def test_a_slate_whose_latest_revision_is_pending_again_counts_as_pending(self) -> None:
        (s,) = wk.slates_from_rows([self.row(latest_status="PENDING", latest_scores=None)])
        self.assertEqual((s.status, dict(s.hits), s.informative, s.portfolio_qualified), ("PENDING", {}, False, False))
        self.assertFalse(wk.in_week(s, START, END))

    def test_an_excluded_slate_keeps_its_status(self) -> None:
        (s,) = wk.slates_from_rows([self.row(latest_status="EXCLUDED", latest_scores=None, first_settled_at=None)])
        self.assertEqual(s.status, "EXCLUDED")


class TextTests(unittest.TestCase):
    def text(self, week=None, everything=None):
        week = sample_week() if week is None else week
        return wk.weekly_message(MON, week, everything if everything is not None else everything_for(week))

    def test_the_exact_message(self) -> None:
        self.assertEqual(
            self.text(),
            "\n".join(
                [
                    "PRORACLE weekly ticket review · 7–13 December",
                    "Reached the prize cutoff on 2 of 5 settled tickets.",
                    "The original qualified once. The draw entry earned 1 extra qualification. The underdog entry added none.",
                    "",
                    "Best finish: 12/15 · 3 wrong · one pick above the cutoff.",
                    "Closest miss: 10/15 · needed 11 · one pick short.",
                    "Same-budget luck check: randomly placing the same changes would qualify on about 0.4 of the 2 close tickets "
                    "(the original missed by one to three picks). We qualified on 1.",
                    "",
                    "Experiment to date: 6 of 30 planned slates settled. 2 tickets still pending. 1 excluded.",
                ]
            ),
        )

    def test_when_both_alternatives_rescue_one_slate_each_gets_half_and_the_slate_counts_once(self) -> None:
        week = [slate(15, 8, 11, 12, settled=day(0), p=0.2), slate(15, 10, 10, 10, settled=day(1))]
        text = self.text(week, week)
        self.assertIn("The draw entry earned 0.5 extra qualifications. The underdog entry earned 0.5 extra qualifications.", text)
        self.assertIn("Reached the prize cutoff on 1 of 2 settled tickets.", text)

    def test_one_extra_each_reads_in_the_singular_and_two_in_the_plural(self) -> None:
        week = [slate(15, 8, 11, 8, settled=day(0)), slate(15, 8, 8, 11, settled=day(1)), slate(15, 7, 11, 7, settled=day(2))]
        text = self.text(week, week)
        self.assertIn("The draw entry earned 2 extra qualifications. The underdog entry earned 1 extra qualification.", text)

    def test_an_alternative_never_earns_credit_on_a_slate_the_original_already_qualified(self) -> None:
        week = [slate(15, 12, 12, 12, settled=day(0)), slate(15, 11, 11, 11, settled=day(1)), slate(15, 5, 5, 5, settled=day(2))]
        text = self.text(week, week)
        self.assertIn("The draw entry added none. The underdog entry added none.", text)
        self.assertIn("The original qualified twice.", text)

    def test_original_qualifications_are_worded_for_none_and_for_many(self) -> None:
        none_week = [slate(15, 5, 5, 5, settled=day(0))]
        self.assertIn("The original did not qualify on any.", self.text(none_week, none_week))
        many = [slate(15, 11, 11, 11, settled=day(k)) for k in range(3)]
        self.assertIn("The original qualified 3 times.", self.text(many, many))

    def test_a_best_finish_exactly_on_the_cutoff_and_a_perfect_ticket(self) -> None:
        on = [slate(15, 11, 11, 11, settled=day(0))]
        self.assertIn("Best finish: 11/15 · 4 wrong · exactly on the cutoff.", self.text(on, on))
        perfect = [slate(15, 15, 15, 15, settled=day(0))]
        self.assertIn("Best finish: 15/15 · 0 wrong · 4 picks above the cutoff.", self.text(perfect, perfect))

    def test_best_finish_is_the_highest_margin_and_ties_go_to_the_earlier_settlement(self) -> None:
        week = [slate(15, 12, 12, 12, settled=day(2)), slate(12, 9, 9, 9, settled=day(1))]  # both one above; the earlier is the 12-slate
        self.assertIn("Best finish: 9/12 · 3 wrong · one pick above the cutoff.", self.text(week, week))

    def test_no_best_finish_line_when_nothing_reached_the_cutoff_and_no_miss_line_when_everything_did(self) -> None:
        miss = [slate(15, 5, 6, 7, settled=day(0))]
        text = self.text(miss, miss)
        self.assertNotIn("Best finish", text)
        self.assertIn("Closest miss: 7/15 · needed 11 · 4 picks short.", text)
        hit = [slate(15, 12, 12, 12, settled=day(0))]
        text = self.text(hit, hit)
        self.assertNotIn("Closest miss", text)
        self.assertIn("Best finish", text)

    def test_the_closest_miss_is_the_smallest_shortfall(self) -> None:
        week = [slate(15, 5, 7, 6, settled=day(0)), slate(15, 8, 9, 10, settled=day(1)), slate(12, 4, 5, 5, settled=day(2))]
        self.assertIn("Closest miss: 10/15 · needed 11 · one pick short.", self.text(week, week))

    def test_the_luck_line_counts_only_close_tickets_and_says_so_when_there_are_none(self) -> None:
        none_close = [slate(15, 12, 12, 12, settled=day(0)), slate(15, 5, 5, 5, settled=day(1))]
        self.assertIn("Same-budget luck check: no ticket this week was close enough to test", self.text(none_close, none_close))
        one = [slate(15, 8, 11, 8, settled=day(0), p=0.3)]
        text = self.text(one, one)
        self.assertIn("about 0.3 of the 1 close ticket (", text)
        self.assertIn("We qualified on 1.", text)

    def test_the_experiment_line_counts_across_all_weeks_and_names_pending_and_excluded(self) -> None:
        week = [slate(15, 12, 12, 12, settled=day(0))]
        text = self.text(week, [*week, slate(15, 5, 5, 5, settled=START - timedelta(days=9))])
        self.assertTrue(text.endswith("Experiment to date: 2 of 30 planned slates settled. No tickets pending."))
        pending = [*week, slate(15, 0, 0, 0, status="PENDING", settled=None)]
        self.assertTrue(self.text(week, pending).endswith("1 ticket still pending."))

    def test_one_settled_ticket_reads_in_the_singular(self) -> None:
        week = [slate(15, 12, 12, 12, settled=day(0))]
        self.assertIn("Reached the prize cutoff on 1 of 1 settled ticket.", self.text(week, week))

    def test_the_text_names_no_fixture_or_id_and_gives_no_stake_or_profit_advice(self) -> None:
        text = self.text()
        self.assertIsNone(re.search(r"[0-9a-f]{8}-[0-9a-f]{4}", text))
        for word in ("stake", "profit", "bet ", "odds", "bankroll", "return"):
            self.assertNotIn(word, text.lower())

    def test_the_text_fits_one_telegram_message(self) -> None:
        self.assertLess(len(self.text()), 4000)


class FakeStore:
    """The weekly reads and the send log, in memory. `log` records every call in order."""

    def __init__(self, rows, *, states=None, claim=True):
        self.rows = rows
        self.states = {} if states is None else {k: set(v) for k, v in states.items()}
        self.claim = claim
        self.log: list[tuple] = []
        self.fail_on: set[str] = set()

    def experiment_weekly_states(self, week_start):
        self.log.append(("states", week_start))
        return set(self.states.get(week_start, set()))

    def experiment_weekly_inputs(self):
        self.log.append(("inputs",))
        return self.rows

    def record_experiment_weekly_state(self, week_start, state):
        if state in self.fail_on:
            raise RuntimeError("database down")
        self.log.append(("record", week_start, state))
        if state == "SENDING" and not self.claim:
            return False
        have = self.states.setdefault(week_start, set())
        if state in have:
            return False
        have.add(state)
        return True


def rows_for(week_slates):
    """The adapter's row shape for slates built with `slate`."""
    out = []
    for s in week_slates:
        out.append(
            {
                "original_count": s.n, "latest_status": s.status, "latest_scores": dict(s.hits) or None,
                "latest_informative": s.informative, "latest_portfolio_qualified": s.portfolio_qualified,
                "latest_p_random": s.p_random, "first_settled_at": None if s.settled_at is None else s.settled_at.isoformat(),
            }
        )
    return out


def run(store, now=NOW, *, dry=False, send=None):
    sent: list[str] = []
    shown: list[str] = []
    summary = wk.run_weekly_review(
        store, now=now, send=None if dry else (send or sent.append), dry_run=dry, show=shown.append, sleep=lambda _s: None
    )
    return summary, sent, shown


def good_store(**kw):
    return FakeStore(rows_for(everything_for(sample_week())), **kw)


class RunTests(unittest.TestCase):
    def test_the_message_is_claimed_then_sent_then_confirmed(self) -> None:
        store = good_store()
        order: list[str] = []
        original = store.record_experiment_weekly_state

        def record(week, state):
            order.append(state)
            return original(week, state)

        store.record_experiment_weekly_state = record
        summary, sent, _ = run(store, send=lambda text: order.append("send"))
        self.assertEqual(order, ["SENDING", "send", "SENT"])
        self.assertEqual(summary["weekly_sent"], 1)

    def test_a_rerun_sends_nothing_a_second_time(self) -> None:
        store = good_store()
        first, sent1, _ = run(store)
        second, sent2, _ = run(store)
        self.assertEqual((first["weekly_sent"], len(sent1), second["weekly_sent"], second["weekly_already_sent"], sent2), (1, 1, 0, 1, []))

    def test_a_week_with_no_settled_slate_sends_nothing_and_claims_nothing(self) -> None:
        rows = rows_for(everything_for([slate(15, 9, 9, 9, settled=START - timedelta(days=2))] * 3))
        store = FakeStore(rows)
        summary, sent, _ = run(store)
        self.assertEqual((summary["weekly_quiet"], sent), (1, []))
        self.assertFalse([c for c in store.log if c[0] == "record"])

    def test_fewer_than_three_settled_slates_in_total_sends_nothing(self) -> None:
        rows = rows_for([slate(15, 12, 12, 12, settled=day(0)), slate(15, 9, 9, 9, settled=day(1))])
        summary, sent, _ = run(FakeStore(rows))
        self.assertEqual((summary["weekly_below_minimum"], sent), (1, []))

    def test_exactly_three_settled_slates_in_total_is_enough(self) -> None:
        rows = rows_for([slate(15, 12, 12, 12, settled=day(k)) for k in range(3)])
        summary, sent, _ = run(FakeStore(rows))
        self.assertEqual((summary["weekly_sent"], len(sent)), (1, 1))

    def test_a_slate_settling_after_the_week_cannot_lift_the_minimum_so_a_missed_monday_is_not_made_up_later(self) -> None:
        rows = rows_for([slate(15, 12, 12, 12, settled=day(0)), slate(15, 9, 9, 9, settled=START - timedelta(days=9)), slate(15, 12, 12, 12, settled=END + timedelta(days=2))])
        late_in_the_week = END + timedelta(days=2, hours=5)
        summary, sent, _ = run(FakeStore(rows), now=late_in_the_week)  # still the due week until the next Monday 07:00 EAT
        self.assertEqual((summary["weekly_below_minimum"], sent), (1, []))

    def test_the_to_date_line_ignores_slates_that_settled_after_the_week(self) -> None:
        rows = rows_for([slate(15, 12, 12, 12, settled=day(0)), slate(15, 9, 9, 9, settled=START - timedelta(days=9)), slate(15, 9, 9, 9, settled=START - timedelta(days=20)),
                         slate(15, 12, 12, 12, settled=END + timedelta(hours=1))])
        summary, sent, _ = run(FakeStore(rows), now=END + timedelta(days=1))
        self.assertEqual(summary["weekly_sent"], 1)
        self.assertIn("Experiment to date: 3 of 30 planned slates settled. 1 ticket still pending.", sent[0])

    def test_as_of_leaves_earlier_and_unsettled_slates_alone(self) -> None:
        a, b = slate(15, 12, 12, 12, settled=day(0)), slate(15, 0, 0, 0, status="EXCLUDED", settled=None)
        self.assertEqual(wk.as_of([a, b], END), [a, b])
        late = slate(15, 12, 12, 12, settled=END)
        self.assertEqual([s.status for s in wk.as_of([late], END)], ["PENDING"])

    def test_the_three_may_include_slates_settled_in_other_weeks(self) -> None:
        rows = rows_for([slate(15, 12, 12, 12, settled=day(0)), slate(15, 9, 9, 9, settled=START - timedelta(days=9)), slate(15, 9, 9, 9, settled=START - timedelta(days=20))])
        summary, sent, _ = run(FakeStore(rows))
        self.assertEqual(summary["weekly_sent"], 1)

    def test_a_dry_run_shows_the_text_and_records_and_sends_nothing(self) -> None:
        store = good_store()
        summary, sent, shown = run(store, dry=True)
        self.assertEqual((sent, len(shown), summary["weekly_sent"]), ([], 1, 0))
        self.assertFalse([c for c in store.log if c[0] == "record"])

    def test_when_the_claim_is_already_held_nothing_is_sent(self) -> None:
        summary, sent, _ = run(good_store(claim=False))
        self.assertEqual((summary["weekly_claim_held"], sent), (1, []))

    def test_when_the_claim_cannot_be_written_nothing_is_sent_and_the_run_stops(self) -> None:
        store = good_store()
        store.fail_on = {"SENDING"}
        with self.assertRaises(wk.WeeklyReviewError):
            run(store)
        self.assertFalse(store.states.get(MON))

    def test_a_send_that_keeps_failing_alerts_once_and_the_message_is_never_repeated(self) -> None:
        store = good_store()

        def broken(_text):
            raise RuntimeError("telegram down")

        with self.assertRaises(wk.WeeklyReviewError):
            run(store, send=broken)
        self.assertEqual(store.states[MON], {"SENDING", "ALERTED"})
        sent: list[str] = []
        later, _, _ = run(store, send=sent.append)
        self.assertEqual((later["weekly_stuck_reported"], sent), (1, []))  # no second alert, no resend

    def test_a_send_that_fails_once_is_retried_inside_the_run_and_goes_out_once(self) -> None:
        store = good_store()
        calls = {"n": 0}
        sent: list[str] = []

        def flaky(text):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("blip")
            sent.append(text)

        summary, _, _ = run(store, send=flaky)
        self.assertEqual((summary["weekly_sent"], len(sent)), (1, 1))

    def test_a_claim_with_no_receipt_found_by_a_later_run_alerts_once_and_never_sends(self) -> None:
        store = good_store(states={MON: {"SENDING"}})
        sent: list[str] = []
        with self.assertRaises(wk.WeeklyReviewError) as raised:
            run(store, send=sent.append)
        self.assertIn("claimed but not confirmed", str(raised.exception))
        self.assertEqual((sent, store.states[MON]), ([], {"SENDING", "ALERTED"}))
        again, sent2, _ = run(store)
        self.assertEqual((again["weekly_stuck_reported"], sent2), (1, []))

    def test_an_operator_who_records_sent_ends_the_alert(self) -> None:
        store = good_store(states={MON: {"SENDING", "ALERTED", "SENT"}})
        summary, sent, _ = run(store)
        self.assertEqual((summary["weekly_already_sent"], sent), (1, []))

    def test_a_dry_run_that_finds_a_stuck_claim_records_and_raises_nothing(self) -> None:
        store = good_store(states={MON: {"SENDING"}})
        summary, _, _ = run(store, dry=True)
        self.assertEqual(summary["weekly_stuck_alerted"], 1)
        self.assertEqual(store.states[MON], {"SENDING"})

    def test_a_sent_message_that_cannot_be_confirmed_stops_the_run_and_is_not_resent(self) -> None:
        store = good_store()
        store.fail_on = {"SENT"}
        sent: list[str] = []
        with self.assertRaises(wk.WeeklyReviewError):
            run(store, send=sent.append)
        self.assertEqual(len(sent), 1)
        later_sent: list[str] = []
        store.fail_on = set()
        with self.assertRaises(wk.WeeklyReviewError):  # the stuck claim is alerted once, never resent
            run(store, send=later_sent.append)
        self.assertEqual(later_sent, [])

    def test_a_missing_log_or_missing_tables_is_not_deployed_and_does_nothing(self) -> None:
        class NoLog(FakeStore):
            def experiment_weekly_states(self, week_start):
                return None

        class NoTables(FakeStore):
            def experiment_weekly_inputs(self):
                return None

        for store in (NoLog(rows_for(everything_for(sample_week()))), NoTables(rows_for(everything_for(sample_week())))):
            summary, sent, _ = run(store)
            self.assertEqual((summary["weekly_not_deployed"], sent), (1, []))

    def test_a_store_without_the_weekly_reads_is_not_deployed(self) -> None:
        summary, sent, _ = run(object())
        self.assertEqual((summary["weekly_not_deployed"], sent), (1, []))

    def test_only_the_latest_due_week_is_considered(self) -> None:
        store = good_store()
        run(store, now=NOW + timedelta(days=14))
        self.assertEqual(store.log[0], ("states", date(2026, 12, 21)))

    def test_a_real_run_needs_a_way_to_send(self) -> None:
        with self.assertRaises(wk.WeeklyReviewError):
            wk.run_weekly_review(good_store(), now=NOW, send=None, dry_run=False)

    def test_the_states_are_read_before_the_slates_so_a_sent_week_costs_one_small_read(self) -> None:
        store = good_store(states={MON: {"SENT"}})
        run(store)
        self.assertEqual([c[0] for c in store.log], ["states"])


class StepTests(unittest.TestCase):
    def args(self, dry=True):
        return argparse.Namespace(dry_run=dry, show_text=False)

    def test_a_failure_prints_the_fixed_label_only_and_exits_four(self) -> None:
        err, out = io.StringIO(), io.StringIO()
        store = good_store(states={MON: {"SENDING"}})
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out), patch("proracle.review.datetime") as clock:
            clock.now.return_value = NOW
            code = legacy_review._weekly_step(store, lambda t: None, self.args(dry=False), "real")
        self.assertEqual(code, 4)
        self.assertIn("PRORACLE weekly review stopped: WeeklyReviewError", err.getvalue())
        self.assertNotIn("Telegram", err.getvalue())

    def test_a_clean_run_prints_counts_and_exits_zero(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch("proracle.review.datetime") as clock:
            clock.now.return_value = NOW
            code = legacy_review._weekly_step(good_store(), lambda t: None, self.args(), "dry-run")
        self.assertEqual(code, 0)
        self.assertIn("PRORACLE weekly review complete (dry-run): ", out.getvalue())

    def test_the_experiment_step_exits_four_when_only_the_weekly_step_fails(self) -> None:
        class Store:
            def experiment_slates_to_settle(self):
                return []

            def experiment_weekly_states(self, week_start):
                raise RuntimeError("x")

            def experiment_weekly_inputs(self):
                return []

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = legacy_review._experiment_step(Store(), lambda t: None, self.args(), "dry-run")
        self.assertEqual(code, 4)
        self.assertIn("PRORACLE experiment review complete", out.getvalue())


def url_of(net, needle):
    return [unquote(r.full_url) for r in net.requests if needle in r.full_url]


class AdapterTests(unittest.TestCase):
    def test_inputs_pair_each_eligible_slate_with_its_latest_revision_and_first_settlement(self) -> None:
        net = rv.Net(
            {
                "experiment_slates": [{"id": "s1", "original_count": 15}, {"id": "s2", "original_count": 12}],
                "experiment_settlements": [
                    {"slate_id": "s1", "revision": 1, "status": "SETTLED", "settled_at": "2026-12-08T10:00:00Z", "scores": {"DRAWS": 10, "UNDERDOGS": 9, "ORIGINAL": 8}, "informative": True, "portfolio_qualified": False, "p_random": "0.1"},
                    {"slate_id": "s1", "revision": 2, "status": "SETTLED", "settled_at": "2026-12-09T10:00:00Z", "scores": {"DRAWS": 11, "UNDERDOGS": 9, "ORIGINAL": 8}, "informative": True, "portfolio_qualified": True, "p_random": "0.1"},
                ],
            }
        )
        with patch("proracle.supabase_adapter.urlopen", net):
            rows = rv.store().experiment_weekly_inputs()
        self.assertEqual(rows[0]["latest_scores"]["DRAWS"], 11)  # the correction wins
        self.assertEqual(rows[0]["first_settled_at"], "2026-12-08T10:00:00Z")  # the first settlement fixes the week
        self.assertTrue(rows[0]["latest_portfolio_qualified"])
        self.assertEqual((rows[1]["latest_status"], rows[1]["first_settled_at"]), (None, None))
        self.assertIn("eligibility_status=eq.ELIGIBLE", url_of(net, "/experiment_slates")[0])
        self.assertIn("order=slate_id.asc,revision.asc", url_of(net, "/experiment_settlements")[0])

    def test_a_slate_settled_then_pending_again_reports_pending_but_keeps_its_first_settlement(self) -> None:
        net = rv.Net(
            {
                "experiment_slates": [{"id": "s1", "original_count": 15}],
                "experiment_settlements": [
                    {"slate_id": "s1", "revision": 1, "status": "SETTLED", "settled_at": "2026-12-08T10:00:00Z", "scores": {"DRAWS": 10, "UNDERDOGS": 9, "ORIGINAL": 8}, "informative": True, "portfolio_qualified": False, "p_random": "0.1"},
                    {"slate_id": "s1", "revision": 2, "status": "PENDING", "settled_at": None, "scores": None, "informative": None, "portfolio_qualified": None, "p_random": None},
                ],
            }
        )
        with patch("proracle.supabase_adapter.urlopen", net):
            (row,) = rv.store().experiment_weekly_inputs()
        self.assertEqual((row["latest_status"], row["first_settled_at"]), ("PENDING", "2026-12-08T10:00:00Z"))

    def test_a_missing_table_is_none_and_a_server_error_is_raised(self) -> None:
        class Missing(rv.Net):
            def __call__(self, request, timeout):
                raise rv.HTTPError(request.full_url, 404, "x", {}, io.BytesIO(b"{}"))

        class Down(rv.Net):
            def __call__(self, request, timeout):
                raise rv.HTTPError(request.full_url, 500, "x", {}, io.BytesIO(b"{}"))

        with patch("proracle.supabase_adapter.urlopen", Missing({})):
            self.assertIsNone(rv.store().experiment_weekly_inputs())
            self.assertIsNone(rv.store().experiment_weekly_states(MON))
        with patch("proracle.supabase_adapter.urlopen", Down({})):
            with self.assertRaises(SupabaseStoreError):
                rv.store().experiment_weekly_inputs()
            with self.assertRaises(SupabaseStoreError):
                rv.store().experiment_weekly_states(MON)

    def test_states_are_read_for_one_week(self) -> None:
        net = rv.Net({"experiment_weekly_log": [{"state": "SENDING"}, {"state": "SENT"}]})
        with patch("proracle.supabase_adapter.urlopen", net):
            self.assertEqual(rv.store().experiment_weekly_states(MON), {"SENDING", "SENT"})
        self.assertIn("week_start=eq.2026-12-07", url_of(net, "/experiment_weekly_log")[0])

    def test_recording_a_state_posts_the_week_and_the_state_and_a_duplicate_is_false(self) -> None:
        net = rv.Net({}, post={"experiment_weekly_log": None})
        with patch("proracle.supabase_adapter.urlopen", net):
            self.assertTrue(rv.store().record_experiment_weekly_state(MON, "SENDING"))
        self.assertEqual(json.loads(net.requests[0].data), {"week_start": "2026-12-07", "state": "SENDING"})
        dup = rv.Net({}, post={"experiment_weekly_log": 409})
        with patch("proracle.supabase_adapter.urlopen", dup):
            self.assertFalse(rv.store().record_experiment_weekly_state(MON, "SENDING"))

    def test_another_database_error_while_recording_is_raised(self) -> None:
        net = rv.Net({}, post={"experiment_weekly_log": 500})
        with patch("proracle.supabase_adapter.urlopen", net):
            with self.assertRaises(SupabaseStoreError):
                rv.store().record_experiment_weekly_state(MON, "SENT")


class MigrationContract(unittest.TestCase):
    ROOT = Path(__file__).resolve().parents[1] / "supabase"
    MIGRATION = (ROOT / "migrations" / "20261213000000_proracle_experiment_weekly_log.sql").read_text(encoding="utf-8")
    ROLLBACK = (ROOT / "tests" / "rollback_experiment_weekly_log.sql").read_text(encoding="utf-8")
    VERIFY = (ROOT / "tests" / "verify_experiment_weekly_log.sql").read_text(encoding="utf-8")

    def test_the_log_is_insert_only_for_the_runtime_role_with_row_security_on(self) -> None:
        m = self.MIGRATION
        self.assertIn("grant select, insert on table proracle.experiment_weekly_log to proracle_runtime, service_role", m)
        self.assertNotRegex(m, r"grant[^;]*\b(update|delete)\b")
        self.assertIn("enable row level security", m)
        self.assertIn("from public, anon, authenticated, service_role, proracle_runtime", m)

    def test_each_state_is_unique_per_week_and_only_three_states_exist(self) -> None:
        m = self.MIGRATION
        self.assertIn("unique (week_start, state)", m)
        self.assertIn("state in ('SENDING', 'SENT', 'ALERTED')", m)
        self.assertIn("isodow from week_start) = 1", m)

    def test_the_migration_is_repeatable_and_changes_no_existing_object(self) -> None:
        m = self.MIGRATION.lower()
        self.assertIn("create table if not exists", m)
        for word in ("drop ", "alter table proracle.experiment_s", "update ", "delete "):
            self.assertNotIn(word, m)

    def test_the_adapter_may_touch_only_the_log_it_needs(self) -> None:
        from proracle import supabase_adapter as adapter

        self.assertIn("experiment_weekly_log", adapter._TABLES)

    def test_rollback_refuses_with_rows_and_the_verify_script_exists(self) -> None:
        self.assertIn("rollback refused", self.ROLLBACK)
        self.assertIn("allow_data_loss", self.ROLLBACK)
        self.assertIn("all checks passed", self.VERIFY)


if __name__ == "__main__":
    unittest.main()
