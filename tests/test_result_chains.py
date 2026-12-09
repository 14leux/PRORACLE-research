"""Result correction chains: keep every version, judge only the current one (DECISION 260, IMP-072).

The incident: a result stored on 2026-11-14 looked "available before kickoff" after the fixture sync
moved its kickoff later. The old read skipped that row, so the correction written later pointed at a
row the code no longer saw, and every read of all results stopped (reported as "database unavailable").
"""

from __future__ import annotations

import contextlib
import io
import re
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from proracle import integrity
from proracle import ticket_mode as tm
from proracle.retrospective import (
    ResultVersion,
    chain_integrity,
    classify_chain,
    current_training_results,
    current_training_results_counted,
    resolve_version,
)
from proracle.supabase_adapter import StoredDataInconsistent, SupabaseStoreError
from tests.test_p0_capture import Recorder, page, store

KICKOFF = datetime(2030, 2, 1, 18, 0, tzinfo=timezone.utc)
BEFORE = KICKOFF - timedelta(days=30)  # a result "known" a month before the (moved) kickoff
AFTER = KICKOFF + timedelta(days=1)
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def v(rid: str, *, available: datetime, supersedes: str | None = None, outcome: str | None = "DRAW",
      status: str = "FINAL", fixture: str = "f1") -> ResultVersion:
    return ResultVersion(
        result_id=rid, fixture_id=fixture, supersedes_id=supersedes, status=status,
        actual_outcome=outcome, kickoff_at=KICKOFF, available_at=available,
    )


class ChainClassifierTests(unittest.TestCase):
    """The pure rule: head = the one version nothing supersedes; valid only if available >= kickoff."""

    def test_valid_then_valid_correction_the_second_is_current(self) -> None:
        head, quarantined = classify_chain([v("r1", available=AFTER, outcome="AWAY_WIN"),
                                            v("r2", available=AFTER + timedelta(hours=5), supersedes="r1")])
        self.assertEqual((head.result_id, quarantined), ("r2", False))

    def test_invalid_then_valid_is_the_production_case_and_the_successor_wins(self) -> None:
        head, quarantined = classify_chain([v("r1", available=BEFORE, outcome="AWAY_WIN"),
                                            v("r2", available=AFTER, supersedes="r1", outcome="DRAW")])
        self.assertEqual((head.result_id, head.actual_outcome, quarantined), ("r2", "DRAW", False))
        # Nothing is inherited from the invalid predecessor.
        self.assertEqual(head.available_at, AFTER)

    def test_invalid_then_valid_seen_before_the_successor_existed_has_no_current_result(self) -> None:
        versions = [v("r1", available=BEFORE), v("r2", available=AFTER, supersedes="r1")]
        head, quarantined = classify_chain(versions, known_before=AFTER - timedelta(hours=1))
        self.assertEqual((head, quarantined), (None, True))

    def test_valid_then_invalid_head_has_no_current_result_and_the_predecessor_is_not_resurrected(self) -> None:
        head, quarantined = classify_chain([v("r1", available=AFTER, outcome="AWAY_WIN"),
                                            v("r2", available=BEFORE, supersedes="r1", outcome="DRAW")])
        self.assertEqual((head, quarantined), (None, True))

    def test_invalid_alone_is_quarantined(self) -> None:
        self.assertEqual(classify_chain([v("r1", available=BEFORE)]), (None, True))

    def test_invalid_invalid_valid_the_last_wins(self) -> None:
        head, quarantined = classify_chain([v("r1", available=BEFORE),
                                            v("r2", available=BEFORE, supersedes="r1"),
                                            v("r3", available=AFTER, supersedes="r2", outcome="HOME_WIN")])
        self.assertEqual((head.result_id, quarantined), ("r3", False))

    def test_a_void_correction_removes_the_final_label(self) -> None:
        training, non_final, quarantined = current_training_results_counted(
            [v("r1", available=AFTER), v("r2", available=AFTER, supersedes="r1", status="VOID", outcome=None)])
        self.assertEqual((training, non_final, quarantined), ([], 1, 0))

    def test_a_fork_is_still_an_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            classify_chain([v("r1", available=AFTER), v("r2", available=AFTER, supersedes="r1"),
                            v("r3", available=AFTER, supersedes="r1")])

    def test_a_missing_link_is_still_an_error(self) -> None:
        with self.assertRaisesRegex(ValueError, "missing version"):
            classify_chain([v("r2", available=AFTER, supersedes="gone")])

    def test_resolve_version_and_the_two_tuple_wrapper_keep_their_old_shape(self) -> None:
        versions = [v("r1", available=BEFORE), v("r2", available=AFTER, supersedes="r1")]
        self.assertEqual(resolve_version(versions).result_id, "r2")
        training, non_final = current_training_results(versions)
        self.assertEqual((len(training), non_final), (1, 0))

    def test_integrity_counts_only_counts(self) -> None:
        versions = [
            v("a1", available=BEFORE, fixture="fa"), v("a2", available=AFTER, supersedes="a1", fixture="fa"),  # fine
            v("b1", available=BEFORE, fixture="fb"),  # quarantined head
            v("c1", available=AFTER, fixture="fc"), v("c2", available=AFTER, supersedes="c1", fixture="fc"),
            v("c3", available=AFTER, supersedes="c1", fixture="fc"),  # fork: two heads
            v("d2", available=AFTER, supersedes="gone", fixture="fd"),  # orphan link
        ]
        self.assertEqual(
            chain_integrity(versions),
            {"rows": 7, "fixtures": 4, "quarantined_heads": 1, "orphan_links": 1, "multi_head_fixtures": 1},
        )


def row(rid: str, fixture_id: str, available: datetime, *, supersedes: str | None = None,
        outcome: str = "DRAW", status: str = "FINAL") -> dict:
    """A results row exactly as PostgREST returns it with the fixture embedded."""
    stamp = available.isoformat().replace("+00:00", "Z")
    return {
        "id": rid, "fixture_id": fixture_id, "supersedes_result_id": supersedes, "status": status,
        "actual_outcome": outcome, "observed_at": stamp, "source_retrieved_at": stamp,
        "fixture": {"kickoff_at": KICKOFF.isoformat().replace("+00:00", "Z"), "competition_id": "L1",
                    "home_team": "H", "away_team": "A"},
    }


def consumers(s) -> dict:
    """Every Python reader of all results, reduced to what it decides."""
    return {
        "draw_counts": (lambda: (s.draw_counts().total, s.draw_counts().draws)),
        "current_results": (lambda: {k: x[0] for k, x in s.current_results(["f1"]).items()}),
        "rating_results": (lambda: [r.actual_outcome for r in s.rating_results()]),
        "training_results": (lambda: [r.actual_outcome for r in s.training_results()]),
        "result_versions": (lambda: len(s.result_versions())),
    }


class ConsumerTests(unittest.TestCase):
    def check(self, rows: list[dict], expected: dict, quarantined: int) -> None:
        for name, call in consumers(store()).items():
            s = store()
            with patch("proracle.supabase_adapter.urlopen", Recorder(*[page(rows)] * 3)):
                got = consumers(s)[name]()
            self.assertEqual(got, expected[name], name)
            # result_versions only reads; the count is set where the chains are resolved.
            self.assertEqual(s.quarantined_result_fixtures, 0 if name == "result_versions" else quarantined, name)

    def test_production_case_invalid_predecessor_with_valid_successor(self) -> None:
        rows = [row("r1", "f1", BEFORE, outcome="AWAY_WIN"), row("r2", "f1", AFTER, supersedes="r1")]
        self.check(rows, {
            "draw_counts": (1, 1), "current_results": {"f1": "DRAW"}, "rating_results": ["DRAW"],
            "training_results": ["DRAW"], "result_versions": 2,  # no row is ever dropped
        }, 0)

    def test_an_invalid_head_leaves_the_fixture_without_a_result_not_its_predecessor(self) -> None:
        rows = [row("r1", "f1", AFTER, outcome="AWAY_WIN"), row("r2", "f1", BEFORE, supersedes="r1")]
        self.check(rows, {
            "draw_counts": (0, 0), "current_results": {}, "rating_results": [],
            "training_results": [], "result_versions": 2,
        }, 1)

    def test_an_invalid_lone_row_is_quarantined_and_counted_not_fatal(self) -> None:
        rows = [row("r1", "f1", BEFORE)]
        self.check(rows, {
            "draw_counts": (0, 0), "current_results": {}, "rating_results": [],
            "training_results": [], "result_versions": 1,
        }, 1)

    def test_a_fork_stops_every_reader_with_a_data_error_not_a_raw_value_error(self) -> None:
        rows = [row("r1", "f1", AFTER), row("r2", "f1", AFTER, supersedes="r1"), row("r3", "f1", AFTER, supersedes="r1")]
        for name in ("draw_counts", "current_results", "rating_results", "training_results"):
            with patch("proracle.supabase_adapter.urlopen", Recorder(*[page(rows)] * 3)):
                with self.assertRaises(StoredDataInconsistent, msg=name):
                    consumers(store())[name]()

    def test_a_malformed_row_is_a_data_error(self) -> None:
        bad = row("r1", "f1", AFTER)
        bad["actual_outcome"] = "SIDEWAYS"
        with patch("proracle.supabase_adapter.urlopen", Recorder(page([bad]))):
            with self.assertRaises(StoredDataInconsistent):
                store().draw_counts()


class ErrorClassTests(unittest.TestCase):
    def test_a_data_error_is_labelled_data_and_never_retryable(self) -> None:
        data, db = StoredDataInconsistent(), SupabaseStoreError()
        self.assertEqual((data.kind, data.retryable, data.error_code), ("data", False, "PERSISTENCE_FAILED"))
        self.assertEqual((db.kind, db.retryable, db.error_code), ("database", True, "PERSISTENCE_FAILED"))
        self.assertIsInstance(data, SupabaseStoreError)  # existing except clauses keep working


ENV = {"SUPABASE_URL": "https://project.example", "SUPABASE_SERVICE_KEY": "k",
       "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c"}
INTAKE = "64761e32-6ff1-4b40-83ee-24ba4bfa8762"


def run_main(side_effect) -> tuple[int, list[str], str]:
    sent: list[str] = []
    err = io.StringIO()
    with patch.object(tm, "run_ticket_mode", side_effect=side_effect), \
            patch("proracle.daily_summary.send_telegram", lambda token, chat, text: sent.append(text)), \
            contextlib.redirect_stderr(err):
        code = tm.main(["--intake-id", INTAKE], env=ENV)
    return code, sent, err.getvalue()


class TicketModeMainTests(unittest.TestCase):
    def test_incident_shaped_data_is_reported_as_a_data_check_not_a_database_outage(self) -> None:
        rows = [row("r1", "f1", BEFORE, outcome="AWAY_WIN"), row("r2", "f1", AFTER, supersedes="r1"),
                row("r3", "f2", AFTER, outcome="HOME_WIN"), row("r4", "f2", AFTER, supersedes="r3"),
                row("r5", "f2", AFTER, supersedes="r3")]  # a real fork elsewhere: must stop with a DATA label
        with patch("proracle.supabase_adapter.urlopen", Recorder(page(rows))):
            code, sent, err = run_main(lambda s, intake, now, reply: s.draw_counts())
        self.assertEqual(code, 5)
        self.assertEqual(sent, ["I could not freeze that ticket: stored results failed a consistency check "
                                "(data, not the database). Nothing was changed."])
        self.assertIn("PERSISTENCE_FAILED kind=data", err)
        self.assertNotRegex(err, UUID_RE)
        self.assertNotIn("unavailable", " ".join(sent))

    def test_the_incident_data_itself_no_longer_stops_the_freeze(self) -> None:
        rows = [row("r1", "f1", BEFORE, outcome="AWAY_WIN"), row("r2", "f1", AFTER, supersedes="r1")]
        with patch("proracle.supabase_adapter.urlopen", Recorder(page(rows))):
            code, sent, err = run_main(lambda s, intake, now, reply: (s.draw_counts(), {"ticket_created": 0})[1])
        self.assertEqual((code, sent), (0, []))

    def test_a_real_database_failure_still_says_database_and_exits_3(self) -> None:
        code, sent, err = run_main(SupabaseStoreError())
        self.assertEqual(code, 3)
        self.assertEqual(sent, ["I could not freeze that ticket because the database was unavailable. Nothing was changed."])
        self.assertEqual(err.strip(), "PRORACLE ticket mode stopped: PERSISTENCE_FAILED")


class IntegrityCommandTests(unittest.TestCase):
    def run_integrity(self, rows) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with patch("proracle.supabase_adapter.urlopen", Recorder(page(rows))),                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = integrity.main([], env=ENV)
        return code, out.getvalue(), err.getvalue()

    def test_the_incident_data_passes_and_reports_counts_only(self) -> None:
        rows = [row("r1", "f1", BEFORE, outcome="AWAY_WIN"), row("r2", "f1", AFTER, supersedes="r1")]
        code, out, err = self.run_integrity(rows)
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "PRORACLE integrity: rows=2 fixtures=1 quarantined_heads=0 orphan_links=0 multi_head_fixtures=0")
        self.assertNotRegex(out + err, UUID_RE)

    def test_a_quarantined_head_is_reported_but_does_not_fail_the_run(self) -> None:
        code, out, _err = self.run_integrity([row("r1", "f1", BEFORE)])
        self.assertEqual(code, 0)
        self.assertIn("quarantined_heads=1", out)

    def test_a_fork_fails_with_exit_5_and_no_ids(self) -> None:
        rows = [row("r1", "f1", AFTER), row("r2", "f1", AFTER, supersedes="r1"), row("r3", "f1", AFTER, supersedes="r1")]
        code, out, err = self.run_integrity(rows)
        self.assertEqual(code, 5)
        self.assertIn("multi_head_fixtures=1", out)
        self.assertIn("inconsistent (multi_head_fixtures)", err)
        self.assertNotRegex(out + err, UUID_RE)

    def test_missing_configuration_is_a_clean_error(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(integrity.main([], env={}), 2)


if __name__ == "__main__":
    unittest.main()
