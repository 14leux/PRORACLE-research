"""Freeze the long-ticket experiment entries (design ``lt-v1``; see docs/LONG_TICKET_EXPERIMENT.md).

A screenshot ticket already stores arm A (the rating model's pick) for every leg that could be frozen.
This module adds two paper entries on top of that stored ticket, never touching it:

* **Draws**: copy arm A, then set up to three legs where A chose a team to DRAW, taking the legs with the
  highest stored model draw probability.
* **Underdogs**: copy arm A, then set up to three legs to the priced underdog (the team side with the longer
  decimal price), taking the legs where the stored model gives the underdog the highest win probability.

The third entry, **Original**, is arm A itself and is not copied.

Everything here is a pure function of rows that were already persisted. Nothing reads the clock: the freeze
point is the ticket's stored ``frozen_at``. A prediction or a price that arrives later changes nothing, and a
slate that fails any check is recorded as ineligible with a reason and is never re-frozen. The odds are used
only to name the underdog (decision 0006); they never reach arm A, arm C or any prediction.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

DESIGN_VERSION = "lt-v1"
NORMALISER_VERSION = "lt-norm-v1"
MIN_LEGS = 10
MAX_LEGS = 20
MAX_CHANGES = 3
# Commit 570be57 (2026-11-28 02:02 EAT) changed a read of more than 20 rows from "cut to 20" to "refused".
# Before it, a read showing exactly 20 rows may have been cut, so it cannot be treated as complete.
CUTOFF_COMMIT_AT = datetime(2026, 11, 27, 23, 2, 53, tzinfo=timezone.utc)
SOURCE_TICKET_KIND = "SCREENSHOT"
SOURCE_READ_KIND = "TICKET"

OUTCOMES = ("HOME_WIN", "DRAW", "AWAY_WIN")
ENTRY_DRAWS = "DRAWS"
ENTRY_UNDERDOGS = "UNDERDOGS"
CHANGE_TEAM_TO_DRAW = "team_to_draw"
CHANGE_DRAW_TO_TEAM = "draw_to_team"
CHANGE_FAVOURITE_TO_UNDERDOG = "favourite_to_underdog"

# Leg statuses.
LEG_OK = "OK"
LEG_UNMAPPED = "UNMAPPED"
LEG_DUPLICATE = "DUPLICATE_FIXTURE"
LEG_NO_ARM_A = "NO_ARM_A"
LEG_NO_PREDICTION = "NO_PREDICTION"
LEG_NOT_AFTER_FREEZE = "KICKOFF_NOT_AFTER_FREEZE"
LEG_LATE_PREDICTION = "PREDICTION_AFTER_FREEZE"
LEG_LATE_PRICE = "PRICE_AFTER_FREEZE"
LEG_PICK_MISMATCH = "ARM_A_PICK_MISMATCH"

STATUS_ELIGIBLE = "ELIGIBLE"
STATUS_INELIGIBLE = "INELIGIBLE"
STATUS_REPEAT = "REPEAT"

_UNCOVERED = frozenset({LEG_UNMAPPED, LEG_DUPLICATE, LEG_NO_ARM_A, LEG_NO_PREDICTION})


# --- the persisted rows a freeze is computed from ----------------------------------------------------


@dataclass(frozen=True)
class ReadRow:
    """One row of the stored read (``intake_ticket_rows``)."""

    position: int
    home_team: str
    away_team: str
    printed_kickoff: datetime | None
    odds: tuple[float, float, float] | None  # home, draw, away decimal prices as read; None when not read
    fixture_id: str | None
    observed_at: datetime


@dataclass(frozen=True)
class ArmARow:
    """Arm A's stored pick for one fixture of the ticket (``ticket_arm_picks``)."""

    fixture_id: str
    pick: str
    source_prediction_id: str
    kickoff_at: datetime


@dataclass(frozen=True)
class PredictionSnapshot:
    prediction_id: str
    fixture_id: str
    home: float
    draw: float
    away: float
    predicted_at: datetime
    kickoff_at: datetime


@dataclass(frozen=True)
class PersistedTicket:
    ticket_id: str
    ticket_kind: str
    design_version: str
    frozen_at: datetime
    fixture_count: int
    intake_id: str | None


@dataclass(frozen=True)
class IntakeRead:
    intake_id: str
    kind: str
    received_at: datetime
    rows_read: int
    rows_kept: int


@dataclass(frozen=True)
class FreezeSource:
    ticket: PersistedTicket
    intake: IntakeRead
    rows: tuple[ReadRow, ...]
    arm_a: tuple[ArmARow, ...]
    fixture_kickoffs: Mapping[str, datetime]  # each fixture's current kickoff
    predictions: Mapping[str, PredictionSnapshot]  # by prediction id; only those arm A names are used


# --- what a freeze produces ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LegRecord:
    position: int
    fixture_id: str | None
    home_team: str
    away_team: str
    printed_kickoff_at: datetime | None
    fixture_kickoff_at: datetime | None
    prediction_kickoff_at: datetime | None
    source_prediction_id: str | None
    predicted_at: datetime | None
    status: str


@dataclass(frozen=True)
class EntryPick:
    position: int
    fixture_id: str
    pick: str
    a_pick: str
    changed: bool
    change_type: str | None
    rank: int | None  # 1-based among the entry's eligible legs; None outside the eligible set
    rank_input: float | None  # draw probability (Draws) or the underdog's win probability (Underdogs)
    in_eligible_set: bool
    source_prediction_id: str
    p_home: float
    p_draw: float
    p_away: float
    home_odds: float | None
    draw_odds: float | None
    away_odds: float | None
    odds_received_at: datetime
    underdog_side: str | None


@dataclass(frozen=True)
class Entry:
    name: str
    picks: tuple[EntryPick, ...]
    changes_made: int
    eligible_count: int


@dataclass(frozen=True)
class SlateFreeze:
    ticket_id: str
    intake_id: str
    design_version: str
    original_count: int
    rejected_count: int
    covered_count: int
    frozen_at: datetime
    status: str
    reason: str | None
    dedup_key: str
    alias_key: str
    normaliser_version: str
    odds_received_at: datetime
    legs: tuple[LegRecord, ...]
    entries: tuple[Entry, ...]


# --- names and keys -----------------------------------------------------------------------------------

# A Python copy of the Telegram function's normalizeTeam (supabase/functions/telegram-intake/matching.ts) at
# the time this design was frozen. It is copied, not shared, so its version is recorded with every slate.
_NOISE = frozenset({"fc", "cf", "afc", "sc", "ac", "fk", "sk", "bk", "the"})
_FOLD = {"ł": "l", "ø": "o", "đ": "d", "ß": "ss", "æ": "ae", "œ": "oe", "ı": "i"}


def normalise_team_name(name: str) -> str:
    text = re.sub("[̀-ͯ]", "", unicodedata.normalize("NFKD", name)).lower()
    for source, target in _FOLD.items():
        text = text.replace(source, target)
    text = re.sub("['‘’`´]", "", text).replace("&", " and ")
    text = re.sub(r"aa|oe|ae", lambda match: match.group(0)[0], text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(token for token in text.split(" ") if token and token not in _NOISE)


def _minute(moment: datetime | None) -> str:
    if moment is None:
        return "none"
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")


def _name_part(row: ReadRow) -> str:
    return f"{normalise_team_name(row.home_team)}|{normalise_team_name(row.away_team)}|{_minute(row.printed_kickoff)}"


def dedup_key(rows: Sequence[ReadRow]) -> str:
    """Sorted legs: ``f:<fixture id>`` for a mapped leg, ``n:<names>|<printed kickoff>`` for one that did not map."""
    parts = [f"f:{r.fixture_id}" if r.fixture_id else f"n:{_name_part(r)}" for r in rows]
    return ";".join(sorted(parts))


def alias_key(rows: Sequence[ReadRow]) -> str:
    """Every leg by normalised names and printed kickoff: links a fully mapped upload to an incomplete one."""
    return ";".join(sorted(f"a:{_name_part(r)}" for r in rows))


# --- the freeze ---------------------------------------------------------------------------------------


def _valid_prices(odds: tuple[float, float, float] | None) -> bool:
    return odds is not None and all(isinstance(o, (int, float)) and math.isfinite(o) and o > 1.0 for o in odds)


def _argmax_pick(home: float, draw: float, away: float) -> str:
    best = max(home, draw, away)
    return "HOME_WIN" if home == best else "DRAW" if draw == best else "AWAY_WIN"


def _first(legs: Sequence[LegRecord], status: str) -> LegRecord | None:
    return next((leg for leg in legs if leg.status == status), None)


def freeze_slate(source: FreezeSource) -> SlateFreeze | None:
    """The slate record, its legs and (when eligible) the Draws and Underdogs entries, or None when the read is
    not a TICKET read of a screenshot ticket (SLATE reads and simulated tickets are never part of the experiment).
    """
    ticket, intake = source.ticket, source.intake
    if ticket.ticket_kind != SOURCE_TICKET_KIND or intake.kind != SOURCE_READ_KIND or ticket.intake_id is None:
        return None
    frozen_at = ticket.frozen_at
    rows = tuple(sorted(source.rows, key=lambda r: r.position))
    arm_a = {a.fixture_id: a for a in source.arm_a}

    seen: set[str] = set()
    legs: list[LegRecord] = []
    for row in rows:
        fixture_id = row.fixture_id
        a_row = arm_a.get(fixture_id) if fixture_id else None
        prediction = source.predictions.get(a_row.source_prediction_id) if a_row else None
        fixture_kickoff = source.fixture_kickoffs.get(fixture_id) if fixture_id else None
        if fixture_id is None:
            status = LEG_UNMAPPED
        elif fixture_id in seen:
            status = LEG_DUPLICATE
        elif a_row is None:
            status = LEG_NO_ARM_A
        elif prediction is None or prediction.fixture_id != fixture_id:
            status = LEG_NO_PREDICTION
        else:
            status = LEG_OK
        if fixture_id is not None and status != LEG_DUPLICATE:
            seen.add(fixture_id)
        if status == LEG_OK:
            assert a_row is not None and prediction is not None
            kickoffs = [k for k in (fixture_kickoff, a_row.kickoff_at, prediction.kickoff_at, row.printed_kickoff) if k is not None]
            if fixture_kickoff is None or not frozen_at < min(kickoffs):
                status = LEG_NOT_AFTER_FREEZE
            elif prediction.predicted_at > frozen_at:
                status = LEG_LATE_PREDICTION
            elif row.observed_at > frozen_at:
                status = LEG_LATE_PRICE
            elif _argmax_pick(prediction.home, prediction.draw, prediction.away) != a_row.pick:
                status = LEG_PICK_MISMATCH
        legs.append(
            LegRecord(
                position=row.position,
                fixture_id=fixture_id,
                home_team=row.home_team,
                away_team=row.away_team,
                printed_kickoff_at=row.printed_kickoff,
                fixture_kickoff_at=fixture_kickoff,
                prediction_kickoff_at=prediction.kickoff_at if prediction else None,
                source_prediction_id=a_row.source_prediction_id if a_row else None,
                predicted_at=prediction.predicted_at if prediction else None,
                status=status,
            )
        )

    n = intake.rows_read
    covered = sum(1 for leg in legs if leg.status not in _UNCOVERED)
    reason = _slate_reason(intake, frozen_at, n, covered, legs)
    status = STATUS_ELIGIBLE if reason is None else STATUS_INELIGIBLE
    entries: tuple[Entry, ...] = ()
    if status == STATUS_ELIGIBLE:
        entries = _entries(rows, legs, arm_a, source.predictions, intake.received_at)
    return SlateFreeze(
        ticket_id=ticket.ticket_id,
        intake_id=intake.intake_id,
        design_version=DESIGN_VERSION,
        original_count=n,
        rejected_count=max(n - intake.rows_kept, 0),
        covered_count=covered,
        frozen_at=frozen_at,
        status=status,
        reason=reason,
        dedup_key=dedup_key(rows),
        alias_key=alias_key(rows),
        normaliser_version=NORMALISER_VERSION,
        odds_received_at=intake.received_at,
        legs=tuple(legs),
        entries=entries,
    )


_LEG_REASON = {
    LEG_NOT_AFTER_FREEZE: "kickoff not strictly after the freeze (started or moved)",
    LEG_LATE_PREDICTION: "its prediction was recorded after the freeze",
    LEG_LATE_PRICE: "its price was recorded after the freeze",
    LEG_PICK_MISMATCH: "arm A pick does not match its stored prediction",
}


def _slate_reason(intake: IntakeRead, frozen_at: datetime, n: int, covered: int, legs: Sequence[LegRecord]) -> str | None:
    """The first failing eligibility check in the fixed order of the pre-registration, or None when eligible."""
    if not MIN_LEGS <= n <= MAX_LEGS:
        return f"original count {n} outside {MIN_LEGS} to {MAX_LEGS}"
    if n == MAX_LEGS and intake.received_at < CUTOFF_COMMIT_AT:
        return "possibly truncated read (exactly 20 rows before commit 570be57)"
    if covered != n:
        return f"incomplete coverage {covered}/{n}"
    if intake.received_at > frozen_at:
        return "upload received after the freeze"
    for status in (LEG_NOT_AFTER_FREEZE, LEG_LATE_PREDICTION, LEG_LATE_PRICE, LEG_PICK_MISMATCH):
        leg = _first(legs, status)
        if leg is not None:
            return f"leg {leg.position}: {_LEG_REASON[status]}"
    return None


def _entries(
    rows: Sequence[ReadRow],
    legs: Sequence[LegRecord],
    arm_a: Mapping[str, ArmARow],
    predictions: Mapping[str, PredictionSnapshot],
    received_at: datetime,
) -> tuple[Entry, ...]:
    by_position = {row.position: row for row in rows}
    items = []
    for leg in legs:
        assert leg.fixture_id is not None and leg.source_prediction_id is not None
        a_row = arm_a[leg.fixture_id]
        prediction = predictions[leg.source_prediction_id]
        row = by_position[leg.position]
        odds = row.odds if _valid_prices(row.odds) else None
        underdog = None
        if odds is not None and odds[0] != odds[2]:
            underdog = "HOME_WIN" if odds[0] > odds[2] else "AWAY_WIN"
        items.append((leg, a_row, prediction, row, odds, underdog))

    def build(name: str) -> Entry:
        rank_input: dict[int, float] = {}
        eligible: list[int] = []
        for index, (leg, a_row, prediction, _row, _odds, underdog) in enumerate(items):
            if name == ENTRY_DRAWS:
                rank_input[index] = prediction.draw
                if a_row.pick != "DRAW":
                    eligible.append(index)
            elif underdog is not None:
                rank_input[index] = prediction.home if underdog == "HOME_WIN" else prediction.away
                if a_row.pick != underdog:
                    eligible.append(index)
        ranked = sorted(eligible, key=lambda i: (-rank_input[i], items[i][0].fixture_id))  # full id breaks ties
        rank_of = {index: place for place, index in enumerate(ranked, start=1)}
        chosen = set(ranked[:MAX_CHANGES])
        picks = []
        for index, (leg, a_row, prediction, row, odds, underdog) in enumerate(items):
            changed = index in chosen
            if name == ENTRY_DRAWS:
                new_pick, change_type = "DRAW", CHANGE_TEAM_TO_DRAW
            else:
                new_pick = underdog or a_row.pick
                change_type = CHANGE_DRAW_TO_TEAM if a_row.pick == "DRAW" else CHANGE_FAVOURITE_TO_UNDERDOG
            picks.append(
                EntryPick(
                    position=leg.position,
                    fixture_id=str(leg.fixture_id),
                    pick=new_pick if changed else a_row.pick,
                    a_pick=a_row.pick,
                    changed=changed,
                    change_type=change_type if changed else None,
                    rank=rank_of.get(index),
                    rank_input=rank_input.get(index),
                    in_eligible_set=index in rank_of,
                    source_prediction_id=str(leg.source_prediction_id),
                    p_home=prediction.home,
                    p_draw=prediction.draw,
                    p_away=prediction.away,
                    home_odds=None if odds is None else odds[0],
                    draw_odds=None if odds is None else odds[1],
                    away_odds=None if odds is None else odds[2],
                    odds_received_at=received_at,
                    underdog_side=underdog,
                )
            )
        return Entry(name=name, picks=tuple(picks), changes_made=len(chosen), eligible_count=len(ranked))

    return (build(ENTRY_DRAWS), build(ENTRY_UNDERDOGS))


# --- the database payload -----------------------------------------------------------------------------


def _text(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def to_payload(freeze: SlateFreeze) -> dict[str, Any]:
    """The four JSON arguments of ``proracle.write_experiment``. Every row of one list has the same keys."""
    slate = {
        "ticket_id": freeze.ticket_id,
        "intake_id": freeze.intake_id,
        "design_version": freeze.design_version,
        "original_count": freeze.original_count,
        "rejected_count": freeze.rejected_count,
        "covered_count": freeze.covered_count,
        "frozen_at": _text(freeze.frozen_at),
        "eligibility_status": freeze.status,
        "eligibility_reason": freeze.reason,
        "dedup_key": freeze.dedup_key,
        "alias_key": freeze.alias_key,
        "normaliser_version": freeze.normaliser_version,
        "odds_received_at": _text(freeze.odds_received_at),
    }
    legs = [
        {
            "position": leg.position,
            "fixture_id": leg.fixture_id,
            "home_team": leg.home_team,
            "away_team": leg.away_team,
            "printed_kickoff_at": _text(leg.printed_kickoff_at),
            "fixture_kickoff_at": _text(leg.fixture_kickoff_at),
            "prediction_kickoff_at": _text(leg.prediction_kickoff_at),
            "source_prediction_id": leg.source_prediction_id,
            "predicted_at": _text(leg.predicted_at),
            "leg_status": leg.status,
        }
        for leg in freeze.legs
    ]
    entries = [
        {"entry": e.name, "changes_made": e.changes_made, "eligible_count": e.eligible_count} for e in freeze.entries
    ]
    picks = [
        {
            "entry": e.name,
            "position": p.position,
            "fixture_id": p.fixture_id,
            "pick": p.pick,
            "a_pick": p.a_pick,
            "changed": p.changed,
            "change_type": p.change_type,
            "rank": p.rank,
            "rank_input": None if p.rank_input is None else round(p.rank_input, 10),
            "in_eligible_set": p.in_eligible_set,
            "source_prediction_id": p.source_prediction_id,
            "p_home": round(p.p_home, 10),
            "p_draw": round(p.p_draw, 10),
            "p_away": round(p.p_away, 10),
            "home_odds": p.home_odds,
            "draw_odds": p.draw_odds,
            "away_odds": p.away_odds,
            "odds_received_at": _text(p.odds_received_at),
            "underdog_side": p.underdog_side,
        }
        for e in freeze.entries
        for p in e.picks
    ]
    return {"p_slate": slate, "p_legs": legs, "p_entries": entries, "p_picks": picks}


# --- running it against the database ------------------------------------------------------------------


class ExperimentStore(Protocol):
    """What ``run_experiment_freeze`` needs (SupabaseRESTStore provides it)."""

    def experiment_switch_rows(self) -> list[tuple[datetime, str]] | None: ...
    def experiment_ticket(self, intake_id: str) -> PersistedTicket | None: ...
    def experiment_source(self, ticket: PersistedTicket) -> FreezeSource | None: ...
    def write_experiment(self, payload: Mapping[str, Any]) -> str | None: ...


def switch_state_at(rows: Sequence[tuple[datetime, str]], moment: datetime) -> str:
    """The kill-switch state at ``moment``: the latest log row at or before it; OFF when there is none."""
    state = "OFF"
    for changed_at, value in sorted(rows, key=lambda r: r[0]):
        if changed_at <= moment:
            state = value
    return state


def run_experiment_freeze(store: ExperimentStore, intake_id: str) -> dict[str, int]:
    """Write the experiment rows for a stored screenshot ticket from its persisted rows. Idempotent.

    Safe to call on a retry after the ticket was already written. The kill switch is read as of the ticket's
    stored ``frozen_at``; a switch that was OFF then writes nothing, ever (nothing is back-filled).
    """
    summary = {
        "experiment_written": 0,
        "experiment_exists": 0,
        "experiment_off": 0,
        "experiment_excluded": 0,
        "experiment_not_deployed": 0,
    }
    ticket = store.experiment_ticket(intake_id)
    if ticket is None:
        summary["experiment_excluded"] = 1
        return summary
    switch = store.experiment_switch_rows()
    if switch is None:  # the migration is not applied
        summary["experiment_not_deployed"] = 1
        return summary
    if switch_state_at(switch, ticket.frozen_at) != "ON":
        summary["experiment_off"] = 1
        return summary
    source = store.experiment_source(ticket)
    # Legacy experiment_legs have a hard 20-position schema limit. Larger cards
    # belong to the separate partial study and must not be partially inserted.
    if source is not None and source.intake.rows_read > MAX_LEGS:
        summary["experiment_excluded"] = 1
        return summary
    freeze = freeze_slate(source) if source is not None else None
    if freeze is None:
        summary["experiment_excluded"] = 1
        return summary
    outcome = store.write_experiment(to_payload(freeze))
    if outcome is None:
        summary["experiment_not_deployed"] = 1
    elif outcome == "SWITCH_OFF":
        summary["experiment_off"] = 1
    elif outcome == "EXISTS":
        summary["experiment_exists"] = 1
    else:
        summary["experiment_written"] = 1
    return summary


__all__ = [
    "ArmARow",
    "CUTOFF_COMMIT_AT",
    "DESIGN_VERSION",
    "Entry",
    "EntryPick",
    "ExperimentStore",
    "FreezeSource",
    "IntakeRead",
    "LegRecord",
    "NORMALISER_VERSION",
    "PersistedTicket",
    "PredictionSnapshot",
    "ReadRow",
    "SlateFreeze",
    "alias_key",
    "dedup_key",
    "freeze_slate",
    "normalise_team_name",
    "run_experiment_freeze",
    "switch_state_at",
    "to_payload",
]
