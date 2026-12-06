"""Offline tests for the luck snapshot command (proracle/luck_snapshot.py)."""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from proracle import luck as lk
from proracle import luck_snapshot as ls
from proracle.rating import RATING_MODEL_NAME
from proracle.supabase_adapter import SupabaseStoreError
from proracle.ticket import Candidate

H, D, A = "HOME_WIN", "DRAW", "AWAY_WIN"


def setUpModule() -> None:
    lk.SHUFFLES = 300  # the real 10,000 shuffles are proved in test_luck.py; here the wiring is what is tested


def tearDownModule() -> None:
    lk.SHUFFLES = 10_000


def make_picks(n_a=40, n_rule=40, rule_differs=True):
    """Arm A plus rule 1 (arm B) and arm C over fixtures f0..; the rule disagrees with A on every fixture when asked."""
    picks, outcomes, probs = [], {}, {}
    for i in range(max(n_a, n_rule)):
        fid = f"f{i}"
        outcomes[fid] = H if i % 3 else D
        probs[f"p{i}"] = (0.5, 0.3, 0.2)
        if i < n_a:
            picks.append({"ticket_id": "t1", "fixture_id": fid, "arm": "A", "arm_version": "v", "pick": H, "source_prediction_id": f"p{i}"})
            picks.append({"ticket_id": "t1", "fixture_id": fid, "arm": "C", "arm_version": "c", "pick": D, "source_prediction_id": None})
        if i < n_rule:
            picks.append({"ticket_id": "t1", "fixture_id": fid, "arm": "B", "arm_version": "rule-v1", "pick": D if rule_differs else H, "source_prediction_id": None})
    return picks, outcomes, probs


class FakeStore:
    def __init__(self, picks=None, outcomes=None, probs=None, slate_rows=(), latest=None, fail_append=False):
        p, o, pr = make_picks()
        self.picks, self.outcomes, self.probs = picks if picks is not None else p, outcomes if outcomes is not None else o, probs if probs is not None else pr
        self.slate_rows = list(slate_rows)
        self.latest = latest
        self.fail_append = fail_append
        self.appended: list[tuple[str, dict]] = []

    def comparison_inputs(self):
        return {"tickets": [], "picks": self.picks, "outcomes": self.outcomes, "probabilities": self.probs}

    def slate_reads(self):
        return self.slate_rows

    def earliest_predictions_any_status(self, ids, model):
        return {i: Candidate(i, "L1", datetime(2030, 1, 1, tzinfo=timezone.utc), f"p-{i}", RATING_MODEL_NAME, 0.6, 0.2, 0.2) for i in ids}

    def current_outcomes(self, ids):
        return {i: H for i in ids}

    def latest_luck_digest(self):
        return self.latest

    def append_luck_snapshot(self, digest, payload):
        if self.fail_append:
            raise SupabaseStoreError()
        self.appended.append((digest, payload))
        self.latest = digest


class PayloadTests(unittest.TestCase):
    def test_the_payload_has_a_sentence_per_arm_one_per_rule_and_a_summary(self) -> None:
        payload = ls.gather(FakeStore())
        self.assertEqual(set(payload["arms"]), {"A", "B1", "C"})
        self.assertEqual(payload["arms"]["A"]["settled"], 40)
        self.assertTrue(payload["arms"]["A"]["line"].startswith("Model pick (A): "))
        self.assertEqual(set(payload["paired"]), {"B1", "C"})
        self.assertIn("differs from the model pick on 40", payload["paired"]["B1"])
        self.assertIn("paired checks against the model pick", payload["summary"])
        self.assertEqual(payload["version"], ls.SNAPSHOT_VERSION)

    def test_the_phrases_used_to_count_ahead_and_behind_exist_in_the_luck_wording(self) -> None:
        ahead = [lk.Row(f"f{i}", D, D, "x", None) for i in range(1)]
        rows_ahead = [lk.Row(f"f{i}", D, H, D, None) for i in range(30)]  # rule right, model pick wrong, on 30 picks
        rows_behind = [lk.Row(f"f{i}", D, H, H, None) for i in range(30)]
        self.assertIn(ls.AHEAD_PHRASE, lk.rule_line("B1", rows_ahead) or "")
        self.assertIn(ls.BEHIND_PHRASE, lk.rule_line("B1", rows_behind) or "")
        del ahead

    def test_ahead_and_behind_are_counted_in_the_summary(self) -> None:
        picks, outcomes, probs = make_picks(40, 40, rule_differs=True)
        outcomes = {k: D for k in outcomes}  # the rule's draw is always right, the model pick's home never
        payload = ls.gather(FakeStore(picks, outcomes, probs))
        self.assertIn("ahead", payload["paired"]["B1"])
        self.assertIn("2 ahead and 0 behind", payload["summary"])

    def test_no_settled_picks_gives_a_plain_summary_not_an_error(self) -> None:
        payload = ls.gather(FakeStore(picks=[], outcomes={}, probs={}))
        self.assertEqual(payload["arms"], {})
        self.assertEqual(payload["summary"], "No settled ticket picks yet.")

    def test_slate_sentences_and_counts_are_included_and_start_with_the_slate_heading(self) -> None:
        rows = [{"matched_fixture_id": f"s{i}", "home_odds": 2.0, "draw_odds": 3.4, "away_odds": 3.8} for i in range(35)]
        payload = ls.gather(FakeStore(slate_rows=rows))
        self.assertEqual((payload["slate"]["model"], payload["slate"]["market"]), (35, 35))
        self.assertEqual(payload["slate"]["lines"][0], "Luck check on slates (each fixture once):")
        self.assertEqual(payload["slate"]["line"], payload["slate"]["lines"][1])
        self.assertTrue(payload["slate"]["line"].startswith("Model pick: "))
        self.assertEqual(ls.gather(FakeStore())["slate"]["line"], "Model pick: no settled slate fixture yet.")

    def test_nothing_in_the_payload_names_a_fixture_a_price_or_a_stake(self) -> None:
        rows = [{"matched_fixture_id": f"s{i}", "home_odds": 2.0, "draw_odds": 3.4, "away_odds": 3.8} for i in range(35)]
        text = json.dumps(ls.gather(FakeStore(slate_rows=rows))).lower()
        for word in ("stake", "profit", "bankroll", "should bet", "guaranteed", "working", "dropping", "f12", "s12", "p12", "3.4"):
            self.assertNotIn(word, text)


class RunTests(unittest.TestCase):
    def test_the_first_run_writes_one_snapshot(self) -> None:
        store = FakeStore()
        counts = ls.run_snapshot(store, dry_run=False)
        self.assertEqual((counts["written"], counts["unchanged"], len(store.appended)), (1, 0, 1))
        digest, payload = store.appended[0]
        self.assertEqual(digest, ls.digest_of(payload))
        self.assertRegex(digest, r"^[0-9a-f]{64}$")

    def test_a_second_run_with_the_same_inputs_writes_nothing(self) -> None:
        store = FakeStore()
        ls.run_snapshot(store, dry_run=False)
        counts = ls.run_snapshot(store, dry_run=False)
        self.assertEqual((counts["written"], counts["unchanged"], len(store.appended)), (0, 1, 1))

    def test_new_results_write_a_new_snapshot_with_a_different_digest(self) -> None:
        store = FakeStore()
        ls.run_snapshot(store, dry_run=False)
        picks, outcomes, probs = make_picks(41, 41)
        store.picks, store.outcomes, store.probs = picks, outcomes, probs
        counts = ls.run_snapshot(store, dry_run=False)
        self.assertEqual((counts["written"], len(store.appended)), (1, 2))
        self.assertNotEqual(store.appended[0][0], store.appended[1][0])

    def test_the_digest_is_stable_for_equal_inputs_and_changes_with_any_difference(self) -> None:
        a = ls.gather(FakeStore())
        b = ls.gather(FakeStore())
        self.assertEqual(ls.digest_of(a), ls.digest_of(b))
        c = json.loads(json.dumps(a))
        c["summary"] += "!"
        self.assertNotEqual(ls.digest_of(a), ls.digest_of(c))

    def test_a_dry_run_works_the_snapshot_out_and_writes_nothing(self) -> None:
        store = FakeStore()
        counts = ls.run_snapshot(store, dry_run=True)
        self.assertEqual((counts["written"], store.appended), (0, []))
        self.assertEqual((counts["arms"], counts["rules"]), (3, 2))


ENV = {"SUPABASE_URL": "https://p.example", "SUPABASE_SERVICE_KEY": "secret-key-value"}


class MainTests(unittest.TestCase):
    def run_main(self, argv, env, store):
        out, err = io.StringIO(), io.StringIO()
        with patch("proracle.supabase_adapter.SupabaseRESTStore", lambda *a, **k: store):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = ls.main(argv, env)
        return code, out.getvalue(), err.getvalue()

    def test_a_real_run_prints_counts_only(self) -> None:
        code, out, err = self.run_main([], ENV, FakeStore())
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.strip(), "PRORACLE luck snapshot complete (real): arms=3 rules=2 slate_model=0 written=1 unchanged=0")

    def test_a_dry_run_says_so_and_writes_nothing(self) -> None:
        store = FakeStore()
        code, out, _ = self.run_main(["--dry-run"], ENV, store)
        self.assertEqual((code, store.appended), (0, []))
        self.assertIn("(dry-run)", out)

    def test_missing_settings_exit_2(self) -> None:
        code, _, err = self.run_main([], {}, FakeStore())
        self.assertEqual(code, 2)
        self.assertIn("required", err)

    def test_a_database_error_exits_3_with_the_code_only(self) -> None:
        code, _, err = self.run_main([], ENV, FakeStore(fail_append=True))
        self.assertEqual((code, err.strip()), (3, "PRORACLE luck snapshot stopped: PERSISTENCE_FAILED"))

    def test_an_unexpected_error_exits_5_with_the_type_only(self) -> None:
        class Broken(FakeStore):
            def comparison_inputs(self):
                raise RuntimeError("secret-key-value fixture name")

        code, out, err = self.run_main([], ENV, Broken())
        self.assertEqual((code, out, err.strip()), (5, "", "PRORACLE luck snapshot stopped: unexpected RuntimeError"))
        self.assertNotIn("secret", err)


if __name__ == "__main__":
    unittest.main()
