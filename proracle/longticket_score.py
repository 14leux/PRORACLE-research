"""Score the frozen long-ticket entries (design lt-v1; docs/LONG_TICKET_EXPERIMENT.md).

Pure: no clock, no database, no network. Given the stored entry picks and the accepted results it gives each
entry's grade, the prize tier at the cutoff T = N - 4, partial states, whether the slate is informative, the exact
matched-random probability of qualifying, and the short per-slate message. Nothing here edits a pick, computes the
primary test (X, a p-value) or mentions money.
"""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from fractions import Fraction

from proracle.longticket import SlateFreeze

ENTRY_ORDER = ("DRAWS", "UNDERDOGS", "ORIGINAL")  # best-entry ties go to the first of these
MISS_ALLOWANCE = 4  # at most four wrong qualifies
MAX_CHANGES = 3
WAIT_AFTER_LAST_KICKOFF = timedelta(days=14)
# Pre-registration 11.2: only a cancelled leg (or a moved kickoff) is permanent. Postponed, abandoned, void, quarantined
# and the like wait for the 14-day upper limit, because they can still be played or replaced by a final result.
PERMANENT_STATUSES = frozenset({"CANCELLED"})
_TIER_BY_MISSES = {0: "PERFECT", 1: "ONE_WRONG", 2: "TWO_WRONG", 3: "THREE_WRONG", 4: "FOUR_WRONG", 5: "ONE_SHORT"}


@dataclass(frozen=True)
class ScoredPick:
    position: int
    fixture_id: str
    pick: str
    a_pick: str
    changed: bool
    in_eligible_set: bool
    underdog_side: str | None


@dataclass(frozen=True)
class EntryInput:
    name: str
    picks: tuple[ScoredPick, ...]
    changes_made: int


@dataclass(frozen=True)
class SlateInput:
    n: int
    original: EntryInput
    draws: EntryInput
    underdogs: EntryInput

    def entries(self) -> tuple[EntryInput, EntryInput, EntryInput]:
        return (self.draws, self.underdogs, self.original)


def cutoff(n: int) -> int:
    return n - MISS_ALLOWANCE


def qualifies(n: int, hits: int) -> bool:
    return hits >= cutoff(n)


def tier(n: int, hits: int) -> str:
    """PERFECT, ONE_WRONG ... FOUR_WRONG (the qualifying levels), ONE_SHORT (five wrong) or MISS."""
    return _TIER_BY_MISSES.get(n - hits, "MISS")


def slate_from_freeze(freeze: SlateFreeze) -> SlateInput:
    """The scoring input for a frozen slate, built from the rows frozen for it (Original is arm A, copied from Draws)."""
    by_name = {e.name: e for e in freeze.entries}

    def convert(name: str) -> EntryInput:
        entry = by_name[name]
        picks = tuple(
            ScoredPick(p.position, p.fixture_id, p.pick, p.a_pick, p.changed, p.in_eligible_set, p.underdog_side)
            for p in sorted(entry.picks, key=lambda p: p.position)
        )
        return EntryInput(name, picks, entry.changes_made)

    draws = convert("DRAWS")
    original = EntryInput(
        "ORIGINAL",
        tuple(ScoredPick(p.position, p.fixture_id, p.a_pick, p.a_pick, False, False, None) for p in draws.picks),
        0,
    )
    return SlateInput(freeze.original_count, original, draws, convert("UNDERDOGS"))


def _hits(entry: EntryInput, outcomes: Mapping[str, str]) -> tuple[int, int]:
    """(hits, unresolved) of one entry against the outcomes known so far."""
    hits = unresolved = 0
    for p in entry.picks:
        outcome = outcomes.get(p.fixture_id)
        if outcome is None:
            unresolved += 1
        elif p.pick == outcome:
            hits += 1
    return hits, unresolved


def _distribution(a_hits: int, pool: Sequence[ScoredPick], k: int, new_pick, outcomes: Mapping[str, str]) -> tuple[Counter, int]:
    """Exact counts of the score when exactly k legs of the pool are changed, chosen uniformly without replacement."""
    k = min(k, len(pool))
    dp: list[Counter] = [Counter() for _ in range(k + 1)]
    dp[0][0] = 1
    for p in pool:
        outcome = outcomes[p.fixture_id]
        delta = (new_pick(p) == outcome) - (p.a_pick == outcome)
        for j in range(k - 1, -1, -1):
            for d, count in dp[j].items():
                dp[j + 1][d + delta] += count
    total = math.comb(len(pool), k)
    return Counter({a_hits + d: c for d, c in dp[k].items()}), total


def _p_entry_misses(n: int, a_hits: int, entry: EntryInput, new_pick, outcomes: Mapping[str, str]) -> Fraction:
    pool = [p for p in entry.picks if p.in_eligible_set]
    counts, total = _distribution(a_hits, pool, entry.changes_made, new_pick, outcomes)
    t = cutoff(n)
    return Fraction(sum(c for score, c in counts.items() if score < t), total)


def matched_random_probability(slate: SlateInput, outcomes: Mapping[str, str]) -> Fraction:
    """P(the random portfolio qualifies), exact, given the final outcomes (pre-registration section 7).

    Keep A; choose each entry's recorded number of changes uniformly without replacement inside the same frozen
    eligible pool, the two entries independently (overlaps allowed): 1 - P(Draws misses) x P(Underdogs misses).
    """
    a_hits, _ = _hits(slate.original, outcomes)
    if qualifies(slate.n, a_hits):
        return Fraction(1)
    p_d = _p_entry_misses(slate.n, a_hits, slate.draws, lambda p: "DRAW", outcomes)
    p_u = _p_entry_misses(slate.n, a_hits, slate.underdogs, lambda p: p.underdog_side, outcomes)
    return 1 - p_d * p_u


def blind_luck_probability(n: int, a_hits: int) -> Fraction:
    """A plus two uniformly random tickets (p = 1/3 per leg): the chance at least one qualifies. Descriptive only."""
    if qualifies(n, a_hits):
        return Fraction(1)
    t = cutoff(n)
    q = Fraction(sum(math.comb(n, k) * 2 ** (n - k) for k in range(t, n + 1)), 3**n)
    return 1 - (1 - q) ** 2


@dataclass(frozen=True)
class SlateScore:
    n: int
    cutoff: int
    state: str  # FINAL, SECURED, OUT or ALIVE
    resolved: int
    unresolved: int
    hits: dict[str, int]
    best_entry: str
    best_hits: int
    shortfall: int  # picks short of the cutoff for the best entry (0 when it qualifies)
    needs: int | None  # what the best-positioned entry still needs while the slate is not final
    changes: dict[str, int]
    effects: dict[str, tuple[int, int, int]]  # changed legs that helped, hurt, left the score unchanged
    # final only (None while partial):
    tiers: dict[str, str] | None = None
    original_qualified: bool | None = None
    portfolio_qualified: bool | None = None
    extra_qualification: bool | None = None
    credit: dict[str, Fraction] | None = None
    informative: bool | None = None
    p_random: Fraction | None = None
    blind_p: Fraction | None = None
    needed_by_original: int | None = None
    ceiling_unreachable: bool | None = None


def score_slate(slate: SlateInput, outcomes: Mapping[str, str]) -> SlateScore:
    n, t = slate.n, cutoff(slate.n)
    hits: dict[str, int] = {}
    unresolved = 0
    for entry in slate.entries():
        hits[entry.name], unresolved = _hits(entry, outcomes)
    best_entry = max(ENTRY_ORDER, key=lambda name: (hits[name], -ENTRY_ORDER.index(name)))
    best_hits = hits[best_entry]
    effects: dict[str, tuple[int, int, int]] = {}
    for entry in (slate.draws, slate.underdogs):
        helped = hurt = same = 0
        for p in entry.picks:
            outcome = outcomes.get(p.fixture_id)
            if not p.changed or outcome is None:
                continue
            gain = (p.pick == outcome) - (p.a_pick == outcome)
            helped += gain > 0
            hurt += gain < 0
            same += gain == 0
        effects[entry.name] = (helped, hurt, same)
    changes = {e.name: sum(p.changed for p in e.picks) for e in slate.entries()}
    common = dict(
        n=n, cutoff=t, resolved=n - unresolved, unresolved=unresolved, hits=hits, best_entry=best_entry,
        best_hits=best_hits, shortfall=max(0, t - best_hits), changes=changes, effects=effects,
    )
    if unresolved:
        if best_hits >= t:
            state = "SECURED"
        elif all(h + unresolved < t for h in hits.values()):
            state = "OUT"
        else:
            state = "ALIVE"
        return SlateScore(state=state, needs=None if state != "ALIVE" else t - best_hits, **common)
    a_hits = hits["ORIGINAL"]
    original_q = qualifies(n, a_hits)
    d_q, u_q = qualifies(n, hits["DRAWS"]), qualifies(n, hits["UNDERDOGS"])
    portfolio = d_q or u_q
    extra = portfolio and not original_q
    both = d_q and u_q
    credit = {"DRAWS": Fraction(0), "UNDERDOGS": Fraction(0)}
    if extra:
        for name, ok in (("DRAWS", d_q), ("UNDERDOGS", u_q)):
            if ok:
                credit[name] = Fraction(1, 2) if both else Fraction(1)
    informative = (not original_q) and (t - a_hits) <= MAX_CHANGES
    return SlateScore(
        state="FINAL",
        needs=None,
        tiers={name: tier(n, h) for name, h in hits.items()},
        original_qualified=original_q,
        portfolio_qualified=portfolio,
        extra_qualification=extra,
        credit=credit,
        informative=informative,
        p_random=matched_random_probability(slate, outcomes),
        blind_p=blind_luck_probability(n, a_hits),
        needed_by_original=None if original_q else t - a_hits,
        ceiling_unreachable=None if original_q else (t - a_hits) > MAX_CHANGES,
        **common,
    )


# --- settlement --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LegResult:
    fixture_id: str
    kind: str  # FINAL, NONFINAL, QUARANTINED or NONE
    outcome: str | None = None
    result_id: str | None = None
    available_at: datetime | None = None
    kickoff_at: datetime | None = None  # the fixture's current kickoff
    status: str | None = None


@dataclass(frozen=True)
class Decision:
    status: str  # SETTLED, PENDING or EXCLUDED
    reason: str | None
    settled_at: datetime | None = None
    result_key: str | None = None
    pending: int = 0
    quarantined: int = 0
    outcomes: dict[str, str] = field(default_factory=dict)
    results: dict[str, str] = field(default_factory=dict)  # fixture id -> result id used


def settlement_decision(
    legs: Sequence[LegResult], *, frozen_at: datetime, last_printed_kickoff: datetime, now: datetime
) -> Decision:
    """Where a slate stands (pre-registration 11.1 and 11.2). Permanent causes exclude it for good."""
    for leg in legs:
        if leg.kickoff_at is not None and leg.kickoff_at <= frozen_at:
            return Decision("EXCLUDED", "a leg's kickoff moved to or before the freeze")
    for leg in legs:
        if leg.kind == "NONFINAL" and (leg.status or "").upper() in PERMANENT_STATUSES:
            return Decision("EXCLUDED", f"a leg was {(leg.status or '').lower()}")
    pending = sum(1 for leg in legs if leg.kind != "FINAL")
    quarantined = sum(1 for leg in legs if leg.kind == "QUARANTINED")
    if pending == 0:
        lines = sorted(f"{leg.fixture_id}|{leg.outcome}|{leg.result_id}" for leg in legs)
        arrived = [leg.available_at for leg in legs if leg.available_at is not None]
        return Decision(
            "SETTLED",
            None,
            settled_at=max(arrived) if arrived else None,
            result_key=hashlib.sha256("\n".join(lines).encode()).hexdigest(),
            outcomes={leg.fixture_id: str(leg.outcome) for leg in legs},
            results={leg.fixture_id: str(leg.result_id) for leg in legs},
        )
    if now > last_printed_kickoff + WAIT_AFTER_LAST_KICKOFF:
        return Decision("EXCLUDED", "no full settlement 14 days after the last kickoff", pending=pending, quarantined=quarantined)
    return Decision("PENDING", None, pending=pending, quarantined=quarantined)


# --- messages ----------------------------------------------------------------------------------------------


def _date(moment: datetime) -> str:
    return f"{moment.day} {moment:%b}"


def _changes_sentence(label: str, changes: int, effect: tuple[int, int, int]) -> str | None:
    if changes <= 0:
        return None
    helped, hurt, same = effect
    if helped == changes:
        return f"The {label} change helped." if changes == 1 else f"All {changes} {label} changes helped."
    tail = f", {same} no effect" if same else ""
    return f"{label.capitalize()} changes: {helped} helped, {hurt} hurt{tail}."


def slate_message(score: SlateScore, when: datetime, *, label: str | None = None) -> str:
    """The short per-slate message: the outcome first, then the entries, then what the changes did."""
    if score.state != "FINAL":
        raise ValueError("a slate message is only for a final score")
    n, t = score.n, score.cutoff
    head = f"{_date(when)} · {n} fixtures · Final" + (f" · {label}" if label else "")
    best_wrong = n - score.best_hits
    if score.best_hits >= t:
        if best_wrong == 0:
            outcome = "Perfect ticket · 0 wrong"
        elif best_wrong == MISS_ALLOWANCE:
            outcome = f"First prize tier reached · {best_wrong} wrong"
        else:
            outcome = f"Prize tier reached · {best_wrong} wrong"
    else:
        k = t - score.best_hits
        outcome = (
            f"{k} {'pick' if k == 1 else 'picks'} short of the first prize tier. Needed {t}/{n}. "
            f"Best entry scored {score.best_hits}/{n}, with {best_wrong} wrong."
        )
    lines = [head, outcome, f"Draws {score.hits['DRAWS']} · Underdogs {score.hits['UNDERDOGS']} · Original {score.hits['ORIGINAL']}."]
    detail = [
        s
        for s in (
            _changes_sentence("draw", score.changes["DRAWS"], score.effects["DRAWS"]),
            _changes_sentence("underdog", score.changes["UNDERDOGS"], score.effects["UNDERDOGS"]),
        )
        if s
    ]
    if score.needed_by_original is not None:
        need = f"The original needed {score.needed_by_original} correct changes to qualify"
        need += ", beyond the three this design allows." if score.ceiling_unreachable else "."
        detail.append(need)
    if detail:
        lines.append(" ".join(detail))
    if score.best_hits >= t and score.p_random is not None:
        lines.append(f"Random placement would have qualified here {float(score.p_random) * 100:.1f}% of the time.")
    return "\n".join(lines)


def excluded_message(n: int, when: datetime, reason: str) -> str:
    return f"{_date(when)} · {n} fixtures · Excluded\nNot counted: {reason}."


__all__: Iterable[str] = (
    "ScoredPick", "EntryInput", "SlateInput", "SlateScore", "LegResult", "Decision", "cutoff", "qualifies", "tier",
    "slate_from_freeze", "matched_random_probability", "blind_luck_probability", "score_slate",
    "settlement_decision", "slate_message", "excluded_message",
)
