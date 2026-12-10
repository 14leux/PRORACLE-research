"""Offline tests for the atomic ticket write (migration 20261210000000_proracle_write_ticket).

Synthetic data only; no network, no clock, no database. The database half (a real transaction, the
fault injection, concurrency and the forced rollback) is in supabase/tests/verify_write_ticket.sql and is
run against a disposable local database; the contract tests here read that SQL as text.
"""

from __future__ import annotations

import io
import json
import re
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import unquote

from proracle import ticket as tk
from proracle.rating import RATING_MODEL_NAME
from proracle.supabase_adapter import SupabaseRESTStore, SupabaseStoreError, StoredDataInconsistent

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "supabase" / "migrations" / "20261210000000_proracle_write_ticket.sql"
ROLLBACK = ROOT / "supabase" / "tests" / "rollback_write_ticket.sql"
VERIFY = ROOT / "supabase" / "tests" / "verify_write_ticket.sql"
NOW = datetime(2030, 1, 1, 9, 0, tzinfo=timezone.utc)
DAY = date(2030, 1, 1)
INTAKE = "00000000-0000-4000-8000-00000000aa01"
COUNTS = tk.DrawCounts(by_competition={"L1": (100, 40)}, total=1000, draws=250)


def cand(i: int) -> tk.Candidate:
    return tk.Candidate(
        fixture_id=f"fx-{i:03d}",
        competition_id="L1",
        kickoff_at=NOW + timedelta(hours=3 + i % 10),
        prediction_id=f"pred-{i:03d}",
        model_name=RATING_MODEL_NAME,
        home=0.5,
        draw=0.3,
        away=0.2,
    )


def simulated_ticket() -> tk.Ticket:
    ticket = tk.build_ticket([cand(i) for i in range(25)], COUNTS, DAY, NOW)
    assert ticket is not None
    return ticket


def screenshot_ticket(*, with_b: bool, b_count: int | None = None) -> tk.Ticket:
    """A screenshot ticket: arms A and C for every fixture, plus arm B rows when asked."""
    base = simulated_ticket()
    picks = list(base.picks)
    if with_b:
        fixtures = base.fixtures[: b_count if b_count is not None else len(base.fixtures)]
        by_fixture = {p.fixture_id: p for p in base.picks if p.arm == "A"}
        for fixture_id in fixtures:
            a = by_fixture[fixture_id]
            picks.append(
                replace(a, arm="B", arm_version="rule-v1", pick="DRAW", source_prediction_id=None, adjustment="FORCED_DRAW")
            )
    return replace(
        base,
        ticket_kind="SCREENSHOT",
        intake_id=INTAKE,
        picks=tuple(picks),
        last_kickoff_at=NOW + timedelta(hours=12),
        review_due_at=NOW + timedelta(hours=48),
    )


class Response:
    status = 200
    headers = {"Content-Type": "application/json"}

    def __init__(self, body: object = None, status: int = 200):
        self.body = b"" if body is None else json.dumps(body).encode()
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return None

    def read(self):
        return self.body


class Transport:
    """Fake urlopen: answers by URL fragment, records every request."""

    def __init__(self, routes: dict[str, object] | None = None, default: object = None):
        self.routes = routes or {}
        self.default = default
        self.requests: list = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        for fragment, answer in self.routes.items():
            if fragment in request.full_url:
                if isinstance(answer, int):
                    raise HTTPError(request.full_url, answer, "x", {}, None)  # type: ignore[arg-type]
                if isinstance(answer, tuple):  # (status, error body)
                    raise HTTPError(request.full_url, answer[0], "x", {}, io.BytesIO(answer[1].encode()))  # type: ignore[arg-type]
                return Response(answer)
        return Response(self.default)

    def paths(self) -> list[str]:
        return [r.full_url.split("/rest/v1/")[1].split("?")[0] for r in self.requests]


def store(atomic: bool = True) -> SupabaseRESTStore:
    return SupabaseRESTStore("https://p.example", "k", atomic_ticket_write=atomic)


class AtomicWriteTests(unittest.TestCase):
    def test_one_request_carries_the_ticket_its_fixtures_and_its_picks(self) -> None:
        ticket = screenshot_ticket(with_b=True)
        net = Transport({"rpc/write_ticket": "CREATED"})
        with patch("proracle.supabase_adapter.urlopen", net):
            store().append_ticket(ticket)
        self.assertEqual(net.paths(), ["rpc/write_ticket"])
        request = net.requests[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Content-profile"), "proracle")
        body = json.loads(request.data)
        self.assertEqual(set(body), {"p_ticket", "p_fixtures", "p_picks"})
        self.assertEqual(body["p_ticket"]["id"], ticket.ticket_id)
        self.assertEqual(body["p_ticket"]["intake_id"], INTAKE)
        self.assertEqual(body["p_ticket"]["fixture_count"], len(ticket.fixtures))
        self.assertEqual([f["fixture_id"] for f in body["p_fixtures"]], list(ticket.fixtures))
        self.assertEqual(len(body["p_picks"]), len(ticket.picks))

    def test_every_pick_row_has_the_same_keys(self) -> None:
        # PostgREST refuses a batch whose objects differ in keys (Lesson 182); the function reads the same
        # keys from every row, so arms A and C carry a null adjustment next to arm B's value.
        for ticket in (screenshot_ticket(with_b=True), screenshot_ticket(with_b=False), simulated_ticket()):
            net = Transport({"rpc/write_ticket": "CREATED"})
            with patch("proracle.supabase_adapter.urlopen", net):
                store().append_ticket(ticket)
            picks = json.loads(net.requests[0].data)["p_picks"]
            self.assertEqual(len({tuple(sorted(p)) for p in picks}), 1)
            self.assertIn("adjustment", picks[0])

    def test_the_simulated_ticket_head_is_unchanged_without_an_intake(self) -> None:
        net = Transport({"rpc/write_ticket": "CREATED"})
        with patch("proracle.supabase_adapter.urlopen", net):
            store().append_ticket(simulated_ticket())
        head = json.loads(net.requests[0].data)["p_ticket"]
        self.assertNotIn("intake_id", head)
        self.assertNotIn("last_kickoff_at", head)

    def test_a_fault_leaves_no_partial_write_and_the_error_is_raised(self) -> None:
        net = Transport({"rpc/write_ticket": 500})
        with patch("proracle.supabase_adapter.urlopen", net):
            with self.assertRaises(SupabaseStoreError):
                store().append_ticket(screenshot_ticket(with_b=False))
        self.assertEqual(net.paths(), ["rpc/write_ticket"])  # no legacy fallback, nothing else sent

    def test_a_rejection_from_the_function_is_raised_not_hidden_by_the_fallback(self) -> None:
        for status in (400, 401, 403, 409, 422):
            net = Transport({"rpc/write_ticket": status})
            with patch("proracle.supabase_adapter.urlopen", net):
                with self.assertRaises(SupabaseStoreError):
                    store().append_ticket(screenshot_ticket(with_b=False))
            self.assertEqual(net.paths(), ["rpc/write_ticket"], status)

    def test_a_database_without_the_migration_gets_the_old_three_requests(self) -> None:
        ticket = screenshot_ticket(with_b=True)
        net = Transport({"rpc/write_ticket": (404, '{"code":"PGRST202","message":"Could not find the function"}')})
        with patch("proracle.supabase_adapter.urlopen", net):
            store().append_ticket(ticket)
        self.assertEqual(net.paths(), ["rpc/write_ticket", "tickets", "ticket_fixtures", "ticket_arm_picks"])

    def test_a_404_that_is_not_a_missing_function_is_not_a_reason_to_fall_back(self) -> None:
        # PostgREST also answers 404 for some errors raised inside a function (a missing relation, say).
        for body in ('{"code":"42P01","message":"relation missing"}', "not json", ""):
            net = Transport({"rpc/write_ticket": (404, body)})
            with patch("proracle.supabase_adapter.urlopen", net):
                with self.assertRaises(SupabaseStoreError):
                    store().append_ticket(screenshot_ticket(with_b=False))
            self.assertEqual(net.paths(), ["rpc/write_ticket"], body)

    def test_a_stranded_ticket_is_reported_as_a_data_problem_not_an_outage(self) -> None:
        net = Transport({"rpc/write_ticket": (400, '{"code":"PR001","message":"exists but is incomplete"}')})
        with patch("proracle.supabase_adapter.urlopen", net):
            with self.assertRaises(StoredDataInconsistent) as caught:
                store().append_ticket(screenshot_ticket(with_b=False))
        self.assertEqual(caught.exception.exit_code, 5)
        self.assertEqual(net.paths(), ["rpc/write_ticket"])

    def test_the_error_keeps_only_a_fixed_format_code_never_the_body_text(self) -> None:
        net = Transport({"rpc/write_ticket": (400, '{"code":"secret value here","message":"a secret"}')})
        with patch("proracle.supabase_adapter.urlopen", net):
            with self.assertRaises(SupabaseStoreError) as caught:
                store().append_ticket(screenshot_ticket(with_b=False))
        self.assertIsNone(caught.exception.db_code)
        self.assertNotIn("secret", str(caught.exception))

    def test_the_answer_says_whether_it_wrote_or_found_the_ticket(self) -> None:
        for answer in ("CREATED", "EXISTS"):
            net = Transport({"rpc/write_ticket": answer})
            with patch("proracle.supabase_adapter.urlopen", net):
                self.assertEqual(store().append_ticket(screenshot_ticket(with_b=False)), answer)
        net = Transport()
        with patch("proracle.supabase_adapter.urlopen", net):
            self.assertIsNone(store(atomic=False).append_ticket(screenshot_ticket(with_b=False)))

    def test_every_pick_row_matches_the_legacy_row_value_for_value(self) -> None:
        ticket = screenshot_ticket(with_b=True)
        atomic, legacy = Transport({"rpc/write_ticket": "CREATED"}), Transport()
        with patch("proracle.supabase_adapter.urlopen", atomic):
            store().append_ticket(ticket)
        with patch("proracle.supabase_adapter.urlopen", legacy):
            store(atomic=False).append_ticket(ticket)
        new = json.loads(atomic.requests[0].data)["p_picks"]
        old = json.loads(legacy.requests[2].data)
        self.assertEqual(new, [{k: v for k, v in row.items() if k != "ticket_id"} for row in old])
        self.assertTrue(all(row["frozen_at"] and row["kickoff_at"] for row in new))
        old_head = json.loads(legacy.requests[0].data)
        self.assertEqual(json.loads(atomic.requests[0].data)["p_ticket"], old_head)
        self.assertEqual(json.loads(atomic.requests[0].data)["p_fixtures"], json.loads(legacy.requests[1].data))

    def test_without_the_flag_the_old_path_is_used_and_the_function_is_never_called(self) -> None:
        net = Transport()
        with patch("proracle.supabase_adapter.urlopen", net):
            store(atomic=False).append_ticket(screenshot_ticket(with_b=False))
        self.assertEqual(net.paths(), ["tickets", "ticket_fixtures", "ticket_arm_picks"])

    def test_only_the_named_function_can_be_called(self) -> None:
        with self.assertRaises(ValueError):
            store()._rpc("drop_everything", {})

    def test_the_retried_write_of_a_complete_ticket_is_accepted(self) -> None:
        net = Transport({"rpc/write_ticket": "EXISTS"})
        with patch("proracle.supabase_adapter.urlopen", net):
            store().append_ticket(screenshot_ticket(with_b=False))  # no error, no second ticket
        self.assertEqual(net.paths(), ["rpc/write_ticket"])


def head_rows(count: int = 20):
    return [{"id": "t1", "fixture_count": count}]


def fixture_rows(n: int):
    return [{"fixture_id": f"f{i}"} for i in range(n)]


def pick_rows(a: int, c: int):
    return [{"arm": "A", "fixture_id": f"f{i}"} for i in range(a)] + [
        {"arm": "C", "fixture_id": f"f{i}"} for i in range(c)
    ]


class CompletenessTests(unittest.TestCase):
    def exists(self, *, head, fixtures, picks, atomic: bool = True) -> bool:
        net = Transport({"/tickets?": head, "/ticket_fixtures?": fixtures, "/ticket_arm_picks?": picks})
        with patch("proracle.supabase_adapter.urlopen", net):
            return store(atomic).screenshot_ticket_exists(INTAKE)

    def test_no_head_row_means_no_ticket(self) -> None:
        self.assertFalse(self.exists(head=[], fixtures=[], picks=[]))

    def test_a_full_ticket_exists(self) -> None:
        self.assertTrue(self.exists(head=head_rows(), fixtures=fixture_rows(20), picks=pick_rows(20, 20)))

    def test_a_head_with_too_few_fixtures_is_not_a_ticket(self) -> None:
        self.assertFalse(self.exists(head=head_rows(), fixtures=fixture_rows(7), picks=pick_rows(20, 20)))

    def test_a_head_with_no_picks_is_not_a_ticket(self) -> None:
        self.assertFalse(self.exists(head=head_rows(), fixtures=fixture_rows(20), picks=[]))

    def test_a_head_with_short_arm_a_or_arm_c_is_not_a_ticket(self) -> None:
        self.assertFalse(self.exists(head=head_rows(), fixtures=fixture_rows(20), picks=pick_rows(19, 20)))
        self.assertFalse(self.exists(head=head_rows(), fixtures=fixture_rows(20), picks=pick_rows(20, 0)))

    def test_the_count_boundary_is_exact(self) -> None:
        # One fixture short, one too many, and the same fixture repeated all fail; exactly 20 distinct passes.
        self.assertFalse(self.exists(head=head_rows(), fixtures=fixture_rows(19), picks=pick_rows(20, 20)))
        self.assertFalse(self.exists(head=head_rows(), fixtures=fixture_rows(21), picks=pick_rows(20, 20)))
        repeated = [{"arm": "A", "fixture_id": "f0"}] * 20 + [{"arm": "C", "fixture_id": f"f{i}"} for i in range(20)]
        self.assertFalse(self.exists(head=head_rows(), fixtures=fixture_rows(20), picks=repeated))
        self.assertTrue(self.exists(head=head_rows(), fixtures=fixture_rows(20), picks=pick_rows(20, 20)))

    def test_fewer_arm_b_picks_do_not_make_a_ticket_incomplete(self) -> None:
        # A league-scoped rule writes fewer arm B rows than fixtures on purpose (audit finding 11). Only arms
        # A and C are asked for, so B can never make a good ticket look incomplete.
        with_b = pick_rows(20, 20) + [{"arm": "B", "fixture_id": "f0"}]  # one B row, 19 fixtures without one
        net = Transport({"/tickets?": head_rows(), "/ticket_fixtures?": fixture_rows(20), "/ticket_arm_picks?": with_b})
        with patch("proracle.supabase_adapter.urlopen", net):
            self.assertTrue(store().screenshot_ticket_exists(INTAKE))
        picks_url = [r.full_url for r in net.requests if "/ticket_arm_picks?" in r.full_url][0]
        self.assertIn("arm=in.(A,C)", unquote(picks_url))

    def test_the_simulated_ticket_check_is_completeness_aware_too(self) -> None:
        net = Transport({"/tickets?": head_rows(), "/ticket_fixtures?": fixture_rows(3), "/ticket_arm_picks?": pick_rows(20, 20)})
        with patch("proracle.supabase_adapter.urlopen", net):
            self.assertFalse(store().ticket_exists(DAY, "sim-v1"))
        net = Transport({"/tickets?": head_rows(), "/ticket_fixtures?": fixture_rows(20), "/ticket_arm_picks?": pick_rows(20, 20)})
        with patch("proracle.supabase_adapter.urlopen", net):
            self.assertTrue(store().ticket_exists(DAY, "sim-v1"))

    def test_without_the_flag_the_head_row_alone_still_answers(self) -> None:
        net = Transport({"/tickets?": [{"id": "t1"}]})
        with patch("proracle.supabase_adapter.urlopen", net):
            self.assertTrue(store(atomic=False).screenshot_ticket_exists(INTAKE))
        self.assertEqual(len(net.requests), 1)


def _sql(text: str) -> str:
    text = re.sub(r"--[^\n]*", "", text)
    return re.sub(r"\s+", " ", text).strip().lower()


class WiringTests(unittest.TestCase):
    """The entry points that write tickets must turn the atomic write on."""

    def test_ticket_mode_and_the_self_hosted_runner_build_the_store_with_the_flag(self) -> None:
        root = Path(__file__).resolve().parent.parent / "proracle"
        for name in ("ticket_mode.py", "self_hosted.py"):
            text = (root / name).read_text(encoding="utf-8")
            call = re.search(r"SupabaseRESTStore\((.*?)\n\s*\)", text, re.S)
            self.assertIsNotNone(call, name)
            self.assertIn("atomic_ticket_write=True", call.group(1), name)

    def test_a_found_ticket_is_counted_as_existing_not_created(self) -> None:
        class Store:
            def ticket_exists(self, d, v):
                return False

            def active_rules(self):
                return []

            def ticket_pool(self, *a):
                return []

            def draw_counts(self):
                return {}

            def append_ticket(self, ticket):
                return "EXISTS"

        now = datetime(2030, 1, 1, 12, tzinfo=timezone.utc)
        with patch.object(tk, "build_ticket", return_value=simulated_ticket()):
            summary = tk.run_daily_ticket(Store(), now)
        self.assertEqual((summary["ticket_exists"], summary["ticket_created"], summary["ticket_errors"]), (1, 0, 0))


class MigrationContractTests(unittest.TestCase):
    sql = _sql(MIGRATION.read_text(encoding="utf-8"))

    def test_the_function_runs_with_the_callers_rights_and_a_pinned_search_path(self) -> None:
        self.assertIn("create or replace function proracle.write_ticket(p_ticket jsonb, p_fixtures jsonb, p_picks jsonb)", self.sql)
        self.assertIn("security invoker", self.sql)
        self.assertNotIn("security definer", self.sql)
        self.assertIn("set search_path = pg_catalog, pg_temp", self.sql)

    def test_execute_goes_only_to_the_roles_that_insert_today(self) -> None:
        self.assertIn("revoke all on function proracle.write_ticket(jsonb, jsonb, jsonb) from public, anon, authenticated", self.sql)
        grants = re.findall(r"grant execute on function proracle\.write_ticket\(jsonb, jsonb, jsonb\) to ([a-z_, ]+);", self.sql)
        self.assertEqual(len(grants), 1)
        self.assertEqual({g.strip() for g in grants[0].split(",")}, {"proracle_runtime", "service_role"})

    def test_it_serialises_concurrent_runs_and_refuses_a_stranded_ticket(self) -> None:
        self.assertIn("pg_advisory_xact_lock", self.sql)
        self.assertIn("raise exception", self.sql)
        self.assertIn("'created'", self.sql)
        self.assertIn("'exists'", self.sql)

    def test_it_checks_completeness_without_requiring_arm_b(self) -> None:
        self.assertIn("arm in ('a', 'c')", self.sql)
        self.assertNotIn("arm = 'b'", self.sql)

    def test_the_insert_lists_are_explicit_and_the_api_cache_is_reloaded(self) -> None:
        for table in ("proracle.tickets", "proracle.ticket_fixtures", "proracle.ticket_arm_picks"):
            self.assertRegex(self.sql, rf"insert into {re.escape(table)} \(")
        self.assertNotIn("jsonb_populate_record", self.sql)
        self.assertIn("notify pgrst", self.sql)

    def test_the_rollback_drops_only_the_function_and_the_verify_script_covers_the_proofs(self) -> None:
        rollback = _sql(ROLLBACK.read_text(encoding="utf-8"))
        self.assertIn("drop function if exists proracle.write_ticket(jsonb, jsonb, jsonb)", rollback)
        self.assertNotIn("drop table", rollback)
        verify = VERIFY.read_text(encoding="utf-8").lower()  # comments included: the concurrent proof is described there
        for proof in ("fault", "retry", "stranded", "league-scoped", "invoker", "concurrent"):
            self.assertIn(proof, verify, proof)


if __name__ == "__main__":
    unittest.main()
