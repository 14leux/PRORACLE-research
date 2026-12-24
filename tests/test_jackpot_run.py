"""The card result after the games and the Monday summary."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from proracle import jackpot_run as run
from tests.test_experiment_wiring import Response, store as rest_store
from tests.test_jackpot_check import records

SAT = datetime(2026, 12, 26, 15, 0, tzinfo=timezone.utc)
MONDAY = datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc)


class Store:
    """One or more reads: {intake id: (received, rows)}; results: {fixture id: outcome}."""

    def __init__(self, reads, results, deployed=True):
        self.reads, self.results, self.deployed = reads, results, deployed
        self.log, self.weekly = [], set()

    def jackpot_reads(self):
        return [{"id": i, "received_at": r.isoformat()} for i, (r, _) in self.reads.items()]

    def intake_rows(self, intake_id):
        return self.reads[intake_id][1]

    def current_outcomes(self, ids):
        return {i: self.results[i] for i in ids if i in self.results}

    def jackpot_messages(self):
        return [{"intake_id": i, "state": s} for i, s in self.log] if self.deployed else None

    def record_jackpot_message(self, intake_id, state):
        if (intake_id, state) in self.log:
            return False
        self.log.append((intake_id, state))
        return True

    def ticket_ids_for_intakes(self, intakes):
        return [f"ticket-{i}" for i in intakes]

    def experiment_weekly_states(self, _):
        return set(self.weekly)

    def record_experiment_weekly_state(self, _, state):
        if state in self.weekly:
            return False
        self.weekly.add(state)
        return True


def all_home(n=17):
    return {f"f{i}": "HOME_WIN" for i in range(n)}


def one_card(results, **kw):
    return Store({"a": (SAT - timedelta(days=2), records(**kw))}, results)


class CardsTests(unittest.TestCase):
    def test_late_uploads_and_repeat_uploads_are_dropped(self):
        store = Store({"early": (SAT - timedelta(days=2), records()),
                       "again": (SAT - timedelta(days=1), records()),
                       "late": (SAT + timedelta(minutes=1), records())}, {})
        self.assertEqual([c.intake_id for c in run.cards_from(store)], ["again"])

    def test_a_card_without_kickoffs_is_skipped(self):
        self.assertEqual(run.cards_from(one_card({}, kickoff=None)), [])


class ResultTests(unittest.TestCase):
    def send(self, store, now):
        out = []
        summary = run.run_results(store, now=now, send=out.append, dry_run=False, sleep=lambda s: None)
        return summary, out

    def test_waits_for_three_hours_then_sends_once(self):
        store = one_card(all_home())
        self.assertEqual(self.send(store, SAT + timedelta(hours=2))[1], [])
        summary, out = self.send(store, SAT + timedelta(hours=4))
        self.assertEqual((summary["jackpot_sent"], len(out)), (1, 1))
        for size in (13, 16, 17):
            self.assertIn(f"{size} matches: ", out[0])
        self.assertIn("17 of 17 results known", out[0])
        self.assertNotIn("unknown", out[0])
        self.assertEqual(self.send(store, SAT + timedelta(hours=5))[1], [])

    def test_missing_results_wait_then_show_as_unknown(self):
        results = all_home(15)
        store = one_card(results)
        self.assertEqual(self.send(store, SAT + timedelta(hours=4))[0]["jackpot_waiting"], 1)
        _, out = self.send(store, SAT + timedelta(hours=37))
        self.assertIn("15 of 17 results known", out[0])
        self.assertIn("does not count towards the card total", out[0])

    def test_unmatched_matches_do_not_hold_the_message(self):
        rows = records()
        rows[0]["matched_fixture_id"] = None
        store = Store({"a": (SAT - timedelta(days=2), rows)}, all_home())
        _, out = self.send(store, SAT + timedelta(hours=4))
        self.assertIn("16 of 17 results known", out[0])

    def test_old_cards_and_a_missing_migration_send_nothing(self):
        old = Store({"a": (SAT - timedelta(days=30), records(kickoff="2026-12-19T15:00:00Z"))}, all_home())
        self.assertEqual(self.send(old, SAT)[1], [])
        store = one_card(all_home())
        store.deployed = False
        self.assertEqual(self.send(store, SAT + timedelta(hours=4))[0]["jackpot_not_deployed"], 1)

    def test_a_failed_send_is_recorded_and_not_repeated(self):
        store = one_card(all_home())

        def boom(_):
            raise RuntimeError("telegram")

        summary = run.run_results(store, now=SAT + timedelta(hours=4), send=boom, dry_run=False,
                                  send_attempts=1, sleep=lambda s: None)
        self.assertEqual(summary["jackpot_errors"], 1)
        self.assertEqual([s for _, s in store.log], ["SENDING", "ALERTED"])
        self.assertEqual(self.send(store, SAT + timedelta(hours=5))[1], [])

    def test_quiet_tickets_only_once_the_log_is_deployed(self):
        store = one_card({})
        self.assertEqual(run.quiet_ticket_ids(store), {"ticket-a"})
        store = one_card({})
        store.deployed = False
        self.assertEqual(run.quiet_ticket_ids(store), set())
        self.assertEqual(run.quiet_ticket_ids(object()), set())


class WeeklyTests(unittest.TestCase):
    def send(self, store):
        out = []
        summary = run.run_weekly(store, now=MONDAY, send=out.append, dry_run=False, sleep=lambda s: None)
        return summary, out

    def test_reports_the_week_once(self):
        store = one_card(all_home())
        summary, out = self.send(store)
        self.assertEqual(summary["weekly_sent"], 1)
        self.assertIn("Jackpot week · 21–27 December", out[0])
        self.assertIn("Cards this week: 1 (1 complete, 0 with results missing)", out[0])
        self.assertIn("Complete cards to date: 1/10", out[0])
        self.assertIn("13 matches: one row best ", out[0])
        self.assertEqual(self.send(store)[0]["weekly_already_sent"], 1)

    def test_an_incomplete_card_has_no_scores_and_does_not_count(self):
        _, out = self.send(one_card(all_home(10)))
        self.assertIn("Cards this week: 1 (0 complete, 1 with results missing)", out[0])
        self.assertIn("Complete cards to date: 0/10", out[0])
        self.assertNotIn("N-4", out[0])

    def test_a_week_without_cards_is_quiet(self):
        self.assertEqual(self.send(Store({}, {}))[0]["weekly_quiet"], 1)


class AdapterTests(unittest.TestCase):
    def test_reads_and_log_over_rest(self):
        def call(request, timeout):
            url = request.full_url
            if "/rest/v1/intake_tickets" in url:
                return Response([{"id": "a", "received_at": "2026-12-24T10:00:00Z"}])
            if "/rest/v1/tickets" in url:
                return Response([{"id": "t1"}])
            if "/rest/v1/jackpot_messages" in url:
                return Response([], status=201)
            raise AssertionError(url)

        with patch("proracle.supabase_adapter.urlopen", call):
            s = rest_store()
            self.assertEqual(s.jackpot_reads()[0]["id"], "a")
            self.assertEqual(s.ticket_ids_for_intakes(["a"]), ["t1"])
            self.assertEqual(s.jackpot_messages(), [])
            self.assertTrue(s.record_jackpot_message("a", "SENDING"))


if __name__ == "__main__":
    unittest.main()
