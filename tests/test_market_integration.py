"""Synthetic integration checks, including the existing ticket path."""
import unittest
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from proracle.market_freeze import run_market_freeze
from proracle.ticket_mode import run_ticket_mode
from tests.test_experiment_wiring import Transport, db_routes, store as rest_store
import json
from tests.test_longticket_freeze import make_source, FROZEN, RECEIVED, INTAKE

LEGS = [('H', .6, .2, .2, (2.1, 3.4, 3.8), 'H')] * 15


class Store:
    experiment_freeze = True

    def __init__(self):
        self.source = make_source(LEGS)
        self.config = {"id": "config", "effective_at": (RECEIVED - timedelta(days=1)).isoformat(),
                       "rules": {"D": 3, "U": 3, "R": 3}}
        self.written = []

    def screenshot_ticket_exists(self, _): return True
    def market_config(self): return self.config
    def experiment_ticket(self, _): return self.source.ticket
    def experiment_source(self, _): return self.source
    def write_market_portfolio(self, payload):
        if self.written:
            return "EXISTS"
        self.written.append(payload)
        return "CREATED"


class IntegrationTests(unittest.TestCase):
    def test_capture_and_idempotence(self):
        store, output = Store(), []
        self.assertEqual(run_market_freeze(store, INTAKE, output.append), {"market_created": 1})
        p = store.written[0]
        self.assertEqual(len(p["fixture_ids"]), 15)
        self.assertEqual(p["prices"][0], [2.1, 3.4, 3.8])
        self.assertEqual(len(p["portfolio"]["entries"]), 8)
        self.assertIn("Cutoff N-4: 11/15", output[0])
        self.assertEqual(run_market_freeze(store, INTAKE, output.append), {"market_exists": 1})
        self.assertEqual(len(output), 1)

    def test_rest_boundary(self):
        fake = Store()
        routes = db_routes(fake.source)
        routes["/rest/v1/market_configs"] = [fake.config]
        routes["rpc/write_market_portfolio"] = "CREATED"
        transport = Transport(routes)
        with patch("proracle.supabase_adapter.urlopen", transport):
            self.assertEqual(run_market_freeze(rest_store(), INTAKE), {"market_created": 1})
        write = next(req for req in transport.requests if "/rpc/write_market_portfolio" in req.full_url)
        self.assertEqual(write.method, "POST")
        payload = json.loads(write.data)["p_payload"]
        self.assertEqual(payload["portfolio"]["entries"]["Market"], "H" * 15)
        self.assertEqual(len(payload["prices"]), 15)
        with patch("proracle.supabase_adapter.urlopen", Transport({"/rest/v1/market_configs": 404})):
            self.assertEqual(run_market_freeze(rest_store(), INTAKE), {"market_off": 1})
        with patch("proracle.supabase_adapter.urlopen", Transport({"/rest/v1/market_portfolios": 404})):
            self.assertIsNone(rest_store().market_portfolios())

    def test_off_and_historical_upload(self):
        store = Store()
        store.config = None
        self.assertEqual(run_market_freeze(store, INTAKE), {"market_off": 1})
        store = Store()
        store.config["effective_at"] = FROZEN.isoformat()
        self.assertEqual(run_market_freeze(store, INTAKE), {"market_ineligible": 1})
        self.assertFalse(store.written)

    def test_incomplete_or_missing_prices(self):
        store = Store()
        store.source = replace(store.source, intake=replace(store.source.intake, rows_read=16))
        self.assertEqual(run_market_freeze(store, INTAKE), {"market_ineligible": 1})
        for field, value in (("odds", None), ("odds", (1, 3, 4)), ("printed_kickoff", None)):
            store = Store()
            store.source = replace(store.source, rows=(replace(store.source.rows[0], **{field: value}), *store.source.rows[1:]))
            self.assertEqual(run_market_freeze(store, INTAKE), {"market_ineligible": 1})

    def test_existing_arm_study_failure_is_independent(self):
        store = Store()
        with patch("proracle.ticket_mode.run_experiment_freeze", side_effect=RuntimeError("private")):
            result = run_ticket_mode(store, INTAKE, FROZEN)
        self.assertEqual(result["experiment_errors"], 1)
        self.assertEqual(result["market_created"], 1)
        self.assertEqual(result["ticket_exists"], 1)

    def test_market_failure_does_not_undo_original(self):
        store = Store()
        with patch("proracle.ticket_mode.run_experiment_freeze", return_value={"old_study": 1}), \
             patch.object(store, "write_market_portfolio", side_effect=RuntimeError("private")):
            result = run_ticket_mode(store, INTAKE, FROZEN)
        self.assertEqual(result["old_study"], 1)
        self.assertEqual(result["market_errors"], 1)
        self.assertEqual(result["ticket_exists"], 1)


class CompactWiringTests(unittest.TestCase):
    def test_new_ticket_created_and_fallbacks(self):
        from tests import test_ticket_mode as tm
        from proracle import ticket_mode
        for outcome in ('created', 'off', 'error'):
            with self.subTest(outcome=outcome):
                class Shot(tm.FakeShotStore):
                    experiment_freeze = True
                    def market_config(self): return {}
                store = Shot(tm.records())
                sent = []
                def freeze(_store, _intake, reply):
                    self.assertEqual(len(store.appended), 1)
                    if outcome == 'error': raise RuntimeError('private')
                    if outcome == 'created':
                        reply('compact confirmation /market')
                        return {'market_created': 1}
                    return {'market_off': 1}
                with patch('proracle.ticket_mode.run_experiment_freeze', return_value={}), \
                     patch('proracle.market_freeze.run_market_freeze', side_effect=freeze):
                    result = ticket_mode.run_ticket_mode(store, tm.INTAKE, tm.NOW, sent.append)
                self.assertEqual(len(sent), 1)
                self.assertEqual('/market' in sent[0], outcome == 'created')
                if outcome == 'error': self.assertEqual(result['market_errors'], 1)
                store.exists = True
                with patch('proracle.ticket_mode.run_experiment_freeze', return_value={}), \
                     patch('proracle.market_freeze.run_market_freeze', return_value={'market_exists': 1}):
                    ticket_mode.run_ticket_mode(store, tm.INTAKE, tm.NOW, sent.append)
                self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main()
