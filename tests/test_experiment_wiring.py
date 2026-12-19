"""Offline tests for the experiment freeze wiring: the adapter reads and writes, the kill switch, ticket mode,
the migration's SQL contract and the odds policy (decision 0006).

Synthetic data only. The database half (a real transaction, the fault injection, the repeat and activation
rules, the privileges) is supabase/tests/verify_experiment_freeze.sql, run against a disposable local database;
the contract tests here read that SQL as text.
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import re
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError


from tests import test_longticket_freeze as base
from proracle import longticket as lt  # noqa: E402
from proracle import ticket_mode as tm  # noqa: E402
from proracle.supabase_adapter import SupabaseRESTStore, SupabaseStoreError, StoredDataInconsistent  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = (ROOT / "supabase" / "migrations" / "20261211000000_proracle_experiment_freeze.sql").read_text(encoding="utf-8")
ROLLBACK = (ROOT / "supabase" / "tests" / "rollback_experiment_freeze.sql").read_text(encoding="utf-8")
VERIFY = (ROOT / "supabase" / "tests" / "verify_experiment_freeze.sql").read_text(encoding="utf-8")
FROZEN = base.FROZEN


def iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class Response:
    status = 200

    def __init__(self, body: object = None, status: int = 200):
        self.body = b"" if body is None else json.dumps(body).encode()
        self.status = status
        total = len(body) if isinstance(body, list) else 0
        self.headers = {"Content-Type": "application/json", "Content-Range": f"0-{max(total - 1, 0)}/{total}"}

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return None

    def read(self):
        return self.body


class Transport:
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
                if isinstance(answer, tuple):
                    raise HTTPError(request.full_url, answer[0], "x", {}, io.BytesIO(answer[1].encode()))  # type: ignore[arg-type]
                return Response(answer)
        return Response(self.default)

    def paths(self) -> list[str]:
        return [r.full_url.split("/rest/v1/")[1].split("?")[0] for r in self.requests]


def db_routes(source: lt.FreezeSource, *, switch=None, outcome: object = "CREATED") -> dict[str, object]:
    """What PostgREST would return for the rows a synthetic source was built from."""
    switch = switch if switch is not None else [{"id": 1, "changed_at": iso(FROZEN - timedelta(days=1)), "state": "ON"}]
    t = source.ticket
    return {
        "/rest/v1/experiment_switch_log": switch,
        "/rest/v1/tickets?": [
            {"id": t.ticket_id, "ticket_kind": t.ticket_kind, "design_version": t.design_version,
             "frozen_at": iso(t.frozen_at), "fixture_count": t.fixture_count, "intake_id": t.intake_id}
        ],
        "/rest/v1/intake_tickets?": [
            {"id": source.intake.intake_id, "kind": source.intake.kind, "received_at": iso(source.intake.received_at),
             "rows_read": source.intake.rows_read, "rows_kept": source.intake.rows_kept}
        ],
        "/rest/v1/intake_ticket_rows": [
            {"position": r.position, "home_team": r.home_team, "away_team": r.away_team, "kickoff_at": iso(r.printed_kickoff),
             "home_odds": None if r.odds is None else r.odds[0], "draw_odds": None if r.odds is None else r.odds[1],
             "away_odds": None if r.odds is None else r.odds[2], "matched_fixture_id": r.fixture_id, "observed_at": iso(r.observed_at)}
            for r in source.rows
        ],
        "/rest/v1/ticket_arm_picks": [
            {"fixture_id": a.fixture_id, "pick": a.pick, "source_prediction_id": a.source_prediction_id, "kickoff_at": iso(a.kickoff_at)}
            for a in source.arm_a
        ],
        "/rest/v1/fixtures": [{"id": f, "kickoff_at": iso(k)} for f, k in source.fixture_kickoffs.items()],
        "/rest/v1/predictions": [
            {"id": p.prediction_id, "fixture_id": p.fixture_id, "predicted_at": iso(p.predicted_at), "kickoff_at": iso(p.kickoff_at),
             "home_win_probability": p.home, "draw_probability": p.draw, "away_win_probability": p.away}
            for p in source.predictions.values()
        ],
        "rpc/write_experiment": outcome,
    }


def store(flag: bool = True) -> SupabaseRESTStore:
    return SupabaseRESTStore("https://p.example", "k", experiment_freeze=flag)


def source_for(name: str = "26 Nov", slate: int = 1) -> lt.FreezeSource:
    return base.make_source(base.SYNTHETIC[name], slate=slate)


class KillSwitch(unittest.TestCase):
    def rows(self, *items):
        return [(FROZEN + timedelta(hours=h), s) for h, s in items]

    def test_default_is_off(self) -> None:
        self.assertEqual(lt.switch_state_at([], FROZEN), "OFF")

    def test_state_is_the_latest_row_at_or_before_the_time(self) -> None:
        rows = self.rows((0, "ON"), (10, "OFF"), (20, "ON"))
        for hours, expected in ((-1, "OFF"), (0, "ON"), (9, "ON"), (10, "OFF"), (19, "OFF"), (20, "ON"), (500, "ON")):
            self.assertEqual(lt.switch_state_at(rows, FROZEN + timedelta(hours=hours)), expected, hours)

    def test_unsorted_log_gives_the_same_answer(self) -> None:
        rows = self.rows((20, "ON"), (0, "ON"), (10, "OFF"))
        self.assertEqual(lt.switch_state_at(rows, FROZEN + timedelta(hours=15)), "OFF")

    def test_off_at_the_freeze_writes_nothing_even_if_the_switch_is_on_now(self) -> None:
        source = source_for()
        late_on = [{"id": 1, "changed_at": iso(FROZEN + timedelta(seconds=1)), "state": "ON"}]
        net = Transport(db_routes(source, switch=late_on))
        with patch("proracle.supabase_adapter.urlopen", net):
            out = lt.run_experiment_freeze(store(), source.intake.intake_id)
        self.assertEqual(out["experiment_off"], 1)
        self.assertNotIn("rpc/write_experiment", net.paths())
        self.assertNotIn("intake_tickets", net.paths())  # no reads either: the switch is checked first

    def test_no_switch_rows_means_off(self) -> None:
        source = source_for()
        net = Transport(db_routes(source, switch=[]))
        with patch("proracle.supabase_adapter.urlopen", net):
            out = lt.run_experiment_freeze(store(), source.intake.intake_id)
        self.assertEqual((out["experiment_off"], out["experiment_written"]), (1, 0))
        self.assertNotIn("rpc/write_experiment", net.paths())

    def test_an_unapplied_migration_is_reported_not_raised(self) -> None:
        source = source_for()
        routes = db_routes(source)
        routes["/rest/v1/experiment_switch_log"] = (404, '{"code":"PGRST205","message":"no table"}')
        with patch("proracle.supabase_adapter.urlopen", Transport(routes)):
            out = lt.run_experiment_freeze(store(), source.intake.intake_id)
        self.assertEqual(out["experiment_not_deployed"], 1)

    def test_a_missing_function_is_reported_not_raised(self) -> None:
        source = source_for()
        routes = db_routes(source)
        routes["rpc/write_experiment"] = (404, '{"code":"PGRST202","message":"no function"}')
        with patch("proracle.supabase_adapter.urlopen", Transport(routes)):
            out = lt.run_experiment_freeze(store(), source.intake.intake_id)
        self.assertEqual((out["experiment_not_deployed"], out["experiment_written"]), (1, 0))

    def test_the_database_can_still_say_off(self) -> None:
        source = source_for()
        with patch("proracle.supabase_adapter.urlopen", Transport(db_routes(source, outcome="SWITCH_OFF"))):
            out = lt.run_experiment_freeze(store(), source.intake.intake_id)
        self.assertEqual((out["experiment_off"], out["experiment_written"]), (1, 0))


class ReadsAndWrites(unittest.TestCase):
    def test_what_is_sent_equals_what_was_frozen_value_for_value(self) -> None:
        for index, name in enumerate(base.SYNTHETIC, start=1):
            source = source_for(name, index)
            expected = lt.freeze_slate(source)
            assert expected is not None
            net = Transport(db_routes(source))
            with patch("proracle.supabase_adapter.urlopen", net):
                out = lt.run_experiment_freeze(store(), source.intake.intake_id)
            self.assertEqual(out["experiment_written"], 1, name)
            sent = [r for r in net.requests if "rpc/write_experiment" in r.full_url]
            self.assertEqual(len(sent), 1)
            self.assertEqual(json.loads(sent[0].data), json.loads(json.dumps(lt.to_payload(expected))), name)
            self.assertEqual(sent[0].get_header("Content-profile"), "proracle")
            self.assertEqual(set(json.loads(sent[0].data)), {"p_slate", "p_legs", "p_entries", "p_picks"})

    def test_the_freeze_is_read_from_the_stored_rows_not_the_clock(self) -> None:
        source = source_for()
        net = Transport(db_routes(source))
        with patch("proracle.supabase_adapter.urlopen", net), patch("proracle.longticket.datetime") as clock:
            clock.now.side_effect = AssertionError("the freeze must not read the clock")
            lt.run_experiment_freeze(store(), source.intake.intake_id)
        sent = json.loads(next(r for r in net.requests if "rpc/write_experiment" in r.full_url).data)
        self.assertEqual(sent["p_slate"]["frozen_at"], iso(FROZEN))

    def test_a_retry_with_a_later_clock_sends_the_same_payload(self) -> None:
        source = source_for()
        bodies = []
        for _ in range(2):
            net = Transport(db_routes(source))
            with patch("proracle.supabase_adapter.urlopen", net):
                lt.run_experiment_freeze(store(), source.intake.intake_id)
            bodies.append(next(r for r in net.requests if "rpc/write_experiment" in r.full_url).data)
        self.assertEqual(bodies[0], bodies[1])

    def test_existing_and_created_are_told_apart(self) -> None:
        source = source_for()
        with patch("proracle.supabase_adapter.urlopen", Transport(db_routes(source, outcome="EXISTS"))):
            out = lt.run_experiment_freeze(store(), source.intake.intake_id)
        self.assertEqual((out["experiment_exists"], out["experiment_written"]), (1, 0))

    def test_a_slate_kind_read_is_excluded_and_nothing_is_sent(self) -> None:
        source = base.make_source(base.SYNTHETIC["26 Nov"], kind="SLATE")
        net = Transport(db_routes(source))
        with patch("proracle.supabase_adapter.urlopen", net):
            out = lt.run_experiment_freeze(store(), source.intake.intake_id)
        self.assertEqual(out["experiment_excluded"], 1)
        self.assertNotIn("rpc/write_experiment", net.paths())

    def test_a_simulated_ticket_is_excluded(self) -> None:
        source = base.make_source(base.SYNTHETIC["26 Nov"], ticket_kind="SIMULATED")
        net = Transport(db_routes(source))
        with patch("proracle.supabase_adapter.urlopen", net):
            out = lt.run_experiment_freeze(store(), source.intake.intake_id)
        self.assertEqual(out["experiment_excluded"], 1)
        self.assertNotIn("rpc/write_experiment", net.paths())

    def test_no_stored_ticket_means_nothing_to_freeze(self) -> None:
        source = source_for()
        routes = db_routes(source)
        routes["/rest/v1/tickets?"] = []
        net = Transport(routes)
        with patch("proracle.supabase_adapter.urlopen", net):
            out = lt.run_experiment_freeze(store(), source.intake.intake_id)
        self.assertEqual(out["experiment_excluded"], 1)

    def test_a_late_prediction_in_the_database_makes_the_slate_ineligible_in_the_payload(self) -> None:
        source = source_for()
        routes = db_routes(source)
        first = routes["/rest/v1/predictions"][0]  # type: ignore[index]
        first["predicted_at"] = iso(FROZEN + timedelta(minutes=1))
        net = Transport(routes)
        with patch("proracle.supabase_adapter.urlopen", net):
            lt.run_experiment_freeze(store(), source.intake.intake_id)
        sent = json.loads(next(r for r in net.requests if "rpc/write_experiment" in r.full_url).data)
        self.assertEqual(sent["p_slate"]["eligibility_status"], "INELIGIBLE")
        self.assertEqual((sent["p_entries"], sent["p_picks"]), ([], []))

    def test_a_stranded_experiment_is_a_data_problem(self) -> None:
        source = source_for()
        routes = db_routes(source)
        routes["rpc/write_experiment"] = (400, '{"code":"PR001","message":"incomplete"}')
        with patch("proracle.supabase_adapter.urlopen", Transport(routes)):
            with self.assertRaises(StoredDataInconsistent):
                lt.run_experiment_freeze(store(), source.intake.intake_id)

    def test_other_database_errors_are_raised_and_keep_only_a_code(self) -> None:
        source = source_for()
        for status in (400, 401, 403, 409, 500):
            routes = db_routes(source)
            routes["rpc/write_experiment"] = (status, '{"code":"22023","message":"secret text"}')
            with patch("proracle.supabase_adapter.urlopen", Transport(routes)):
                with self.assertRaises(SupabaseStoreError) as caught:
                    lt.run_experiment_freeze(store(), source.intake.intake_id)
            self.assertNotIn("secret", str(caught.exception))

    def test_a_404_that_is_not_a_missing_function_is_not_not_deployed(self) -> None:
        source = source_for()
        routes = db_routes(source)
        routes["rpc/write_experiment"] = (404, '{"code":"42P01","message":"x"}')
        with patch("proracle.supabase_adapter.urlopen", Transport(routes)):
            with self.assertRaises(SupabaseStoreError):
                lt.run_experiment_freeze(store(), source.intake.intake_id)

    def test_an_unexpected_answer_is_refused(self) -> None:
        source = source_for()
        with patch("proracle.supabase_adapter.urlopen", Transport(db_routes(source, outcome="MAYBE"))):
            with self.assertRaises(SupabaseStoreError):
                lt.run_experiment_freeze(store(), source.intake.intake_id)

    def test_the_adapter_only_calls_allowed_functions_and_tables(self) -> None:
        with self.assertRaises(ValueError):
            store()._rpc("drop_everything", {})
        with self.assertRaises(ValueError):
            store()._request("GET", "experiment_activations")


class TicketModeWiring(unittest.TestCase):
    """run_ticket_mode with the experiment step. A fake store; nothing is sent to Telegram."""

    class Store:
        def __init__(self, *, exists: bool, experiment: bool = True):
            self.exists = exists
            self.experiment_freeze = experiment
            self.appended = []

        def screenshot_ticket_exists(self, intake_id):
            return self.exists

        def intake_ticket(self, intake_id):
            return {"id": intake_id, "kind": "TICKET"}

        def intake_rows(self, intake_id):
            from tests.test_ticket_mode import records

            return records()

        def active_rules(self):
            return []

        def earliest_predictions(self, fixture_ids, model_name):
            from tests.test_ticket_mode import cand, probs_for

            return {f"fx-{i:03d}": cand(i, probs_for(i)) for i in range(10) if f"fx-{i:03d}" in fixture_ids}

        def draw_counts(self):
            from tests.test_ticket_mode import COUNTS

            return COUNTS

        def append_ticket(self, ticket):
            self.appended.append(ticket)

    def run_it(self, store, *, side_effect=None, result=None):
        from tests.test_ticket_mode import INTAKE, NOW

        sent: list[str] = []
        patched = patch.object(tm, "run_experiment_freeze", side_effect=side_effect, return_value=result or {"experiment_written": 1})
        with patched as step:
            out = tm.run_ticket_mode(store, INTAKE, NOW, sent.append)
        return out, sent, step

    def test_a_new_ticket_is_followed_by_the_experiment_step(self) -> None:
        out, sent, step = self.run_it(self.Store(exists=False))
        self.assertEqual((out["ticket_created"], out["experiment_written"]), (1, 1))
        step.assert_called_once()
        self.assertEqual(len(sent), 1)

    def test_a_retry_that_finds_the_ticket_still_writes_the_experiment_rows(self) -> None:
        out, sent, step = self.run_it(self.Store(exists=True))
        self.assertEqual((out["ticket_exists"], out["ticket_created"], out["experiment_written"]), (1, 0, 1))
        step.assert_called_once()
        self.assertEqual(sent, [])  # no second Telegram reply

    def test_a_concurrent_run_that_lost_the_race_still_runs_the_step(self) -> None:
        store = self.Store(exists=False)
        store.append_ticket = lambda ticket: "EXISTS"  # type: ignore[method-assign]
        out, sent, step = self.run_it(store)
        self.assertEqual((out["ticket_exists"], out["experiment_written"]), (1, 1))
        step.assert_called_once()
        self.assertEqual(sent, [])

    def test_a_store_without_the_flag_never_runs_the_step(self) -> None:
        for exists in (True, False):
            out, _sent, step = self.run_it(self.Store(exists=exists, experiment=False))
            step.assert_not_called()
            self.assertNotIn("experiment_written", out)

    def test_a_failure_never_undoes_the_ticket_or_its_reply(self) -> None:
        store = self.Store(exists=False)
        out, sent, _step = self.run_it(store, side_effect=SupabaseStoreError())
        self.assertEqual((out["ticket_created"], out["experiment_errors"]), (1, 1))
        self.assertEqual(len(store.appended), 1)
        self.assertEqual(len(sent), 1)

    def test_the_reply_is_sent_before_the_experiment_step(self) -> None:
        from tests.test_ticket_mode import INTAKE, NOW

        order: list[str] = []
        with patch.object(tm, "run_experiment_freeze", side_effect=lambda s, i: order.append("experiment") or {}):
            tm.run_ticket_mode(self.Store(exists=False), INTAKE, NOW, lambda text: order.append("reply"))
        self.assertEqual(order, ["reply", "experiment"])

    def test_a_slate_read_gets_no_ticket_and_no_experiment(self) -> None:
        store = self.Store(exists=False)
        store.intake_ticket = lambda intake_id: {"id": intake_id, "kind": "SLATE"}  # type: ignore[method-assign]
        out, _sent, step = self.run_it(store)
        self.assertEqual(out.get("slate_ignored"), 1)
        step.assert_not_called()

    def test_main_exits_4_when_only_the_experiment_failed(self) -> None:
        env = {"SUPABASE_URL": "https://p.example", "SUPABASE_SERVICE_KEY": "k"}
        err = io.StringIO()
        with patch.object(tm, "run_ticket_mode", return_value={"ticket_created": 1, "experiment_errors": 1}), contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = tm.main(["--intake-id", "00000000-0000-4000-8000-00000000cc01", "--no-reply"], env=env)
        self.assertEqual(code, 4)
        self.assertIn("experiment rows could not be written", err.getvalue())

    def test_main_builds_the_store_with_the_experiment_flag(self) -> None:
        env = {"SUPABASE_URL": "https://p.example", "SUPABASE_SERVICE_KEY": "k"}
        seen = {}

        def capture(store, intake_id, now, reply):
            seen["flag"] = store.experiment_freeze
            return {"ticket_created": 0}

        with patch.object(tm, "run_ticket_mode", side_effect=capture), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(tm.main(["--intake-id", "00000000-0000-4000-8000-00000000cc01", "--no-reply"], env=env), 0)
        self.assertTrue(seen["flag"])
        self.assertFalse(store(False).experiment_freeze)


class MigrationContract(unittest.TestCase):
    def test_both_functions_are_invoker_with_a_pinned_search_path_and_two_roles(self) -> None:
        for name in ("write_experiment(p_slate jsonb, p_legs jsonb, p_entries jsonb, p_picks jsonb)", "experiment_switch_state(p_at timestamptz)"):
            self.assertIn(f"create or replace function proracle.{name}", MIGRATION)
        self.assertEqual(MIGRATION.count("security invoker"), 2)
        self.assertEqual(MIGRATION.count("set search_path = pg_catalog, pg_temp"), 3)
        self.assertNotIn("security definer", MIGRATION.lower())
        self.assertIn("grant execute on function proracle.write_experiment(jsonb, jsonb, jsonb, jsonb) to proracle_runtime, service_role;", MIGRATION)
        self.assertIn("revoke all on function proracle.write_experiment(jsonb, jsonb, jsonb, jsonb) from public, anon, authenticated;", MIGRATION)

    def test_nothing_that_exists_is_changed(self) -> None:
        for forbidden in ("alter table proracle.tickets", "alter table proracle.ticket_arm_picks", "alter table proracle.ticket_fixtures",
                          "drop table", "drop view", "create or replace view", "alter table proracle.intake"):
            self.assertNotIn(forbidden, MIGRATION.lower(), forbidden)

    def test_every_table_is_append_only_and_the_runtime_roles_cannot_write_the_switch(self) -> None:
        self.assertNotRegex(MIGRATION, r"grant[^;]*\b(update|delete|truncate)\b[^;]*to")
        self.assertIn("grant select on table proracle.experiment_switch_log to proracle_runtime, service_role;", MIGRATION)
        self.assertNotRegex(MIGRATION, r"grant select, insert on table\s+proracle\.experiment_switch_log")
        self.assertNotIn("proracle_runtime_insert_' || table_name", MIGRATION.split("table_name <> 'experiment_switch_log'")[0].split("experiment_switch_log', 'experiment_activation'")[-1])
        self.assertIn("table_name <> 'experiment_switch_log' and not exists", MIGRATION)
        self.assertEqual(MIGRATION.count("enable row level security"), 6)

    def test_the_switch_is_read_as_of_the_stored_freeze_time_and_defaults_to_off(self) -> None:
        self.assertIn("proracle.experiment_switch_state(v_t_frozen) <> 'ON'", MIGRATION)
        self.assertIn("'OFF'\n    )", MIGRATION)
        self.assertNotIn("now()", MIGRATION.split("create or replace function proracle.write_experiment")[1].split("comment on function proracle.write_experiment")[0])
        self.assertNotIn("clock_timestamp", MIGRATION.split("create or replace function proracle.write_experiment")[1])

    def test_the_function_does_not_trust_the_payload_for_the_freeze_or_the_arm_a_copy(self) -> None:
        self.assertIn("is distinct from v_t_frozen", MIGRATION)
        self.assertIn("does not copy the stored arm A of the ticket", MIGRATION)
        self.assertIn("a.arm = 'A'", MIGRATION)
        self.assertIn("least(3, v_entry.eligible_count)", MIGRATION)  # never topped up, never more than three

    def test_the_lock_order_is_ticket_key_alias_activation(self) -> None:
        function = MIGRATION.split("create or replace function proracle.write_experiment")[1]
        positions = [function.index(token) for token in (
            "'proracle.write_experiment:'", "'proracle.write_experiment.key:'", "'proracle.write_experiment.alias:'",
            "'proracle.write_experiment.activation:'")]
        self.assertEqual(positions, sorted(positions))

    def test_rollback_drops_everything_the_migration_adds_and_nothing_else(self) -> None:
        tables = re.findall(r"create table if not exists proracle\.(\w+)", MIGRATION)
        self.assertEqual(len(tables), 6)
        for table in tables:
            self.assertIn(f"drop table if exists proracle.{table};", ROLLBACK, table)
            self.assertIn(f"'{table}'", ROLLBACK, table)  # and the data-loss guard names it
        self.assertIn("drop function if exists proracle.write_experiment(jsonb, jsonb, jsonb, jsonb);", ROLLBACK)
        self.assertIn("drop function if exists proracle.experiment_switch_state(timestamptz);", ROLLBACK)
        self.assertEqual(len(re.findall(r"^drop ", ROLLBACK, flags=re.M)), 9)
        self.assertIn("rollback refused", ROLLBACK)
        self.assertIn("allow_data_loss", ROLLBACK)
        # drop order: children before parents
        order = [ROLLBACK.index(f"drop table if exists proracle.{t};") for t in (
            "experiment_entry_picks", "experiment_entries", "experiment_slate_legs", "experiment_slates")]
        self.assertEqual(order, sorted(order))

    def test_the_verify_script_covers_every_proof_the_plan_asks_for(self) -> None:
        for fragment in (
            "SECURITY DEFINER", "search_path", "kill switch", "SWITCH_OFF", "EXISTS", "CREATED",
            "a bad pick row", "does not copy the stored arm A", "a moved freeze time", "a simulated ticket",
            "repeat of an incomplete slate", "repeat of a slate frozen before activation", "frozen before activation",
            "shared_fixtures", "set local role proracle_runtime", "rollback;",
        ):
            self.assertIn(fragment, VERIFY, fragment)
        self.assertEqual(len(re.findall(r"-- \d+\.", VERIFY)), 15)
        # each refusal is checked for its reason and for leaving no rows behind
        self.assertIn("failed for the wrong reason", VERIFY)
        self.assertIn("left rows behind", VERIFY)
        self.assertTrue(VERIFY.rstrip().endswith("rollback;"))

    def test_the_experiment_migrations_are_the_last_ones_and_additive_by_name(self) -> None:
        names = sorted(p.name for p in (ROOT / "supabase" / "migrations").glob("*.sql"))
        self.assertIn("20261211000000_proracle_experiment_freeze.sql", names)
        # freeze, then settlement (Goal 4), then the weekly send log (DECISION 280); nothing else sits between them
        self.assertEqual(
            names[names.index("20261211000000_proracle_experiment_freeze.sql"):names.index("20261216000000_proracle_market_portfolios.sql") + 1],
            [
                "20261211000000_proracle_experiment_freeze.sql",
                "20261212000000_proracle_experiment_settlement.sql",
                "20261213000000_proracle_experiment_weekly_log.sql",
                "20261216000000_proracle_market_portfolios.sql",
            ],
        )


class OddsPolicy(unittest.TestCase):
    """Decision 0006: odds name the underdog for one paper entry and its control; they never reach a prediction."""

    PREDICTION_PATH = ("rating.py", "features.py", "baselines.py", "contracts.py", "domain.py", "evaluate.py", "self_hosted.py", "bsd.py", "flow.py", "integrity.py")

    def test_no_prediction_or_rating_module_mentions_a_price(self) -> None:
        for name in self.PREDICTION_PATH:
            tree = ast.parse((ROOT / "proracle" / name).read_text(encoding="utf-8"))
            words = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
            words |= {n.arg for n in ast.walk(tree) if isinstance(n, ast.arg)}
            words |= {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
            for word in words:
                self.assertNotRegex(word.lower(), r"odds|price|devig|bookmaker", f"{name}: {word}")

    def test_the_simulated_ticket_builder_takes_no_price(self) -> None:
        import inspect

        from proracle import ticket

        signature = inspect.signature(ticket.build_ticket)
        self.assertFalse([p for p in signature.parameters if re.search("odds|price|market", p)])

    def test_arm_a_and_arm_c_of_a_screenshot_ticket_ignore_the_prices(self) -> None:
        from tests.test_ticket_mode import build, picks

        with_odds = build(odds=(2.0, 3.4, 3.8))
        other_odds = build(odds=(9.0, 1.2, 1.5))
        no_odds = build(odds=None)
        assert with_odds is not None and other_odds is not None and no_odds is not None
        for arm in ("A", "C"):
            reference = {f: (p.pick, p.score, p.forced, p.source_prediction_id) for f, p in picks(with_odds, arm).items()}
            for other in (other_odds, no_odds):
                self.assertEqual({f: (p.pick, p.score, p.forced, p.source_prediction_id) for f, p in picks(other, arm).items()}, reference, arm)

    def test_the_freeze_module_uses_prices_only_to_name_the_underdog(self) -> None:
        source = base.make_source(base.SYNTHETIC["8 Dec"], slate=4)
        stripped = replace(source, rows=tuple(replace(r, odds=None) for r in source.rows))
        a, b = lt.freeze_slate(source), lt.freeze_slate(stripped)
        assert a is not None and b is not None
        draws_a = [(p.position, p.pick, p.a_pick, p.rank, p.rank_input) for p in base.entry_picks(a, "DRAWS")]
        draws_b = [(p.position, p.pick, p.a_pick, p.rank, p.rank_input) for p in base.entry_picks(b, "DRAWS")]
        self.assertEqual(draws_a, draws_b)

    def test_the_public_record_and_the_wording_are_in_place(self) -> None:
        record = (ROOT / "docs" / "decisions" / "0006-odds-policy-for-the-ticket-experiment.md").read_text(encoding="utf-8")
        for fragment in ("Underdogs", "Never allowed", "market benchmarks", "odds_disagreement", "upload was received"):
            self.assertIn(fragment, record, fragment)
        contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
        self.assertIn("docs/decisions/0006-odds-policy-for-the-ticket-experiment.md", contributing)
        self.assertNotIn("for one experimental arm only", contributing)
        docstring = ast.get_docstring(ast.parse((ROOT / "proracle" / "ticket_mode.py").read_text(encoding="utf-8")))
        assert docstring is not None
        self.assertIn("decision 0006", docstring)
        self.assertNotIn("Odds are used only by a rule's odds-disagreement basis and by the market comparison line in the reply", docstring)
        self.assertNotRegex(record + contributing, r"(?i)\b(stake|profit|return on)\b.*\b(proves|shows|guarantee)")


class ReviewFixes(unittest.TestCase):
    def test_the_migration_refuses_what_the_review_found(self) -> None:
        self.assertIn("an eligible slate needs every leg OK", MIGRATION)
        self.assertIn("v_status is null or", MIGRATION)
        self.assertIn("experiment_switch_log_append_only", MIGRATION)
        self.assertIn("proracle.experiment_switch_state(t2.frozen_at) <> 'ON'", MIGRATION)


class NoRealData(unittest.TestCase):
    def test_the_test_fixtures_hold_no_real_names_or_ids(self) -> None:
        for name in ("test_longticket_freeze.py", "test_experiment_wiring.py"):
            text = (Path(__file__).parent / name).read_text(encoding="utf-8")
            for found in re.findall(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", text):
                self.assertTrue(found.startswith("00000000-0000-4000-8000-"), f"{name}: only synthetic ids are allowed, found {found}")


if __name__ == "__main__":
    unittest.main()
