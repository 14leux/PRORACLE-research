"""A stored read as a jackpot card: what counts as one, and the pre-match check message.

A read counts as a jackpot card when it holds exactly 17 rows and every row has all three prices. The ticket step
sends the check once, after a new ticket is frozen. A failure here never stops the freeze: the caller catches it.
The picks need no separate storage: they follow from the stored prices, which are written once, before kickoff.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from .jackpot_odds import MATCHES
from .jackpot_tickets import check_text


def card_from_rows(records: Sequence[Mapping[str, Any]]) -> Optional[tuple[list[tuple[str, str]], list[tuple[float, float, float]]]]:
    """(team names, prices) in slate order, or None when the read is not a fully priced 17-row card."""
    if len(records) != MATCHES:
        return None
    ordered = sorted(records, key=lambda r: int(r["position"]))
    names, prices = [], []
    for r in ordered:
        odds = (r.get("home_odds"), r.get("draw_odds"), r.get("away_odds"))
        home, away = str(r.get("home_team") or "").strip(), str(r.get("away_team") or "").strip()
        if any(o is None for o in odds) or not home or not away:
            return None
        names.append((home, away))
        prices.append((float(odds[0]), float(odds[1]), float(odds[2])))
    return names, prices


def check_message(store: Any, intake_id: str) -> Optional[str]:
    """The message for this read, or None when it is not a jackpot card."""
    records = store.intake_rows(intake_id)
    card = card_from_rows(records)
    if card is None:
        return None
    followed = sum(1 for r in records if r.get("matched_fixture_id"))
    return check_text(card[0], card[1], followed)
