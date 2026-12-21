"""Plain Telegram text for a jackpot card check.

Pure: no clock, no network, no storage. It takes the matches and prices read from a jackpot slate and says what
the card would cost and how likely each number of right matches is (proracle/jackpot_odds.py does the arithmetic).
It echoes every price it was given so a misread can be caught before anyone relies on the odds.

It does not tell anyone to play. The slate label only says how the odds compare with the six real cards checked so
far, and the message says plainly that most weeks the stake is lost.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional, Sequence

from .jackpot_odds import DEFAULT_STAKE, MATCHES, MAX_DOUBLES, one_in, plan

TIERS = (17, 16, 15, 14, 13, 12)
OPTIONS = (0, 3, 5, 7)  # the double counts shown when no budget is given: 1, 8, 32, 128 lines
# Chance of 13 or more right with 7 doubles, averaged over the six real 17-match cards checked on 2026-12-21
# (they ranged from 3.7% to 14.7%). Six cards is a thin base; revisit once the scorekeeper has more.
TYPICAL_13 = 0.071
STRONG_RATIO = 1.25
WEAK_RATIO = 0.75


@dataclass(frozen=True)
class CardMatch:
    home: str
    away: str
    prices: tuple[float, float, float]


def _chance(p: float) -> str:
    """A chance as a percent when it is one in ten or better, otherwise '1 in N' to two significant figures."""
    if p >= 0.1:
        return f"{p * 100:.0f}%"
    n = one_in(p)
    if math.isinf(n):
        return "never"
    if n >= 100:
        n = round(n, 1 - int(math.floor(math.log10(n))))
    return f"1 in {int(round(n)):,}"


def slate_label(p13: float) -> str:
    """How the card compares with the six real cards checked so far, judged on 13 or more right with 7 doubles."""
    ratio = p13 / TYPICAL_13
    if ratio >= STRONG_RATIO:
        return "Stronger than typical"
    if ratio <= WEAK_RATIO:
        return "Weaker than typical"
    return "About typical"


def doubles_for_budget(budget: int, stake: int = DEFAULT_STAKE) -> int:
    """Most doubles a budget pays for (each double doubles the lines), capped at the allowed 7. -1 if it can't pay for one line."""
    if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
        raise ValueError("budget must be a whole number of shillings")
    if budget < stake:
        return -1
    return min(MAX_DOUBLES, int(math.floor(math.log2(budget // stake))))


def _validated(matches: Sequence[CardMatch]) -> list[CardMatch]:
    if isinstance(matches, (str, bytes)) or len(matches) != MATCHES:
        raise ValueError(f"a jackpot card has {MATCHES} matches")
    for m in matches:
        if not isinstance(m, CardMatch) or not m.home.strip() or not m.away.strip():
            raise ValueError("each match needs a home and an away team")
    return list(matches)


def report(matches: Sequence[CardMatch], budget: Optional[int] = None, stake: int = DEFAULT_STAKE) -> str:
    """The card check message. `budget` (shillings) limits the double counts shown to what it pays for."""
    matches = _validated(matches)
    card = [list(m.prices) for m in matches]
    full = plan(card, MAX_DOUBLES, stake)  # also validates every price
    lines = ["Jackpot card check (17 matches). Check these prices against the slate first:"]
    for i, m in enumerate(matches, 1):
        h, d, a = m.prices
        lines.append(f"{i}. {m.home} v {m.away}: {h:g} / {d:g} / {a:g}")
    lines.append(f"Slate: {slate_label(full.at_least(13))} (judged on 13 or more right with 7 doubles; "
                 f"typical is the average of six real cards).")

    if budget is None:
        options = list(OPTIONS)
    else:
        top = doubles_for_budget(budget, stake)
        if top < 0:
            lines.append(f"A budget of KSh {budget:,} does not cover one line (KSh {stake}).")
            lines.append("Odds are from the prices on the card only. Prize amounts for 12 to 16 right are not included.")
            return "\n".join(lines)
        options = [d for d in OPTIONS if d <= top]
        if top not in options:
            options.append(top)
    for d in options:
        p = plan(card, d, stake)
        where = "; doubles on " + ", ".join(str(i + 1) for i in p.doubles) if p.doubles else ", favourites only"
        lines.append("")
        lines.append(f"{p.lines} line{'s' if p.lines != 1 else ''}, KSh {p.cost:,} ({d} double{'s' if d != 1 else ''}{where})")
        lines.append("  Chance of at least this many right: " + ", ".join(f"{k}: {_chance(p.at_least(k))}" for k in TIERS))
    lines.append("")
    lines.append("Odds come from the prices on the card only. Prize amounts for 12 to 16 right are not included, "
                 "and a shared jackpot pays less. Most weeks the stake is lost; this does not predict results.")
    return "\n".join(lines)
