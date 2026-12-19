"""Capture the opt-in price-only paper study from the persisted ticket."""
from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Any, Callable

from proracle.longticket import freeze_slate, STATUS_ELIGIBLE
from proracle.market_portfolio import build_portfolio


def run_market_freeze(store: Any, intake_id: str, reply: Callable[[str], None] | None = None) -> dict[str, int]:
    config = store.market_config()
    if not config or not config["rules"]:
        return {"market_off": 1}
    ticket = store.experiment_ticket(intake_id)
    if ticket is None:
        return {"market_ineligible": 1}
    effective = datetime.fromisoformat(config["effective_at"].replace("Z", "+00:00"))
    if effective > ticket.frozen_at or not 15 <= ticket.fixture_count <= 19:
        return {"market_ineligible": 1}
    source = store.experiment_source(ticket)
    if source is None or effective > source.intake.received_at:
        return {"market_ineligible": 1}
    rows = sorted(source.rows, key=lambda row: row.position)
    n = ticket.fixture_count
    ids = [row.fixture_id for row in rows]
    if (source.intake.rows_read != n or source.intake.rows_kept != n or len(rows) != n
            or None in ids or len(set(ids)) != n
            or [row.position for row in rows] != list(range(1, n + 1))
            or any(row.odds is None or row.printed_kickoff is None for row in rows)):
        return {"market_ineligible": 1}
    frozen = freeze_slate(source)
    if frozen is None or frozen.status != STATUS_ELIGIBLE:
        return {"market_ineligible": 1}
    prices = [list(row.odds) for row in rows]
    seed = hashlib.sha256(("market-v1|" + "|".join(sorted(ids))).encode()).hexdigest()
    try:
        portfolio = build_portfolio(prices, config["rules"], seed)
    except ValueError:
        return {"market_ineligible": 1}
    result = store.write_market_portfolio({
        "ticket_id": ticket.ticket_id, "config_id": config["id"], "frozen_at": ticket.frozen_at.isoformat(),
        "fixture_ids": ids, "prices": prices, "portfolio": portfolio,
    })
    if result is None:
        return {"market_not_deployed": 1}
    if result == "OTHER_COHORT" and reply is not None:
        reply("This upload already has a partial-card portfolio. Use /ticket details to review it.")
    if result == "CREATED" and reply is not None:
        from math import ceil
        names = ", ".join(portfolio["entries"])
        reply(f"Paper portfolio {ticket.ticket_id[:8]} | config {config['id'][:8]}\n"
              f"{n} fixtures; entries: {names}; equal-size control frozen.\n"
              f"Cutoff N-4: {n-4}/{n}; 90% target: {ceil(.9*n)}/{n}.\n"
              "Research only. Use /market details.")
    return {"market_" + result.lower(): 1}
