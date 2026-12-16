"""Gap-closing tests for Goal 4, written from the mutation reviewer's survivors. Synthetic data only."""

from __future__ import annotations

import contextlib
import io
import json
import re
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import unquote

from proracle import longticket_review as lr
from proracle import longticket_score as ls
from proracle import review as legacy_review
from proracle.supabase_adapter import StoredDataInconsistent, SupabaseStoreError
from tests import test_longticket_review as rv
from tests import test_longticket_score as sc

FX = [f"00000000-0000-4000-8000-{i:012d}" for i in range(1, 13)]


def url_of(net, needle):
    return [unquote(r.full_url) for r in net.requests if needle in r.full_url]


class AdapterQueries(unittest.TestCase):
    def test_slate_list_filters_eligible_and_orders_revisions(self) -> None:
        net = rv.Net({"experiment_slates": [], "experiment_settlements": [], "experiment_slate_messages": []})
        with patch("proracle.supabase_adapter.urlopen", net):
            rv.store().experiment_slates_to_settle()
        self.assertIn("eligibility_status=eq.ELIGIBLE", url_of(net, "/experiment_slates")[0])
        self.assertIn("order=slate_id.asc,revision.asc", url_of(net, "/experiment_settlements")[0])

    def test_a_server_error_is_not_reported_as_not_deployed(self) -> None:
        class Down(rv.Net):
            def __call__(self, request, timeout):
                raise rv.HTTPError(request.full_url, 500, "x", {}, io.BytesIO(b"{}"))

        with patch("proracle.supabase_adapter.urlopen", Down({})):
            with self.assertRaises(SupabaseStoreError):
                rv.store().experiment_slates_to_settle()

    def test_latest_settlement_id_asks_for_the_newest_revision(self) -> None:
        net = rv.Net({"experiment_settlements": [{"id": "x"}]})
        with patch("proracle.supabase_adapter.urlopen", net):
            self.assertEqual(rv.store().experiment_latest_settlement_id("s1"), "x")
        q = url_of(net, "/experiment_settlements")[0]
        self.assertIn("order=revision.desc", q)
        self.assertIn("limit=1", q)

    def test_the_claim_body_names_slate_and_settlement(self) -> None:
        net = rv.Net({}, post={"experiment_slate_messages": None})
        with patch("proracle.supabase_adapter.urlopen", net):
            rv.store().claim_experiment_message("s1", "set1")
        self.assertEqual(json.loads(net.requests[0].data), {"slate_id": "s1", "settlement_id": "set1"})

    def test_only_a_missing_function_means_not_deployed(self) -> None:
        with patch("proracle.supabase_adapter.urlopen", rv.Net({}, rpc={"write_experiment_settlement": (404, "OTHER")})):
            with self.assertRaises(SupabaseStoreError):
                rv.store().write_experiment_settlement({})

    def test_leg_results_select_the_kickoff_join_and_carry_the_kickoff(self) -> None:
        rows = [rv.result_row("00000000-0000-4000-8000-0000000000c1", FX[0])]
        fixtures = [{"id": FX[0], "kickoff_at": "2030-01-01T14:00:00Z"}]
        net = rv.Net({"results": rows, "fixtures": fixtures})
        with patch("proracle.supabase_adapter.urlopen", net):
            out = rv.store(page=500).experiment_leg_results([FX[0]])
        self.assertIn("results_fixture_id_fkey(kickoff_at)", url_of(net, "/results")[0])
        self.assertEqual(out[FX[0]].kickoff_at, datetime(2030, 1, 1, 14, tzinfo=timezone.utc))

    def test_a_final_without_a_usable_outcome_is_not_settled(self) -> None:
        rows = [rv.result_row("00000000-0000-4000-8000-0000000000c2", FX[0], outcome=None)]
        with patch("proracle.supabase_adapter.urlopen", rv.Net({"results": rows, "fixtures": []})):
            out = rv.store(page=500).experiment_leg_results([FX[0]])
        self.assertEqual(out[FX[0]].kind, "NONFINAL")

    def test_a_forked_chain_stops_instead_of_dropping_the_leg(self) -> None:
        a, b, c = (f"00000000-0000-4000-8000-0000000000d{i}" for i in (1, 2, 3))
        rows = [rv.result_row(a, FX[0]), rv.result_row(b, FX[0], supersedes=a), rv.result_row(c, FX[0], supersedes=a)]
        with patch("proracle.supabase_adapter.urlopen", rv.Net({"results": rows, "fixtures": []})):
            with self.assertRaises(StoredDataInconsistent):
                rv.store(page=500).experiment_leg_results([FX[0]])

    def _scoring_net(self, slate, *, kickoffs=None, drop_entry=None, short=False):
        kickoffs = kickoffs or {}
        t = {
            "experiment_slate_legs": [
                {"position": p.position, "fixture_id": p.fixture_id,
                 "printed_kickoff_at": kickoffs.get(p.position, "2030-01-01T14:00:00Z")} for p in slate.original.picks],
            "experiment_entries": [e for e in ({"id": "e1", "entry": "DRAWS", "changes_made": sum(p.changed for p in slate.draws.picks)},
                                               {"id": "e2", "entry": "UNDERDOGS", "changes_made": sum(p.changed for p in slate.underdogs.picks)})
                                   if e["entry"] != drop_entry],
            "experiment_entry_picks": [],
        }

        class Picks(rv.Net):
            def __call__(self, request, timeout):
                if "/experiment_entry_picks" in request.full_url:
                    side = slate.draws if "entry_id=eq.e1" in request.full_url else slate.underdogs
                    ps = side.picks[:-1] if (short and "entry_id=eq.e2" in request.full_url) else side.picks
                    self.tables["experiment_entry_picks"] = [
                        {"position": p.position, "fixture_id": p.fixture_id, "pick": p.pick, "a_pick": p.a_pick, "changed": p.changed,
                         "in_eligible_set": p.in_eligible_set, "underdog_side": p.underdog_side} for p in ps]
                return super().__call__(request, timeout)

        return Picks(t)

    def test_scoring_input_round_trips_the_stored_slate_and_uses_the_latest_kickoff(self) -> None:
        slate, _ = rv.frozen_slate()
        kicks = {p.position: f"2030-01-01T{10 + (p.position % 5):02d}:00:00Z" for p in slate.original.picks}
        with patch("proracle.supabase_adapter.urlopen", self._scoring_net(slate, kickoffs=kicks)):
            got, last = rv.store(page=500).experiment_scoring_input("s1")
        self.assertEqual(last, datetime(2030, 1, 1, 14, tzinfo=timezone.utc))
        for name in ("draws", "underdogs"):
            self.assertEqual(getattr(got, name).changes_made, getattr(slate, name).changes_made)
            self.assertEqual([(p.pick, p.a_pick, p.changed, p.in_eligible_set, p.underdog_side) for p in getattr(got, name).picks],
                             [(p.pick, p.a_pick, p.changed, p.in_eligible_set, p.underdog_side) for p in getattr(slate, name).picks])

    def test_a_missing_entry_or_a_short_entry_is_inconsistent_data(self) -> None:
        slate, _ = rv.frozen_slate()
        for kw in ({"drop_entry": "UNDERDOGS"}, {"short": True}):
            with patch("proracle.supabase_adapter.urlopen", self._scoring_net(slate, **kw)):
                with self.assertRaises(StoredDataInconsistent):
                    rv.store(page=500).experiment_scoring_input("s1")

    def test_a_missing_printed_kickoff_is_inconsistent_data(self) -> None:
        slate, _ = rv.frozen_slate()
        net = self._scoring_net(slate)
        net.tables["experiment_slate_legs"][0]["printed_kickoff_at"] = None
        with patch("proracle.supabase_adapter.urlopen", net):
            with self.assertRaises(StoredDataInconsistent):
                rv.store(page=500).experiment_scoring_input("s1")


class ReviewFlow(unittest.TestCase):
    def setUp(self) -> None:
        self.slate, self.outcomes = rv.frozen_slate()
        self.store = rv.FakeStore(self.slate, self.outcomes)

    def test_the_scoring_input_is_read_for_the_slate_id(self) -> None:
        seen = []

        class Spy(rv.FakeStore):
            def experiment_scoring_input(self, slate_id):
                seen.append(slate_id)
                return super().experiment_scoring_input(slate_id)

        rv.run(Spy(self.slate, self.outcomes), rv.Sender())
        self.assertEqual(seen, ["s1"])

    def test_a_kickoff_moved_to_the_freeze_excludes_with_the_reason_recorded(self) -> None:
        class Moved(rv.FakeStore):
            def experiment_leg_results(self, ids):
                out = super().experiment_leg_results(ids)
                f = next(iter(out))
                out[f] = ls.LegResult(f, "FINAL", self.outcomes[f], "rz", rv.NOW - timedelta(hours=4), rv.FROZEN, "FINAL")
                return out

        store = Moved(self.slate, self.outcomes)
        sender = rv.Sender()
        self.assertEqual(rv.run(store, sender)["experiment_excluded"], 1)
        self.assertEqual(store.latest[-1]["status"], "EXCLUDED")
        self.assertIn("kickoff moved", store.latest[-1]["reason"])

    def test_not_deployed_on_write_stops_before_any_claim_or_send(self) -> None:
        class NoFn(rv.FakeStore):
            def write_experiment_settlement(self, payload):
                return None

        store, sender = NoFn(self.slate, self.outcomes), rv.Sender()
        out = rv.run(store, sender)
        self.assertEqual((out["experiment_not_deployed"], sender.sent, store.calls), (1, [], []))

    def test_a_missing_settlement_id_stops_before_the_claim(self) -> None:
        class NoId(rv.FakeStore):
            def experiment_latest_settlement_id(self, slate_id):
                return None

        store = NoId(self.slate, self.outcomes)
        with self.assertRaises(lr.ExperimentReviewError):
            rv.run(store, rv.Sender())
        self.assertNotIn("claim", store.calls)

    def test_an_existing_revision_is_not_counted_and_a_first_settlement_is_not_a_correction(self) -> None:
        out = rv.run(self.store, rv.Sender())
        self.assertEqual(out["experiment_corrections"], 0)

        class Exists(rv.FakeStore):
            def write_experiment_settlement(self, payload):
                return "EXISTS"

            def experiment_latest_settlement_id(self, slate_id):
                return "x"

        self.assertEqual(rv.run(Exists(self.slate, self.outcomes), rv.Sender())["experiment_revisions_written"], 0)

    def test_a_resettle_after_pending_is_not_a_correction(self) -> None:
        sender = rv.Sender()
        rv.run(self.store, sender)
        self.store.final[list(self.outcomes)[0]] = False
        rv.run(self.store, sender)
        self.store.final[list(self.outcomes)[0]] = True
        self.store.version = 2
        self.assertEqual(rv.run(self.store, sender)["experiment_corrections"], 0)

    def test_no_pending_write_before_anything_was_settled(self) -> None:
        self.store.final[list(self.outcomes)[0]] = False
        rv.run(self.store, rv.Sender())
        self.assertNotIn("write:PENDING", self.store.calls)

    def test_a_quarantined_leg_is_counted_and_keeps_the_slate_pending(self) -> None:
        class Q(rv.FakeStore):
            def experiment_leg_results(self, ids):
                out = super().experiment_leg_results(ids)
                f = next(iter(out))
                out[f] = ls.LegResult(f, "QUARANTINED", kickoff_at=rv.LAST_KICKOFF)
                return out

        out = rv.run(Q(self.slate, self.outcomes), rv.Sender())
        self.assertEqual((out["experiment_quarantined_legs"], out["experiment_pending"]), (1, 1))

    def test_one_failed_send_attempt_is_retried(self) -> None:
        sender = rv.Sender(fail_times=1)
        out = rv.run(self.store, sender)
        self.assertEqual((out["experiment_messages_sent"], len(sender.sent)), (1, 1))

    def test_the_message_is_dated_by_the_last_kickoff_not_the_run_time(self) -> None:
        sender = rv.Sender()
        lr.run_experiment_review(self.store, now=rv.NOW + timedelta(days=3), send=sender, dry_run=False, sleep=lambda _s: None)
        self.assertTrue(sender.sent[0].startswith(ls._date(rv.LAST_KICKOFF)))

    def test_an_exclusion_after_a_pending_stretch_is_recorded(self) -> None:
        sender = rv.Sender()
        rv.run(self.store, sender)
        self.store.final[list(self.outcomes)[0]] = False
        rv.run(self.store, sender)
        late = rv.LAST_KICKOFF + timedelta(days=14, seconds=1)
        lr.run_experiment_review(self.store, now=late, send=sender, dry_run=False, sleep=lambda _s: None)
        self.assertEqual(self.store.latest[-1]["status"], "EXCLUDED")
        self.assertTrue(self.store.latest[-1]["reason"])

    def test_a_dry_run_does_not_show_a_message_that_was_already_claimed(self) -> None:
        rv.run(self.store, rv.Sender())
        shown: list[str] = []
        rv.run(self.store, None, dry=True, show=shown.append)
        self.assertEqual(shown, [])

    def test_no_second_claim_is_tried_once_claimed(self) -> None:
        rv.run(self.store, rv.Sender())
        self.store.calls.clear()
        rv.run(self.store, rv.Sender())
        self.assertNotIn("claim", self.store.calls)

    def test_the_default_limit_is_three_messages_a_run(self) -> None:
        self.assertEqual(lr.MAX_MESSAGES_PER_RUN, 3)

        class Four(rv.FakeStore):
            def experiment_slates_to_settle(self):
                one = super().experiment_slates_to_settle()[0]
                return [{**one, "id": f"s{i}"} for i in range(4)]

            def claim_experiment_message(self, slate_id, settlement_id):
                self.calls.append("claim")
                return True

        out = rv.run(Four(self.slate, self.outcomes), rv.Sender())
        self.assertEqual((out["experiment_messages_sent"], out["experiment_left_for_next_run"]), (3, 1))

    def test_the_payload_for_a_qualifying_slate_carries_the_right_flags_and_exact_fields(self) -> None:
        slate, outcomes = rv.frozen_slate("26 Nov", 2) if "26 Nov" in rv.base.SYNTHETIC else (None, None)
        if slate is None:
            self.skipTest("no 26 Nov fixture")
        store = rv.FakeStore(slate, outcomes)
        rv.run(store, rv.Sender())
        p = store.latest[0]
        score = ls.score_slate(slate, outcomes)
        self.assertEqual((p["informative"], p["portfolio_qualified"]), (bool(score.informative), bool(score.portfolio_qualified)))
        self.assertTrue(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", p["settled_at"]))
        first = next(iter(p["results"]))
        self.assertEqual(p["results"][first], {"outcome": outcomes[first], "result_id": f"r1-{first[-3:]}"})


class Hook(unittest.TestCase):
    def test_the_message_text_is_not_printed_without_show_text(self) -> None:
        import argparse

        slate, outcomes = rv.frozen_slate()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            legacy_review._experiment_step(rv.FakeStore(slate, outcomes), lambda t: None, argparse.Namespace(dry_run=True, show_text=False), "dry-run")
        self.assertNotIn("fixtures ·", out.getvalue())
        self.assertIn("complete (dry-run)", out.getvalue())

    def test_main_returns_the_experiment_exit_code(self) -> None:
        env = {"SUPABASE_URL": "https://example.invalid", "SUPABASE_SERVICE_KEY": "test"}
        with patch("proracle.supabase_adapter.SupabaseRESTStore", return_value=object()), \
             patch.object(legacy_review, "run_review", return_value={}), \
             patch.object(legacy_review, "_experiment_step", return_value=4) as experiment, \
             patch.object(legacy_review, "_market_step", return_value=0) as market:
            self.assertEqual(legacy_review.main(["--dry-run"], env), 4)
        experiment.assert_called_once()
        market.assert_called_once()



class ScoreGaps(unittest.TestCase):
    A = ["HOME_WIN"] * 10  # T = 6

    def test_a_slate_is_out_only_when_every_entry_is_out(self) -> None:
        res = {sc.fx(i): "DRAW" for i in range(3)} | {sc.fx(3): "HOME_WIN"} | {sc.fx(i): "AWAY_WIN" for i in range(4, 8)}
        s = ls.score_slate(sc.slate_from(self.A, draws_changes={0, 1, 2}), res)
        self.assertEqual((s.hits["DRAWS"], s.hits["ORIGINAL"], s.state), (4, 1, "ALIVE"))

    def test_partial_states_have_no_needs_unless_alive_and_no_negative_shortfall(self) -> None:
        six = {sc.fx(i): "HOME_WIN" for i in range(6)}
        s = ls.score_slate(sc.slate_from(self.A), six)
        self.assertEqual((s.state, s.needs, s.shortfall), ("SECURED", None, 0))
        gone = {sc.fx(i): "AWAY_WIN" for i in range(8)}
        s = ls.score_slate(sc.slate_from(self.A), gone)
        self.assertEqual((s.state, s.needs), ("OUT", None))

    def test_when_the_original_qualifies_nobody_gets_credit_and_nothing_is_needed(self) -> None:
        s = ls.score_slate(sc.slate_from(self.A), sc.results_for(self.A, set(range(2))))
        self.assertEqual(s.state, "FINAL")
        self.assertFalse(s.extra_qualification)
        self.assertTrue(all(v == 0 for v in s.credit.values()))
        self.assertIsNone(s.needed_by_original)
        self.assertNotIn("original needed", ls.slate_message(s, rv.NOW))

    def test_three_missing_changes_are_within_the_design_four_are_not(self) -> None:
        three = ls.score_slate(sc.slate_from(self.A), sc.results_for(self.A, set(range(7))))  # A hits 3, needs 3
        self.assertEqual((three.needed_by_original, three.ceiling_unreachable), (3, False))
        self.assertTrue(ls.slate_message(three, rv.NOW).rstrip().endswith("3 correct changes to qualify.")
                        or "3 correct changes to qualify." in ls.slate_message(three, rv.NOW))
        four = ls.score_slate(sc.slate_from(self.A), sc.results_for(self.A, set(range(8))))
        self.assertEqual((four.needed_by_original, four.ceiling_unreachable), (4, True))

    def test_blind_luck_uses_the_original_ticket(self) -> None:
        s = ls.score_slate(sc.slate_from(self.A), sc.results_for(self.A, set(range(7))))
        self.assertEqual(s.blind_p, ls.blind_luck_probability(10, s.hits["ORIGINAL"]))

    def test_a_message_is_only_for_a_final_score(self) -> None:
        alive = ls.score_slate(sc.slate_from(self.A), {sc.fx(0): "HOME_WIN"})
        with self.assertRaises(ValueError):
            ls.slate_message(alive, rv.NOW)

    def test_change_sentences(self) -> None:
        f = ls._changes_sentence
        self.assertEqual(f("draw", 1, (1, 0, 0)), "The draw change helped.")
        self.assertEqual(f("draw", 2, (2, 0, 0)), "All 2 draw changes helped.")
        self.assertEqual(f("draw", 2, (1, 1, 0)), "Draw changes: 1 helped, 1 hurt.")
        self.assertEqual(f("underdog", 3, (1, 0, 2)), "Underdog changes: 1 helped, 0 hurt, 2 no effect.")
        self.assertIsNone(f("draw", 0, (0, 0, 0)))

    def test_abandoned_is_not_permanent_but_lowercase_cancelled_is(self) -> None:
        d = sc.Settlement().decide
        base = [sc.leg(i) for i in range(9)]
        self.assertEqual(d(base + [sc.leg(9, kind="NONFINAL", status="ABANDONED", outcome=None, result_id="rx")]).status, "PENDING")
        self.assertEqual(d(base + [sc.leg(9, kind="NONFINAL", status="cancelled", outcome=None, result_id="rx")]).status, "EXCLUDED")
        both = base + [sc.leg(9, kind="NONFINAL", status="CANCELLED", outcome=None, result_id="rx", kickoff_at=sc.FROZEN)]
        self.assertIn("kickoff moved", d(both).reason)


class MigrationPins(unittest.TestCase):
    M = rv.MigrationContract.MIGRATION

    def test_key_rules_are_in_the_function_text(self) -> None:
        for needle in (
            "v_t := v_n - 4", "v_t - v_a <= 3", "pg_advisory_xact_lock", "unique (slate_id, revision)",
            "slate_id uuid primary key references proracle.experiment_slates", "<> 'ELIGIBLE'",
            "return 'EXISTS';  -- an excluded", "revoke all privileges on table", "notify pgrst",
        ):
            self.assertIn(needle, self.M)


if __name__ == "__main__":
    unittest.main()
