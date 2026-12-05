"""A luck check: is a hit rate better than luck would give? (docs/TICKETS.md, "The luck check").

Two different questions, both over distinct fixtures (a fixture counts once per arm however many tickets or
slates hold it):

- the luck band: if the model's own probabilities are right, how many hits would luck alone give? An exact
  distribution (no randomness): expected hits, a 95% band, and where the actual count sits;
- the shuffle test: reassign the real results among the same fixtures 10,000 times with a fixed seed and count
  how often luck matches or beats the arm. No model is assumed.

For an arm other than the model pick (arm C, and each rule) there is also a paired check on the fixtures where
its pick differs from the model pick: how often each was right, and an exact sign test.

Pure functions over stored values, plus a small seeded generator written out here (not ``random``) so the same
seed gives the same shuffles in any language; the golden vectors in the tests pin it. Wording never gives stakes,
profit or advice. A verdict needs a minimum number of settled picks, otherwise it says too early to tell.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from math import comb

OUTCOMES = ("HOME_WIN", "DRAW", "AWAY_WIN")
SHUFFLES = 10_000
SEED = 20261205  # fixed so a rerun prints the same numbers; it carries no other meaning
MIN_PICKS_FOR_VERDICT = 30
MIN_DIFFERING_FOR_VERDICT = 20
BAND_TAIL = 0.025  # a 95% band
VERDICT_LEVEL = 0.05
_MASK = (1 << 64) - 1


class Rng:
    """splitmix64: a few lines, no dependency, identical in any language that has 64-bit integers."""

    def __init__(self, seed: int) -> None:
        self.state = seed & _MASK

    def next(self) -> int:
        self.state = (self.state + 0x9E3779B97F4A7C15) & _MASK
        z = self.state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & _MASK
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & _MASK
        return z ^ (z >> 31)

    def below(self, n: int) -> int:
        return self.next() % n


@dataclass(frozen=True)
class Row:
    """One distinct fixture for one arm, settled."""

    fixture_id: str
    pick: str
    a_pick: str | None  # the model pick on the same fixture
    outcome: str
    probability: float | None  # the model's probability of this arm's pick; None when unknown


@dataclass(frozen=True)
class Shuffle:
    actual: int
    expected: float  # mean hits over the shuffles
    share_at_least: float  # share of shuffles that matched or beat the actual count (never 0)
    share_at_most: float  # share that matched or fell short of it (never 0)


@dataclass(frozen=True)
class Band:
    hits: int  # actual hits among the rows that carry a probability
    rows: int
    expected: float
    low: int
    high: int


def shuffle_test(picks: Sequence[str], outcomes: Sequence[str], *, shuffles: int | None = None, seed: int = SEED) -> Shuffle:
    """Hits of `picks` against `outcomes`, and against `shuffles` (default SHUFFLES) random reassignments of those outcomes."""
    shuffles = SHUFFLES if shuffles is None else shuffles
    n = len(picks)
    index = {name: i for i, name in enumerate(OUTCOMES)}
    p = [index[x] for x in picks]
    o = [index[x] for x in outcomes]
    actual = sum(a == b for a, b in zip(p, o))
    rng = Rng(seed)
    ge = le = total = 0
    for _ in range(shuffles):
        for i in range(n - 1, 0, -1):  # Fisher-Yates
            j = rng.next() % (i + 1)
            o[i], o[j] = o[j], o[i]
        hits = sum(a == b for a, b in zip(p, o))
        total += hits
        ge += hits >= actual
        le += hits <= actual
    return Shuffle(actual, total / shuffles if shuffles else 0.0, (ge + 1) / (shuffles + 1), (le + 1) / (shuffles + 1))


def poisson_binomial(probabilities: Iterable[float]) -> list[float]:
    """The exact distribution of the number of successes of independent trials with these probabilities."""
    dist = [1.0]
    for p in probabilities:
        nxt = [0.0] * (len(dist) + 1)
        for k, mass in enumerate(dist):
            nxt[k] += mass * (1 - p)
            nxt[k + 1] += mass * p
        dist = nxt
    return dist


def luck_band(rows: Sequence[Row]) -> Band | None:
    """Expected hits and a 95% band from the model's own probabilities; None when no row carries one."""
    used = [r for r in rows if r.probability is not None]
    if not used:
        return None
    dist = poisson_binomial(r.probability for r in used if r.probability is not None)
    cumulative = 0.0
    low = high = len(used)
    found_low = False
    for k, mass in enumerate(dist):
        cumulative += mass
        if not found_low and cumulative >= BAND_TAIL:
            low, found_low = k, True
        if cumulative >= 1 - BAND_TAIL:
            high = k
            break
    return Band(
        hits=sum(r.pick == r.outcome for r in used),
        rows=len(used),
        expected=sum(r.probability for r in used if r.probability is not None),
        low=low,
        high=high,
    )


def sign_test(right: int, other_right: int) -> float:
    """Exact two-sided sign test: of the picks where exactly one was right, is the split better than 50/50?"""
    n = right + other_right
    if n == 0:
        return 1.0
    tail = sum(comb(n, k) for k in range(min(right, other_right) + 1)) / 2**n
    return min(1.0, 2 * tail)


def arm_name(label: str) -> str:
    if label == "A":
        return "Model pick (A)"
    if label == "C":
        return "Draw-forced (C)"
    return f"Rule {label[1:]} ({label})" if label[1:].isdigit() else label


def arm_label(arm: str, version: str) -> str:
    return f"B{version.removeprefix('rule-v')}" if arm == "B" else arm


def _arm_order(label: str) -> tuple[str, int]:
    return (label[0], int(label[1:]) if label[1:].isdigit() else 0)


def build_rows(
    picks: Iterable[Mapping[str, object]],
    outcomes: Mapping[str, str],
    probabilities: Mapping[str, tuple[float, float, float]],
) -> dict[str, list[Row]]:
    """Distinct settled rows per arm label. The first pick seen for an arm on a fixture is kept, so a fixture that
    sits on several tickets counts once. The model probability of any arm's pick comes from the model pick's
    stored prediction for that fixture."""
    first: dict[tuple[str, str], str] = {}
    a_pick: dict[str, str] = {}
    a_probs: dict[str, tuple[float, float, float]] = {}
    for p in picks:
        fixture = str(p["fixture_id"])
        label = arm_label(str(p["arm"]), str(p.get("arm_version") or ""))
        first.setdefault((label, fixture), str(p["pick"]))
        if label == "A":
            a_pick.setdefault(fixture, str(p["pick"]))
            prediction = p.get("source_prediction_id")
            if fixture not in a_probs and isinstance(prediction, str) and prediction in probabilities:
                a_probs[fixture] = probabilities[prediction]
    rows: dict[str, list[Row]] = {}
    for (label, fixture), pick in first.items():
        if fixture not in outcomes:
            continue
        probs = a_probs.get(fixture)
        rows.setdefault(label, []).append(
            Row(fixture, pick, a_pick.get(fixture), outcomes[fixture], probs[OUTCOMES.index(pick)] if probs else None)
        )
    return {label: rows[label] for label in sorted(rows, key=_arm_order)}


def _pct(share: float) -> str:
    return f"{share * 100:.0f}%" if share >= 0.1 else f"{share * 100:.1f}%"


def arm_line(label: str, rows: Sequence[Row]) -> str:
    """One line for an arm: hits, the model's expectation with its band, the shuffle result, and a verdict."""
    n = len(rows)
    hits = sum(r.pick == r.outcome for r in rows)
    parts = [f"{arm_name(label)}: {hits} of {n}."]
    band = luck_band(rows)
    if band is not None:
        where = "below the band" if band.hits < band.low else "above the band" if band.hits > band.high else "within the band"
        parts.append(
            f"Its own probabilities expect {band.expected:.1f} (95% band {band.low} to {band.high}): "
            f"{band.hits} of {band.rows} is {where}."
        )
    if n < 2:
        return " ".join(parts + ["Too few picks to shuffle."])
    sh = shuffle_test([r.pick for r in rows], [r.outcome for r in rows])
    parts.append(f"Shuffling the results gives {sh.expected:.1f} on average; luck matched or beat it in {_pct(sh.share_at_least)} of shuffles.")
    if n < MIN_PICKS_FOR_VERDICT:
        parts.append(f"Too early to tell (needs {MIN_PICKS_FOR_VERDICT} settled picks).")
    elif sh.share_at_least <= VERDICT_LEVEL:
        parts.append("Better than chance.")
    elif sh.share_at_most <= VERDICT_LEVEL:
        parts.append("Worse than chance.")
    else:
        parts.append("Not distinguishable from chance.")
    return " ".join(parts)


def rule_line(label: str, rows: Sequence[Row]) -> str | None:
    """The paired check of an arm against the model pick on the fixtures where the two differ."""
    differing = [r for r in rows if r.a_pick is not None and r.pick != r.a_pick]
    if not differing:
        return None
    right = sum(r.pick == r.outcome for r in differing)
    a_right = sum(r.a_pick == r.outcome for r in differing)
    both_wrong = len(differing) - right - a_right
    p = sign_test(right, a_right)
    head = (
        f"{arm_name(label)} differs from the model pick on {len(differing)}: "
        f"it was right on {right}, the model pick on {a_right}, neither on {both_wrong}."
    )
    if len(differing) < MIN_DIFFERING_FOR_VERDICT:
        return f"{head} Too early to tell (needs {MIN_DIFFERING_FOR_VERDICT} such picks)."
    verdict = "no difference we can see" if p > VERDICT_LEVEL else ("ahead of the model pick" if right > a_right else "behind the model pick")
    return f"{head} Sign test p = {p:.2f}: {verdict}."


def luck_lines(this: Mapping[str, Sequence[Row]], pooled: Mapping[str, Sequence[Row]] | None) -> list[str]:
    """The luck check for a ticket review: this ticket, then every ticket together, then the paired check per arm."""
    lines = ["Luck check (is this better than chance?):"]
    for label, rows in this.items():
        lines.append(f"- {arm_line(label, rows)}")
    if pooled is None:
        lines.append("All tickets together: not available this time.")
        return lines + [CHECKED_NOTE.format(count=len(this))]
    if pooled:
        distinct = max(len(rows) for rows in pooled.values())
        lines.append(f"All tickets together (each fixture once per arm, up to {distinct} fixtures):")
        for label, rows in pooled.items():
            lines.append(f"- {arm_line(label, rows)}")
        paired = [(label, rule_line(label, rows)) for label, rows in pooled.items() if label != "A"]
        paired = [(label, text) for label, text in paired if text]
        if paired:
            lines.append("Against the model pick, only where the pick differs:")
            for _label, text in paired:
                lines.append(f"- {text}")
    checked = len(pooled) + len(this) if pooled else len(this)
    return lines + [CHECKED_NOTE.format(count=checked)]


CHECKED_NOTE = "{count} checks above; about 1 in 20 look good or bad by luck alone."


def slate_lines(model_rows: Sequence[Row], market_rows: Sequence[Row]) -> list[str]:
    """The luck check for stored slates: the model pick, and the market favourite where prices were printed."""
    lines = ["Luck check on slates (each fixture once):"]
    if model_rows:
        lines.append(arm_line_for("Model pick", model_rows))
    else:
        lines.append("Model pick: no settled slate fixture yet.")
    if market_rows:
        lines.append(arm_line_for("Market favourite (all three prices printed)", market_rows))
    lines.append(CHECKED_NOTE.format(count=(1 if model_rows else 0) + (1 if market_rows else 0)))
    return lines


def arm_line_for(name: str, rows: Sequence[Row]) -> str:
    return arm_line("A", rows).replace(arm_name("A"), name, 1)
