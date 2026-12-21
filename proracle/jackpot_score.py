"""Track record for the jackpot card check: what the prices said would happen against what did.

Pure arithmetic over cards that have fully settled. Each card is its 17 rows of prices and the 17 results
(H, D or A). For every card it works out how many matches the best line was right on, against how many the prices
expected, for the favourites-only line and for the 7-double line. It never changes anything; it only shows whether
the stated chances were honest.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from .jackpot_odds import MATCHES, MAX_DOUBLES, chances, double_positions, plan

MIN_CARDS = 10  # below this the summary says it is too early to tell
_INDEX = {"H": 0, "D": 1, "A": 2}


@dataclass(frozen=True)
class SettledCard:
    prices: tuple[tuple[float, float, float], ...]  # 17 rows of home, draw, away
    outcomes: str  # 17 characters, each H, D or A


@dataclass(frozen=True)
class CardScore:
    expected_right_0: float   # favourites-only line: matches the prices expect it to get right
    right_0: int
    expected_right_7: float   # 7-double best line
    right_7: int
    p13_7: float              # chance of 13 or more right with 7 doubles
    hit13_7: bool


def _check(card: SettledCard) -> None:
    if len(card.prices) != MATCHES or len(card.outcomes) != MATCHES or any(c not in _INDEX for c in card.outcomes):
        raise ValueError("a settled card needs 17 rows of prices and 17 results (H, D or A)")


def score_card(card: SettledCard) -> CardScore:
    _check(card)
    rows = [chances(p) for p in card.prices]
    doubles = set(double_positions(rows, MAX_DOUBLES))
    right_0 = right_7 = 0
    for i, (row, result) in enumerate(zip(rows, card.outcomes)):
        order = sorted(range(3), key=lambda j: (-row[j], j))
        got = _INDEX[result]
        right_0 += got == order[0]
        right_7 += got in (order[:2] if i in doubles else order[:1])
    p0, p7 = plan([list(p) for p in card.prices], 0), plan([list(p) for p in card.prices], MAX_DOUBLES)
    return CardScore(sum(p0.hit_chances), right_0, sum(p7.hit_chances), right_7, p7.at_least(13), right_7 >= 13)


def track_record(cards: Sequence[SettledCard]) -> str:
    """A short plain summary over settled cards, or an empty string when there are none."""
    scores = [score_card(c) for c in cards]
    n = len(scores)
    if n == 0:
        return ""
    avg = lambda values: sum(values) / n
    lines = [
        f"Track record: {n} settled card{'s' if n != 1 else ''} so far.",
        f"Favourites only: the prices expected {avg([s.expected_right_0 for s in scores]):.1f} right per card, "
        f"actual {avg([s.right_0 for s in scores]):.1f}.",
        f"7 doubles: expected {avg([s.expected_right_7 for s in scores]):.1f} right per card, "
        f"actual {avg([s.right_7 for s in scores]):.1f}.",
        f"13 or more right with 7 doubles: expected {sum(s.p13_7 for s in scores):.1f} of {n} cards, "
        f"actual {sum(s.hit13_7 for s in scores)}.",
    ]
    if n < MIN_CARDS:
        lines.append(f"Too early to tell: {MIN_CARDS} settled cards are needed before this says anything.")
    return "\n".join(lines)
