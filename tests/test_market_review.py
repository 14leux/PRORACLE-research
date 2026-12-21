from datetime import datetime, timedelta, timezone
import unittest

from proracle.longticket_score import LegResult
from proracle.market_portfolio import build_portfolio
from proracle.market_review import run_market_review

NOW = datetime(2026, 1, 20, tzinfo=timezone.utc)


class Store:
    def __init__(self):
        self.ids = [str(i) for i in range(15)]
        self.cards = [{'ticket_id': 't', 'config_id': 'c', 'frozen_at': (NOW - timedelta(days=3)).isoformat(),
                       'fixture_ids': self.ids, 'portfolio': build_portfolio([[2, 3, 4]] * 15, {'D': 1}, 'seed')}]
        self.legs = {i: LegResult(i, 'FINAL', 'HOME_WIN', i, NOW - timedelta(days=1), NOW - timedelta(days=2)) for i in self.ids}
        self.settlements = []
        self.messages = []
    def market_portfolios(self): return self.cards
    def market_settlements(self): return self.settlements[:]
    def market_messages(self): return self.messages[:]
    def experiment_leg_results(self, ids): return self.legs
    def append_market_settlement(self, ticket_id, revision, result_key, summary):
        self.settlements.append(dict(ticket_id=ticket_id, revision=revision, result_key=result_key, summary=summary))
        return True
    def record_market_message(self, ticket_id, revision, state):
        self.messages.append(dict(ticket_id=ticket_id, revision=revision, state=state))
        return True


def test_revision_dedup_and_correction():
    store, sent = Store(), []
    run_market_review(store, now=NOW, send=sent.append, dry_run=False)
    run_market_review(store, now=NOW, send=sent.append, dry_run=False)
    assert len(sent) == 1 and len(store.settlements) == 1
    assert sent[0].startswith('Ticket review · 15 matches (15 settled, 0 pending)')
    assert 'Experiment: 1/30 tickets settled' in sent[0] and 'Control: ' in sent[0]
    assert 'Market favourites: ' in sent[0] and sent[0].endswith('Details: /market details')
    store.legs['0'] = LegResult('0', 'FINAL', 'DRAW', 'corrected', NOW, NOW - timedelta(days=2))
    run_market_review(store, now=NOW, send=sent.append, dry_run=False)
    assert len(sent) == 2 and store.settlements[-1]['revision'] == 2


def test_dry_run_and_ambiguous_send():
    store, shown = Store(), []
    run_market_review(store, now=NOW, send=None, dry_run=True, show=shown.append)
    assert shown and not store.settlements and not store.messages
    def fail(_): raise RuntimeError('secret')
    assert run_market_review(store, now=NOW, send=fail, dry_run=False)['market_errors'] == 1
    sent = []
    run_market_review(store, now=NOW, send=sent.append, dry_run=False)
    assert not sent


def test_pending_and_excluded():
    store = Store()
    store.legs['0'] = LegResult('0', 'NONE', kickoff_at=NOW - timedelta(days=2))
    assert run_market_review(store, now=NOW, send=None, dry_run=True)['market_pending'] == 1
    assert run_market_review(store, now=NOW + timedelta(days=15), send=None, dry_run=True)['market_excluded'] == 1
    store.cards = None
    assert run_market_review(store, now=NOW, send=None, dry_run=True)['market_not_deployed'] == 1


def test_future_result_and_empty_portfolios():
    store = Store()
    store.legs['0'] = LegResult('0', 'FINAL', 'HOME_WIN', 'future', NOW + timedelta(hours=1), NOW - timedelta(days=2))
    assert run_market_review(store, now=NOW, send=None, dry_run=True)['market_pending'] == 1
    assert not store.settlements
    store.cards = []
    def unexpected(): raise AssertionError('history queried')
    store.market_settlements = unexpected
    store.market_messages = unexpected
    assert run_market_review(store, now=NOW, send=None, dry_run=False)['market_portfolios'] == 0


class MarketReviewTests(unittest.TestCase):
    def test_revision_dedup_and_correction(self): test_revision_dedup_and_correction()
    def test_dry_run_and_ambiguous_send(self): test_dry_run_and_ambiguous_send()
    def test_pending_and_excluded(self): test_pending_and_excluded()
    def test_future_result_and_empty_portfolios(self): test_future_result_and_empty_portfolios()
