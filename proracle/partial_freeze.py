"""Pure partial-card paper study preparation; no storage or live side effects.

This is a separate v2 study, never a full-card market-v1 freeze. Source rows
are joined to the compacted frozen ticket by fixture ID, never by position.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import math
from collections import Counter
from typing import Sequence

from proracle.partial_portfolio import build_portfolio, score_portfolio


@dataclass(frozen=True)
class Row:
    position: int
    home: str
    away: str
    fixture_id: str | None
    prices: tuple[float, float, float] | None
    printed_kickoff: datetime | None
    observed_at: datetime
    omission_reason: str | None = None


@dataclass(frozen=True)
class FrozenFixture:
    fixture_id: str
    kickoff: datetime


@dataclass(frozen=True)
class PartialSource:
    ticket_id: str
    original_count: int
    rows: tuple[Row, ...]
    frozen_fixtures: tuple[FrozenFixture, ...]
    intake_received: datetime
    frozen_at: datetime


def prepare_partial(*, rows: Sequence[Row], original_count: int, frozen_fixtures: Sequence[FrozenFixture],
                    intake_received: datetime, frozen_at: datetime, capture_at: datetime,
                    config_effective: datetime, rules: dict[str, int]) -> dict:
    """Build a candidate only from immutable source rows available pre-kickoff.

    Raises ValueError when safe prospective capture is impossible. The caller
    must expose the reason, and the DB must independently verify every input.
    """
    count = original_count
    if not 11 <= count <= 100 or sorted(r.position for r in rows) != list(range(1, count + 1)):
        raise ValueError("original card rows are incomplete or outside 11–100")
    if not (config_effective <= intake_received <= frozen_at <= capture_at):
        raise ValueError("invalid capture chronology")
    frozen = {f.fixture_id: f for f in frozen_fixtures}
    if len(frozen) != len(frozen_fixtures):
        raise ValueError("duplicate frozen fixture")
    matched_ids = [r.fixture_id for r in rows if r.fixture_id is not None]
    id_counts = Counter(matched_ids)
    if not set(frozen).issubset(set(matched_ids)):
        raise ValueError("frozen fixture has no unique source row")
    chosen, omitted = [], []
    for row in sorted(rows, key=lambda r: r.position):
        fixture = frozen.get(row.fixture_id) if row.fixture_id is not None else None
        if row.fixture_id is not None and id_counts[row.fixture_id] != 1:
            omitted.append({"position": row.position, "reason": "duplicate fixture needs review"})
            continue
        if fixture is None:
            omitted.append({"position": row.position, "reason": row.omission_reason or "not in frozen ticket"})
            continue
        if (row.prices is None or len(row.prices) != 3 or any(
                isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 1
                for v in row.prices)):
            omitted.append({"position": row.position, "reason": "missing or invalid prices"})
            continue
        if row.printed_kickoff is None:
            omitted.append({"position": row.position, "reason": "missing kickoff"})
            continue
        if not intake_received <= row.observed_at <= frozen_at:
            omitted.append({"position": row.position, "reason": "price observed after freeze"})
            continue
        if min(row.printed_kickoff, fixture.kickoff) <= capture_at:
            omitted.append({"position": row.position, "reason": "kickoff already passed"})
            continue
        chosen.append(row)
    if len(chosen) < 11:
        raise ValueError(f"only {len(chosen)} eligible fixtures; 11 needed")
    ids = [r.fixture_id for r in chosen]
    seed = hashlib.sha256(("market-partial-v2|" + "|".join(sorted(ids))).encode()).hexdigest()
    portfolio = build_portfolio([r.prices for r in chosen], rules, seed)
    return {"version": "market-partial-v2", "original_count": count,
            "fixture_ids": ids, "original_positions": [r.position for r in chosen],
            "prices": [list(r.prices) for r in chosen], "omitted": omitted,
            "portfolio": portfolio}


def result_message(card: dict, outcomes: str) -> str:
    score = score_portfolio(card["portfolio"], outcomes)
    n, original = len(outcomes), card["original_count"]
    cutoff = n - 4
    achieved = "reached" if score["qualified"] else "not reached"
    return (f"Ticket review: {n} of {original} matches processed\n"
            f"Best: {score['best']}/{n}; market: {score['scores']['Market']}/{n}; "
            f"control: {score['control_best']}/{n}\n"
            f"{n}-fixture research tier ({cutoff}/{n}): {achieved}\n"
            "This evaluates the processed selection, not the original full card.")


def card_details(card: dict, rows: Sequence[Row]) -> str:
    """Display every source row in original order, with its capture disposition."""
    if len(rows) != card["original_count"]:
        raise ValueError("full original card unavailable")
    if sorted(r.position for r in rows) != list(range(1, card["original_count"] + 1)):
        raise ValueError("original positions unavailable")
    processing = set(card["original_positions"])
    omitted = {r["position"]: r["reason"] for r in card["omitted"]}
    if processing & set(omitted) or processing | set(omitted) != set(range(1, len(rows) + 1)):
        raise ValueError("card coverage inconsistent")
    lines = [f"Original card: {len(rows)} matches; processing {len(processing)}"]
    for row in sorted(rows, key=lambda r: r.position):
        mark = "processing" if row.position in processing else f"not included: {omitted[row.position]}"
        lines.append(f"{row.position}. {row.home} v {row.away} — {mark}")
    return "\n".join(lines)


def run_partial_freeze(store, intake_id: str, capture_at: datetime, reply=None) -> dict:
    """Draft adapter boundary. Missing source data fails visibly, never backfills.

    The adapter must implement partial_source, market_config and
    write_partial_market_portfolio. This function is not wired into production.
    """
    config = store.market_config()
    if not config or not config.get("rules"):
        return {"partial_off": 1}  # silent, like the full-card path when the study is off
    existing = getattr(store, "has_partial_portfolio", None)
    if callable(existing) and existing(intake_id):
        # A retry after kickoffs must report the stored portfolio, never a false "not started".
        if reply is not None:
            reply(f"This ticket already has a frozen partial-card portfolio. Use /ticket details {intake_id[:8]}.")
        return {"partial_exists": 1}
    source = store.partial_source(intake_id, capture_at)
    if source is None:
        if reply is not None:
            reply("D/U/R not started: the original card or frozen selection could not be read.")
        return {"partial_source_unavailable": 1}
    try:
        card = prepare_partial(rows=source.rows, original_count=source.original_count,
                               frozen_fixtures=source.frozen_fixtures,
                               intake_received=source.intake_received, frozen_at=source.frozen_at,
                               capture_at=capture_at,
                               config_effective=(datetime.fromisoformat(config["effective_at"].replace("Z", "+00:00"))
                                                 if isinstance(config["effective_at"], str) else config["effective_at"]),
                               rules=config["rules"])
    except ValueError:
        if source.original_count < 11:
            return {"partial_unavailable": 1}  # not a partial-card candidate; stay silent
        if reply is not None:
            reply("D/U/R not started: fewer than 11 fixtures have the required pre-kickoff information, "
                  "or the selection could not support the configured changes. Check ticket details.")
        return {"partial_unavailable": 1}
    payload = {**card, "intake_id": source.ticket_id, "config_id": config["id"],
               "frozen_at": source.frozen_at.isoformat()}
    outcome = store.write_partial_market_portfolio(payload)
    if reply is not None:
        n = len(card["fixture_ids"])
        if outcome == "CREATED":
            reply(f"Ticket processed: {n} of {card['original_count']} matches.\n"
                  f"{n}-fixture hypothetical subset tier: {n-4}/{n} (not the original card's payout). Use /ticket details {source.ticket_id[:8]}.")
        elif outcome == "EXISTS":
            reply(f"This ticket already has a frozen partial-card portfolio. Use /ticket details {source.ticket_id[:8]}.")
        elif outcome == "OTHER_COHORT":
            reply(f"This upload already has a full-card portfolio. Use /ticket details {source.ticket_id[:8]}.")
        elif isinstance(outcome, str) and outcome.startswith("DUPLICATE "):
            reply(f"This looks like the same card as ticket {outcome.split()[1]}, which is already counted, so no second portfolio was created. "
                  "If the first read was wrong, ask for it to be excluded and send the card again.")
        elif outcome == "LATE":
            reply("D/U/R could not freeze: at least one selected fixture has already kicked off. No new portfolio was created.")
        elif outcome == "OFF":
            reply("D/U/R could not freeze: the configuration was disabled or changed before capture.")
        else:
            reply("D/U/R could not freeze: storage is unavailable or returned an unexpected result. Please retry or check system status.")
    return {"partial_" + str(outcome).split()[0].lower(): 1}
