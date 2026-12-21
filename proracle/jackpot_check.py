"""The jackpot card check for a stored read: build the message, with the track record from earlier settled cards.

A read counts as a jackpot card when it holds exactly 17 rows and every row has all three prices. The ticket step
sends the message once, after a new ticket is frozen, and only when the store offers `jackpot_history`. A failure
here never stops the freeze: the caller catches it and carries on.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from .jackpot_odds import MATCHES
from .jackpot_report import CardMatch, report
from .jackpot_score import SettledCard, track_record

OUTCOME_LETTER = {"HOME_WIN": "H", "DRAW": "D", "AWAY_WIN": "A"}


def card_from_rows(records: Sequence[Mapping[str, Any]]) -> Optional[list[CardMatch]]:
    """The 17 matches with prices, or None when the read is not a fully priced 17-row card."""
    if len(records) != MATCHES:
        return None
    ordered = sorted(records, key=lambda r: int(r["position"]))
    card = []
    for r in ordered:
        odds = (r.get("home_odds"), r.get("draw_odds"), r.get("away_odds"))
        if any(o is None for o in odds) or not str(r.get("home_team") or "").strip() or not str(r.get("away_team") or "").strip():
            return None
        card.append(CardMatch(str(r["home_team"]), str(r["away_team"]), (float(odds[0]), float(odds[1]), float(odds[2]))))
    return card


def settled_card(records: Sequence[Mapping[str, Any]], outcomes: Mapping[str, str]) -> Optional[SettledCard]:
    """A priced 17-row read whose every match is matched and has a final result, else None."""
    card = card_from_rows(records)
    if card is None:
        return None
    ordered = sorted(records, key=lambda r: int(r["position"]))
    letters = []
    for r in ordered:
        letter = OUTCOME_LETTER.get(outcomes.get(str(r.get("matched_fixture_id")) or "", ""))
        if letter is None:
            return None
        letters.append(letter)
    return SettledCard(tuple(m.prices for m in card), "".join(letters))


def check_message(store: Any, intake_id: str) -> Optional[str]:
    """The message for this read, or None when it is not a jackpot card or the store cannot give history."""
    history_reader = getattr(store, "jackpot_history", None)
    if not callable(history_reader):
        return None
    card = card_from_rows(store.intake_rows(intake_id))
    if card is None:
        return None
    text = report(card)
    try:
        record = track_record(history_reader(intake_id))
    except Exception:  # the track record is a bonus; the check itself must still go out
        record = ""
    return f"{text}\n\n{record}" if record else text
