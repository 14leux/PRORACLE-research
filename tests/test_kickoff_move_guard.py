"""The fixture sync must not move a kickoff past a stored result (DECISION 261, IMP-072).

A fixture's kickoff was moved later after its result was stored, so the result looked known before
kickoff. The IMP-071 guard covered only COMPLETED -> not COMPLETED; these cases cover the rest.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from tests.test_p0_capture import Recorder, Response, bsd_match, page, store

FIXTURE = "6c1dd748-6eb9-4420-b16a-3a852816854e"


def existing(status: str = "COMPLETED", kickoff: str = "2030-01-01T18:00:00Z"):
    return page([{"id": FIXTURE, "kickoff_at": kickoff, "status": status, "source_event_key": "1"}])


def stored_result(available: str):
    return page([{"source_retrieved_at": available, "observed_at": available}])


def methods(rec: Recorder) -> list[str]:
    return [request.get_method() for request in rec.requests]


class KickoffMoveGuardTests(unittest.TestCase):
    def sync(self, *responses, kickoff="2030-02-01T18:00:00Z", finished=True):
        rec = Recorder(*responses)
        s = store()
        with patch("proracle.supabase_adapter.urlopen", rec):
            s._save_fixture(bsd_match(1, kickoff, finished=finished))
        return rec, s

    def test_a_later_kickoff_is_held_when_a_stored_result_would_look_early(self) -> None:
        rec, s = self.sync(existing(), stored_result("2030-01-01T21:00:00Z"))
        self.assertEqual(methods(rec), ["GET", "GET"])  # no PATCH
        self.assertEqual((s.kickoff_moves_held, s.fixture_reopen_skipped), (1, 0))

    def test_it_is_held_for_a_scheduled_fixture_too_not_only_a_completed_one(self) -> None:
        rec, s = self.sync(existing("SCHEDULED"), stored_result("2030-01-01T21:00:00Z"), finished=False)
        self.assertEqual((methods(rec), s.kickoff_moves_held), (["GET", "GET"], 1))

    def test_a_later_kickoff_with_no_stored_result_still_goes_through(self) -> None:
        rec, s = self.sync(existing(), page([]), Response())
        self.assertEqual((methods(rec), s.kickoff_moves_held), (["GET", "GET", "PATCH"], 0))

    def test_a_result_stored_after_the_new_kickoff_does_not_hold_it(self) -> None:
        rec, s = self.sync(existing(), stored_result("2030-03-01T00:00:00Z"), Response())
        self.assertEqual((methods(rec), s.kickoff_moves_held), (["GET", "GET", "PATCH"], 0))

    def test_an_unchanged_or_earlier_kickoff_needs_no_results_read(self) -> None:
        for kickoff in ("2030-01-01T18:00:00Z", "2029-12-31T18:00:00Z"):
            rec, s = self.sync(existing(), Response(), kickoff=kickoff)
            self.assertEqual((methods(rec), s.kickoff_moves_held), (["GET", "PATCH"], 0), kickoff)

    def test_a_held_move_appends_no_result_for_the_other_match(self) -> None:
        rec = Recorder(existing(), stored_result("2030-01-01T21:00:00Z"))
        s = store()
        with patch("proracle.supabase_adapter.urlopen", rec):
            fixture_id, written = s.ingest_match(
                bsd_match(1, "2030-02-01T18:00:00Z", finished=True), datetime(2030, 2, 2, 3, tzinfo=timezone.utc)
            )
        self.assertEqual((str(fixture_id), written), (FIXTURE, False))
        self.assertEqual(methods(rec), ["GET", "GET"])  # no result read, no result POST
        self.assertEqual(s.kickoff_moves_held, 1)

    def test_the_next_sync_is_not_held_again_once_the_flag_is_per_call(self) -> None:
        rec = Recorder(existing(), stored_result("2030-01-01T21:00:00Z"), existing(kickoff="2030-02-01T18:00:00Z"), Response(), page([]), Response())
        s = store()
        with patch("proracle.supabase_adapter.urlopen", rec):
            s._save_fixture(bsd_match(1, "2030-02-01T18:00:00Z", finished=True))
            self.assertTrue(s._fixture_held)
            s._save_fixture(bsd_match(1, "2030-02-01T18:00:00Z", finished=True))
            self.assertFalse(s._fixture_held)


if __name__ == "__main__":
    unittest.main()
