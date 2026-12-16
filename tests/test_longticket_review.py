"""Offline tests for settling the long-ticket slates and sending the per-slate message
(proracle/longticket_review.py, the adapter's settlement methods, and the hook in proracle/review.py).

Synthetic data only. Nothing here can send a message: `send` is always a recording fake, and the adapter is driven by
a scripted transport.
"""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.error import HTTPError

from proracle import longticket as lt
from proracle import longticket_review as lr
from proracle import longticket_score as ls
from proracle import review as legacy_review
from proracle.supabase_adapter import StoredDataInconsistent, SupabaseRESTStore, SupabaseStoreError
from tests import test_longticket_freeze as base

NOW = datetime(2030, 1, 1, 19, 0, tzinfo=timezone.utc)
FROZEN = base.FROZEN
LAST_KICKOFF = FROZEN + timedelta(hours=5)


def frozen_slate(name: str = "8 Dec", slate: int = 4):
    legs = base.SYNTHETIC[name]
    freeze = lt.freeze_slate(base.make_source(legs, slate=slate))
    assert freeze is not None
    outcomes = {leg.fixture_id: base.PICK[legs[i][5]] for i, leg in enumerate(freeze.legs)}
    return ls.slate_from_freeze(freeze), outcomes


class FakeStore:
    """What the adapter returns, kept in memory, with the database function's idempotency rules."""

    def __init__(self, slate_input, outcomes, *, claim_result=True):
        self.slate_input = slate_input
        self.outcomes = dict(outcomes)
        self.final = {f: True for f in outcomes}
        self.nonfinal: dict[str, str] = {}
        self.kickoffs: dict[str, datetime] = {}
        self.latest: list[dict] = []
        self.claims: list[str] = []
        self.claim_result = claim_result
        self.deployed = True
        self.calls: list[str] = []
        self.version = 1

    # -- adapter surface --
    def experiment_slates_to_settle(self):
        if not self.deployed:
            return None
        last = self.latest[-1] if self.latest else None
        return [
            {
                "id": "s1", "ticket_id": "t1", "design_version": "lt-v1", "original_count": self.slate_input.n,
                "frozen_at": FROZEN.isoformat(), "latest_settlement_id": None if not last else f"set{len(self.latest)}",
                "latest_status": None if not last else last["status"], "latest_result_key": None if not last else last.get("result_key"),
                "latest_revision": len(self.latest), "latest_reason": None if not last else last.get("reason"), "message_claimed": bool(self.claims),
            }
        ]

    def experiment_scoring_input(self, slate_id):
        return self.slate_input, LAST_KICKOFF

    def experiment_leg_results(self, fixture_ids):
        out = {}
        for f in fixture_ids:
            if f in self.nonfinal:
                out[f] = ls.LegResult(f, "NONFINAL", result_id="rx", kickoff_at=LAST_KICKOFF, status=self.nonfinal[f])
            elif self.final.get(f):
                out[f] = ls.LegResult(f, "FINAL", self.outcomes[f], f"r{self.version}-{f[-3:]}", NOW - timedelta(hours=4), LAST_KICKOFF, "FINAL")
            else:
                out[f] = ls.LegResult(f, "NONE", kickoff_at=LAST_KICKOFF)
        return out

    def write_experiment_settlement(self, payload):
        self.calls.append("write:" + payload["status"])
        last = self.latest[-1] if self.latest else None
        if last and last["status"] == "EXCLUDED":
            return "EXISTS"
        if payload["status"] == "PENDING" and (not last or last["status"] == "PENDING"):
            return "EXISTS"
        if payload["status"] == "SETTLED" and last and last["status"] == "SETTLED" and last["result_key"] == payload["result_key"]:
            return "EXISTS"
        self.latest.append(dict(payload))
        return "CREATED"

    def experiment_latest_settlement_id(self, slate_id):
        return f"set{len(self.latest)}" if self.latest else None

    def claim_experiment_message(self, slate_id, settlement_id):
        self.calls.append("claim")
        if not self.claim_result or self.claims:
            return False
        self.claims.append(settlement_id)
        return True


class Sender:
    def __init__(self, fail_times=0, store=None):
        self.sent: list[str] = []
        self.fail_times = fail_times
        self.store = store
        self.claimed_when_sending: list[bool] = []

    def __call__(self, text):
        if self.store is not None:
            self.claimed_when_sending.append(bool(self.store.claims))
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("down")
        self.sent.append(text)


def run(store, send, *, dry=False, show=None, **kw):
    return lr.run_experiment_review(store, now=NOW, send=None if dry else send, dry_run=dry, show=show, sleep=lambda _s: None, **kw)


class MarketSuppression(unittest.TestCase):
    def test_weekly_runs_if_experiment_review_fails(self):
        from argparse import Namespace
        args = Namespace(dry_run=False, show_text=False)
        with patch('proracle.longticket_review.run_experiment_review', side_effect=RuntimeError('private')), \
             patch('proracle.review._weekly_step', return_value=0) as weekly:
            self.assertEqual(legacy_review._experiment_step(object(), lambda _: None, args, 'real'), 4)
        weekly.assert_called_once()

    def test_settlement_and_correction_persist_without_claim(self):
        slate, outcomes = frozen_slate()
        class MarketStore(FakeStore):
            def market_portfolios(self): return [{'ticket_id': 't1'}]
        store = MarketStore(slate, outcomes)
        sender = Sender()
        run(store, sender)
        self.assertEqual((len(store.latest), store.claims, sender.sent), (1, [], []))
        store.version += 1
        run(store, sender)
        self.assertEqual((len(store.latest), store.claims, sender.sent), (2, [], []))
        run(store, sender)
        self.assertEqual(len(store.latest), 2)


class Settling(unittest.TestCase):
    def setUp(self) -> None:
        self.slate, self.outcomes = frozen_slate()
        self.store = FakeStore(self.slate, self.outcomes)

    def test_a_settled_slate_is_recorded_and_messaged_once(self) -> None:
        sender = Sender(store=self.store)
        first = run(self.store, sender)
        self.assertEqual((first["experiment_settled"], first["experiment_revisions_written"], first["experiment_messages_sent"]), (1, 1, 1))
        self.assertEqual(len(sender.sent), 1)
        self.assertIn("3 picks short of the first prize tier", sender.sent[0])
        again = run(self.store, sender)
        self.assertEqual((again["experiment_revisions_written"], again["experiment_messages_sent"]), (0, 0))
        self.assertEqual(len(sender.sent), 1)
        self.assertEqual(len(self.store.latest), 1)

    def test_the_claim_is_written_before_the_send(self) -> None:
        sender = Sender(store=self.store)
        run(self.store, sender)
        self.assertEqual(sender.claimed_when_sending, [True])
        self.assertLess(self.store.calls.index("claim"), len(self.store.calls))

    def test_a_failed_send_stops_loudly_and_is_never_repeated(self) -> None:
        sender = Sender(fail_times=10, store=self.store)
        with self.assertRaises(lr.ExperimentReviewError):
            run(self.store, sender)
        self.assertEqual(len(self.store.claims), 1)
        ok = Sender()
        again = run(self.store, ok)
        self.assertEqual((again["experiment_messages_sent"], ok.sent), (0, []))

    def test_a_claim_held_by_another_run_sends_nothing(self) -> None:
        store = FakeStore(self.slate, self.outcomes, claim_result=False)
        sender = Sender()
        self.assertEqual(run(store, sender)["experiment_messages_sent"], 0)
        self.assertEqual(sender.sent, [])

    def test_a_failed_claim_sends_nothing_and_stops(self) -> None:
        class Broken(FakeStore):
            def claim_experiment_message(self, *a):
                raise SupabaseStoreError()

        sender = Sender()
        with self.assertRaises(lr.ExperimentReviewError):
            run(Broken(self.slate, self.outcomes), sender)
        self.assertEqual(sender.sent, [])

    def test_a_correction_is_the_next_revision_and_is_not_messaged_again(self) -> None:
        sender = Sender()
        run(self.store, sender)
        key = self.store.latest[0]["result_key"]
        first = next(iter(self.outcomes))
        self.store.outcomes[first] = "DRAW" if self.outcomes[first] != "DRAW" else "HOME_WIN"
        self.store.version = 2
        out = run(self.store, sender)
        self.assertEqual((out["experiment_corrections"], out["experiment_revisions_written"], out["experiment_messages_sent"]), (1, 1, 0))
        self.assertEqual(len(self.store.latest), 2)
        self.assertNotEqual(key, self.store.latest[1]["result_key"])
        self.assertEqual(len(sender.sent), 1)

    def test_pending_until_the_last_result_then_settles(self) -> None:
        last = list(self.outcomes)[-1]
        self.store.final[last] = False
        sender = Sender()
        out = run(self.store, sender)
        self.assertEqual((out["experiment_pending"], out["experiment_revisions_written"], sender.sent), (1, 0, []))
        self.store.final[last] = True
        self.assertEqual(run(self.store, sender)["experiment_settled"], 1)
        self.assertEqual(len(sender.sent), 1)

    def test_a_settled_slate_that_loses_a_result_returns_to_pending_once(self) -> None:
        sender = Sender()
        run(self.store, sender)
        self.store.final[list(self.outcomes)[0]] = False
        out = run(self.store, sender)
        self.assertEqual((out["experiment_pending"], out["experiment_revisions_written"]), (1, 1))
        self.assertEqual(self.store.latest[-1]["status"], "PENDING")
        self.assertEqual(run(self.store, sender)["experiment_revisions_written"], 0)
        self.store.final[list(self.outcomes)[0]] = True
        self.assertEqual(run(self.store, sender)["experiment_revisions_written"], 1)
        self.assertEqual(len(sender.sent), 1)

    def test_a_void_leg_excludes_the_slate_for_good_with_one_message(self) -> None:
        self.store.nonfinal[list(self.outcomes)[0]] = "CANCELLED"
        sender = Sender()
        out = run(self.store, sender)
        self.assertEqual((out["experiment_excluded"], out["experiment_messages_sent"]), (1, 1))
        self.assertIn("Excluded\nNot counted: a leg was cancelled.", sender.sent[0])
        del self.store.nonfinal[list(self.outcomes)[0]]  # the result turns up later: never re-admitted
        later = run(self.store, sender)
        self.assertEqual((later["experiment_excluded"], later["experiment_revisions_written"], later["experiment_messages_sent"]), (1, 0, 0))
        self.assertEqual(self.store.latest[-1]["status"], "EXCLUDED")

    def test_unsettled_after_fourteen_days_is_excluded(self) -> None:
        self.store.final[list(self.outcomes)[0]] = False
        sender = Sender()
        late = LAST_KICKOFF + timedelta(days=14, seconds=1)
        out = lr.run_experiment_review(self.store, now=late, send=sender, dry_run=False, sleep=lambda _s: None)
        self.assertEqual(out["experiment_excluded"], 1)
        self.assertIn("no full settlement 14 days after the last kickoff", sender.sent[0])

    def test_an_exclusion_whose_message_was_never_claimed_is_sent_on_a_later_run(self) -> None:
        self.store.nonfinal[list(self.outcomes)[0]] = "CANCELLED"
        sender = Sender()
        first = run(self.store, sender, max_messages=0)
        self.assertEqual((first["experiment_excluded"], first["experiment_left_for_next_run"], sender.sent), (1, 1, []))
        second = run(self.store, sender)
        self.assertEqual(second["experiment_messages_sent"], 1)
        self.assertIn("Excluded\nNot counted: a leg was cancelled.", sender.sent[0])
        self.assertEqual(run(self.store, sender)["experiment_messages_sent"], 0)
        self.assertEqual(len(self.store.latest), 1)

    def test_a_settled_slate_is_held_three_hours_so_a_quick_correction_lands_first(self) -> None:
        self.store.final  # every leg final, last result known 4 hours ago in FakeStore
        sender = Sender()
        early = lr.run_experiment_review(self.store, now=NOW - timedelta(hours=2), send=sender, dry_run=False, sleep=lambda _s: None)
        self.assertEqual((early["experiment_waiting"], early["experiment_revisions_written"], sender.sent), (1, 1, []))
        late = run(self.store, sender)
        self.assertEqual((late["experiment_waiting"], late["experiment_messages_sent"]), (0, 1))

    def test_abandoned_and_void_legs_wait_for_the_fourteen_day_limit(self) -> None:
        for status in ("ABANDONED", "VOID", "POSTPONED"):
            store = FakeStore(self.slate, self.outcomes)
            store.nonfinal[list(self.outcomes)[0]] = status
            out = run(store, Sender())
            self.assertEqual((out["experiment_pending"], out["experiment_excluded"], store.latest), (1, 0, []), status)

    def test_one_bad_slate_does_not_stop_the_next(self) -> None:
        class Two(FakeStore):
            def experiment_slates_to_settle(self):
                good = super().experiment_slates_to_settle()[0]
                return [{**good, "id": "bad"}, good]

            def experiment_scoring_input(self, slate_id):
                if slate_id == "bad":
                    raise StoredDataInconsistent()
                return super().experiment_scoring_input(slate_id)

        store = Two(self.slate, self.outcomes)
        sender = Sender()
        out = run(store, sender)
        self.assertEqual((out["experiment_slate_errors"], out["experiment_messages_sent"]), (1, 1))

    def test_a_dry_run_writes_claims_and_sends_nothing(self) -> None:
        shown: list[str] = []
        out = run(self.store, None, dry=True, show=shown.append)
        self.assertEqual(self.store.latest, [])
        self.assertEqual(self.store.claims, [])
        self.assertEqual(len(shown), 1)
        self.assertEqual(out["experiment_messages_sent"], 0)

    def test_a_real_run_without_a_sender_is_refused(self) -> None:
        with self.assertRaises(lr.ExperimentReviewError):
            lr.run_experiment_review(self.store, now=NOW, send=None, dry_run=False)

    def test_at_most_the_limit_per_run_and_the_rest_next_time(self) -> None:
        sender = Sender()
        out = run(self.store, sender, max_messages=0)
        self.assertEqual((out["experiment_left_for_next_run"], out["experiment_revisions_written"]), (1, 1))
        self.assertEqual(sender.sent, [])
        self.assertEqual(run(self.store, sender)["experiment_messages_sent"], 1)

    def test_not_deployed_is_reported_and_does_nothing(self) -> None:
        self.store.deployed = False
        self.assertEqual(run(self.store, Sender())["experiment_not_deployed"], 1)

    def test_a_non_informative_slate_is_counted(self) -> None:
        slate, outcomes = frozen_slate("28 Nov", 3)
        out = run(FakeStore(slate, outcomes), Sender())
        self.assertEqual((out["experiment_settled"], out["experiment_not_informative"]), (1, 1))

    def test_the_payload_carries_the_scores_flags_and_the_exact_probability(self) -> None:
        run(self.store, Sender())
        payload = self.store.latest[0]
        self.assertEqual(payload["scores"], {"DRAWS": 8, "UNDERDOGS": 6, "ORIGINAL": 5})
        self.assertEqual((payload["informative"], payload["portfolio_qualified"], payload["p_random"]), (False, False, 0.0))
        self.assertEqual(len(payload["results"]), 15)
        self.assertTrue(all({"outcome", "result_id"} == set(v) for v in payload["results"].values()))


# ---- the adapter ------------------------------------------------------------------------------------------


class Net:
    """A scripted PostgREST: serves each table's rows with its real total and honours the Range header."""

    def __init__(self, tables, *, rpc=None, post=None):
        self.tables = tables
        self.rpc = rpc or {}
        self.post = post or {}
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        url = request.full_url
        name = url.split("/rest/v1/")[1].split("?")[0]
        if request.get_method() == "POST":
            answer = self.post.get(name) or self.rpc.get(name.removeprefix("rpc/"))
            if isinstance(answer, int):
                raise HTTPError(url, answer, "x", {}, io.BytesIO(b'{"code":"23505"}'))
            if isinstance(answer, tuple):
                raise HTTPError(url, answer[0], "x", {}, io.BytesIO(json.dumps({"code": answer[1]}).encode()))
            return _Resp(answer)
        rows = self.tables.get(name, [])
        lo, hi = 0, len(rows)
        if "Range" in request.headers:
            a, b = request.headers["Range"].split("-")
            lo, hi = int(a), min(int(b) + 1, len(rows))
        return _Resp(rows[lo:hi], total=len(rows))


class _Resp:
    status = 200

    def __init__(self, body, total=None):
        self.body = b"" if body is None else json.dumps(body).encode()
        n = total if total is not None else (len(body) if isinstance(body, list) else 0)
        self.headers = {"Content-Type": "application/json", "Content-Range": f"0-{max(n - 1, 0)}/{n}"}

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return None

    def read(self):
        return self.body


def result_row(rid, fixture, status="FINAL", outcome="HOME_WIN", supersedes=None, observed="2030-01-01T20:00:00Z", kickoff="2030-01-01T14:00:00Z"):
    return {"id": rid, "fixture_id": fixture, "supersedes_result_id": supersedes, "status": status, "actual_outcome": outcome,
            "observed_at": observed, "source_retrieved_at": observed, "fixture": {"kickoff_at": kickoff}}


def store(page=2):
    return SupabaseRESTStore("https://p.example", "k", page_size=page)


class Adapter(unittest.TestCase):
    F = [f"00000000-0000-4000-8000-{i:012d}" for i in range(1, 6)]

    def test_leg_results_resolve_chains_and_read_across_a_page_boundary(self) -> None:
        f = self.F
        rows = [
            result_row("00000000-0000-4000-8000-0000000000a1", f[0]),
            result_row("00000000-0000-4000-8000-0000000000a2", f[1], outcome="HOME_WIN"),
            # a correction: the second version supersedes the first and wins
            result_row("00000000-0000-4000-8000-0000000000a3", f[1], outcome="DRAW", supersedes="00000000-0000-4000-8000-0000000000a2", observed="2030-01-01T22:00:00Z"),
            result_row("00000000-0000-4000-8000-0000000000a4", f[2], status="POSTPONED", outcome=None),
            # looks available before kickoff: quarantined, never replaced by an older version
            result_row("00000000-0000-4000-8000-0000000000a5", f[3], observed="2030-01-01T10:00:00Z"),
        ]
        fixtures = [{"id": x, "kickoff_at": "2030-01-01T14:00:00Z"} for x in f]
        net = Net({"results": rows, "fixtures": fixtures})
        with patch("proracle.supabase_adapter.urlopen", net):
            out = store(page=2).experiment_leg_results(f)
        self.assertEqual([out[x].kind for x in f], ["FINAL", "FINAL", "NONFINAL", "QUARANTINED", "NONE"])
        self.assertEqual((out[f[1]].outcome, out[f[1]].result_id), ("DRAW", "00000000-0000-4000-8000-0000000000a3"))
        self.assertEqual(out[f[2]].status, "POSTPONED")
        self.assertTrue(all(r.headers["Range"] for r in net.requests if r.get_method() == "GET" and "results" in r.full_url))
        pages = [r.headers["Range"] for r in net.requests if "/results" in r.full_url]
        self.assertEqual(pages, ["0-1", "2-3", "4-5"])  # three pages: the third holds the last row

    def test_a_truncated_page_is_an_error_not_a_small_dataset(self) -> None:
        class Short(Net):
            def __call__(self, request, timeout):
                resp = super().__call__(request, timeout)
                if "/results" in request.full_url and request.headers.get("Range") == "2-3":
                    resp.body = b"[]"
                return resp

        rows = [result_row(f"00000000-0000-4000-8000-0000000000b{i}", self.F[i]) for i in range(4)]
        with patch("proracle.supabase_adapter.urlopen", Short({"results": rows, "fixtures": []})):
            with self.assertRaises(SupabaseStoreError):
                store(page=2).experiment_leg_results(self.F[:4])

    def test_settlement_function_results(self) -> None:
        for answer, expected in (("CREATED", "CREATED"), ("EXISTS", "EXISTS")):
            with patch("proracle.supabase_adapter.urlopen", Net({}, rpc={"write_experiment_settlement": answer})):
                self.assertEqual(store().write_experiment_settlement({"slate_id": "s", "status": "PENDING"}), expected)
        with patch("proracle.supabase_adapter.urlopen", Net({}, rpc={"write_experiment_settlement": (404, "PGRST202")})):
            self.assertIsNone(store().write_experiment_settlement({}))
        with patch("proracle.supabase_adapter.urlopen", Net({}, rpc={"write_experiment_settlement": "SOMETHING"})):
            with self.assertRaises(SupabaseStoreError):
                store().write_experiment_settlement({})

    def test_a_claim_that_already_exists_is_false_not_an_error(self) -> None:
        with patch("proracle.supabase_adapter.urlopen", Net({}, post={"experiment_slate_messages": 409})):
            self.assertFalse(store().claim_experiment_message("s", "x"))
        with patch("proracle.supabase_adapter.urlopen", Net({}, post={"experiment_slate_messages": 500})):
            with self.assertRaises(SupabaseStoreError):
                store().claim_experiment_message("s", "x")
        with patch("proracle.supabase_adapter.urlopen", Net({}, post={"experiment_slate_messages": None})):
            self.assertTrue(store().claim_experiment_message("s", "x"))

    def test_the_slate_list_reports_the_latest_revision_and_claims(self) -> None:
        tables = {
            "experiment_slates": [{"id": "s1", "ticket_id": "t", "design_version": "lt-v1", "original_count": 10, "frozen_at": "2030-01-01T09:00:00Z"},
                                  {"id": "s2", "ticket_id": "t2", "design_version": "lt-v1", "original_count": 10, "frozen_at": "2030-01-02T09:00:00Z"}],
            "experiment_settlements": [{"id": "a", "slate_id": "s1", "revision": 1, "status": "SETTLED", "result_key": "k1"},
                                       {"id": "b", "slate_id": "s1", "revision": 2, "status": "PENDING", "result_key": None}],
            "experiment_slate_messages": [{"slate_id": "s1"}],
        }
        with patch("proracle.supabase_adapter.urlopen", Net(tables)):
            out = store().experiment_slates_to_settle()
        assert out is not None
        self.assertEqual([(s["latest_revision"], s["latest_status"], s["message_claimed"]) for s in out], [(2, "PENDING", True), (0, None, False)])

    def test_not_deployed_gives_none(self) -> None:
        class Gone(Net):
            def __call__(self, request, timeout):
                raise HTTPError(request.full_url, 404, "x", {}, io.BytesIO(b"{}"))

        with patch("proracle.supabase_adapter.urlopen", Gone({})):
            self.assertIsNone(store().experiment_slates_to_settle())

    def test_scoring_input_needs_both_entries_and_every_leg(self) -> None:
        with patch("proracle.supabase_adapter.urlopen", Net({"experiment_slate_legs": [], "experiment_entries": []})):
            with self.assertRaises(StoredDataInconsistent):
                store().experiment_scoring_input("s1")

    def test_a_full_run_through_the_adapter_never_writes_a_pick(self) -> None:
        slate, outcomes = frozen_slate()
        fixtures = [p.fixture_id for p in slate.original.picks]
        tables = {
            "experiment_slates": [{"id": "s1", "ticket_id": "t1", "design_version": "lt-v1", "original_count": 15, "frozen_at": FROZEN.isoformat().replace("+00:00", "Z")}],
            "experiment_settlements": [],
            "experiment_slate_messages": [],
            "experiment_slate_legs": [{"position": p.position, "fixture_id": p.fixture_id, "printed_kickoff_at": LAST_KICKOFF.isoformat().replace("+00:00", "Z")} for p in slate.original.picks],
            "experiment_entries": [{"id": "e1", "entry": "DRAWS", "changes_made": 3}, {"id": "e2", "entry": "UNDERDOGS", "changes_made": 3}],
            "experiment_entry_picks": [],
            "fixtures": [{"id": f, "kickoff_at": LAST_KICKOFF.isoformat().replace("+00:00", "Z")} for f in fixtures],
            "results": [result_row(f"00000000-0000-4000-8000-{i + 1000:012d}", f, outcome=outcomes[f], observed="2030-01-01T20:00:00Z", kickoff=LAST_KICKOFF.isoformat().replace("+00:00", "Z")) for i, f in enumerate(fixtures)],
        }

        class PerEntry(Net):
            def __call__(self, request, timeout):
                if "/experiment_entry_picks" in request.full_url:
                    entry = "e1" if "entry_id=eq.e1" in request.full_url else "e2"
                    side = slate.draws if entry == "e1" else slate.underdogs
                    self.tables["experiment_entry_picks"] = [
                        {"position": p.position, "fixture_id": p.fixture_id, "pick": p.pick, "a_pick": p.a_pick, "changed": p.changed,
                         "in_eligible_set": p.in_eligible_set, "underdog_side": p.underdog_side} for p in side.picks
                    ]
                return super().__call__(request, timeout)

        net = PerEntry(tables, rpc={"write_experiment_settlement": "CREATED"}, post={"experiment_slate_messages": None})
        net.tables["experiment_settlements"] = []
        sender = Sender()

        class LatestId(PerEntry):
            def __call__(self, request, timeout):
                if "/experiment_settlements" in request.full_url and "limit=1" in request.full_url:
                    return _Resp([{"id": "set1"}])
                return super().__call__(request, timeout)

        net = LatestId(tables, rpc={"write_experiment_settlement": "CREATED"}, post={"experiment_slate_messages": None})
        with patch("proracle.supabase_adapter.urlopen", net):
            out = lr.run_experiment_review(store(page=500), now=NOW + timedelta(days=1), send=sender, dry_run=False, sleep=lambda _s: None)
        self.assertEqual((out["experiment_settled"], out["experiment_messages_sent"], len(sender.sent)), (1, 1, 1))
        writes = [(r.get_method(), r.full_url.split("/rest/v1/")[1].split("?")[0]) for r in net.requests if r.get_method() != "GET"]
        self.assertEqual(sorted(writes), [("POST", "experiment_slate_messages"), ("POST", "rpc/write_experiment_settlement")])
        body = json.loads(next(r.data for r in net.requests if "rpc/write_experiment_settlement" in r.full_url))
        self.assertEqual(body["p"]["scores"], {"DRAWS": 8, "UNDERDOGS": 6, "ORIGINAL": 5})


class LegacyHook(unittest.TestCase):
    def args(self, dry=True):
        import argparse

        return argparse.Namespace(dry_run=dry, show_text=False)

    def test_a_failure_in_the_experiment_step_prints_the_class_only_and_exits_four(self) -> None:
        class Boom:
            def experiment_slates_to_settle(self):
                raise RuntimeError("https://secret.example/?key=SECRET-VALUE")

        err, out = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
            code = legacy_review._experiment_step(Boom(), lambda t: None, self.args(), "dry-run")
        self.assertEqual(code, 4)
        self.assertNotIn("SECRET", err.getvalue() + out.getvalue())
        self.assertIn("RuntimeError", err.getvalue())

    def test_a_database_failure_prints_its_fixed_label(self) -> None:
        class Down:
            def experiment_slates_to_settle(self):
                raise SupabaseStoreError(http_status=500)

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(legacy_review._experiment_step(Down(), lambda t: None, self.args(), "real"), 4)
        self.assertIn("PERSISTENCE_FAILED", err.getvalue())

    def test_a_slate_error_exits_four(self) -> None:
        class Bad:
            def experiment_slates_to_settle(self):
                return [{"id": "s", "latest_status": None, "message_claimed": False, "frozen_at": FROZEN.isoformat()}]

            def experiment_scoring_input(self, _):
                raise StoredDataInconsistent()

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(legacy_review._experiment_step(Bad(), lambda t: None, self.args(), "dry-run"), 4)
        self.assertIn("experiment_slate_errors=1", out.getvalue())

    def test_not_deployed_is_a_clean_exit(self) -> None:
        class Old:
            def experiment_slates_to_settle(self):
                return None

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(legacy_review._experiment_step(Old(), lambda t: None, self.args(), "dry-run"), 0)
        self.assertIn("experiment_not_deployed=1", out.getvalue())

    def test_the_legacy_review_text_is_unchanged_by_the_experiment(self) -> None:
        import inspect

        source = inspect.getsource(legacy_review.build_review) + inspect.getsource(legacy_review.run_review)
        self.assertNotIn("experiment", source.lower())


class MigrationContract(unittest.TestCase):
    ROOT = __import__("pathlib").Path(__file__).resolve().parents[1] / "supabase"
    MIGRATION = (ROOT / "migrations" / "20261212000000_proracle_experiment_settlement.sql").read_text(encoding="utf-8")
    ROLLBACK = (ROOT / "tests" / "rollback_experiment_settlement.sql").read_text(encoding="utf-8")
    VERIFY = (ROOT / "tests" / "verify_experiment_settlement.sql").read_text(encoding="utf-8")

    def test_the_function_is_invoker_pinned_and_limited_to_two_roles(self) -> None:
        m = self.MIGRATION
        self.assertIn("security invoker", m)
        self.assertNotIn("security definer", m.lower())
        self.assertEqual(m.count("set search_path = pg_catalog, pg_temp"), 1)
        self.assertIn("grant execute on function proracle.write_experiment_settlement(jsonb) to proracle_runtime, service_role;", m)
        self.assertIn("from public, anon, authenticated;", m)

    def test_tables_are_select_and_insert_only_with_row_level_security(self) -> None:
        m = self.MIGRATION
        self.assertIn("grant select, insert on table proracle.experiment_settlements, proracle.experiment_slate_messages to proracle_runtime, service_role;", m)
        self.assertNotRegex(m, r"grant[^;]*\b(update|delete)\b")
        self.assertEqual(m.count("enable row level security"), 2)

    def test_nothing_existing_is_altered(self) -> None:
        for line in self.MIGRATION.splitlines():
            stripped = line.strip().lower()
            self.assertFalse(stripped.startswith("alter table proracle.tickets") or stripped.startswith("alter table proracle.ticket_"), line)
            self.assertFalse(stripped.startswith("drop "), line)
        self.assertNotIn("update proracle.", self.MIGRATION.lower().replace("-- ", ""))

    def test_rollback_drops_exactly_what_the_migration_adds(self) -> None:
        r = self.ROLLBACK
        self.assertEqual(r.count("\ndrop "), 3)
        for name in ("write_experiment_settlement(jsonb)", "experiment_slate_messages", "experiment_settlements"):
            self.assertIn(name, r)
        self.assertIn("rollback refused", r)
        self.assertIn("allow_data_loss", r)

    def test_the_verify_script_covers_each_proof(self) -> None:
        v = self.VERIFY
        for needle in ("check 1 failed", "check 2 failed", "check 3 failed", "check 4 failed", "check 5 (", "check 6 failed", "check 7 failed", "check 8 failed", "rollback;"):
            self.assertIn(needle, v)
        self.assertEqual(v.count("check 5 ("), 12)


if __name__ == "__main__":
    unittest.main()
