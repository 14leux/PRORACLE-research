"""The jackpot check on a stored read: what counts as a card, the message, and the ticket-step wiring."""
import io
import json
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from proracle.jackpot_check import card_from_rows, check_message, settled_card
from proracle.ticket_mode import _send_jackpot_check
from tests.test_experiment_wiring import Transport, store as rest_store
from tests.test_jackpot_odds import CARD
from tests.test_jackpot_score import favourites_result


def records(n=17, fixtures=True):
    return [
        {"position": i + 1, "home_team": f"H{i}", "away_team": f"A{i}", "kickoff_at": None,
         "home_odds": r[0], "draw_odds": r[1], "away_odds": r[2],
         "matched_fixture_id": f"f{i}" if fixtures else None}
        for i, r in enumerate(CARD[:n] if n <= 17 else CARD + CARD[: n - 17])
    ]


class Store:
    def __init__(self, rows, history=None, fail=False):
        self.rows, self.history, self.fail = rows, history, fail

    def intake_rows(self, _):
        return self.rows

    def jackpot_history(self, _):
        if self.fail:
            raise RuntimeError("boom")
        return self.history or []


class CardTests(unittest.TestCase):
    def test_only_a_fully_priced_17_row_read_is_a_card(self):
        self.assertEqual(len(card_from_rows(records())), 17)
        self.assertIsNone(card_from_rows(records(16)))
        self.assertIsNone(card_from_rows(records(18)))
        broken = records()
        broken[4]["draw_odds"] = None
        self.assertIsNone(card_from_rows(broken))

    def test_rows_are_put_in_position_order(self):
        shuffled = list(reversed(records()))
        self.assertEqual([m.home for m in card_from_rows(shuffled)][:3], ["H0", "H1", "H2"])

    def test_settled_card_needs_every_result(self):
        result = {f"f{i}": "HOME_WIN" for i in range(17)}
        self.assertEqual(len(settled_card(records(), result).outcomes), 17)
        del result["f3"]
        self.assertIsNone(settled_card(records(), result))
        self.assertIsNone(settled_card(records(fixtures=False), {}))


class MessageTests(unittest.TestCase):
    def test_store_without_history_reader_sends_nothing(self):
        class Plain:
            def intake_rows(self, _):
                return records()
        self.assertIsNone(check_message(Plain(), "x"))

    def test_not_a_card_sends_nothing(self):
        self.assertIsNone(check_message(Store(records(16)), "x"))

    def test_message_has_report_and_track_record(self):
        from proracle.jackpot_score import SettledCard
        history = [SettledCard(tuple(tuple(r) for r in CARD), favourites_result())]
        text = check_message(Store(records(), history), "x")
        self.assertIn("Jackpot card check (17 matches)", text)
        self.assertIn("Track record: 1 settled card so far", text)

    def test_a_failing_history_still_sends_the_check(self):
        text = check_message(Store(records(), fail=True), "x")
        self.assertIn("Jackpot card check (17 matches)", text)
        self.assertNotIn("Track record", text)


class WiringTests(unittest.TestCase):
    def test_sends_one_message(self):
        out = []
        _send_jackpot_check(Store(records()), "x", out.append)
        self.assertEqual(len(out), 1)

    def test_no_reply_sends_nothing(self):
        _send_jackpot_check(Store(records()), "x", None)

    def test_a_failure_never_escapes(self):
        class Broken:
            def intake_rows(self, _):
                raise RuntimeError("db down")
            def jackpot_history(self, _):
                return []
        out, err = [], io.StringIO()
        with redirect_stderr(err):
            _send_jackpot_check(Broken(), "x", out.append)
        self.assertEqual(out, [])
        self.assertIn("jackpot check failed", err.getvalue())


class HistoryReadTests(unittest.TestCase):
    """SupabaseRESTStore.jackpot_history over a fake HTTP transport."""

    def transport(self, tickets, fixtures_of, settled=17):
        from tests.test_experiment_wiring import Response

        def final():
            return [{"id": f"r{i}", "fixture_id": f"f{i}", "supersedes_result_id": None, "status": "FINAL",
                     "actual_outcome": "HOME_WIN", "observed_at": "2026-12-20T18:00:00Z", "source_retrieved_at": None,
                     "fixture": {"kickoff_at": "2026-12-20T15:00:00Z"}} for i in range(settled)]

        def call(request, timeout):
            url = request.full_url
            if "/rest/v1/intake_tickets" in url:
                return Response([{"id": t} for t in tickets])
            if "/rest/v1/intake_ticket_rows" in url:
                ticket = url.split("intake_id=eq.")[1].split("&")[0]
                prefix = fixtures_of[ticket]
                rows = [dict(r, matched_fixture_id=f"{prefix}{i}", fixture=None) for i, r in enumerate(records())]
                return Response(rows)
            if "/rest/v1/results" in url:
                return Response(final())
            raise AssertionError(url)

        return call

    def test_an_earlier_settled_card_is_returned(self):
        call = self.transport(["t0", "t1"], {"t0": "c", "t1": "f"})
        with patch("proracle.supabase_adapter.urlopen", call):
            cards = rest_store().jackpot_history("t0")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].outcomes, "H" * 17)

    def test_a_card_sent_twice_and_the_current_card_count_once_or_not_at_all(self):
        call = self.transport(["t0", "t1", "t2", "t3"], {"t0": "c", "t1": "f", "t2": "f", "t3": "c"})
        with patch("proracle.supabase_adapter.urlopen", call):
            cards = rest_store().jackpot_history("t0")
        self.assertEqual(len(cards), 1)  # t2 repeats t1; t3 repeats the current card

    def test_a_card_with_a_missing_result_is_left_out(self):
        call = self.transport(["t0", "t1"], {"t0": "c", "t1": "f"}, settled=16)
        with patch("proracle.supabase_adapter.urlopen", call):
            self.assertEqual(rest_store().jackpot_history("t0"), [])


class EndToEndTests(unittest.TestCase):
    """run_ticket_mode with a store that offers the check: one extra message, only for a new 17-row priced card."""

    def store(self, n=17, **kw):
        from tests import test_ticket_mode as ttm

        class WithHistory(ttm.FakeShotStore):
            def jackpot_history(self, _):
                return []

        return ttm, WithHistory(ttm.records(n), **kw)

    def test_a_new_17_row_card_gets_the_check_after_the_freeze_reply(self):
        ttm, store = self.store()
        sent = []
        out = ttm.tm.run_ticket_mode(store, ttm.INTAKE, ttm.NOW, sent.append)
        self.assertEqual(out["ticket_created"], 1)
        self.assertTrue(sent[-1].startswith("Jackpot card check (17 matches)"))
        self.assertEqual(sum(m.startswith("Jackpot card check") for m in sent), 1)

    def test_a_rerun_does_not_send_it_again(self):
        ttm, store = self.store(exists=True)
        sent = []
        ttm.tm.run_ticket_mode(store, ttm.INTAKE, ttm.NOW, sent.append)
        self.assertFalse(any(m.startswith("Jackpot card check") for m in sent))

    def test_a_ten_row_ticket_gets_no_check(self):
        ttm, store = self.store(n=10)
        sent = []
        ttm.tm.run_ticket_mode(store, ttm.INTAKE, ttm.NOW, sent.append)
        self.assertFalse(any(m.startswith("Jackpot card check") for m in sent))

    def test_a_store_without_history_changes_nothing(self):
        from tests import test_ticket_mode as ttm
        store, sent = ttm.FakeShotStore(ttm.records(17)), []
        ttm.tm.run_ticket_mode(store, ttm.INTAKE, ttm.NOW, sent.append)
        self.assertFalse(any(m.startswith("Jackpot card check") for m in sent))


if __name__ == "__main__":
    unittest.main()
