import argparse
from datetime import datetime, timezone
import unittest
from unittest.mock import patch

from proracle.ticket_mode import _freeze_partial, run_ticket_mode
from proracle.review import _partial_step, market_ticket_ids, MarketLookupError

NOW = datetime.now(timezone.utc)

class Store:
    def partial_source(self, _): pass
    def market_portfolios(self): return [{"ticket_id": "full"}]
    def partial_market_portfolios(self): return [{"ticket_id": "subset"}]
    def partial_market_ticket_ids(self): return {"subset"}

class PartialWiringTests(unittest.TestCase):
    def test_only_cohort_conflict_maps_to_other_cohort(self):
        from proracle.supabase_adapter import SupabaseRESTStore, SupabaseStoreError
        from unittest.mock import Mock
        store = object.__new__(SupabaseRESTStore)
        for method in (store.write_partial_market_portfolio, store.write_market_portfolio):
            store._rpc = Mock(side_effect=SupabaseStoreError(http_status=400, db_code="P7501"))
            self.assertEqual(method({}), "OTHER_COHORT")
            store._rpc = Mock(side_effect=SupabaseStoreError(http_status=409, db_code="23505"))
            with self.assertRaises(SupabaseStoreError):
                method({})

    def test_ineligible_full_card_runs_partial_with_same_clock(self):
        state = {"market_ineligible": 1}
        with patch("proracle.partial_freeze.run_partial_freeze", return_value={"partial_created": 1}) as run:
            _freeze_partial(Store(), "id", state, NOW)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[2], NOW)
        self.assertEqual(state["partial_created"], 1)

    def test_full_card_or_unknown_does_not_duplicate(self):
        with patch("proracle.partial_freeze.run_partial_freeze") as run:
            _freeze_partial(Store(), "id", {"market_created": 1}, NOW)
            _freeze_partial(Store(), "id", {"market_errors": 1}, NOW)
        run.assert_not_called()

    def test_complete_card_declined_for_quota_or_repeat_never_enters_the_partial_cohort(self):
        for status in ("market_full", "market_repeat"):
            with self.subTest(status=status), patch("proracle.partial_freeze.run_partial_freeze") as run:
                _freeze_partial(Store(), "id", {status: 1}, NOW)
                run.assert_not_called()

    def test_retry_reports_the_stored_portfolio_instead_of_a_false_not_started(self):
        from proracle.partial_freeze import run_partial_freeze
        class S:
            def market_config(self): return {"id": "c", "rules": {"D": 3}}
            def has_partial_portfolio(self, i): return True
            def partial_source(self, *a): raise AssertionError("must not be read once a portfolio exists")
        out = []
        self.assertEqual(run_partial_freeze(S(), "12345678-aaaa", NOW, out.append), {"partial_exists": 1})
        self.assertIn("already has a frozen", out[0])
        self.assertNotIn("not started", out[0])

    def test_study_off_is_silent(self):
        from proracle.partial_freeze import run_partial_freeze
        class S:
            def market_config(self): return None
        out = []
        self.assertEqual(run_partial_freeze(S(), "i", NOW, out.append), {"partial_off": 1})
        self.assertEqual(out, [])

    def test_known_market_statuses_try_partial_but_unknown_failure_does_not(self):
        for status in ("market_ineligible", "market_late", "market_off", "market_not_deployed"):
            with self.subTest(status=status), patch("proracle.partial_freeze.run_partial_freeze", return_value={"partial_off": 1}) as run:
                _freeze_partial(Store(), "id", {status: 1}, NOW)
                run.assert_called_once()
        messages = []
        with patch("proracle.partial_freeze.run_partial_freeze") as run:
            _freeze_partial(Store(), "id", {"market_errors": 1}, NOW, messages.append)
        run.assert_not_called()
        self.assertIn("could not be verified", messages[0])

    def test_old_experiment_skips_cards_over_20_before_write(self):
        from types import SimpleNamespace
        from proracle.longticket import run_experiment_freeze
        class Legacy:
            def experiment_ticket(self, _): return SimpleNamespace(frozen_at=NOW)
            def experiment_switch_rows(self): return [{"effective_at": "2000-01-01T00:00:00Z", "state": "ON"}]
            def experiment_source(self, _): return SimpleNamespace(intake=SimpleNamespace(rows_read=30))
            def write_experiment(self, _): raise AssertionError("must not write 30 rows into 20-position schema")
        with patch("proracle.longticket.switch_state_at", return_value="ON"):
            result = run_experiment_freeze(Legacy(), "id")
        self.assertEqual(result["experiment_excluded"], 1)
        self.assertEqual(result["experiment_written"], 0)

    def test_partial_failure_reported_and_counted(self):
        state = {"market_ineligible": 1}
        messages = []
        with patch("proracle.partial_freeze.run_partial_freeze", side_effect=RuntimeError("private")):
            _freeze_partial(Store(), "id", state, NOW, messages.append)
        self.assertEqual(state["partial_errors"], 1)
        self.assertNotIn("private", messages[0])

    def test_partial_membership_replaces_legacy_message(self):
        self.assertEqual(market_ticket_ids(Store()), {"full", "subset"})
        class Broken(Store):
            def partial_market_ticket_ids(self): raise RuntimeError("failed")
        with self.assertRaises(MarketLookupError):
            market_ticket_ids(Broken())

    def test_partial_source_uses_matched_intake_without_a_rating_ticket(self):
        from proracle.supabase_adapter import SupabaseRESTStore
        from unittest.mock import Mock
        store = object.__new__(SupabaseRESTStore)
        store._request = Mock(return_value=([{"rows_read": 1, "received_at": "2030-01-01T00:00:00Z", "kind": "TICKET"}], None))
        uid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        def rows(name, query):
            if name == "intake_ticket_rows":
                return [{"source_position": 1, "home_team": "A", "away_team": "B", "matched_fixture_id": uid,
                         "home_odds": 2, "draw_odds": 3, "away_odds": 4,
                         "observed_at": "2030-01-01T00:00:01Z", "kickoff_at": "2030-01-02T00:00:00Z"}]
            if name == "intake_rejected_rows": return []
            if name == "fixtures": return [{"id": uid, "kickoff_at": "2030-01-02T00:00:00Z"}]
            raise AssertionError("rating ticket lookup is not allowed")
        store._fetch_all = Mock(side_effect=rows)
        capture = datetime(2030, 1, 1, 0, 2, tzinfo=timezone.utc)
        source = store.partial_source("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", capture)
        self.assertEqual(source.frozen_fixtures[0].fixture_id, uid)
        self.assertEqual(source.frozen_at, capture)

    def test_slate_is_not_treated_as_partial_ticket(self):
        from proracle.supabase_adapter import SupabaseRESTStore
        from unittest.mock import Mock
        store = object.__new__(SupabaseRESTStore)
        store._request = Mock(return_value=([{"rows_read": 30, "received_at": "2030-01-01T00:00:00Z", "kind": "SLATE"}], None))
        store._fetch_all = Mock(side_effect=AssertionError("slate rows must not be queried"))
        self.assertIsNone(store.partial_source("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", NOW))
        store._fetch_all.assert_not_called()

    def test_partial_capture_precedes_model_failure_for_incomplete_card(self):
        from types import SimpleNamespace
        rows = [SimpleNamespace(fixture_id=str(i), prices=(2, 3, 4), printed_kickoff=NOW) for i in range(17)]
        rows.extend(SimpleNamespace(fixture_id=None, prices=None, printed_kickoff=None) for _ in range(13))
        class BrokenModel(Store):
            def partial_source(self, *args): return SimpleNamespace(rows=rows, original_count=30)
            def screenshot_ticket_exists(self, _): raise RuntimeError("model private error")
        messages = []
        with patch("proracle.partial_freeze.run_partial_freeze", return_value={"partial_created": 1}) as capture:
            result = run_ticket_mode(BrokenModel(), "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", NOW, messages.append)
        self.assertEqual(capture.call_count, 1)
        self.assertEqual(result["partial_created"], 1)
        self.assertEqual(result["rating_errors"], 1)
        self.assertTrue(any("saved" in msg for msg in messages))

    def test_full_card_v1_success_does_not_capture_partial(self):
        from types import SimpleNamespace
        rows = [SimpleNamespace(fixture_id=str(i), prices=(2, 3, 4), printed_kickoff=NOW) for i in range(17)]
        class Full(Store):
            def partial_source(self, *args): return SimpleNamespace(rows=rows, original_count=17)
        with patch("proracle.ticket_mode._run_ticket_mode_inner", return_value={"market_created": 1}), \
             patch("proracle.partial_freeze.run_partial_freeze") as capture:
            result = run_ticket_mode(Full(), "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", NOW)
        capture.assert_not_called()
        self.assertEqual(result["market_created"], 1)

    def test_full_card_model_failure_uses_partial_fallback_once(self):
        from types import SimpleNamespace
        rows = [SimpleNamespace(fixture_id=str(i), prices=(2, 3, 4), printed_kickoff=NOW) for i in range(17)]
        class BrokenModel(Store):
            def partial_source(self, *args): return SimpleNamespace(rows=rows, original_count=17)
            def screenshot_ticket_exists(self, _): raise RuntimeError("model private error")
        with patch("proracle.partial_freeze.run_partial_freeze", return_value={"partial_created": 1}) as capture:
            result = run_ticket_mode(BrokenModel(), "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", NOW)
        self.assertEqual(capture.call_count, 1)
        self.assertEqual(result["rating_errors"], 1)

    def test_partial_review_is_called_and_fails_loudly(self):
        args = argparse.Namespace(dry_run=True, show_text=False)
        with patch("proracle.partial_review.run_partial_review", return_value={"market_errors": 0}) as run:
            self.assertEqual(_partial_step(Store(), lambda _: None, args, "dry-run"), 0)
        self.assertTrue(run.call_args.kwargs["dry_run"])
        with patch("proracle.partial_review.run_partial_review", return_value={"market_errors": 1}):
            self.assertEqual(_partial_step(Store(), lambda _: None, args, "dry-run"), 4)

class DuplicateCardTests(unittest.TestCase):
    def test_a_duplicate_card_is_reported_with_the_counted_ticket_and_counted_as_duplicate(self):
        from types import SimpleNamespace
        from proracle import partial_freeze
        card = {"fixture_ids": ["f"] * 12, "original_count": 50}
        class S:
            def market_config(self): return {"id": "c", "rules": {"D": 3}, "effective_at": "2026-01-01T00:00:00+00:00"}
            def has_partial_portfolio(self, i): return False
            def partial_source(self, *a):
                return SimpleNamespace(rows=[], original_count=50, frozen_fixtures=[], intake_received=NOW, frozen_at=NOW, ticket_id="a7f245d8-0000")
            def write_partial_market_portfolio(self, payload): return "DUPLICATE fea7d9c5"
        out = []
        with patch.object(partial_freeze, "prepare_partial", return_value=card):
            result = partial_freeze.run_partial_freeze(S(), "a7f245d8-0000", NOW, out.append)
        self.assertEqual(result, {"partial_duplicate": 1})
        self.assertIn("fea7d9c5", out[0])
        self.assertIn("same card", out[0])
        self.assertIn("excluded", out[0])

    def test_adapter_accepts_only_the_known_outcomes_and_a_well_formed_duplicate(self):
        from proracle.supabase_adapter import SupabaseRESTStore, SupabaseStoreError
        store = SupabaseRESTStore("https://p.example", "k")
        for good in ("CREATED", "EXISTS", "OFF", "LATE", "DUPLICATE fea7d9c5"):
            with patch.object(store, "_rpc", return_value=good):
                self.assertEqual(store.write_partial_market_portfolio({}), good)
        for bad in ("DUPLICATE", "DUPLICATE fea7d9c5; drop", "DUPLICATE FEA7D9C5", "MAYBE", None):
            with self.subTest(bad=bad), patch.object(store, "_rpc", return_value=bad), self.assertRaises(SupabaseStoreError):
                store.write_partial_market_portfolio({})

    def test_the_adapter_reads_exclusions_and_keeps_study_membership_unchanged(self):
        from proracle.supabase_adapter import SupabaseRESTStore
        store = SupabaseRESTStore("https://p.example", "k")
        rows = {
            "partial_market_portfolios": [{"intake_id": "11111111-1111-1111-1111-111111111111"}, {"intake_id": "22222222-2222-2222-2222-222222222222"}],
            "partial_market_exclusions": [{"intake_id": "11111111-1111-1111-1111-111111111111"}],
        }
        with patch.object(store, "_market_rows", side_effect=lambda table, order: rows[table]):
            self.assertEqual(store.partial_market_exclusions(), {"11111111-1111-1111-1111-111111111111"})
            # membership is every stored portfolio: an excluded ticket keeps its market-study message handling
            self.assertEqual(len(store.partial_market_portfolios()), 2)
        # before the exclusions table exists (404) there are none
        with patch.object(store, "_market_rows", return_value=None):
            self.assertIsNone(store.partial_market_exclusions())

    def test_the_partial_review_leaves_excluded_portfolios_out(self):
        from proracle.partial_review import run_partial_review
        class S:
            def partial_market_portfolios(self): return [{"intake_id": "x1", "ticket_id": "x1"}, {"intake_id": "x2", "ticket_id": "x2"}]
            def partial_market_exclusions(self): return {"x1", "x2"}
            def partial_market_settlements(self): raise AssertionError("nothing is left to settle")
            def partial_market_messages(self): raise AssertionError("nothing is left to message")
        counts = run_partial_review(S(), now=NOW, send=None, dry_run=True)
        self.assertEqual(counts["market_portfolios"], 0)
        self.assertEqual(counts["market_errors"], 0)

    def test_the_dedupe_migration_has_its_guard_exclusions_and_rollback(self):
        import pathlib
        root = pathlib.Path(__file__).resolve().parents[1]
        sql = (root / "supabase/migrations/20261219170000_partial_market_dedupe.sql").read_text(encoding="utf-8")
        self.assertIn("partial_market_exclusions", sql)
        self.assertIn("'DUPLICATE '", sql)
        self.assertIn(">= 0.8*least(", sql)
        self.assertNotIn("delete from", sql.lower())
        self.assertIn("grant select on proracle.partial_market_exclusions to proracle_runtime,service_role", sql)
        self.assertNotRegex(sql, r"grant\s+(?:select,\s*)?insert[^;]*partial_market_exclusions")
        rollback = (root / "supabase/tests/rollback_partial_market_dedupe.sql").read_text(encoding="utf-8")
        self.assertIn("refusing to roll back", rollback)
        self.assertNotIn("'DUPLICATE '", rollback)


if __name__ == "__main__":
    unittest.main()


class RealAdapterReadsTests(unittest.TestCase):
    """The review once failed in production because a table the code read was not in the adapter's allow-list.
    A fake store never reaches that list, so these go through the real adapter with only the network stubbed."""

    def _store(self):
        import io, json
        from proracle.supabase_adapter import SupabaseRESTStore
        seen = []

        class Resp(io.BytesIO):
            status = 200
            headers = {"Content-Range": "*/0"}
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake_urlopen(request, timeout=None):
            seen.append(request.full_url.split("/rest/v1/")[1].split("?")[0])
            return Resp(json.dumps([]).encode())

        return SupabaseRESTStore("https://p.example", "k"), seen, fake_urlopen

    def test_every_partial_cohort_reader_passes_the_table_allow_list(self):
        store, seen, fake = self._store()
        with patch("proracle.supabase_adapter.urlopen", fake):
            for name in ("partial_market_exclusions", "partial_market_portfolios",
                         "partial_market_settlements", "partial_market_messages"):
                self.assertEqual(getattr(store, name)() in ([], set()), True, name)
        self.assertIn("partial_market_exclusions", seen)

    def test_the_original_picks_reader_passes_the_table_allow_list(self):
        store, seen, fake = self._store()
        with patch("proracle.supabase_adapter.urlopen", fake):
            self.assertEqual(store.market_original_picks("t"), {})
        self.assertIn("ticket_arm_picks", seen)

    def test_the_weekly_message_runs_to_the_end_on_the_real_adapter(self):
        from proracle.market_weekly import run_market_weekly
        store, seen, fake = self._store()
        with patch("proracle.supabase_adapter.urlopen", fake):
            summary = run_market_weekly(store, now=NOW, send=None, dry_run=True)
        self.assertEqual(summary["weekly_ticket_errors"], 0)
        self.assertEqual(summary["weekly_not_deployed"], 0)
        self.assertIn("market_portfolios", seen)
        self.assertIn("partial_market_portfolios", seen)

    def test_a_partial_review_runs_to_the_end_on_the_real_adapter(self):
        from proracle.partial_review import run_partial_review
        store, seen, fake = self._store()
        with patch("proracle.supabase_adapter.urlopen", fake):
            counts = run_partial_review(store, now=NOW, send=None, dry_run=True)
        self.assertEqual(counts["market_errors"], 0)
        self.assertIn("partial_market_exclusions", seen)
