"""The database's current-result rule must stay the same rule as proracle.retrospective.classify_chain.

Offline: reads the migration, rollback and verify files as text. It checks the pieces of the rule rather than
exact formatting, so reflowing the SQL does not break it but dropping a piece of the rule does.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUPABASE = ROOT / "supabase"
MIGRATION = (SUPABASE / "migrations" / "20261209000000_proracle_current_results.sql").read_text(encoding="utf-8")
ROLLBACK = (SUPABASE / "tests" / "rollback_current_results.sql").read_text(encoding="utf-8")
VERIFY = (SUPABASE / "tests" / "verify_current_results.sql").read_text(encoding="utf-8")
SIX = (
    "intake_arm_scoreboard",
    "intake_scoreboard",
    "intake_recent_window",
    "intake_slate_score",
    "intake_window_summary",
    "intake_ticket_hits",
)


def _sql(text: str) -> str:
    """Comments removed, whitespace collapsed, lower case."""
    text = re.sub(r"--[^\n]*", "", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def _views(text: str) -> dict[str, str]:
    """Each `create or replace view proracle.<name>` statement body, keyed by name."""
    sql = _sql(text)
    found = {}
    for match in re.finditer(r"create or replace view proracle\.(\w+)(.*?);", sql):
        found[match.group(1)] = match.group(2)
    return found


VIEWS = _views(MIGRATION)


class CurrentResultsSqlContractTests(unittest.TestCase):
    def test_the_view_implements_every_piece_of_the_rule(self) -> None:
        body = VIEWS["current_results"]
        self.assertIn("with (security_invoker = true)", body)
        for column in ("fixture_id", "result_id", "status", "actual_outcome", "available_at", "kickoff_at"):
            self.assertRegex(body, rf"\b{column}\b", column)
        # the head: nothing supersedes it
        self.assertIn("not exists (select 1 from proracle.results s where s.supersedes_result_id = r.id)", body)
        # valid only if available at or after kickoff, available meaning source_retrieved_at first
        self.assertIn("coalesce(r.source_retrieved_at, r.observed_at) >= f.kickoff_at", body)
        self.assertIn("coalesce(r.source_retrieved_at, r.observed_at) as available_at", body)
        # a head that is not FINAL counts no outcome
        self.assertIn("r.status = 'final'", body)
        self.assertIn("r.actual_outcome is not null", body)

    def test_the_view_never_falls_back_to_a_predecessor(self) -> None:
        body = VIEWS["current_results"]
        # one row per result version, never a walk back along the chain: no recursion, no ordering, no
        # "latest valid" pick, and the kickoff test sits on the head's own row
        for forbidden in ("recursive", "order by", "distinct on", "max(", "row_number", "lag(", "lead("):
            self.assertNotIn(forbidden, body, forbidden)
        self.assertNotRegex(body, r"\bjoin proracle\.results\b")
        self.assertNotRegex(body, r"s\.id\s*=\s*r\.supersedes_result_id")

    def test_all_six_views_read_results_only_through_the_view(self) -> None:
        for name in SIX:
            with self.subTest(view=name):
                body = VIEWS[name]
                self.assertIn("with (security_invoker = true)", body)
                self.assertIn("from proracle.current_results", body)
                self.assertNotRegex(body, r"proracle\.results\b")
                self.assertNotIn("supersedes_result_id", body)

    def test_grants_follow_the_existing_views(self) -> None:
        sql = _sql(MIGRATION)
        self.assertIn(
            "revoke all privileges on table proracle.current_results from public, anon, authenticated, service_role, proracle_runtime;",
            sql,
        )
        self.assertIn("grant select on table proracle.current_results to service_role;", sql)
        self.assertNotRegex(sql, r"grant [^;]*proracle\.current_results[^;]* to [^;]*proracle_runtime")
        # the six views keep their grants: the migration does not touch them
        for name in SIX:
            self.assertNotRegex(sql, rf"(grant|revoke) [^;]*proracle\.{name}\b", name)

    def test_one_first_version_per_fixture(self) -> None:
        sql = _sql(MIGRATION)
        self.assertRegex(
            sql,
            r"create unique index if not exists \w+ on proracle\.results \(fixture_id\) where supersedes_result_id is null;",
        )

    def test_additive_only(self) -> None:
        sql = _sql(MIGRATION)
        for forbidden in ("drop ", "delete ", "update ", "truncate ", "alter table"):
            self.assertNotIn(forbidden, sql, forbidden)

    def test_the_rollback_restores_the_six_views_and_drops_the_new_objects(self) -> None:
        restored = _views(ROLLBACK)
        self.assertEqual(sorted(restored), sorted(SIX))
        for name in SIX:
            with self.subTest(view=name):
                body = restored[name]
                self.assertIn("r.status = 'final'", body)
                self.assertIn("not exists (select 1 from proracle.results s where s.supersedes_result_id = r.id)", body)
                self.assertNotIn("proracle.current_results", body)
                # outside the result CTE, the restored body is the migration's body
                self.assertEqual(_strip_cte(body), _strip_cte(VIEWS[name]))
        sql = _sql(ROLLBACK)
        self.assertIn("drop view if exists proracle.current_results;", sql)
        self.assertIn("drop index if exists proracle.results_one_first_version_per_fixture_idx;", sql)

    def test_the_verify_script_covers_the_matrix(self) -> None:
        for case in ("valid -> valid", "invalid -> valid", "valid -> invalid head", "invalid alone",
                     "invalid -> invalid -> valid", "valid final -> void", "unique_violation"):
            self.assertIn(case, VERIFY.lower(), case)
        for name in SIX:
            self.assertIn(name, VERIFY, name)
        self.assertTrue(VERIFY.rstrip().splitlines()[-2].strip() == "rollback;")


def _strip_cte(body: str) -> str:
    """The view body with its current_results CTE removed (the only part the migration changes)."""
    return re.sub(r"current_results as \( select [^()]*?(\([^()]*\)[^()]*?)*\)", "current_results as (...)", body, count=1)


if __name__ == "__main__":
    unittest.main()
