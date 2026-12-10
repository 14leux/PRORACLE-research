"""Boundary, payload and request-shape tests added after a mutation review of the long-ticket freeze."""

from __future__ import annotations

import io
import unittest
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from proracle import longticket as lt
from proracle import ticket_mode as tm
from tests import test_longticket_freeze as base
from tests.test_experiment_wiring import Transport, db_routes, store

FROZEN = base.FROZEN
LEGS = base.SYNTHETIC["26 Nov"]


def src(**kw):
    return base.make_source(LEGS, **kw)


def with_prediction(source, index, **changes):
    pid = base.pid(1, index)
    preds = dict(source.predictions)
    preds[pid] = replace(preds[pid], **changes)
    return replace(source, predictions=preds)


def with_rows(source, index, **changes):
    rows = list(source.rows)
    rows[index] = replace(rows[index], **changes)
    return replace(source, rows=tuple(rows))


def status(source):
    freeze = lt.freeze_slate(source)
    assert freeze is not None
    return freeze


class Boundaries(unittest.TestCase):
    def test_a_prediction_price_or_upload_at_the_freeze_instant_is_still_eligible(self) -> None:
        self.assertEqual(status(with_prediction(src(), 0, predicted_at=FROZEN)).status, "ELIGIBLE")
        self.assertEqual(status(with_rows(src(), 0, observed_at=FROZEN)).status, "ELIGIBLE")
        source = src()
        source = replace(source, intake=replace(source.intake, received_at=FROZEN))
        self.assertEqual(status(source).status, "ELIGIBLE")

    def test_one_microsecond_later_is_ineligible(self) -> None:
        late = timedelta(microseconds=1)
        self.assertEqual(status(with_prediction(src(), 0, predicted_at=FROZEN + late)).status, "INELIGIBLE")
        self.assertEqual(status(with_rows(src(), 0, observed_at=FROZEN + late)).status, "INELIGIBLE")
        source = src()
        self.assertEqual(status(replace(source, intake=replace(source.intake, received_at=FROZEN + late))).status, "INELIGIBLE")

    def test_exactly_twenty_rows_at_the_cutoff_instant_is_eligible_and_just_before_is_not(self) -> None:
        legs = (LEGS * 4)[:20]
        for delta, expected in ((timedelta(0), "ELIGIBLE"), (-timedelta(microseconds=1), "INELIGIBLE")):
            source = base.make_source(legs, received_at=lt.CUTOFF_COMMIT_AT + delta, frozen_at=lt.CUTOFF_COMMIT_AT + delta + timedelta(hours=1))
            self.assertEqual(status(source).status, expected, delta)

    def test_a_kickoff_equal_to_the_freeze_is_ineligible_for_each_of_the_four_sources(self) -> None:
        source = src()
        a = list(source.arm_a)
        a[0] = replace(a[0], kickoff_at=FROZEN)
        self.assertEqual(status(replace(source, arm_a=tuple(a))).status, "INELIGIBLE")
        self.assertEqual(status(with_prediction(src(), 0, kickoff_at=FROZEN)).status, "INELIGIBLE")
        self.assertEqual(status(with_rows(src(), 0, printed_kickoff=FROZEN)).status, "INELIGIBLE")
        kicks = dict(src().fixture_kickoffs)
        kicks[base.fid(1, 0)] = FROZEN
        self.assertEqual(status(replace(src(), fixture_kickoffs=kicks)).status, "INELIGIBLE")

    def test_a_missing_fixture_kickoff_is_ineligible(self) -> None:
        kicks = dict(src().fixture_kickoffs)
        del kicks[base.fid(1, 0)]
        freeze = status(replace(src(), fixture_kickoffs=kicks))
        self.assertEqual(freeze.legs[0].status, lt.LEG_NOT_AFTER_FREEZE)

    def test_the_first_failing_check_names_the_reason(self) -> None:
        source = with_prediction(src(), 0, predicted_at=FROZEN + timedelta(hours=1))
        kicks = dict(source.fixture_kickoffs)
        kicks[base.fid(1, 1)] = FROZEN - timedelta(hours=1)
        reason = status(replace(source, fixture_kickoffs=kicks)).reason or ""
        self.assertTrue(reason.startswith("leg 2:"), reason)

    def test_more_stored_rows_than_rows_read_is_ineligible(self) -> None:
        freeze = status(base.make_source(base.SYNTHETIC["28 Nov"], slate=3, rows_read=12))
        self.assertEqual(freeze.status, "INELIGIBLE")
        self.assertTrue((freeze.reason or "").startswith("incomplete coverage"), freeze.reason)


class LegRules(unittest.TestCase):
    def test_a_prediction_that_belongs_to_another_fixture_is_not_used(self) -> None:
        source = with_prediction(src(), 0, fixture_id=base.fid(1, 5))
        self.assertEqual(status(source).legs[0].status, lt.LEG_NO_PREDICTION)

    def test_a_tie_for_the_largest_probability_does_not_make_a_pick_mismatch(self) -> None:
        source = with_prediction(src(), 0, home=0.4, draw=0.4, away=0.2)
        a = list(source.arm_a)
        a[0] = replace(a[0], pick="HOME_WIN")
        self.assertEqual(status(replace(source, arm_a=tuple(a))).legs[0].status, lt.LEG_OK)

    def test_a_second_copy_of_an_unusable_fixture_is_a_duplicate(self) -> None:
        source = base.make_source(LEGS, ids=[base.fid(1, 0)] * len(LEGS))
        a = tuple(x for x in source.arm_a if False)
        source = replace(source, arm_a=a)
        legs = status(source).legs
        self.assertEqual(legs[0].status, lt.LEG_NO_ARM_A)
        self.assertEqual(legs[1].status, lt.LEG_DUPLICATE)

    def test_eligible_count_can_exceed_the_three_changes(self) -> None:
        freeze = status(src())
        draws = next(e for e in freeze.entries if e.name == "DRAWS")
        self.assertGreater(draws.eligible_count, 3)
        self.assertEqual(draws.changes_made, 3)


class Payload(unittest.TestCase):
    def test_the_slate_block_carries_the_computed_keys_and_counts(self) -> None:
        source = src()
        freeze = status(source)
        slate = lt.to_payload(freeze)["p_slate"]
        self.assertEqual(slate["dedup_key"], freeze.dedup_key)
        self.assertEqual(slate["alias_key"], freeze.alias_key)
        self.assertNotEqual(slate["dedup_key"], slate["alias_key"])
        self.assertEqual(slate["normaliser_version"], lt.NORMALISER_VERSION)
        self.assertEqual(slate["rejected_count"], 0)
        self.assertEqual(slate["original_count"], len(LEGS))

    def test_the_keys_do_not_depend_on_row_order_or_positions(self) -> None:
        source = src()
        flipped = replace(source, rows=tuple(reversed(source.rows)))
        self.assertEqual(status(flipped).dedup_key, status(source).dedup_key)
        self.assertEqual(status(flipped).alias_key, status(source).alias_key)
        self.assertIn(";", status(source).dedup_key)
        self.assertEqual(status(source).dedup_key, ";".join(sorted(status(source).dedup_key.split(";"))))
        self.assertEqual(status(source).alias_key, ";".join(sorted(status(source).alias_key.split(";"))))

    def test_pick_fields_are_copied_from_the_right_source(self) -> None:
        freeze = status(src())
        payload = lt.to_payload(freeze)
        picks = {(p["entry"], p["position"]): p for p in payload["p_picks"]}
        legs = {leg["position"]: leg for leg in payload["p_legs"]}
        for (entry, position), pick in picks.items():
            row = src().rows[position - 1]
            expected = (None, None, None) if row.odds is None else tuple(row.odds)
            self.assertEqual((pick["home_odds"], pick["draw_odds"], pick["away_odds"]), expected)
            self.assertIsNotNone(pick["odds_received_at"])
        kick = {leg["fixture_kickoff_at"] for leg in payload["p_legs"]}
        self.assertEqual(len(kick), 1)
        self.assertTrue(any(p["home_odds"] is not None for p in picks.values()))
        self.assertEqual(next(iter({leg["prediction_kickoff_at"] for leg in payload["p_legs"]})), next(iter(kick)))

    def test_rank_input_keeps_full_precision(self) -> None:
        source = with_prediction(src(), 0, draw=0.123456789012)
        picks = lt.to_payload(status(source))["p_picks"]
        values = [p["rank_input"] for p in picks if p["entry"] == "DRAWS" and p["position"] == 1]
        self.assertTrue(values and abs(values[0] - 0.123456789012) < 1e-9)


class RequestShape(unittest.TestCase):
    def test_every_read_is_filtered_to_this_ticket_and_the_a_arm(self) -> None:
        source = src()
        net = Transport(db_routes(source))
        with patch("proracle.supabase_adapter.urlopen", net):
            lt.run_experiment_freeze(store(), source.ticket.intake_id)
        urls = [r.full_url for r in net.requests]
        arm = [u for u in urls if "/ticket_arm_picks" in u]
        self.assertTrue(arm and all("arm=eq.A" in u and source.ticket.ticket_id in u for u in arm), arm)
        for table in ("tickets", "intake_ticket_rows"):
            hits = [u for u in urls if f"/rest/v1/{table}" in u]
            self.assertTrue(hits and all(source.ticket.intake_id in u for u in hits), (table, hits))

    def test_one_missing_price_makes_only_that_leg_unpriced(self) -> None:
        source = src()
        routes = db_routes(source)
        routes["/rest/v1/intake_ticket_rows"] = [
            dict(r, draw_odds=None) if r["position"] == 1 else r for r in routes["/rest/v1/intake_ticket_rows"]
        ]
        with patch("proracle.supabase_adapter.urlopen", Transport(routes)):
            st = store()
            read = st.experiment_source(st.experiment_ticket(source.ticket.intake_id))
        self.assertIsNone(read.rows[0].odds)
        self.assertIsNotNone(read.rows[1].odds)


class NoLeak(unittest.TestCase):
    def test_the_experiment_error_line_never_carries_the_exception_text(self) -> None:
        class Boom:
            experiment_freeze = True

        secret = "https://secret.example/rest?key=SECRET"
        summary: dict = {}
        err = io.StringIO()
        with patch.object(tm, "run_experiment_freeze", side_effect=RuntimeError(secret)), patch("sys.stderr", err):
            tm._freeze_experiment(Boom(), "i", summary)
        self.assertEqual(summary.get("experiment_errors"), 1)
        self.assertNotIn("SECRET", err.getvalue())
        self.assertIn("RuntimeError", err.getvalue())


if __name__ == "__main__":
    unittest.main()
