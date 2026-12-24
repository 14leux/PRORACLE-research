"""The 13, 16 and 17 match jackpot tickets for a 17-match card: what to leave out, where doubles go, and the odds.

Pure arithmetic on the card's prices, standard library only. Nothing here predicts anything: the pick on a match is
its likeliest outcome by price, and no rule tested in this project has beaten that.

Rules used (SportPesa terms and conditions, clause 5.3.4, read 2026-12-24): each jackpot is won only when every
selected match is right; at most 10 doubles and 5 triples (the app also caps the two together at 10); one row costs
one stake. An entry of `size` matches leaves the rest of the card out.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional, Sequence

from .jackpot_odds import DEFAULT_STAKE, MATCHES, chances, count_distribution, one_in

SIZES = (13, 16, 17)
ROW_BUDGETS = (1, 8, 128)
# The score Mailu counts as close: three short of the entry, and 13 of 17.
TARGETS = {13: 10, 16: 13, 17: 13}
MAX_DOUBLES, MAX_TRIPLES, MAX_WIDENED = 10, 5, 10
LETTERS = "HDA"


@dataclass(frozen=True)
class Ticket:
    size: int
    covers: tuple[int, ...]  # per match, 0 = left out, else how many outcomes are picked (1, 2 or 3)
    order: tuple[tuple[int, int, int], ...]  # per match, outcomes (0 home, 1 draw, 2 away) likeliest first
    chance_all: float  # chance every selected match is covered
    chance_target: float  # chance of TARGETS[size] or more covered
    expected_right: float

    @property
    def rows(self) -> int:
        return math.prod(c for c in self.covers if c)

    def picks(self, index: int) -> str:
        return "".join(LETTERS[j] for j in self.order[index][: self.covers[index]])

    def numbers(self, cover: int) -> list[int]:
        """1-based match numbers with exactly this many picks (0 = left out)."""
        return [i + 1 for i, c in enumerate(self.covers) if c == cover]


def build(card: Sequence, size: int, max_rows: int) -> Ticket:
    """The ticket with the best chance of every selected match right, for at most `max_rows` rows.

    Exact: walks the matches once, keeping the best chance for each (selected, doubles, triples) state.
    Ties keep the first found, so the same card always gives the same ticket.
    """
    if len(card) != MATCHES:
        raise ValueError(f"the card needs {MATCHES} matches")
    if not 1 <= size <= MATCHES or max_rows < 1:
        raise ValueError("size must be 1 to 17 and rows at least 1")
    p = [chances(row) for row in card]
    order = tuple(tuple(sorted(range(3), key=lambda j, r=r: (-r[j], j))) for r in p)
    states: dict[tuple[int, int, int], tuple[float, tuple[int, ...]]] = {(0, 0, 0): (1.0, ())}
    for i in range(MATCHES):
        cumulative = [1.0]
        total = 0.0
        for j in order[i]:
            total += p[i][j]
            cumulative.append(total)
        nxt: dict[tuple[int, int, int], tuple[float, tuple[int, ...]]] = {}
        for (chosen, doubles, triples), (value, covers) in states.items():
            for cover in range(4):
                c = chosen + (cover > 0)
                d = doubles + (cover == 2)
                t = triples + (cover == 3)
                if c > size or size - c > MATCHES - 1 - i:
                    continue
                if d > MAX_DOUBLES or t > MAX_TRIPLES or d + t > MAX_WIDENED or 2 ** d * 3 ** t > max_rows:
                    continue
                score = value * cumulative[cover]
                key = (c, d, t)
                if key not in nxt or score > nxt[key][0] * (1 + 1e-12):
                    nxt[key] = (score, covers + (cover,))
        states = nxt
    best = None
    for key in sorted(states, key=lambda k: (k[2], k[1])):  # prefer fewer triples, then fewer doubles, on a tie
        value, covers = states[key]
        if best is None or value > best[0] * (1 + 1e-12):
            best = (value, covers)
    assert best is not None
    covers = best[1]
    hits = [sum(p[i][j] for j in order[i][:c]) for i, c in enumerate(covers) if c]
    target = TARGETS.get(size, size)
    return Ticket(size, covers, order, best[0], sum(count_distribution(hits)[target:]), sum(hits))


def money(rows: int, stake: int = DEFAULT_STAKE) -> str:
    return f"KSh {rows * stake:,}"


def odds(p: float) -> str:
    """'1 in N', two significant figures above 100."""
    n = one_in(p)
    if math.isinf(n):
        return "never"
    if n >= 100:
        n = round(n, 1 - int(math.floor(math.log10(n))))
    return f"1 in {int(round(n)):,}"


def _nums(values: Sequence[int]) -> str:
    return ", ".join(str(v) for v in values) if values else "none"


def check_text(names: Sequence[tuple[str, str]], card: Sequence, followed: Optional[int] = None) -> str:
    """The pre-match jackpot check. `followed` is how many of the 17 results can be collected automatically."""
    if len(names) != MATCHES:
        raise ValueError(f"the card needs {MATCHES} matches")
    singles = build(card, MATCHES, 1)
    lines = ["Jackpot check (17 matches). Check the prices against the slate first.",
             "First pick is the likeliest by price; the second in brackets is used where a match is doubled."]
    for i, ((home, away), row) in enumerate(zip(names, card), 1):
        first, second = (LETTERS[j] for j in singles.order[i - 1][:2])
        h, d, a = row
        lines.append(f"{i}. {home} v {away}: {h:g} / {d:g} / {a:g}  {first} ({second})")
    for size in SIZES:
        target = TARGETS[size]
        lines.append("")
        lines.append(f"{size} matches, all {size} must be right:")
        for budget in ROW_BUDGETS:
            t = build(card, size, budget)
            lines.append(f"  {t.rows} row{'s' if t.rows != 1 else ''}, {money(t.rows)}: all {size} {odds(t.chance_all)}, "
                         f"{target}+ {odds(t.chance_target)}")
            detail = []
            if size < MATCHES:
                detail.append(f"leave out {_nums(t.numbers(0))}")
            if t.numbers(2):
                detail.append(f"double {_nums(t.numbers(2))}")
            if t.numbers(3):
                detail.append(f"triple {_nums(t.numbers(3))}")
            if detail:
                lines.append("    " + "; ".join(detail))
    lines.append("")
    if followed is not None:
        tail = "" if followed == MATCHES else "; the others will show as unknown"
        lines.append(f"Results I can follow automatically: {followed} of {MATCHES}{tail}.")
    lines.append("Most weeks the stake is lost; this does not predict results.")
    return "\n".join(lines)
