"""Minimal server-side Supabase REST adapter for one operator's installation."""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

from proracle.bsd import BSDMatch
from proracle.contracts import PredictionFailureEvent, PredictionRecord, parse_prediction_record
from proracle.evaluate import Result
from proracle.longticket import (
    ArmARow,
    FreezeSource,
    IntakeRead,
    PersistedTicket,
    PredictionSnapshot,
    ReadRow,
)
from proracle.longticket_score import EntryInput, LegResult, ScoredPick, SlateInput
from proracle.rating import RatingResult
from proracle.retrospective import (
    ResultVersion,
    StoredPrediction,
    classify_chain,
    current_training_results_counted,
)
from proracle.ticket import Candidate, DrawCounts, Ticket

_TABLES = frozenset(
    {
        "fixtures",
        "predictions",
        "results",
        "prediction_failures",
        # P0 capture tables (migration 20261126000000); the runtime role can only read and insert.
        "match_scores",
        "competition_countries",
        "tickets",
        "ticket_fixtures",
        "ticket_arm_picks",
        # Telegram intake (migration 20261127000000); read-only for the runtime role.
        "intake_tickets",
        "intake_ticket_rows",
        "intake_active_rules",  # migration 20261128000000 (several rules at once)
        "ticket_reviews",  # migration 20261129000000: the runtime role can read and insert (one review per ticket)
        "luck_snapshots",  # migration 20261206000000: the runtime role can read and insert (append-only snapshots)
        # Long-ticket experiment (migration 20261211000000). The runtime role can read the kill switch and
        # cannot write it; the other tables are append-only and written only by proracle.write_experiment.
        "experiment_switch_log",
        "experiment_slates",
        "experiment_slate_legs",
        "experiment_entries",
        "experiment_entry_picks",
        # Settlement of those slates (migration 20261212000000): insert-only, written by
        # proracle.write_experiment_settlement; the claim table is written before a per-slate message is sent.
        "experiment_settlements",
        "experiment_slate_messages",
        # The weekly message's insert-only send log (migration 20261213000000).
        "experiment_weekly_log",
        "market_configs", "market_portfolios", "market_settlements", "market_messages", "jackpot_messages", "jackpot_found_results", "jackpot_result_log",
        "intake_rejected_rows", "partial_market_portfolios", "partial_market_settlements", "partial_market_messages",
        # Operator exclusions of partial portfolios (migration 20261219170000): read-only for the runtime role.
        "partial_market_exclusions",
    }
)
# Database functions the adapter may call (migrations 20261210000000 and 20261211000000). Anything else is refused.
_FUNCTIONS = frozenset({"write_ticket", "write_experiment", "write_experiment_settlement", "write_market_portfolio", "write_partial_market_portfolio"})
_CANDIDATE_FIXTURE = "fixture:fixtures!predictions_fixture_id_fkey(competition_id,competition_name,status)"
# Insert, and quietly keep the row that is already there when the key already exists.
_IGNORE_DUPLICATES = "resolution=ignore-duplicates,return=minimal"


_DB_CODE = re.compile(r"[0-9A-Z]{5}|PGRST[0-9]{3}")


def _function_error_code(table: str, raw: bytes) -> str | None:
    """The error code of a failed database-function call, and nothing else from the body."""
    if not table.startswith("rpc/"):
        return None
    try:
        code = json.loads(raw).get("code")
    except (ValueError, AttributeError, TypeError):
        return None
    return code if isinstance(code, str) and _DB_CODE.fullmatch(code) else None


# write_ticket raises this code for a ticket left incomplete by an earlier partial write (the old path).
_STRANDED_CODE = "PR001"
# PostgREST's code for "no such function": the migration has not been applied yet.
_NO_FUNCTION_CODE = "PGRST202"


class SupabaseStoreError(Exception):
    """Safe database failure with no URL, key, response body, or raw exception text."""

    kind = "database"

    def __init__(self, *, http_status: int | None = None, db_code: str | None = None):
        self.error_code = "PERSISTENCE_FAILED"
        # Only a fixed-format code (SQLSTATE or PGRST###) read from a database-function error; never text.
        self.db_code = db_code
        self.retryable = http_status is None or http_status >= 500
        self.http_status = http_status
        super().__init__(self.error_code)

    @property
    def stop_label(self) -> str:
        """The fixed text an entry point prints to stderr; names the class of failure, never a value."""
        return self.error_code if self.kind == "database" else f"{self.error_code} kind={self.kind}"

    @property
    def exit_code(self) -> int:
        """3 = the database could not be read or written; 5 = it answered but its data failed a check."""
        return 3 if self.kind == "database" else 5


class StoredDataInconsistent(SupabaseStoreError):
    """The database answered, but what it holds failed a consistency check (a data problem, not an outage).

    Never retryable: asking again returns the same rows. ``error_code`` stays PERSISTENCE_FAILED so the
    failure-event contract is unchanged; ``kind`` lets entry points say which class of failure it was.
    """

    kind = "data"

    def __init__(self) -> None:
        super().__init__()
        self.retryable = False


def _utc_text(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_time(value: object, label: str) -> datetime:
    if not isinstance(value, str):
        raise SupabaseStoreError()
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as error:
        raise SupabaseStoreError() from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise SupabaseStoreError()
    return parsed.astimezone(timezone.utc)


class SupabaseRESTStore:
    """Use only the server-side Data API; the service key must remain private."""

    def __init__(
        self,
        project_url: str,
        service_key: str,
        *,
        schema: str = "proracle",
        timeout_seconds: float = 10.0,
        page_size: int = 500,
        max_pages: int = 100,
        max_retries: int = 3,
        api_key: str | None = None,
        sleeper: Callable[[float], None] = time.sleep,
        atomic_ticket_write: bool = False,
        experiment_freeze: bool = False,
    ) -> None:
        parsed = urlsplit(project_url.strip() if isinstance(project_url, str) else "")
        local_host = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            parsed.scheme not in ({"https"} if not local_host else {"https", "http"})
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("SUPABASE_URL must be a project base URL without path or credentials")
        if not isinstance(service_key, str) or not service_key.strip() or "\n" in service_key:
            raise ValueError("SUPABASE_SERVICE_KEY must be set to a single-line server key")
        if not isinstance(schema, str) or re.fullmatch(r"[a-z_][a-z0-9_]*", schema) is None:
            raise ValueError("PRORACLE_DB_SCHEMA must be a lowercase PostgreSQL schema name")
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if not 1 <= page_size <= 1000 or not 1 <= max_pages <= 500:
            raise ValueError("database pagination bounds are invalid")
        if not 0 <= max_retries <= 5:
            raise ValueError("max_retries must be between 0 and 5")
        self._base_url = urlunsplit(
            (parsed.scheme, parsed.netloc, "", "", "")
        ).rstrip("/")
        if api_key is not None and (
            not isinstance(api_key, str) or not api_key.strip() or "\n" in api_key
        ):
            raise ValueError("SUPABASE_API_KEY must be a single-line project key")
        self._service_key = service_key.strip()
        # The gateway wants a project key in `apikey` (the public publishable key is enough) and
        # the credential that selects the database role in `Authorization`. With the restricted
        # runtime role, the bearer is that role's token and `apikey` is the publishable key.
        self._api_key = api_key.strip() if api_key else self._service_key
        self._schema = schema
        self._timeout = timeout_seconds
        self._page_size = page_size
        self._max_pages = max_pages
        self._max_retries = max_retries
        # True: write a ticket with the database function write_ticket (one transaction) and count a ticket as
        # present only when it is complete (IMP-117). If the function is absent (migration not applied) the old
        # three-request path is used. False (the default): the old behaviour, unchanged.
        self._atomic_ticket_write = atomic_ticket_write
        # True: after a screenshot ticket is stored, also write its long-ticket experiment rows (docs/LONG_TICKET_EXPERIMENT.md).
        # Only ticket_mode sets it. What is written is still decided by the database's kill switch, which is OFF
        # until the operator turns it ON.
        self.experiment_freeze = experiment_freeze
        self.fixture_reopen_skipped = 0  # source tried to reopen a COMPLETED fixture; left as it is (IMP-071)
        self.kickoff_moves_held = 0  # source moved a kickoff past a stored result; fixture left as it is (IMP-072)
        self._fixture_held = False  # set by _save_fixture: this sync was held, so no result may be appended
        self.quarantined_result_fixtures = 0  # fixtures with no current result because it looks available before kickoff (IMP-072); the largest count seen in one read
        self._sleep = sleeper

    # Only requests that are safe to repeat are retried. GET reads; PATCH sets the same
    # values again. POST is never retried: a timed-out insert may have succeeded, and a
    # repeat could append a duplicate row. A failed POST is left to the caller and to the
    # next scheduled run, which skips what is already stored.
    _RETRYABLE_METHODS = frozenset({"GET", "PATCH"})

    def _request(self, method: str, table: str, **kwargs: Any) -> tuple[Any, Mapping[str, str]]:
        attempt = 0
        while True:
            try:
                return self._request_once(method, table, **kwargs)
            except SupabaseStoreError as error:
                transient = error.http_status is None or error.http_status >= 500 or error.http_status == 429
                if method not in self._RETRYABLE_METHODS or not transient or attempt >= self._max_retries:
                    raise
                self._sleep(min(0.5 * (2**attempt), 8.0))
                attempt += 1

    def _request_once(
        self,
        method: str,
        table: str,
        *,
        query: Sequence[tuple[str, str]] = (),
        payload: Mapping[str, object] | Sequence[Mapping[str, object]] | None = None,
        prefer: str | None = None,
        item_range: tuple[int, int] | None = None,
    ) -> tuple[Any, Mapping[str, str]]:
        if table not in _TABLES and not (table.startswith("rpc/") and table[4:] in _FUNCTIONS):
            raise ValueError("unsupported PRORACLE table")
        query_string = urlencode(query)
        url = f"{self._base_url}/rest/v1/{table}"
        if query_string:
            url += f"?{query_string}"
        headers = {
            "apikey": self._api_key,
            "Authorization": f"Bearer {self._service_key}",
            "Accept": "application/json",
            "Accept-Profile": self._schema,
        }
        if payload is not None:
            headers["Content-Type"] = "application/json"
            headers["Content-Profile"] = self._schema
        if prefer:
            headers["Prefer"] = prefer
        if item_range is not None:
            headers["Range-Unit"] = "items"
            headers["Range"] = f"{item_range[0]}-{item_range[1]}"
        request = Request(
            url,
            data=json.dumps(payload, separators=(",", ":")).encode("utf-8")
            if payload is not None
            else None,
            headers=headers,
            method=method,
        )
        try:
            with urlopen(request, timeout=self._timeout) as response:
                body = response.read()
                status = response.status
                response_headers = response.headers
        except HTTPError as error:
            # The body and URL are deliberately discarded; neither enters logs or exceptions.
            raw = error.read()
            raise SupabaseStoreError(http_status=error.code, db_code=_function_error_code(table, raw)) from None
        except (URLError, OSError, TimeoutError):
            raise SupabaseStoreError() from None
        if status < 200 or status >= 300:
            raise SupabaseStoreError(http_status=status)
        if not body:
            return None, response_headers
        try:
            result = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise SupabaseStoreError(http_status=status) from None
        return result, response_headers

    def _rpc(self, name: str, payload: Mapping[str, object]) -> Any:
        """Call one allowed database function. A POST, so it is not retried here; write_ticket is idempotent."""
        if name not in _FUNCTIONS:
            raise ValueError("unsupported PRORACLE function")
        value, _ = self._request("POST", f"rpc/{name}", payload=payload)
        return value

    def _ticket_complete(self, ticket_id: str, fixture_count: int) -> bool:
        """Every fixture stored and arms A and C each holding one pick per fixture. Arm B is not required to
        match: a league-scoped rule writes fewer arm B rows by design."""
        fixtures, _ = self._request(
            "GET", "ticket_fixtures", query=(("select", "fixture_id"), ("ticket_id", f"eq.{ticket_id}"))
        )
        if len(self._rows(fixtures)) != fixture_count:
            return False
        picks, _ = self._request(
            "GET",
            "ticket_arm_picks",
            query=(("select", "arm,fixture_id"), ("ticket_id", f"eq.{ticket_id}"), ("arm", "in.(A,C)")),
        )
        rows = self._rows(picks)
        return all(
            len({str(row["fixture_id"]) for row in rows if row.get("arm") == arm}) == fixture_count
            and sum(1 for row in rows if row.get("arm") == arm) == fixture_count
            for arm in ("A", "C")
        )

    def _complete_head(self, value: object) -> bool:
        heads = self._rows(value)
        if not heads:
            return False
        if not self._atomic_ticket_write:
            return True  # the old rule: the head row alone
        head = heads[0]
        count = head.get("fixture_count")
        return isinstance(count, int) and self._ticket_complete(str(head["id"]), count)

    @staticmethod
    def _rows(value: object) -> list[Mapping[str, Any]]:
        if not isinstance(value, list) or any(not isinstance(row, Mapping) for row in value):
            raise SupabaseStoreError()
        return value

    def _save_fixture(self, match: BSDMatch) -> UUID:
        self._fixture_held = False
        existing_value, _ = self._request(
            "GET",
            "fixtures",
            query=(
                ("select", "id,kickoff_at,status,source_event_key"),
                ("source_name", "eq.bsd"),
                ("source_event_key", f"eq.{match.source_event_key}"),
            ),
        )
        existing = self._rows(existing_value)
        if len(existing) > 1:
            raise SupabaseStoreError()
        if existing:
            try:
                fixture_id = UUID(str(existing[0]["id"]))
            except (KeyError, ValueError, AttributeError) as error:
                raise SupabaseStoreError() from error
            if existing[0].get("status") == "COMPLETED" and match.fixture_status != "COMPLETED":
                # The source now shows an already finished match as upcoming (a moved or reused event). Moving
                # the kickoff would make its stored result look known before kickoff, so the fixture stays as
                # it is and the case is counted (IMP-071).
                self.fixture_reopen_skipped += 1
                self._fixture_held = True
                return fixture_id
            if self._kickoff_move_would_hide_a_result(fixture_id, existing[0], match):
                # The same harm by another route: a later kickoff than a stored result's availability, whatever
                # the stored status. The fixture stays as it is; nothing is guessed, and the case is counted so
                # an operator can review it privately (DECISION 261).
                self.kickoff_moves_held += 1
                self._fixture_held = True
                return fixture_id
            self._request(
                "PATCH",
                "fixtures",
                query=(("id", f"eq.{fixture_id}"),),
                payload={"kickoff_at": _utc_text(match.kickoff_at), "status": match.fixture_status},
                prefer="return=minimal",
            )
            return fixture_id

        fixture_id = uuid4()
        payload = {
            "id": str(fixture_id),
            "sport": "football",
            "competition_id": match.competition_id,
            "competition_name": match.competition_name,
            "home_team": match.home_team,
            "away_team": match.away_team,
            "kickoff_at": _utc_text(match.kickoff_at),
            "status": match.fixture_status,
            "source_name": "bsd",
            "source_event_key": match.source_event_key,
        }
        try:
            self._request("POST", "fixtures", payload=payload, prefer="return=minimal")
            return fixture_id
        except SupabaseStoreError as error:
            # A competing run may win the source-key unique index between our read and insert.
            if error.http_status != 409:
                raise
            retry_value, _ = self._request(
                "GET",
                "fixtures",
                query=(
                    ("select", "id"),
                    ("source_name", "eq.bsd"),
                    ("source_event_key", f"eq.{match.source_event_key}"),
                ),
            )
            retry_rows = self._rows(retry_value)
            if len(retry_rows) != 1:
                raise
            return UUID(str(retry_rows[0]["id"]))

    def _kickoff_move_would_hide_a_result(
        self, fixture_id: UUID, stored: Mapping[str, Any], match: BSDMatch
    ) -> bool:
        """True when this sync would move the kickoff later than a result stored for the fixture.

        Reads results only when a LATER kickoff is seen, so an unchanged or earlier kickoff costs nothing.
        """
        if match.kickoff_at <= _parse_time(stored.get("kickoff_at"), "kickoff_at"):
            return False
        value, _ = self._request(
            "GET",
            "results",
            query=(
                ("select", "source_retrieved_at,observed_at"),
                ("fixture_id", f"eq.{fixture_id}"),
            ),
        )
        for row in self._rows(value):
            available = _parse_time(row.get("source_retrieved_at") or row.get("observed_at"), "available_at")
            if available < match.kickoff_at:
                return True
        return False

    def ingest_match(self, match: BSDMatch, observed_at: datetime) -> tuple[UUID, bool]:
        fixture_id = self._save_fixture(match)
        if self._fixture_held:
            # The source's view of this event contradicts what is stored; add no result until it is reviewed.
            return fixture_id, False
        outcome = match.actual_outcome
        if outcome is None:
            return fixture_id, False
        if observed_at.astimezone(timezone.utc) < match.kickoff_at:
            raise ValueError("a finished result cannot be available before kickoff")

        existing_value, _ = self._request(
            "GET",
            "results",
            query=(
                ("select", "id,supersedes_result_id,status,actual_outcome"),
                ("fixture_id", f"eq.{fixture_id}"),
            ),
        )
        versions = self._rows(existing_value)
        superseded = {
            str(row["supersedes_result_id"])
            for row in versions
            if row.get("supersedes_result_id") is not None
        }
        current = [row for row in versions if str(row.get("id")) not in superseded]
        if len(current) > 1:
            raise SupabaseStoreError()
        if current and current[0].get("status") == "FINAL" and current[0].get("actual_outcome") == outcome:
            return fixture_id, False

        payload = {
            "id": str(uuid4()),
            "fixture_id": str(fixture_id),
            "supersedes_result_id": str(current[0]["id"]) if current else None,
            "status": "FINAL",
            "actual_outcome": outcome,
            "observed_at": _utc_text(observed_at),
            "finalized_at": _utc_text(observed_at),
            "source_name": "bsd",
            "source_retrieved_at": _utc_text(observed_at),
        }
        self._request("POST", "results", payload=payload, prefer="return=minimal")
        return fixture_id, True

    @staticmethod
    def _content_range_total(headers: Mapping[str, str]) -> int:
        """The exact row total from `Content-Range: 0-499/1234`. Missing or unknown fails closed."""
        value = None
        for key in headers.keys():
            if key.casefold() == "content-range":
                value = headers[key]
                break
        if not isinstance(value, str) or "/" not in value:
            raise SupabaseStoreError()
        total = value.rsplit("/", 1)[1].strip()
        if not total.isdigit():
            raise SupabaseStoreError()
        return int(total)

    def _fetch_all(self, table: str, query: Sequence[tuple[str, str]]) -> list[Mapping[str, Any]]:
        """Read every row, and prove it: the rows collected must equal the database's own total.

        A page cap, a short page, or a table that changed mid-read must never pass as a complete read
        (Lesson 163: a silently truncated read looked like a small, valid dataset).
        """
        rows: list[Mapping[str, Any]] = []
        total: int | None = None
        for page in range(self._max_pages):
            start = page * self._page_size
            value, headers = self._request(
                "GET",
                table,
                query=query,
                prefer="count=exact",
                item_range=(start, start + self._page_size - 1),
            )
            page_total = self._content_range_total(headers)
            if total is None:
                total = page_total
            elif page_total != total:
                raise SupabaseStoreError()
            batch = self._rows(value)
            rows.extend(batch)
            if len(rows) >= total or len(batch) < self._page_size:
                if len(rows) != total:
                    raise SupabaseStoreError()
                return rows
        raise SupabaseStoreError()

    _RESULT_VERSION_COLUMNS = (
        "id,fixture_id,supersedes_result_id,status,actual_outcome,observed_at,source_retrieved_at"
    )

    @staticmethod
    def _result_version(row: Mapping[str, Any]) -> ResultVersion:
        """One stored row as a version. Whether it counts is decided on the chain, never here."""
        fixture = row.get("fixture")
        fixture_id = row.get("fixture_id")
        outcome = row.get("actual_outcome")
        supersedes = row.get("supersedes_result_id")
        if (
            not isinstance(fixture, Mapping)
            or not isinstance(fixture_id, str)
            or not isinstance(row.get("id"), str)
            or not isinstance(row.get("status"), str)
            or (outcome is not None and outcome not in {"HOME_WIN", "DRAW", "AWAY_WIN"})
            or (supersedes is not None and not isinstance(supersedes, str))
        ):
            raise StoredDataInconsistent()
        try:
            kickoff_at = _parse_time(fixture.get("kickoff_at"), "kickoff_at")
            available_at = _parse_time(
                row.get("source_retrieved_at") or row.get("observed_at"), "available_at"
            )
        except SupabaseStoreError:
            raise StoredDataInconsistent() from None
        return ResultVersion(
            result_id=row["id"],
            fixture_id=fixture_id,
            supersedes_id=supersedes,
            status=row["status"],
            actual_outcome=outcome,
            kickoff_at=kickoff_at,
            available_at=available_at,
        )

    def _versions(self, rows: Sequence[Mapping[str, Any]]) -> list[ResultVersion]:
        """Every row as a version: none is dropped, so every correction link stays intact."""
        return [self._result_version(row) for row in rows]

    def _resolve_current(self, versions: Sequence[ResultVersion]) -> tuple[list[Result], int]:
        """Current FINAL results from all versions, counting fixtures left without one.

        A fixture whose current result looks available before kickoff has no current result (it is
        counted in ``quarantined_result_fixtures``, never replaced by an older version). A genuinely
        inconsistent chain (a fork, a missing link) is a data error, not a database outage.
        """
        try:
            training, non_final, quarantined = current_training_results_counted(versions)
        except ValueError:
            raise StoredDataInconsistent() from None
        self.quarantined_result_fixtures = max(self.quarantined_result_fixtures, quarantined)
        return training, non_final

    def result_versions(self) -> list[ResultVersion]:
        """Read every result version, whatever its status, so supersession stays intact."""
        rows = self._fetch_all(
            "results",
            (
                (
                    "select",
                    f"{self._RESULT_VERSION_COLUMNS},fixture:fixtures!results_fixture_id_fkey(kickoff_at)",
                ),
                ("order", "id.asc"),
            ),
        )
        return self._versions(rows)

    def rating_results(self) -> list[RatingResult]:
        """Current FINAL results with their fixture's team labels, for the rating model.

        Same exact-total paginated read and the same correction resolution as
        ``training_results``; the fixture join adds only the allowlisted team labels.
        """
        rows = self._fetch_all(
            "results",
            (
                (
                    "select",
                    f"{self._RESULT_VERSION_COLUMNS},fixture:fixtures!results_fixture_id_fkey(kickoff_at,home_team,away_team)",
                ),
                ("order", "id.asc"),
            ),
        )
        versions: list[ResultVersion] = []
        teams: dict[str, tuple[str, str]] = {}
        for row in rows:
            version = self._result_version(row)
            fixture = row["fixture"]
            home, away = fixture.get("home_team"), fixture.get("away_team")
            if not isinstance(home, str) or not isinstance(away, str):
                raise StoredDataInconsistent()
            if teams.setdefault(version.fixture_id, (home, away)) != (home, away):
                raise StoredDataInconsistent()
            versions.append(version)
        current, _non_final = self._resolve_current(versions)
        return [
            RatingResult(
                fixture_id=item.fixture_id,
                home_team=teams[item.fixture_id][0],
                away_team=teams[item.fixture_id][1],
                kickoff_at=item.kickoff_at,
                available_at=item.available_at,  # type: ignore[arg-type]
                actual_outcome=item.actual_outcome,
            )
            for item in current
        ]

    def training_results(self) -> list[Result]:
        # Resolve corrections across all statuses first: a later VOID/CANCELLED version
        # must remove the earlier FINAL label rather than leave it current.
        training, _non_final = self._resolve_current(self.result_versions())
        return training

    def stored_predictions(self) -> list[StoredPrediction]:
        """Read immutable prediction rows with their fixture's competition label."""
        rows = self._fetch_all(
            "predictions",
            (
                (
                    "select",
                    "id,fixture_id,contract_version,predicted_at,kickoff_at,model_provider,model_name,model_version,prompt_version,input_schema_version,input_snapshot_hash,home_win_probability,draw_probability,away_win_probability,fixture:fixtures!predictions_fixture_id_fkey(competition_id)",
                ),
                ("order", "id.asc"),
            ),
        )
        stored: list[StoredPrediction] = []
        for row in rows:
            fixture = row.get("fixture")
            if not isinstance(fixture, Mapping):
                raise SupabaseStoreError()
            try:
                record = parse_prediction_record(
                    {
                        "contract_version": row["contract_version"],
                        "prediction_id": row["id"],
                        "fixture_id": row["fixture_id"],
                        "predicted_at": row["predicted_at"],
                        "kickoff_at": row["kickoff_at"],
                        "model": {
                            "provider": row["model_provider"],
                            "name": row["model_name"],
                            "version": row["model_version"],
                        },
                        "prompt_version": row["prompt_version"],
                        "input_schema_version": row["input_schema_version"],
                        "input_snapshot_hash": row["input_snapshot_hash"],
                        "probabilities": {
                            "HOME_WIN": float(row["home_win_probability"]),
                            "DRAW": float(row["draw_probability"]),
                            "AWAY_WIN": float(row["away_win_probability"]),
                        },
                    }
                )
            except (KeyError, TypeError, ValueError):
                raise SupabaseStoreError() from None
            competition = fixture.get("competition_id")
            stored.append(
                StoredPrediction(
                    record=record, competition_id=competition if isinstance(competition, str) else None
                )
            )
        return stored

    def append_prediction(self, record: PredictionRecord) -> None:
        self._request(
            "POST",
            "predictions",
            payload={
                "id": str(record.prediction_id),
                "fixture_id": str(record.fixture_id),
                "contract_version": record.contract_version,
                "predicted_at": _utc_text(record.predicted_at),
                "kickoff_at": _utc_text(record.kickoff_at),
                "model_provider": record.model.provider,
                "model_name": record.model.name,
                "model_version": record.model.version,
                "prompt_version": record.prompt_version,
                "input_schema_version": record.input_schema_version,
                "input_snapshot_hash": record.input_snapshot_hash,
                "home_win_probability": record.probabilities.home_win,
                "draw_probability": record.probabilities.draw,
                "away_win_probability": record.probabilities.away_win,
            },
            prefer="return=minimal",
        )

    def append_failure(self, event: PredictionFailureEvent) -> None:
        self._request(
            "POST",
            "prediction_failures",
            payload=event.as_dict(),
            prefer="return=minimal",
        )

    # --- P0 capture: scores, league countries, the daily simulated ticket -----------------------

    def fixture_ids_by_source_key(self) -> dict[str, str]:
        """Every stored BSD fixture: source event key -> fixture id (exact-total paginated read)."""
        rows = self._fetch_all(
            "fixtures",
            (("select", "id,source_event_key"), ("source_name", "eq.bsd"), ("order", "id.asc")),
        )
        mapping: dict[str, str] = {}
        for row in rows:
            key, fixture_id = row.get("source_event_key"), row.get("id")
            if not isinstance(key, str) or not isinstance(fixture_id, str):
                raise SupabaseStoreError()
            mapping[key] = fixture_id
        return mapping

    def score_fixture_ids(self) -> set[str]:
        """Fixture ids that already have a stored score."""
        rows = self._fetch_all("match_scores", (("select", "fixture_id"), ("order", "id.asc")))
        ids: set[str] = set()
        for row in rows:
            fixture_id = row.get("fixture_id")
            if not isinstance(fixture_id, str):
                raise SupabaseStoreError()
            ids.add(fixture_id)
        return ids

    def append_match_score(
        self, fixture_id: UUID | str, home_score: int, away_score: int, observed_at: datetime
    ) -> None:
        """One regulation-time score per fixture; a fixture that already has one is left as it is."""
        self._request(
            "POST",
            "match_scores",
            query=(("on_conflict", "fixture_id"),),
            payload={
                "fixture_id": str(fixture_id),
                "home_score": home_score,
                "away_score": away_score,
                "source_name": "bsd",
                "observed_at": _utc_text(observed_at),
            },
            prefer=_IGNORE_DUPLICATES,
        )

    def append_competition_countries(
        self, countries: Mapping[str, str], observed_at: datetime
    ) -> None:
        """League country labels in one request; ones already stored are left as they are."""
        if not countries:
            return
        self._request(
            "POST",
            "competition_countries",
            query=(("on_conflict", "competition_id"),),
            payload=[
                {
                    "competition_id": competition_id,
                    "country": country,
                    "source_name": "bsd",
                    "observed_at": _utc_text(observed_at),
                }
                for competition_id, country in sorted(countries.items())
            ],
            prefer=_IGNORE_DUPLICATES,
        )

    # --- reviews and slate scoring (read-only, plus one append-only review row) ---------------------

    _IN_LIMIT = 40  # ids per request, so a URL never grows past what PostgREST accepts

    def _chunks(self, ids: Sequence[str]) -> list[list[str]]:
        unique = sorted(set(ids))
        return [unique[i : i + self._IN_LIMIT] for i in range(0, len(unique), self._IN_LIMIT)]

    def reviewable_tickets(self, frozen_after: datetime) -> list[Mapping[str, Any]]:
        """Screenshot tickets frozen after `frozen_after`, oldest first, with their kickoff and due times."""
        return list(
            self._fetch_all(
                "tickets",
                (
                    ("select", "id,intake_id,frozen_at,fixture_count,last_kickoff_at,review_due_at"),
                    ("ticket_kind", "eq.SCREENSHOT"),
                    ("frozen_at", f"gt.{_utc_text(frozen_after)}"),
                    ("order", "frozen_at.asc,id.asc"),
                ),
            )
        )

    def reviewed_ticket_ids(self) -> set[str]:
        """Tickets that already have a stored review (the database allows one each)."""
        rows = self._fetch_all("ticket_reviews", (("select", "ticket_id"), ("order", "id.asc")))
        ids: set[str] = set()
        for row in rows:
            ticket_id = row.get("ticket_id")
            if not isinstance(ticket_id, str):
                raise SupabaseStoreError()
            ids.add(ticket_id)
        return ids

    def experiment_slate_ticket_ids(self) -> set[str] | None:
        """Tickets that have an ELIGIBLE experiment slate, whose message replaces the old review.

        None when the experiment tables are not there yet."""
        try:
            rows = self._fetch_all(
                "experiment_slates",
                (("select", "ticket_id"), ("eligibility_status", "eq.ELIGIBLE"), ("order", "ticket_id.asc")),
            )
        except SupabaseStoreError as error:
            if error.http_status == 404:
                return None
            raise
        ids: set[str] = set()
        for row in rows:
            ticket_id = row.get("ticket_id")
            if not isinstance(ticket_id, str):
                raise SupabaseStoreError()
            ids.add(ticket_id)
        return ids

    def ticket_review_inputs(self, ticket_id: str) -> Mapping[str, Any]:
        """A ticket's fixtures (in ticket order, with names and kickoffs) and every frozen arm pick."""
        fixture_rows = self._fetch_all(
            "ticket_fixtures",
            (("select", "fixture_id,position"), ("ticket_id", f"eq.{ticket_id}"), ("order", "position.asc")),
        )
        picks = self._fetch_all(
            "ticket_arm_picks",
            (
                (
                    "select",
                    "fixture_id,arm,arm_version,pick,forced,adjustment,source_prediction_id,kickoff_at",
                ),
                ("ticket_id", f"eq.{ticket_id}"),
                ("order", "fixture_id.asc,arm.asc,arm_version.asc"),
            ),
        )
        names: dict[str, Mapping[str, Any]] = {}
        for chunk in self._chunks([str(r["fixture_id"]) for r in fixture_rows]):
            for row in self._fetch_all(
                "fixtures",
                (
                    ("select", "id,home_team,away_team,kickoff_at"),
                    ("id", f"in.({','.join(chunk)})"),
                    ("order", "id.asc"),
                ),
            ):
                names[str(row["id"])] = row
        fixtures = [dict(r, fixture=names.get(str(r["fixture_id"]), {})) for r in fixture_rows]
        return {"fixtures": fixtures, "picks": picks}

    def comparison_inputs(self) -> Mapping[str, Any]:
        """Every stored ticket, every arm pick, the current outcome of each picked fixture and the model probabilities of the stored predictions (for the review's comparison and luck check)."""
        tickets = self._fetch_all(
            "tickets", (("select", "id,ticket_kind,frozen_at,fixture_count"), ("order", "id.asc"))
        )
        picks = self._fetch_all(
            "ticket_arm_picks",
            (("select", "ticket_id,fixture_id,arm,arm_version,pick,source_prediction_id"), ("order", "created_at.asc,id.asc")),  # oldest first: the first pick seen for an arm and fixture is the earliest
        )
        outcomes = self.current_outcomes([str(p["fixture_id"]) for p in picks])
        prediction_ids = [str(p["source_prediction_id"]) for p in picks if p.get("source_prediction_id")]
        probabilities = self.prediction_probabilities(prediction_ids) if prediction_ids else {}
        return {"tickets": tickets, "picks": picks, "outcomes": outcomes, "probabilities": probabilities}

    def current_outcomes(self, fixture_ids: Sequence[str]) -> dict[str, str]:
        """The current FINAL outcome of each given fixture that has one (corrections resolved)."""
        return {fixture_id: outcome for fixture_id, (outcome, _at) in self.current_results(fixture_ids).items()}

    def current_results(self, fixture_ids: Sequence[str]) -> dict[str, tuple[str, datetime]]:
        """Each given fixture's current FINAL outcome and the time that result became known here."""
        versions: list[ResultVersion] = []
        for chunk in self._chunks(fixture_ids):
            rows = self._fetch_all(
                "results",
                (
                    (
                        "select",
                        f"{self._RESULT_VERSION_COLUMNS},fixture:fixtures!results_fixture_id_fkey(kickoff_at)",
                    ),
                    ("fixture_id", f"in.({','.join(chunk)})"),
                    ("order", "id.asc"),
                ),
            )
            versions.extend(self._versions(rows))
        current, _non_final = self._resolve_current(versions)
        return {item.fixture_id: (item.actual_outcome, item.available_at) for item in current}

    def stored_scores(self, fixture_ids: Sequence[str]) -> dict[str, tuple[int, int]]:
        """Regulation-time scores captured for the given fixtures (some may have none)."""
        scores: dict[str, tuple[int, int]] = {}
        for chunk in self._chunks(fixture_ids):
            for row in self._fetch_all(
                "match_scores",
                (
                    ("select", "fixture_id,home_score,away_score"),
                    ("fixture_id", f"in.({','.join(chunk)})"),
                    ("order", "id.asc"),
                ),
            ):
                scores[str(row["fixture_id"])] = (int(row["home_score"]), int(row["away_score"]))
        return scores

    def prediction_probabilities(self, prediction_ids: Sequence[str]) -> dict[str, tuple[float, float, float]]:
        """The stored home, draw and away probabilities of the given prediction rows."""
        out: dict[str, tuple[float, float, float]] = {}
        for chunk in self._chunks(prediction_ids):
            for row in self._fetch_all(
                "predictions",
                (
                    ("select", "id,home_win_probability,draw_probability,away_win_probability"),
                    ("id", f"in.({','.join(chunk)})"),
                    ("order", "id.asc"),
                ),
            ):
                out[str(row["id"])] = (
                    float(row["home_win_probability"]),
                    float(row["draw_probability"]),
                    float(row["away_win_probability"]),
                )
        return out

    def earliest_predictions_any_status(
        self, fixture_ids: Sequence[str], model_name: str
    ) -> dict[str, Candidate]:
        """One model's earliest prediction made before kickoff, whatever the fixture's status now.

        `earliest_predictions` only offers fixtures that are still scheduled, which is right for freezing
        a ticket; scoring happens after the match, when the status has moved on.
        """
        found: dict[str, Candidate] = {}
        for chunk in self._chunks(fixture_ids):
            rows = self._fetch_all(
                "predictions",
                (
                    (
                        "select",
                        "id,fixture_id,predicted_at,kickoff_at,model_name,home_win_probability,"
                        "draw_probability,away_win_probability," + _CANDIDATE_FIXTURE,
                    ),
                    ("model_name", f"eq.{model_name}"),
                    ("fixture_id", f"in.({','.join(chunk)})"),
                    ("order", "predicted_at.asc,id.asc"),
                ),
            )
            for item in self._earliest_candidates(rows, model_name, scheduled_only=False):
                found[item.fixture_id] = item
        return found

    def slate_reads(self) -> list[Mapping[str, Any]]:
        """Every matched slate row with its upload's read time, oldest upload first."""
        reads = self._fetch_all(
            "intake_tickets",
            (("select", "id,received_at"), ("kind", "eq.SLATE"), ("order", "received_at.asc,id.asc")),
        )
        read_at = {str(r["id"]): r["received_at"] for r in reads}
        if not read_at:
            return []
        rows = self._fetch_all(
            "intake_ticket_rows",
            (
                ("select", "intake_id,position,matched_fixture_id,home_odds,draw_odds,away_odds"),
                ("read_kind", "eq.SLATE"),
                ("matched_fixture_id", "not.is.null"),
                ("order", "intake_id.asc,position.asc"),
            ),
        )
        return [dict(r, received_at=read_at[str(r["intake_id"])]) for r in rows if str(r["intake_id"]) in read_at]

    def latest_luck_digest(self) -> str | None:
        """The input digest of the newest luck snapshot, or None when there is none."""
        value, _ = self._request(
            "GET",
            "luck_snapshots",
            query=(("select", "input_digest"), ("order", "computed_at.desc"), ("limit", "1")),
        )
        rows = self._rows(value)
        if not rows:
            return None
        digest = rows[0].get("input_digest")
        if not isinstance(digest, str):
            raise SupabaseStoreError()
        return digest

    def append_luck_snapshot(self, input_digest: str, payload: Mapping[str, Any]) -> None:
        """Store one luck snapshot. The database refuses a second row with the same digest."""
        self._request(
            "POST",
            "luck_snapshots",
            payload={"input_digest": input_digest, "payload": dict(payload)},
            prefer="return=minimal",
        )

    def append_review(
        self, ticket_id: str, completeness: str, picks_total: int, picks_settled: int, summary: Mapping[str, Any]
    ) -> None:
        """Record one review. The database refuses a second row for the same ticket."""
        self._request(
            "POST",
            "ticket_reviews",
            payload={
                "ticket_id": ticket_id,
                "completeness": completeness,
                "picks_total": picks_total,
                "picks_settled": picks_settled,
                "summary": dict(summary),
            },
            prefer="return=minimal",
        )

    def ticket_exists(self, ticket_date: date, design_version: str) -> bool:
        value, _ = self._request(
            "GET",
            "tickets",
            query=(
                ("select", "id,fixture_count"),
                ("ticket_date", f"eq.{ticket_date.isoformat()}"),
                ("ticket_kind", "eq.SIMULATED"),
                ("design_version", f"eq.{design_version}"),
            ),
        )
        return self._complete_head(value)

    def ticket_pool(self, after: datetime, until: datetime, model_name: str) -> list[Candidate]:
        """Scheduled fixtures kicking off in (after, until) with their earliest prediction by one model."""
        rows = self._fetch_all(
            "predictions",
            (
                (
                    "select",
                    "id,fixture_id,predicted_at,kickoff_at,model_name,home_win_probability,"
                    "draw_probability,away_win_probability," + _CANDIDATE_FIXTURE,
                ),
                ("model_name", f"eq.{model_name}"),
                ("kickoff_at", f"gt.{_utc_text(after)}"),
                ("kickoff_at", f"lt.{_utc_text(until)}"),
                ("order", "predicted_at.asc,id.asc"),
            ),
        )
        return self._earliest_candidates(rows, model_name)

    def _earliest_candidates(
        self, rows: Sequence[Mapping[str, Any]], model_name: str, *, scheduled_only: bool = True
    ) -> list[Candidate]:
        """The earliest usable prediction per scheduled fixture; rows must be ordered by predicted_at."""
        pool: dict[str, Candidate] = {}
        for row in rows:
            fixture = row.get("fixture")
            if not isinstance(fixture, Mapping):
                raise SupabaseStoreError()
            fixture_id = row.get("fixture_id")
            if (scheduled_only and fixture.get("status") != "SCHEDULED") or not isinstance(fixture_id, str):
                continue
            if fixture_id in pool:
                continue  # rows are ordered by predicted_at, so the first one seen is the earliest
            try:
                predicted_at = _parse_time(row["predicted_at"], "predicted_at")
                kickoff_at = _parse_time(row["kickoff_at"], "kickoff_at")
                probabilities = [
                    float(row["home_win_probability"]),
                    float(row["draw_probability"]),
                    float(row["away_win_probability"]),
                ]
                prediction_id = str(row["id"])
            except (KeyError, TypeError, ValueError):
                continue  # one malformed row removes that fixture from the pool, nothing more
            if predicted_at >= kickoff_at or not math.isclose(sum(probabilities), 1.0, abs_tol=1e-4):
                continue
            competition = fixture.get("competition_id")
            name = fixture.get("competition_name")
            pool[fixture_id] = Candidate(
                fixture_id=fixture_id,
                competition_id=competition if isinstance(competition, str) else None,
                kickoff_at=kickoff_at,
                prediction_id=prediction_id,
                model_name=model_name,
                home=probabilities[0],
                draw=probabilities[1],
                away=probabilities[2],
                competition_name=name if isinstance(name, str) else None,
            )
        return list(pool.values())

    # --- screenshot tickets (Telegram intake): reads for proracle.ticket_mode ---------------------

    def earliest_predictions(self, fixture_ids: Sequence[str], model_name: str) -> dict[str, Candidate]:
        """One model's earliest usable pre-kickoff prediction for each of the given scheduled fixtures."""
        if not fixture_ids or len(fixture_ids) > 40:
            raise ValueError("between 1 and 40 fixture ids are required")
        rows = self._fetch_all(
            "predictions",
            (
                (
                    "select",
                    "id,fixture_id,predicted_at,kickoff_at,model_name,home_win_probability,"
                    "draw_probability,away_win_probability," + _CANDIDATE_FIXTURE,
                ),
                ("model_name", f"eq.{model_name}"),
                ("fixture_id", f"in.({','.join(fixture_ids)})"),
                ("order", "predicted_at.asc,id.asc"),
            ),
        )
        return {c.fixture_id: c for c in self._earliest_candidates(rows, model_name)}

    def intake_ticket(self, intake_id: str) -> Mapping[str, Any] | None:
        """The stored read of a screenshot or PDF (parsed values only), or None."""
        value, _ = self._request(
            "GET",
            "intake_tickets",
            query=(("select", "id,ticket_date,bookmaker_label,rows_kept,rows_matched,kind"), ("id", f"eq.{intake_id}")),
        )
        rows = self._rows(value)
        return rows[0] if rows else None

    def intake_rows(self, intake_id: str) -> list[Mapping[str, Any]]:
        """The parsed rows of one read, in the order shown, with the matched fixture's label fields."""
        return list(
            self._fetch_all(
                "intake_ticket_rows",
                (
                    (
                        "select",
                        "position,home_team,away_team,kickoff_at,home_odds,draw_odds,away_odds,"
                        "matched_fixture_id,"
                        "fixture:fixtures!intake_ticket_rows_matched_fixture_id_fkey(competition_name)",
                    ),
                    ("intake_id", f"eq.{intake_id}"),
                    ("order", "position.asc"),
                ),
            )
        )

    def jackpot_reads(self, limit: int = 120) -> list[Mapping[str, Any]]:
        """Recent 17-row ticket reads, newest first: the candidates for jackpot cards."""
        value, _ = self._request(
            "GET",
            "intake_tickets",
            query=(("select", "id,received_at"), ("kind", "eq.TICKET"), ("rows_kept", "eq.17"),
                   ("order", "received_at.desc"), ("limit", str(limit))),
        )
        return list(self._rows(value))

    def ticket_ids_for_intakes(self, intake_ids: Sequence[str]) -> list[str]:
        value, _ = self._request(
            "GET", "tickets", query=(("select", "id"), ("intake_id", f"in.({','.join(intake_ids)})"))
        )
        return [str(row["id"]) for row in self._rows(value)]

    def jackpot_messages(self) -> list[Mapping[str, Any]] | None:
        """The send log of the card result messages; None until its migration is applied."""
        return self._market_rows("jackpot_messages", "intake_id.asc,state.asc")

    def record_jackpot_message(self, intake_id: str, state: str) -> bool:
        return self._append_market_row("jackpot_messages", {"intake_id": intake_id, "state": state})

    def jackpot_found_results(self) -> list[Mapping[str, Any]] | None:
        """Results found by web search or screenshot; None until their migration is applied."""
        return self._market_rows("jackpot_found_results", "intake_id.asc,position.asc,source.asc")

    def record_jackpot_found(self, row: Mapping[str, Any]) -> bool:
        return self._append_market_row("jackpot_found_results", row)

    def jackpot_result_log(self) -> list[Mapping[str, Any]] | None:
        return self._market_rows("jackpot_result_log", "intake_id.asc,state.asc")

    def record_jackpot_log(self, intake_id: str, state: str, outcomes: str | None = None) -> bool:
        payload: dict[str, object] = {"intake_id": intake_id, "state": state}
        if outcomes is not None:
            payload["outcomes"] = outcomes
        return self._append_market_row("jackpot_result_log", payload)

    def screenshot_ticket_exists(self, intake_id: str) -> bool:
        value, _ = self._request(
            "GET", "tickets", query=(("select", "id,fixture_count"), ("intake_id", f"eq.{intake_id}"))
        )
        return self._complete_head(value)

    def active_rules(self) -> list[Mapping[str, Any]]:
        """Every rule set in force for arm B (the intake_active_rules view), oldest version first."""
        value, _ = self._request(
            "GET",
            "intake_active_rules",
            query=(("select", "rule_id,version,structure"), ("order", "version.asc"), ("limit", "20")),
        )
        return list(self._rows(value))

    def draw_counts(self) -> DrawCounts:
        """Matches and draws per competition over every current FINAL result (corrections resolved)."""
        rows = self._fetch_all(
            "results",
            (
                (
                    "select",
                    f"{self._RESULT_VERSION_COLUMNS},fixture:fixtures!results_fixture_id_fkey(kickoff_at,competition_id)",
                ),
                ("order", "id.asc"),
            ),
        )
        versions: list[ResultVersion] = []
        competition_of: dict[str, str] = {}
        for row in rows:
            versions.append(self._result_version(row))
            competition = row["fixture"].get("competition_id")
            if isinstance(competition, str):
                competition_of[str(row["fixture_id"])] = competition
        current, _non_final = self._resolve_current(versions)
        counts: dict[str, list[int]] = {}
        total = draws = 0
        for item in current:
            drawn = int(item.actual_outcome == "DRAW")
            total += 1
            draws += drawn
            competition = competition_of.get(item.fixture_id)
            if competition is not None:
                entry = counts.setdefault(competition, [0, 0])
                entry[0] += 1
                entry[1] += drawn
        return DrawCounts(
            by_competition={key: (value[0], value[1]) for key, value in counts.items()},
            total=total,
            draws=draws,
        )

    # --- long-ticket experiment (proracle.longticket) ----------------------------------------------

    def experiment_switch_rows(self) -> list[tuple[datetime, str]] | None:
        """The kill-switch log, oldest first, or None when the experiment migration is not applied."""
        try:
            rows = self._fetch_all(
                "experiment_switch_log", (("select", "id,changed_at,state"), ("order", "changed_at.asc,id.asc"))
            )
        except SupabaseStoreError as error:
            if error.http_status == 404:
                return None
            raise
        out: list[tuple[datetime, str]] = []
        for row in rows:
            state = row.get("state")
            if state not in ("ON", "OFF"):
                raise SupabaseStoreError()
            out.append((_parse_time(row.get("changed_at"), "changed_at"), str(state)))
        return out

    def experiment_ticket(self, intake_id: str) -> PersistedTicket | None:
        """The stored ticket of an intake, as the experiment reads it, or None."""
        value, _ = self._request(
            "GET",
            "tickets",
            query=(
                ("select", "id,ticket_kind,design_version,frozen_at,fixture_count,intake_id"),
                ("intake_id", f"eq.{intake_id}"),
            ),
        )
        rows = self._rows(value)
        if not rows:
            return None
        row = rows[0]
        count = row.get("fixture_count")
        if not isinstance(count, int) or not all(isinstance(row.get(k), str) for k in ("id", "ticket_kind", "design_version")):
            raise SupabaseStoreError()
        return PersistedTicket(
            ticket_id=str(row["id"]),
            ticket_kind=str(row["ticket_kind"]),
            design_version=str(row["design_version"]),
            frozen_at=_parse_time(row.get("frozen_at"), "frozen_at"),
            fixture_count=count,
            intake_id=str(row["intake_id"]) if row.get("intake_id") else None,
        )

    def experiment_source(self, ticket: PersistedTicket) -> FreezeSource | None:
        """Everything the experiment freeze is computed from, read back from the stored rows (never from now)."""
        if ticket.intake_id is None:
            return None
        header, _ = self._request(
            "GET",
            "intake_tickets",
            query=(("select", "id,kind,received_at,rows_read,rows_kept"), ("id", f"eq.{ticket.intake_id}")),
        )
        heads = self._rows(header)
        if not heads:
            return None
        head = heads[0]
        if not (isinstance(head.get("rows_read"), int) and isinstance(head.get("rows_kept"), int) and isinstance(head.get("kind"), str)):
            raise SupabaseStoreError()
        intake = IntakeRead(
            intake_id=ticket.intake_id,
            kind=str(head["kind"]),
            received_at=_parse_time(head.get("received_at"), "received_at"),
            rows_read=int(head["rows_read"]),
            rows_kept=int(head["rows_kept"]),
        )
        rows = tuple(
            self._read_row(row)
            for row in self._fetch_all(
                "intake_ticket_rows",
                (
                    (
                        "select",
                        "position,home_team,away_team,kickoff_at,home_odds,draw_odds,away_odds,matched_fixture_id,observed_at",
                    ),
                    ("intake_id", f"eq.{ticket.intake_id}"),
                    ("order", "position.asc"),
                ),
            )
        )
        arm_a = tuple(
            ArmARow(
                fixture_id=str(row["fixture_id"]),
                pick=str(row["pick"]),
                source_prediction_id=str(row["source_prediction_id"]),
                kickoff_at=_parse_time(row.get("kickoff_at"), "kickoff_at"),
            )
            for row in self._fetch_all(
                "ticket_arm_picks",
                (
                    ("select", "fixture_id,pick,source_prediction_id,kickoff_at"),
                    ("ticket_id", f"eq.{ticket.ticket_id}"),
                    ("arm", "eq.A"),
                    ("order", "fixture_id.asc"),
                ),
            )
            if row.get("source_prediction_id")
        )
        fixture_ids = sorted({r.fixture_id for r in rows if r.fixture_id} | {a.fixture_id for a in arm_a})
        kickoffs: dict[str, datetime] = {}
        for chunk in self._chunks(fixture_ids):
            for row in self._fetch_all(
                "fixtures", (("select", "id,kickoff_at"), ("id", f"in.({','.join(chunk)})"), ("order", "id.asc"))
            ):
                kickoffs[str(row["id"])] = _parse_time(row.get("kickoff_at"), "kickoff_at")
        predictions: dict[str, PredictionSnapshot] = {}
        for chunk in self._chunks(sorted({a.source_prediction_id for a in arm_a})):
            for row in self._fetch_all(
                "predictions",
                (
                    (
                        "select",
                        "id,fixture_id,predicted_at,kickoff_at,home_win_probability,draw_probability,away_win_probability",
                    ),
                    ("id", f"in.({','.join(chunk)})"),
                    ("order", "id.asc"),
                ),
            ):
                try:
                    predictions[str(row["id"])] = PredictionSnapshot(
                        prediction_id=str(row["id"]),
                        fixture_id=str(row["fixture_id"]),
                        home=float(row["home_win_probability"]),
                        draw=float(row["draw_probability"]),
                        away=float(row["away_win_probability"]),
                        predicted_at=_parse_time(row.get("predicted_at"), "predicted_at"),
                        kickoff_at=_parse_time(row.get("kickoff_at"), "kickoff_at"),
                    )
                except (KeyError, TypeError, ValueError) as error:
                    raise SupabaseStoreError() from error
        return FreezeSource(
            ticket=ticket, intake=intake, rows=rows, arm_a=arm_a, fixture_kickoffs=kickoffs, predictions=predictions
        )

    @staticmethod
    def _read_row(row: Mapping[str, Any]) -> ReadRow:
        try:
            odds = (row.get("home_odds"), row.get("draw_odds"), row.get("away_odds"))
            kickoff = row.get("kickoff_at")
            return ReadRow(
                position=int(row["position"]),
                home_team=str(row["home_team"]),
                away_team=str(row["away_team"]),
                printed_kickoff=_parse_time(kickoff, "kickoff_at") if kickoff is not None else None,
                odds=(float(odds[0]), float(odds[1]), float(odds[2])) if all(o is not None for o in odds) else None,
                fixture_id=str(row["matched_fixture_id"]) if row.get("matched_fixture_id") else None,
                observed_at=_parse_time(row.get("observed_at"), "observed_at"),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise SupabaseStoreError() from error

    def write_experiment(self, payload: Mapping[str, Any]) -> str | None:
        """Write the experiment rows of one ticket in one transaction. CREATED, EXISTS or SWITCH_OFF; None when the
        function is not there yet (PGRST202: the migration is not applied; there is no older path to fall back to)."""
        try:
            outcome = self._rpc("write_experiment", dict(payload))
        except SupabaseStoreError as error:
            if error.db_code == _STRANDED_CODE:
                raise StoredDataInconsistent() from None
            if error.http_status == 404 and error.db_code == _NO_FUNCTION_CODE:
                return None
            raise
        if outcome not in ("CREATED", "EXISTS", "SWITCH_OFF"):
            raise SupabaseStoreError()
        return str(outcome)

    # --- settlement of the experiment slates (migration 20261212000000) --------------------------------------

    def experiment_slates_to_settle(self) -> list[Mapping[str, Any]] | None:
        """Every eligible slate with its latest settlement revision and whether its message was claimed.

        None when the settlement tables are not there yet. Nothing is filtered out by status here: the caller
        decides, and counts what it leaves."""
        try:
            slates = self._fetch_all(
                "experiment_slates",
                (
                    ("select", "id,ticket_id,design_version,original_count,frozen_at"),
                    ("eligibility_status", "eq.ELIGIBLE"),
                    ("order", "frozen_at.asc,id.asc"),
                ),
            )
            settlements = self._fetch_all(
                "experiment_settlements",
                (("select", "id,slate_id,revision,status,result_key,reason"), ("order", "slate_id.asc,revision.asc")),
            )
            claims = self._fetch_all("experiment_slate_messages", (("select", "slate_id"), ("order", "slate_id.asc")))
        except SupabaseStoreError as error:
            if error.http_status == 404:
                return None
            raise
        latest: dict[str, Mapping[str, Any]] = {}
        for row in settlements:
            latest[str(row["slate_id"])] = row  # ascending revision: the last one wins
        claimed = {str(row["slate_id"]) for row in claims}
        out: list[Mapping[str, Any]] = []
        for slate in slates:
            slate_id = str(slate["id"])
            row = latest.get(slate_id)
            out.append(
                {
                    **slate,
                    "latest_settlement_id": None if row is None else row["id"],
                    "latest_status": None if row is None else row["status"],
                    "latest_result_key": None if row is None else row["result_key"],
                    "latest_reason": None if row is None else row.get("reason"),
                    "latest_revision": 0 if row is None else int(row["revision"]),
                    "message_claimed": slate_id in claimed,
                }
            )
        return out

    def experiment_scoring_input(self, slate_id: str) -> tuple[SlateInput, datetime]:
        """The stored entries of a slate as scoring input, and its last printed kickoff."""
        legs = self._fetch_all(
            "experiment_slate_legs",
            (("select", "position,fixture_id,printed_kickoff_at"), ("slate_id", f"eq.{slate_id}"), ("order", "position.asc")),
        )
        entries = self._fetch_all(
            "experiment_entries", (("select", "id,entry,changes_made"), ("slate_id", f"eq.{slate_id}"), ("order", "entry.asc"))
        )
        by_name: dict[str, EntryInput] = {}
        for entry in entries:
            rows = self._fetch_all(
                "experiment_entry_picks",
                (
                    ("select", "position,fixture_id,pick,a_pick,changed,in_eligible_set,underdog_side"),
                    ("entry_id", f"eq.{entry['id']}"),
                    ("order", "position.asc"),
                ),
            )
            picks = tuple(
                ScoredPick(
                    int(r["position"]), str(r["fixture_id"]), str(r["pick"]), str(r["a_pick"]),
                    bool(r["changed"]), bool(r["in_eligible_set"]), r.get("underdog_side"),
                )
                for r in rows
            )
            by_name[str(entry["entry"])] = EntryInput(str(entry["entry"]), picks, int(entry["changes_made"]))
        if set(by_name) != {"DRAWS", "UNDERDOGS"} or not legs:
            raise StoredDataInconsistent()
        draws = by_name["DRAWS"]
        original = EntryInput(
            "ORIGINAL", tuple(ScoredPick(p.position, p.fixture_id, p.a_pick, p.a_pick, False, False, None) for p in draws.picks), 0
        )
        n = len(draws.picks)
        if len(by_name["UNDERDOGS"].picks) != n or len(legs) != n:
            raise StoredDataInconsistent()
        if any(not row.get("printed_kickoff_at") for row in legs):
            raise StoredDataInconsistent()  # the 14-day clock needs every printed kickoff
        kickoffs = [_parse_time(row["printed_kickoff_at"], "printed_kickoff_at") for row in legs]
        return SlateInput(n, original, draws, by_name["UNDERDOGS"]), max(kickoffs)

    def experiment_leg_results(self, fixture_ids: Sequence[str]) -> dict[str, LegResult]:
        """Each fixture's standing under the project's current-result chain: an accepted FINAL (with the result id
        and the time it became known), a head that is not FINAL (with its status), a quarantined head, or nothing yet.
        The fixture's current kickoff is included. No version is dropped before the chain is resolved."""
        kickoffs: dict[str, datetime] = {}
        for chunk in self._chunks(fixture_ids):
            for row in self._fetch_all(
                "fixtures", (("select", "id,kickoff_at"), ("id", f"in.({','.join(chunk)})"), ("order", "id.asc"))
            ):
                kickoffs[str(row["id"])] = _parse_time(row.get("kickoff_at"), "kickoff_at")
        versions: list[ResultVersion] = []
        for chunk in self._chunks(fixture_ids):
            rows = self._fetch_all(
                "results",
                (
                    ("select", f"{self._RESULT_VERSION_COLUMNS},fixture:fixtures!results_fixture_id_fkey(kickoff_at)"),
                    ("fixture_id", f"in.({','.join(chunk)})"),
                    ("order", "id.asc"),
                ),
            )
            versions.extend(self._versions(rows))
        by_fixture: dict[str, list[ResultVersion]] = {}
        for version in versions:
            by_fixture.setdefault(version.fixture_id, []).append(version)
        out: dict[str, LegResult] = {}
        for fixture_id in sorted(set(fixture_ids)):
            kickoff = kickoffs.get(fixture_id)
            chain = by_fixture.get(fixture_id)
            if not chain:
                out[fixture_id] = LegResult(fixture_id, "NONE", kickoff_at=kickoff)
                continue
            try:
                head, quarantined = classify_chain(chain)
            except ValueError:
                raise StoredDataInconsistent() from None
            if quarantined:
                out[fixture_id] = LegResult(fixture_id, "QUARANTINED", kickoff_at=kickoff)
            elif head is None:
                out[fixture_id] = LegResult(fixture_id, "NONE", kickoff_at=kickoff)
            elif head.status != "FINAL" or head.actual_outcome not in {"HOME_WIN", "DRAW", "AWAY_WIN"}:
                out[fixture_id] = LegResult(fixture_id, "NONFINAL", result_id=head.result_id, kickoff_at=kickoff, status=head.status)
            else:
                out[fixture_id] = LegResult(
                    fixture_id, "FINAL", head.actual_outcome, head.result_id, head.available_at, kickoff, "FINAL"
                )
        return out

    def write_experiment_settlement(self, payload: Mapping[str, Any]) -> str | None:
        """Record one settlement revision. CREATED or EXISTS; None when the function is not there yet."""
        try:
            outcome = self._rpc("write_experiment_settlement", {"p": dict(payload)})
        except SupabaseStoreError as error:
            if error.http_status == 404 and error.db_code == _NO_FUNCTION_CODE:
                return None
            raise
        if outcome not in ("CREATED", "EXISTS"):
            raise SupabaseStoreError()
        return str(outcome)

    def experiment_latest_settlement_id(self, slate_id: str) -> str | None:
        value, _ = self._request(
            "GET",
            "experiment_settlements",
            query=(("select", "id"), ("slate_id", f"eq.{slate_id}"), ("order", "revision.desc"), ("limit", "1")),
        )
        rows = self._rows(value)
        return str(rows[0]["id"]) if rows else None

    def claim_experiment_message(self, slate_id: str, settlement_id: str) -> bool:
        """Claim the one per-slate message before sending it. False when the slate was already claimed."""
        try:
            self._request(
                "POST",
                "experiment_slate_messages",
                payload={"slate_id": slate_id, "settlement_id": settlement_id},
                prefer="return=minimal",
            )
        except SupabaseStoreError as error:
            if error.http_status == 409:
                return False
            raise
        return True

    def experiment_weekly_inputs(self) -> list[Mapping[str, Any]] | None:
        """Every eligible slate with its latest settlement revision and when it first settled, for the weekly message.

        None when the settlement tables are not there yet."""
        try:
            slates = self._fetch_all(
                "experiment_slates",
                (("select", "id,original_count"), ("eligibility_status", "eq.ELIGIBLE"), ("order", "frozen_at.asc,id.asc")),
            )
            settlements = self._fetch_all(
                "experiment_settlements",
                (
                    ("select", "slate_id,revision,status,settled_at,scores,informative,portfolio_qualified,p_random"),
                    ("order", "slate_id.asc,revision.asc"),
                ),
            )
        except SupabaseStoreError as error:
            if error.http_status == 404:
                return None
            raise
        latest: dict[str, Mapping[str, Any]] = {}
        first_settled: dict[str, Any] = {}
        for row in settlements:  # ascending revision: the last row wins, the first SETTLED row fixes the week
            slate_id = str(row["slate_id"])
            latest[slate_id] = row
            if row.get("status") == "SETTLED" and slate_id not in first_settled:
                first_settled[slate_id] = row.get("settled_at")
        out: list[Mapping[str, Any]] = []
        for slate in slates:
            slate_id = str(slate["id"])
            row = latest.get(slate_id)
            out.append(
                {
                    "original_count": slate["original_count"],
                    "latest_status": None if row is None else row["status"],
                    "latest_scores": None if row is None else row.get("scores"),
                    "latest_informative": None if row is None else row.get("informative"),
                    "latest_portfolio_qualified": None if row is None else row.get("portfolio_qualified"),
                    "latest_p_random": None if row is None else row.get("p_random"),
                    "first_settled_at": first_settled.get(slate_id),
                }
            )
        return out

    def experiment_weekly_states(self, week_start: date) -> set[str] | None:
        """The states recorded for one week's message (SENDING, SENT, ALERTED). None when the log is not there yet."""
        try:
            rows = self._fetch_all(
                "experiment_weekly_log",
                (("select", "state"), ("week_start", f"eq.{week_start.isoformat()}"), ("order", "state.asc")),
            )
        except SupabaseStoreError as error:
            if error.http_status == 404:
                return None
            raise
        states: set[str] = set()
        for row in rows:
            if not isinstance(row.get("state"), str):
                raise SupabaseStoreError()
            states.add(row["state"])
        return states

    def record_experiment_weekly_state(self, week_start: date, state: str) -> bool:
        """Append one state for a week. False when that state is already recorded (the claim is already held)."""
        try:
            self._request(
                "POST",
                "experiment_weekly_log",
                payload={"week_start": week_start.isoformat(), "state": state},
                prefer="return=minimal",
            )
        except SupabaseStoreError as error:
            if error.http_status == 409:
                return False
            raise
        return True

    # Independent market-paper study. Missing migration is a safe no-op.
    def market_config(self) -> Mapping[str, Any] | None:
        try:
            value, _ = self._request("GET", "market_configs", query=(
                ("select", "id,effective_at,rules"), ("order", "effective_at.desc,id.desc"), ("limit", "1")))
        except SupabaseStoreError as error:
            if error.http_status == 404:
                return None
            raise
        rows = self._rows(value)
        return rows[0] if rows else None

    def partial_source(self, intake_id: str, capture_at):
        """Read intake and matched fixtures independently of rating-model ticket creation."""
        from proracle.partial_freeze import FrozenFixture, PartialSource, Row
        value, _ = self._request("GET", "intake_tickets", query=(("select", "rows_read,received_at,kind"), ("id", f"eq.{intake_id}")))
        headers = self._rows(value)
        if len(headers) != 1 or not isinstance(headers[0].get("rows_read"), int):
            raise StoredDataInconsistent()
        if headers[0].get("kind") == "SLATE":
            return None
        if headers[0].get("kind") != "TICKET":
            raise StoredDataInconsistent()
        received = _parse_time(headers[0]["received_at"], "received_at")
        raw = self._fetch_all("intake_ticket_rows", (("select", "source_position,home_team,away_team,kickoff_at,home_odds,draw_odds,away_odds,matched_fixture_id,observed_at,unmatched_reason"), ("intake_id", f"eq.{intake_id}")))
        if any(row.get("source_position") is None for row in raw):
            return None  # legacy intake from before source positions existed: never reconstruct
        rejected = self._fetch_all("intake_rejected_rows", (("select", "position,home_team,away_team,reason"), ("intake_id", f"eq.{intake_id}")))
        rows = []
        try:
            for row in raw:
                prices = (row.get("home_odds"), row.get("draw_odds"), row.get("away_odds"))
                rows.append(Row(int(row["source_position"]), str(row["home_team"]), str(row["away_team"]),
                                str(row["matched_fixture_id"]) if row.get("matched_fixture_id") else None,
                                tuple(float(x) for x in prices) if all(x is not None for x in prices) else None,
                                _parse_time(row["kickoff_at"], "kickoff_at") if row.get("kickoff_at") else None,
                                _parse_time(row["observed_at"], "observed_at"), row.get("unmatched_reason")))
            for row in rejected:
                rows.append(Row(int(row["position"]), str(row.get("home_team") or "Unknown"),
                                str(row.get("away_team") or "Unknown"), None, None, None, received,
                                str(row.get("reason") or "unreadable row")))
        except (KeyError, TypeError, ValueError) as error:
            raise StoredDataInconsistent() from error
        ids = sorted({row.fixture_id for row in rows if row.fixture_id is not None})
        # UUIDs are validated rather than interpolating arbitrary user input into the filter.
        try:
            ids = [str(UUID(x)) for x in ids]
        except ValueError as error:
            raise StoredDataInconsistent() from error
        fixtures = self._fetch_all("fixtures", (("select", "id,kickoff_at"), ("id", "in.(" + ",".join(ids) + ")"))) if ids else []
        if len(fixtures) != len(ids):
            raise StoredDataInconsistent()
        return PartialSource(intake_id, headers[0]["rows_read"], tuple(rows),
                             tuple(FrozenFixture(str(f["id"]), _parse_time(f["kickoff_at"], "kickoff_at")) for f in fixtures),
                             received, capture_at)

    def has_partial_portfolio(self, intake_id: str) -> bool:
        value, _ = self._request("GET", "partial_market_portfolios", query=(("select", "intake_id"), ("intake_id", f"eq.{intake_id}")))
        return bool(self._rows(value))

    def write_partial_market_portfolio(self, payload: Mapping[str, Any]) -> str | None:
        try:
            outcome = self._rpc("write_partial_market_portfolio", {"p_payload": payload})
        except SupabaseStoreError as error:
            if error.db_code == "P7501":
                return "OTHER_COHORT"
            if error.http_status == 404 and error.db_code == _NO_FUNCTION_CODE:
                return None
            raise
        # "DUPLICATE <first 8 characters of the counted portfolio's intake id>": this card is already counted.
        if outcome not in ("CREATED", "EXISTS", "OFF", "LATE") and not (
            isinstance(outcome, str) and re.fullmatch(r"DUPLICATE [0-9a-f]{8}", outcome)
        ):
            raise SupabaseStoreError()
        return str(outcome)

    def partial_market_exclusions(self):
        """Intake ids whose partial portfolio is excluded from every analysis (None before the table exists)."""
        rows = self._market_rows("partial_market_exclusions", "intake_id.asc")
        return None if rows is None else {str(row["intake_id"]) for row in rows}

    def partial_market_portfolios(self):
        # Every stored portfolio, excluded or not: membership of the market study does not change when one is
        # excluded. partial_review leaves the excluded ones out of the analysis (partial_market_exclusions).
        rows = self._market_rows("partial_market_portfolios", "created_at.asc,intake_id.asc")
        return None if rows is None else [{**row, "ticket_id": row["intake_id"]} for row in rows]

    def partial_market_settlements(self):
        rows = self._market_rows("partial_market_settlements", "intake_id.asc,revision.asc")
        return None if rows is None else [{**row, "ticket_id": row["intake_id"]} for row in rows]

    def partial_market_messages(self):
        rows = self._market_rows("partial_market_messages", "intake_id.asc,revision.asc,state.asc")
        return None if rows is None else [{**row, "ticket_id": row["intake_id"]} for row in rows]

    def partial_market_ticket_ids(self):
        portfolios = self.partial_market_portfolios()
        if portfolios is None:
            return None
        intake_ids = [str(UUID(row["intake_id"])) for row in portfolios]
        if not intake_ids:
            return set()
        tickets = self._fetch_all("tickets", (("select", "id,intake_id"),
                                              ("intake_id", "in.(" + ",".join(intake_ids) + ")")))
        return {str(row["id"]) for row in tickets}

    def append_partial_market_settlement(self, intake_id: str, revision: int, result_key: str, summary: Mapping) -> bool:
        return self._append_market_row("partial_market_settlements", {"intake_id": intake_id, "revision": revision, "result_key": result_key, "summary": summary})

    def record_partial_market_message(self, intake_id: str, revision: int, state: str) -> bool:
        return self._append_market_row("partial_market_messages", {"intake_id": intake_id, "revision": revision, "state": state})

    def write_market_portfolio(self, payload: Mapping[str, Any]) -> str | None:
        try:
            outcome = self._rpc("write_market_portfolio", {"p_payload": payload})
        except SupabaseStoreError as error:
            if error.db_code == "P7501":
                return "OTHER_COHORT"
            if error.http_status == 404 and error.db_code == _NO_FUNCTION_CODE:
                return None
            raise
        if outcome not in ("CREATED", "EXISTS", "OFF", "REPEAT", "FULL", "LATE"):
            raise SupabaseStoreError()
        return str(outcome)

    def _market_rows(self, table: str, order: str) -> list[Mapping[str, Any]] | None:
        try:
            return self._fetch_all(table, (("select", "*"), ("order", order)))
        except SupabaseStoreError as error:
            if error.http_status == 404:
                return None
            raise

    def market_portfolios(self) -> list[Mapping[str, Any]] | None:
        # Off stops enrollment; previously frozen lines still receive final reviews.
        return self._market_rows("market_portfolios", "created_at.asc,ticket_id.asc")

    def market_settlements(self) -> list[Mapping[str, Any]] | None:
        return self._market_rows("market_settlements", "ticket_id.asc,revision.asc")

    def market_messages(self) -> list[Mapping[str, Any]] | None:
        return self._market_rows("market_messages", "ticket_id.asc,revision.asc,state.asc")

    def _append_market_row(self, table: str, payload: Mapping[str, Any]) -> bool:
        try:
            self._request("POST", table, payload=payload, prefer="return=minimal")
        except SupabaseStoreError as error:
            if error.http_status == 409:
                return False
            raise
        return True

    def append_market_settlement(self, ticket_id: str, revision: int, result_key: str, summary: Mapping) -> bool:
        return self._append_market_row("market_settlements", {
            "ticket_id": ticket_id, "revision": revision, "result_key": result_key, "summary": summary})

    def record_market_message(self, ticket_id: str, revision: int, state: str) -> bool:
        return self._append_market_row("market_messages", {
            "ticket_id": ticket_id, "revision": revision, "state": state})

    def market_original_picks(self, ticket_id: str) -> dict[str, str]:
        """The model's own picks (arm A) frozen for a full-card ticket, by fixture id. Empty when it has none."""
        rows = self._fetch_all(
            "ticket_arm_picks",
            (
                ("select", "fixture_id,pick"),
                ("ticket_id", f"eq.{ticket_id}"),
                ("arm", "eq.A"),
                ("order", "fixture_id.asc"),
            ),
        )
        return {str(row["fixture_id"]): str(row["pick"]) for row in rows}

    def experiment_rows(self, ticket_id: str) -> Mapping[str, Any] | None:
        """The stored experiment rows of one ticket (slate, legs, entries, picks), for checks and reports."""
        value, _ = self._request(
            "GET", "experiment_slates", query=(("select", "*"), ("ticket_id", f"eq.{ticket_id}"))
        )
        slates = self._rows(value)
        if not slates:
            return None
        slate = slates[0]
        legs = self._fetch_all(
            "experiment_slate_legs", (("select", "*"), ("slate_id", f"eq.{slate['id']}"), ("order", "position.asc"))
        )
        entries = self._fetch_all(
            "experiment_entries", (("select", "*"), ("slate_id", f"eq.{slate['id']}"), ("order", "entry.asc"))
        )
        picks: list[Mapping[str, Any]] = []
        for entry in entries:
            picks.extend(
                self._fetch_all(
                    "experiment_entry_picks",
                    (("select", "*"), ("entry_id", f"eq.{entry['id']}"), ("order", "position.asc")),
                )
            )
        return {"slate": slate, "legs": list(legs), "entries": list(entries), "picks": picks}

    def append_ticket(self, ticket: Ticket) -> str | None:
        """Write a ticket, its fixtures and its arm picks; returns EXISTS when the function found it already
        complete, CREATED when it wrote it, None on the old path.

        With atomic_ticket_write, one database function does all three inserts in one transaction (all or
        nothing), and a missing function (PGRST202, migration not applied) falls back to the old path below. The old path is three
        requests, not one transaction: if a later one fails, the ticket row stays with fewer ticket_fixtures
        rows than its fixture_count; such a ticket is incomplete and is ignored when arms are scored.
        """
        frozen = _utc_text(ticket.frozen_at)
        has_arm_b = any(p.arm == "B" for p in ticket.picks)
        head: dict[str, object] = {
            "id": ticket.ticket_id,
            "ticket_date": ticket.ticket_date.isoformat(),
            "ticket_kind": ticket.ticket_kind,
            "design_version": ticket.design_version,
            "seed": ticket.seed,
            "pool_size": ticket.pool_size,
            "fixture_count": len(ticket.fixtures),
            "frozen_at": frozen,
        }
        if ticket.intake_id is not None:
            # Only a screenshot ticket names its intake, so the daily simulated ticket's payload is
            # unchanged and keeps working on a database without the intake migration.
            head["intake_id"] = ticket.intake_id
        if ticket.last_kickoff_at is not None and ticket.review_due_at is not None:
            # Needs the ticket-and-slate migration; set together (the database requires both or neither).
            head["last_kickoff_at"] = _utc_text(ticket.last_kickoff_at)
            head["review_due_at"] = _utc_text(ticket.review_due_at)
        fixture_rows = [
            {"ticket_id": ticket.ticket_id, "fixture_id": fixture_id, "position": position}
            for position, fixture_id in enumerate(ticket.fixtures, start=1)
        ]
        if self._atomic_ticket_write:
            # One transaction: all three inserts or none. Every pick row carries the same keys (Lesson 182),
            # so arms A and C have a null adjustment. A 404 means the function is not there yet.
            try:
                outcome = self._rpc(
                    "write_ticket",
                    {
                        "p_ticket": head,
                        "p_fixtures": fixture_rows,
                        "p_picks": [
                            {
                                "fixture_id": pick.fixture_id,
                                "arm": pick.arm,
                                "arm_version": pick.arm_version,
                                "pick": pick.pick,
                                "forced": pick.forced,
                                "score": None if pick.score is None else round(pick.score, 10),
                                "source_prediction_id": pick.source_prediction_id,
                                "kickoff_at": _utc_text(pick.kickoff_at),
                                "frozen_at": frozen,
                                "adjustment": pick.adjustment,
                            }
                            for pick in ticket.picks
                        ],
                    },
                )
                return "EXISTS" if outcome == "EXISTS" else "CREATED"
            except SupabaseStoreError as error:
                if error.db_code == _STRANDED_CODE:
                    # The database answered: this ticket is half-written. A data problem, not an outage.
                    raise StoredDataInconsistent() from None
                if not (error.http_status == 404 and error.db_code == _NO_FUNCTION_CODE):
                    raise
        self._request("POST", "tickets", payload=head, prefer="return=minimal")
        self._request(
            "POST",
            "ticket_fixtures",
            payload=fixture_rows,
            prefer="return=minimal",
        )
        self._request(
            "POST",
            "ticket_arm_picks",
            payload=[
                {
                    "ticket_id": ticket.ticket_id,
                    "fixture_id": pick.fixture_id,
                    "arm": pick.arm,
                    "arm_version": pick.arm_version,
                    "pick": pick.pick,
                    "forced": pick.forced,
                    "score": None if pick.score is None else round(pick.score, 10),
                    "source_prediction_id": pick.source_prediction_id,
                    "kickoff_at": _utc_text(pick.kickoff_at),
                    "frozen_at": frozen,
                    # Only when the ticket has an arm B (needs the intake migration). PostgREST wants
                    # every row of one batch to have the same keys, so then every row carries it
                    # (null for arms A and C); without arm B the P0 payload is unchanged.
                    **({"adjustment": pick.adjustment} if has_arm_b else {}),
                }
                for pick in ticket.picks
            ],
            prefer="return=minimal",
        )
