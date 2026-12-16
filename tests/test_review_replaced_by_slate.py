"""The old per-ticket review stays quiet for a ticket whose eligible experiment slate sends the short message."""

from __future__ import annotations

import io
import unittest
from unittest.mock import patch
from urllib.parse import unquote
from urllib.error import HTTPError

from proracle.supabase_adapter import SupabaseStoreError
from tests import test_longticket_review as lr_tests
from tests import test_ticket_review as tr


class SlateStore(tr.FakeReviewStore):
    """The legacy fake plus the one read that names tickets with an eligible slate."""

    def __init__(self, tickets, *, slate_tickets=(), **kw):
        super().__init__(tickets, **kw)
        self.slate_tickets = set(slate_tickets)
        self.slate_reads = 0

    def experiment_slate_ticket_ids(self):
        self.slate_reads += 1
        return set(self.slate_tickets)


def settled(store, tickets):
    for t in tickets:
        store.settle(t, "HHDA")


class ReplacedBySlateTests(tr.unittest.TestCase):
    def test_a_ticket_with_an_eligible_slate_gets_no_old_review_and_no_row(self) -> None:
        t = tr.make_ticket(1)
        store = SlateStore([t], slate_tickets=[t["header"]["id"]])
        settled(store, [t])
        summary, sent, shown = tr.run(store)
        self.assertEqual(sent, [])
        self.assertEqual(store.appended, [])
        self.assertEqual((summary["replaced_by_slate"], summary["reviewed"], summary["considered"]), (1, 0, 0))

    def test_every_other_ticket_is_still_reviewed(self) -> None:
        a, b, c = tr.make_ticket(1), tr.make_ticket(2), tr.make_ticket(3)
        store = SlateStore([a, b, c], slate_tickets=[b["header"]["id"]])
        settled(store, [a, b, c])
        summary, sent, _ = tr.run(store)
        self.assertEqual((summary["reviewed"], summary["sent"], summary["replaced_by_slate"]), (2, 2, 1))
        self.assertEqual({row[0] for row in store.appended}, {a["header"]["id"], c["header"]["id"]})

    def test_a_replaced_ticket_does_not_use_up_the_review_cap(self) -> None:
        tickets = [tr.make_ticket(i) for i in range(1, 6)]
        store = SlateStore(tickets, slate_tickets=[tickets[0]["header"]["id"], tickets[1]["header"]["id"]])
        settled(store, tickets)
        summary, sent, _ = tr.run(store, cap=3)
        self.assertEqual((summary["reviewed"], len(sent), summary["replaced_by_slate"], summary["left_for_next_run"]), (3, 3, 2, 0))

    def test_a_replaced_ticket_is_left_alone_on_every_later_run(self) -> None:
        t = tr.make_ticket(1)
        store = SlateStore([t], slate_tickets=[t["header"]["id"]])
        settled(store, [t])
        tr.run(store)
        second, sent, _ = tr.run(store)
        self.assertEqual((sent, store.appended, second["replaced_by_slate"]), ([], [], 1))

    def test_the_slate_ticket_list_is_read_once_per_run(self) -> None:
        tickets = [tr.make_ticket(i) for i in range(1, 4)]
        store = SlateStore(tickets, slate_tickets=[tickets[0]["header"]["id"]])
        settled(store, tickets)
        tr.run(store)
        self.assertEqual(store.slate_reads, 1)

    def test_a_dry_run_counts_the_replacement_and_still_sends_and_records_nothing(self) -> None:
        a, b = tr.make_ticket(1), tr.make_ticket(2)
        store = SlateStore([a, b], slate_tickets=[a["header"]["id"]])
        settled(store, [a, b])
        summary, sent, shown = tr.run(store, dry=True)
        self.assertEqual((summary["replaced_by_slate"], summary["reviewed"], sent, store.appended), (1, 1, [], []))
        self.assertEqual(len(shown), 1)

    def test_a_store_without_the_experiment_read_reviews_every_ticket_as_before(self) -> None:
        t = tr.make_ticket(1)
        store = tr.FakeReviewStore([t])
        settled(store, [t])
        summary, sent, _ = tr.run(store)
        self.assertEqual((summary["sent"], summary["replaced_by_slate"], summary["replacement_unknown"]), (1, 0, 0))

    def test_tables_not_deployed_means_no_replacement(self) -> None:
        t = tr.make_ticket(1)

        class NotDeployed(SlateStore):
            def experiment_slate_ticket_ids(self):
                return None

        store = NotDeployed([t])
        settled(store, [t])
        summary, sent, _ = tr.run(store)
        self.assertEqual((summary["sent"], summary["replaced_by_slate"], summary["replacement_unknown"]), (1, 0, 0))

    def test_a_failed_read_sends_the_old_review_and_counts_it_without_naming_the_cause(self) -> None:
        t = tr.make_ticket(1)

        class Broken(SlateStore):
            def experiment_slate_ticket_ids(self):
                raise RuntimeError("secret detail that must not be printed")

        store = Broken([t], slate_tickets=[t["header"]["id"]])
        settled(store, [t])
        summary, sent, _ = tr.run(store)
        self.assertEqual((summary["sent"], summary["replacement_unknown"], summary["replaced_by_slate"]), (1, 1, 0))
        self.assertNotIn("secret", " ".join(f"{k}={v}" for k, v in summary.items()))

    def test_a_ticket_already_reviewed_stays_reviewed_not_replaced(self) -> None:
        t = tr.make_ticket(1)
        store = SlateStore([t], slate_tickets=[t["header"]["id"]], reviewed=[t["header"]["id"]])
        settled(store, [t])
        summary, sent, _ = tr.run(store)
        self.assertEqual((summary["replaced_by_slate"], sent), (0, []))


class MarketReplacementTests(unittest.TestCase):
    def test_lookup_failure_allows_independent_steps_and_returns_failure(self):
        from proracle import review
        env = {'SUPABASE_URL': 'https://example.invalid', 'SUPABASE_SERVICE_KEY': 'test'}
        with patch('proracle.supabase_adapter.SupabaseRESTStore', return_value=object()), \
             patch('proracle.review.run_review', side_effect=review.MarketLookupError()), \
             patch('proracle.review._experiment_step', return_value=0) as experiment, \
             patch('proracle.review._market_step', return_value=0) as market:
            self.assertEqual(review.main(['--dry-run'], env), 4)
        experiment.assert_called_once()
        market.assert_called_once()

    def test_mixed_tickets_are_recorded_but_only_old_is_sent(self):
        a, b = tr.make_ticket(1), tr.make_ticket(2)
        class MarketStore(SlateStore):
            def market_portfolios(self): return [{'ticket_id': b['header']['id']}]
        store = MarketStore([a, b], slate_tickets=[b['header']['id']])
        settled(store, [a, b])
        summary, sent, _ = tr.run(store)
        self.assertEqual((summary['reviewed'], summary['sent'], len(sent)), (2, 1, 1))
        self.assertEqual({r[0] for r in store.appended}, {a['header']['id'], b['header']['id']})
        _, sent_again, _ = tr.run(store)
        self.assertEqual(sent_again, [])

    def test_unknown_membership_defers_without_claim(self):
        from proracle.review import MarketLookupError
        t = tr.make_ticket(1)
        class Broken(SlateStore):
            def market_portfolios(self): raise RuntimeError('private')
        store = Broken([t])
        settled(store, [t])
        with self.assertRaises(MarketLookupError): tr.run(store)
        self.assertEqual(store.appended, [])


def url_of(net, needle):
    return [unquote(r.full_url) for r in net.requests if needle in r.full_url]


class AdapterRead(unittest.TestCase):
    def test_it_asks_for_eligible_slates_only_and_returns_their_tickets(self) -> None:
        net = lr_tests.Net({"experiment_slates": [{"ticket_id": "t1"}, {"ticket_id": "t2"}]})
        with patch("proracle.supabase_adapter.urlopen", net):
            ids = lr_tests.store().experiment_slate_ticket_ids()
        self.assertEqual(ids, {"t1", "t2"})
        query = url_of(net, "/experiment_slates")[0]
        self.assertIn("eligibility_status=eq.ELIGIBLE", query)
        self.assertIn("select=ticket_id", query)

    def test_a_missing_table_means_none_not_deployed(self) -> None:
        class Missing(lr_tests.Net):
            def __call__(self, request, timeout):
                raise HTTPError(request.full_url, 404, "x", {}, io.BytesIO(b"{}"))

        with patch("proracle.supabase_adapter.urlopen", Missing({})):
            self.assertIsNone(lr_tests.store().experiment_slate_ticket_ids())

    def test_a_server_error_is_raised_not_treated_as_not_deployed(self) -> None:
        class Down(lr_tests.Net):
            def __call__(self, request, timeout):
                raise HTTPError(request.full_url, 500, "x", {}, io.BytesIO(b"{}"))

        with patch("proracle.supabase_adapter.urlopen", Down({})):
            with self.assertRaises(SupabaseStoreError):
                lr_tests.store().experiment_slate_ticket_ids()

    def test_a_row_without_a_ticket_id_is_a_store_error(self) -> None:
        net = lr_tests.Net({"experiment_slates": [{"ticket_id": None}]})
        with patch("proracle.supabase_adapter.urlopen", net):
            with self.assertRaises(SupabaseStoreError):
                lr_tests.store().experiment_slate_ticket_ids()


if __name__ == "__main__":
    unittest.main()
