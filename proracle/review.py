"""Automatic post-fixtures review of screenshot tickets (docs/TICKETS.md, "The review").

Started by hand (the ``ticket_review`` workflow has no schedule until Mailu has seen the first report).
Each run finds screenshot tickets frozen after the activation time that are fully settled or 36 hours past
their last kickoff, sends one Telegram report per ticket (at most three per run), and records each review so
the same one is never sent twice. A report never gives stakes, profit or betting advice, and states the time
its results were read, because results can be corrected later.

The review is recorded first and sent second (IMP-066). The database allows one review per ticket, so the row
is the claim: a rerun that finds it sends nothing. If the row cannot be stored, nothing is sent and the run
stops. If the send still fails after a few tries, the run stops too; the row stays, so the message is never
repeated on the 30-minute schedule. The cost is one lost message, which needs the row deleted by hand to
resend (docs/TICKETS.md).
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from proracle import luck
from proracle.ticket import REVIEW_WAIT, devig, utc_and_eat

MAX_REVIEWS_PER_RUN = 3
SEND_ATTEMPTS = 3  # tries per message part before the run stops
SEND_RETRY_WAIT = 5.0  # seconds; waits 5 then 10 between tries
SETTLE_WAIT = timedelta(hours=3)  # a fully settled ticket is reviewed this long after its last result, not at once
MESSAGE_LIMIT = 3800  # Telegram refuses more than 4096 characters; a report is split at line breaks below this
OUTCOME_LABEL = {"HOME_WIN": "home", "DRAW": "draw", "AWAY_WIN": "away"}
_OUTCOME_INDEX = {"HOME_WIN": 0, "DRAW": 1, "AWAY_WIN": 2}
FROZEN_AFTER_SETTING = "PRORACLE_REVIEW_FROZEN_AFTER"


class ReviewError(Exception):
    """A review run could not continue; the message is safe to print (no names, no values)."""


@dataclass(frozen=True)
class Pick:
    fixture_id: str
    arm: str  # "A", "C" or "B3" (arm B of rule v3)
    pick: str
    forced: bool
    adjustment: str | None
    prediction_id: str | None


@dataclass(frozen=True)
class Fixture:
    fixture_id: str
    home: str
    away: str
    kickoff_at: datetime | None


@dataclass(frozen=True)
class Review:
    ticket_id: str
    completeness: str  # COMPLETE or PARTIAL
    picks_total: int
    picks_settled: int
    text: str
    summary: Mapping[str, Any]


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _arm_label(arm: str, version: str) -> str:
    return f"B{version.removeprefix('rule-v')}" if arm == "B" else arm


def _arm_order(label: str) -> tuple[str, int]:
    return (label[0], int(label[1:]) if label[1:].isdigit() else 0)


def parse_inputs(inputs: Mapping[str, Any]) -> tuple[list[Fixture], list[Pick]]:
    fixtures: list[Fixture] = []
    for row in inputs["fixtures"]:
        detail = row.get("fixture") or {}
        fixtures.append(
            Fixture(
                fixture_id=str(row["fixture_id"]),
                home=str(detail.get("home_team", "?")),
                away=str(detail.get("away_team", "?")),
                kickoff_at=_parse_time(detail.get("kickoff_at")),
            )
        )
    picks = [
        Pick(
            fixture_id=str(p["fixture_id"]),
            arm=_arm_label(str(p["arm"]), str(p.get("arm_version") or "")),
            pick=str(p["pick"]),
            forced=bool(p.get("forced")),
            adjustment=p.get("adjustment") if isinstance(p.get("adjustment"), str) else None,
            prediction_id=str(p["source_prediction_id"]) if p.get("source_prediction_id") else None,
        )
        for p in inputs["picks"]
    ]
    return fixtures, picks


def picks_complete(fixtures: Sequence[Fixture], picks: Sequence[Pick]) -> bool:
    """True when arms A and C, and every arm present, hold exactly one pick for every fixture.

    The ticket's writes are three requests (ticket, fixtures, picks), so a stopped append can leave some arms
    short. A review is stored once and never redone, so a short set must not be reviewed (IMP-065).
    """
    wanted = {f.fixture_id for f in fixtures}
    by_arm: dict[str, list[str]] = {}
    for p in picks:
        by_arm.setdefault(p.arm, []).append(p.fixture_id)
    if "A" not in by_arm or "C" not in by_arm:
        return False
    return all(len(ids) == len(wanted) and set(ids) == wanted for ids in by_arm.values())


def due_time(header: Mapping[str, Any], fixtures: Sequence[Fixture], picks_kickoffs: Sequence[datetime]) -> datetime | None:
    """When the review falls due: the stored time, else the latest kickoff plus the wait (older tickets)."""
    stored = _parse_time(header.get("review_due_at"))
    if stored is not None:
        return stored
    kickoffs = list(picks_kickoffs) or [f.kickoff_at for f in fixtures if f.kickoff_at is not None]
    return max(kickoffs) + REVIEW_WAIT if kickoffs else None


def is_due(*, all_settled: bool, due_at: datetime | None, now: datetime, settled_at: datetime | None = None) -> bool:
    """Fully settled and the settle wait has passed, or past the due time.

    `settled_at` is when the last result became known. A fully settled ticket is held for SETTLE_WAIT after it so a
    quick correction can land; without a known time (older callers) it is due at once. A ticket that is not fully
    settled falls back to the due time (36 hours after its last kickoff); with no known due time it waits for results.
    """
    if all_settled:
        return settled_at is None or now >= settled_at + SETTLE_WAIT
    return due_at is not None and now >= due_at


MIN_ARM_PICKS_TO_RANK = 8  # settled picks an arm needs on a ticket before a hit rate is compared or ranked
TOP_TICKETS_SHOWN = 3


@dataclass(frozen=True)
class TicketRecord:
    """What one ticket's settled picks say: per arm hits, per arm and pick hits, and the results' mix."""

    ticket_id: str
    kind: str
    frozen_at: datetime | None
    fixtures: int
    arms: Mapping[str, tuple[int, int]]  # arm label -> (correct, settled)
    by_pick: Mapping[str, Mapping[str, tuple[int, int]]]  # arm label -> picked outcome -> (correct, settled)
    results: Mapping[str, int]  # outcome -> fixtures with that result


def arm_name(label: str) -> str:
    if label == "A":
        return "Model pick (A)"
    if label == "C":
        return "Draw-forced (C)"
    return f"Rule {label[1:]} ({label})" if label[1:].isdigit() else label


def make_record(
    ticket_id: str,
    kind: str,
    frozen_at: datetime | None,
    fixtures: int,
    picks: Sequence[tuple[str, str, str]],  # (fixture_id, arm label, picked outcome)
    outcomes: Mapping[str, str],
) -> TicketRecord:
    arms: dict[str, list[int]] = {}
    by_pick: dict[str, dict[str, list[int]]] = {}
    seen: set[str] = set()
    for fixture_id, arm, pick in picks:
        if fixture_id not in outcomes:
            continue
        seen.add(fixture_id)
        right = int(pick == outcomes[fixture_id])
        cell = arms.setdefault(arm, [0, 0])
        cell[0] += right
        cell[1] += 1
        cell = by_pick.setdefault(arm, {}).setdefault(pick, [0, 0])
        cell[0] += right
        cell[1] += 1
    results: dict[str, int] = {}
    for fixture_id in seen:
        results[outcomes[fixture_id]] = results.get(outcomes[fixture_id], 0) + 1
    return TicketRecord(
        ticket_id, kind, frozen_at, fixtures,
        {arm: (c[0], c[1]) for arm, c in arms.items()},
        {arm: {pick: (c[0], c[1]) for pick, c in picks_.items()} for arm, picks_ in by_pick.items()},
        results,
    )


def records_from(inputs: Mapping[str, Any]) -> list[TicketRecord]:
    """One record per stored ticket from the store's comparison read (tickets, their picks, current outcomes)."""
    picks_by_ticket: dict[str, list[tuple[str, str, str]]] = {}
    for row in inputs["picks"]:
        label = _arm_label(str(row["arm"]), str(row.get("arm_version") or ""))
        picks_by_ticket.setdefault(str(row["ticket_id"]), []).append((str(row["fixture_id"]), label, str(row["pick"])))
    outcomes: Mapping[str, str] = inputs["outcomes"]
    return [
        make_record(
            str(t["id"]), str(t.get("ticket_kind") or "TICKET"), _parse_time(t.get("frozen_at")),
            int(t.get("fixture_count") or 0), picks_by_ticket.get(str(t["id"]), []), outcomes,
        )
        for t in inputs["tickets"]
    ]


def _pct(correct: int, settled: int) -> str:
    return f"{correct / settled * 100:.0f}%" if settled else "n/a"


def _ticket_label(record: TicketRecord) -> str:
    when = record.frozen_at.strftime("%d %b") if record.frozen_at else "undated"
    return f"{record.kind.lower()} {when}, {record.fixtures} fixtures"


def _why_line(record: TicketRecord, arm: str, others: Sequence[TicketRecord]) -> str:
    """Plain description of what the arm's rate leaned on: the results' mix and the arm's hits by pick."""
    total = sum(record.results.values())
    mix = ", ".join(f"{record.results.get(k, 0)} {OUTCOME_LABEL[k]}" for k in ("HOME_WIN", "DRAW", "AWAY_WIN"))
    picked = record.by_pick.get(arm, {})
    leaned = ", ".join(
        f"{picked[k][0]}/{picked[k][1]} on {OUTCOME_LABEL[k]} picks"
        for k in ("HOME_WIN", "DRAW", "AWAY_WIN")
        if k in picked
    )
    other_total = sum(sum(o.results.values()) for o in others)
    usual = ""
    if other_total:
        home_here = record.results.get("HOME_WIN", 0) / total * 100 if total else 0
        home_other = sum(o.results.get("HOME_WIN", 0) for o in others) / other_total * 100
        draw_here = record.results.get("DRAW", 0) / total * 100 if total else 0
        draw_other = sum(o.results.get("DRAW", 0) for o in others) / other_total * 100
        usual = f" Home wins were {home_here:.0f}% of results here against {home_other:.0f}% on the others, draws {draw_here:.0f}% against {draw_other:.0f}%."
    return f"Why: results were {mix}; {arm_name(arm).split(' (')[0]} got {leaned}.{usual}"


def comparison_lines(
    this: TicketRecord, others: Sequence[TicketRecord] | None, arms: Sequence[str]
) -> list[str]:
    """How this ticket's hit rates sit against every other ticket's, and which tickets did best."""
    if others is None:
        return ["Comparison with other tickets: not available this time."]
    comparable = [o for o in others if o.ticket_id != this.ticket_id and any(n for _, n in o.arms.values())]
    if not comparable:
        return ["Comparison with other tickets: no other ticket has settled picks yet."]
    lines = [f"Against the {len(comparable)} other ticket(s) (correct picks out of settled picks):"]
    for arm in arms:
        correct, settled = this.arms.get(arm, (0, 0))
        pool = [o for o in comparable if o.arms.get(arm, (0, 0))[1] >= MIN_ARM_PICKS_TO_RANK]
        if settled < MIN_ARM_PICKS_TO_RANK:
            lines.append(f"- {arm_name(arm)}: too few settled picks on this ticket to compare.")
            continue
        if not pool:
            lines.append(f"- {arm_name(arm)}: no other ticket has {MIN_ARM_PICKS_TO_RANK} or more settled picks for this arm yet.")
            continue
        others_correct = sum(o.arms[arm][0] for o in pool)
        others_settled = sum(o.arms[arm][1] for o in pool)
        here_rate = correct / settled
        higher = sum(o.arms[arm][0] / o.arms[arm][1] > here_rate for o in pool)
        lines.append(
            f"- {arm_name(arm)}: {_pct(correct, settled)} here, {_pct(others_correct, others_settled)} on the others "
            f"({len(pool)} ticket(s)); this ticket is {higher + 1} of {len(pool) + 1}."
        )
    return lines


def highest_lines(this: TicketRecord, others: Sequence[TicketRecord] | None, arms: Sequence[str]) -> list[str]:
    """The tickets with the best hit rate for the model pick (with why), and the best for each other arm."""
    if others is None:
        return []
    rest = [o for o in others if o.ticket_id != this.ticket_id and any(n for _, n in o.arms.values())]
    if not rest:
        return []  # a list of one is no comparison
    everyone = [this, *rest]

    def ranked(arm: str) -> list[TicketRecord]:
        pool = [r for r in everyone if r.arms.get(arm, (0, 0))[1] >= MIN_ARM_PICKS_TO_RANK]
        return sorted(
            pool,
            key=lambda r: (-r.arms[arm][0] / r.arms[arm][1], -r.arms[arm][1], -(r.frozen_at.timestamp() if r.frozen_at else 0), r.ticket_id),
        )

    lines: list[str] = []
    top = ranked("A")
    if top:
        lines.append(f"Highest hit rates, {arm_name('A')}:")
        for n, record in enumerate(top[:TOP_TICKETS_SHOWN], 1):
            correct, settled = record.arms["A"]
            tag = " (this ticket)" if record.ticket_id == this.ticket_id else ""
            lines.append(f"{n}. {_ticket_label(record)}: {correct}/{settled} ({_pct(correct, settled)}){tag}")
            lines.append("   " + _why_line(record, "A", [o for o in everyone if o.ticket_id != record.ticket_id]))
    for arm in arms:
        if arm == "A":
            continue
        best = ranked(arm)
        if best:
            correct, settled = best[0].arms[arm]
            tag = " (this ticket)" if best[0].ticket_id == this.ticket_id else ""
            lines.append(f"Best {arm_name(arm)}: {_ticket_label(best[0])}, {correct}/{settled} ({_pct(correct, settled)}){tag}.")
    return lines


def build_review(
    *,
    ticket_id: str,
    frozen_at: datetime | None,
    fixtures: Sequence[Fixture],
    picks: Sequence[Pick],
    outcomes: Mapping[str, str],
    scores: Mapping[str, tuple[int, int]],
    odds: Mapping[str, tuple[float, float, float]],
    model_probs: Mapping[str, tuple[float, float, float]],
    now: datetime,
    others: Sequence[TicketRecord] | None = None,
    kind: str = "SCREENSHOT",
    luck_text: Sequence[str] | None = None,
) -> Review:
    """The report for one ticket from what is stored now. Pure: the same inputs give the same text.

    `others` holds the other tickets' records for the comparison; None says the comparison is unavailable.
    """
    settled_ids = [f.fixture_id for f in fixtures if f.fixture_id in outcomes]
    unsettled = [f for f in fixtures if f.fixture_id not in outcomes]
    picks_settled = [p for p in picks if p.fixture_id in outcomes]
    completeness = "COMPLETE" if not unsettled else "PARTIAL"
    arms = sorted({p.arm for p in picks}, key=_arm_order)

    def hit(p: Pick) -> bool:
        return p.pick == outcomes[p.fixture_id]

    head = f"Ticket review, frozen {utc_and_eat(frozen_at)}: " if frozen_at else "Ticket review: "
    head += (
        f"{len(settled_ids)} of {len(fixtures)} fixtures settled"
        if unsettled
        else f"all {len(fixtures)} fixtures settled"
    )
    lines = [head + ".", f"Results read {utc_and_eat(now)}. Results can still be corrected later.", ""]

    this = make_record(ticket_id, kind, frozen_at, len(fixtures), [(p.fixture_id, p.arm, p.pick) for p in picks], outcomes)
    lines.append("This ticket (correct picks out of settled picks):")
    for arm in arms:
        correct, settled = this.arms.get(arm, (0, 0))
        lines.append(f"- {arm_name(arm)}: {correct}/{settled}" + (f" ({_pct(correct, settled)})" if settled else ""))
    if not arms or not picks_settled:
        lines.append("- nothing settled yet")
    elif others is not None and "A" in this.arms:
        lines.append(_why_line(this, "A", [o for o in others if o.ticket_id != this.ticket_id]))

    lines.append("")
    lines += comparison_lines(this, others, arms)
    top = highest_lines(this, others, arms)
    if top:
        lines.append("")
        lines += top
    if luck_text:
        lines.append("")
        lines += luck_text

    by_fixture: dict[str, dict[str, Pick]] = {}
    for p in picks:
        by_fixture.setdefault(p.fixture_id, {})[p.arm] = p
    compared = []
    for f in fixtures:
        if f.fixture_id not in outcomes or f.fixture_id not in odds:
            continue
        a = by_fixture.get(f.fixture_id, {}).get("A")
        probs = model_probs.get(a.prediction_id) if a and a.prediction_id else None
        if probs is None:
            continue
        index = _OUTCOME_INDEX[outcomes[f.fixture_id]]
        compared.append((probs[index], devig(odds[f.fixture_id])[index]))
    lines.append("")
    if compared:
        model_avg = sum(m for m, _ in compared) / len(compared)
        market_avg = sum(k for _, k in compared) / len(compared)
        higher = sum(m > k for m, k in compared)
        lines.append(
            f"Model against market ({len(compared)} settled fixture(s) with all three prices printed): "
            f"the model gave the actual result {model_avg * 100:.0f}% on average, the de-vigged market "
            f"{market_avg * 100:.0f}%; the model was higher on {higher} of {len(compared)}."
        )
    else:
        lines.append("Model against market: no settled fixture had all three prices printed.")

    if unsettled:
        lines.append(f"Not settled yet ({len(unsettled)} of {len(fixtures)}):")
        for f in unsettled:
            when = f" (kickoff {utc_and_eat(f.kickoff_at)})" if f.kickoff_at else ""
            lines.append(f"- {f.home} v {f.away}{when}")
        lines.append("This review is not repeated when they settle.")
    lines.append("Small samples: read these as a description of what happened, not as proof of why.")
    lines.append("Calibration tracking only: this is not betting advice and says nothing about returns.")

    summary: dict[str, Any] = {
        "as_of": now.astimezone(timezone.utc).isoformat(),
        "fixtures_total": len(fixtures),
        "fixtures_settled": len(settled_ids),
        "arms": {arm: [sum(hit(p) for p in picks_settled if p.arm == arm), sum(p.arm == arm for p in picks_settled)] for arm in arms},
        "market_compared": len(compared),
    }
    return Review(ticket_id, completeness, len(picks), len(picks_settled), "\n".join(lines), summary)


def split_for_telegram(text: str, limit: int = MESSAGE_LIMIT) -> list[str]:
    """Whole lines per message, never cut mid-line (a single longer line is cut at the limit)."""
    parts: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        if current and len(current) + 1 + len(line) > limit:
            parts.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        parts.append(current)
    return parts


def _slate_ticket_ids(store: Any, summary: dict[str, int]) -> set[str]:
    """Tickets an eligible experiment slate reports on, so the old review is not sent for them as well.

    Empty when the settlement tables are not deployed, and empty when the read fails: a duplicate message is a
    smaller failure than a ticket that is never reported, so the old review then goes out as before."""
    reader = getattr(store, "experiment_slate_ticket_ids", None)
    if reader is None:
        return set()
    try:
        ids = reader()
    except Exception:  # noqa: BLE001 - the old review must still go out; counted, the class is not printed here
        summary["replacement_unknown"] += 1
        return set()
    return set() if ids is None else set(ids)


class MarketLookupError(Exception):
    """Portfolio membership is unknown; notification must wait."""


def market_ticket_ids(store):
    """Read enrolled tickets; an unavailable migration preserves historical behavior."""
    reader = getattr(type(store), "market_portfolios", None)
    if not callable(reader):
        return set()
    try:
        rows = store.market_portfolios()
        ids = {str(row["ticket_id"]) for row in rows} if rows is not None else set()
        if callable(getattr(type(store), "partial_market_ticket_ids", None)):
            partial = store.partial_market_ticket_ids()
            if partial is not None:
                ids.update(str(ticket_id) for ticket_id in partial)
        return ids
    except Exception as error:
        raise MarketLookupError("market portfolio membership unavailable") from error


def run_review(
    store: Any,
    *,
    now: datetime,
    frozen_after: datetime | None,
    send: Callable[[str], None] | None,
    dry_run: bool,
    show: Callable[[str], None] | None = None,
    max_reviews: int = MAX_REVIEWS_PER_RUN,
    send_attempts: int = SEND_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, int]:
    """Review what is due. Counts only; nothing here prints a name. `send` is None only in a dry run."""
    now = now.astimezone(timezone.utc)
    summary = {
        "considered": 0, "not_due": 0, "incomplete": 0, "reviewed": 0, "sent": 0,
        "left_for_next_run": 0, "no_activation_time": 0, "replaced_by_slate": 0, "replacement_unknown": 0,
    }
    if frozen_after is None:
        # Without an activation time every old ticket would look like backlog, so nothing is reviewed.
        summary["no_activation_time"] = 1
        return summary
    if not dry_run and send is None:
        raise ReviewError("a real run needs a way to send")
    reviewed = store.reviewed_ticket_ids()
    replaced = _slate_ticket_ids(store, summary)
    from proracle.jackpot_run import quiet_ticket_ids

    market_ids = market_ticket_ids(store) | quiet_ticket_ids(store)
    records: list[TicketRecord] | None = None  # read once, only when a review is actually built
    pooled_rows: dict[str, list[luck.Row]] | None = None
    records_failed = False
    for header in store.reviewable_tickets(frozen_after):
        ticket_id = str(header["id"])
        if ticket_id in reviewed:
            continue
        if ticket_id in replaced and ticket_id not in market_ids:
            # A ticket with an eligible slate gets the short prize-tier message instead (DECISION 280). No review row is
            # written: nothing else reads one, and a slate that is never counted still gets its own message.
            summary["replaced_by_slate"] += 1
            continue
        if summary["reviewed"] >= max_reviews:
            summary["left_for_next_run"] += 1
            continue
        summary["considered"] += 1
        inputs = store.ticket_review_inputs(ticket_id)
        fixtures, picks = parse_inputs(inputs)
        if not fixtures or len(fixtures) != int(header["fixture_count"]) or not picks_complete(fixtures, picks):
            summary["incomplete"] += 1  # an append that did not finish; it is never scored
            continue
        results = store.current_results([f.fixture_id for f in fixtures])
        outcomes = {fixture_id: outcome for fixture_id, (outcome, _at) in results.items()}
        all_settled = all(f.fixture_id in outcomes for f in fixtures)
        settled_at = max(at for _outcome, at in results.values()) if all_settled else None
        kickoffs = [t for t in (_parse_time(p.get("kickoff_at")) for p in inputs["picks"]) if t is not None]
        due_at = due_time(header, fixtures, kickoffs)
        if not is_due(all_settled=all_settled, due_at=due_at, now=now, settled_at=settled_at):
            summary["not_due"] += 1
            continue
        ids = [f.fixture_id for f in fixtures]
        odds: dict[str, tuple[float, float, float]] = {}
        intake_id = header.get("intake_id")
        if isinstance(intake_id, str):
            for row in store.intake_rows(intake_id):
                values = (row.get("home_odds"), row.get("draw_odds"), row.get("away_odds"))
                if row.get("matched_fixture_id") and all(v is not None for v in values):
                    odds.setdefault(str(row["matched_fixture_id"]), (float(values[0]), float(values[1]), float(values[2])))
        prediction_ids = [p.prediction_id for p in picks if p.arm == "A" and p.prediction_id]
        if records is None and not records_failed:
            try:
                comparison = store.comparison_inputs()
                records = records_from(comparison)
                pooled_rows = luck.build_rows(comparison["picks"], comparison["outcomes"], comparison["probabilities"])
            except Exception:  # noqa: BLE001 - a review is stored once, so a failed comparison must not block it
                records_failed = True
        model_probs = store.prediction_probabilities(prediction_ids) if prediction_ids else {}
        this_rows = luck.build_rows(inputs["picks"], outcomes, model_probs)
        luck_text = luck.luck_lines(this_rows, pooled_rows) if this_rows else None
        review = build_review(
            ticket_id=ticket_id,
            frozen_at=_parse_time(header.get("frozen_at")),
            fixtures=fixtures,
            picks=picks,
            outcomes=outcomes,
            scores=store.stored_scores([i for i in ids if i in outcomes]),
            odds=odds,
            model_probs=model_probs,
            now=now,
            others=records,
            kind=str(header.get("ticket_kind") or "SCREENSHOT"),
            luck_text=luck_text,
        )
        summary["reviewed"] += 1
        if dry_run:
            if show is not None and ticket_id not in market_ids:
                show(review.text)
            continue
        assert send is not None
        try:
            store.append_review(ticket_id, review.completeness, review.picks_total, review.picks_settled, review.summary)
        except Exception:
            # Not claimed, so nothing is sent: a retry on the next run cannot send twice.
            raise ReviewError("a review could not be recorded, so it was not sent; stopping") from None
        if ticket_id in market_ids:
            continue
        try:
            for part in split_for_telegram(review.text):
                _send_with_retries(send, part, attempts=send_attempts, sleep=sleep)
        except Exception:
            # Claimed but not delivered: stop loudly. The row stays so the schedule cannot repeat it.
            raise ReviewError("a review was recorded but its send failed; it will not be retried (delete its row to resend)") from None
        summary["sent"] += 1
    return summary


def _send_with_retries(send: Callable[[str], None], text: str, *, attempts: int, sleep: Callable[[float], None]) -> None:
    """Send one message part, trying again after a short wait; the last failure is raised."""
    for attempt in range(attempts):
        try:
            send(text)
            return
        except Exception:  # noqa: BLE001 - any send failure is retried, then reported by the caller
            if attempt == attempts - 1:
                raise
            sleep(SEND_RETRY_WAIT * (attempt + 1))


def _parse_frozen_after(raw: str | None) -> datetime | None:
    if raw is None or raw.strip() == "":
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ReviewError("the activation time is not an ISO date and time") from None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    """Run the review. Any error this module did not expect is reported by its type alone (exit 5).

    This repository's Actions logs are public and a traceback can quote a stored value (an odds string, a
    name), so nothing but the exception's class name is ever printed (IMP-064).
    """
    try:
        return _main(argv, env)
    except Exception as error:  # noqa: BLE001 - deliberate: no traceback or message may reach a public log
        print(f"PRORACLE review stopped: unexpected {type(error).__name__}", file=sys.stderr)
        return 5


def _main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Review screenshot tickets that are settled or 36 hours past their last kickoff.")
    parser.add_argument("--dry-run", action="store_true", help="work out the reviews but send and record nothing")
    parser.add_argument("--frozen-after", default=None, help="only tickets frozen after this time (ISO); else the setting")
    parser.add_argument("--show-text", action="store_true", help="in a dry run, print the report text (not for public logs)")
    args = parser.parse_args(argv)
    env = os.environ if env is None else env

    from proracle.daily_summary import SummaryError, send_telegram
    from proracle.supabase_adapter import SupabaseRESTStore, SupabaseStoreError

    url, key = env.get("SUPABASE_URL", ""), env.get("SUPABASE_SERVICE_KEY", "")
    if not url or not key:
        print("PRORACLE review: SUPABASE_URL and SUPABASE_SERVICE_KEY are required", file=sys.stderr)
        return 2
    token, chat = env.get("TELEGRAM_BOT_TOKEN", ""), env.get("TELEGRAM_CHAT_ID", "")
    if not args.dry_run and not (token and chat):
        print("PRORACLE review: a real run needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID", file=sys.stderr)
        return 2
    try:
        frozen_after = _parse_frozen_after(args.frozen_after if args.frozen_after is not None else env.get(FROZEN_AFTER_SETTING))
    except ReviewError as error:
        print(f"PRORACLE review stopped: {error}", file=sys.stderr)
        return 2

    def send(text: str) -> None:
        send_telegram(token, chat, text)

    try:
        store = SupabaseRESTStore(
            url, key, schema=env.get("PRORACLE_DB_SCHEMA", "proracle"), api_key=env.get("SUPABASE_API_KEY") or None
        )
    except SupabaseStoreError as error:
        print(f"PRORACLE review stopped: {error.stop_label}", file=sys.stderr)
        return error.exit_code
    legacy_code = 0
    try:
        summary = run_review(
            store,
            now=datetime.now(timezone.utc),
            frozen_after=frozen_after,
            send=None if args.dry_run else send,
            dry_run=args.dry_run,
            show=print if args.show_text else None,
        )
    except MarketLookupError:
        print("PRORACLE review deferred: market portfolio membership unavailable", file=sys.stderr)
        summary = None
        legacy_code = 4
    except ReviewError as error:
        print(f"PRORACLE review stopped: {error}", file=sys.stderr)
        return 4
    except SummaryError:
        print("PRORACLE review stopped: the Telegram send failed; nothing more was sent", file=sys.stderr)
        return 4
    except SupabaseStoreError as error:
        print(f"PRORACLE review stopped: {error.stop_label}", file=sys.stderr)
        return error.exit_code
    mode = "dry-run" if args.dry_run else "real"
    jackpot_code = _jackpot_step(store, send, args, mode)
    if summary is not None:
        print(f"PRORACLE review complete ({mode}): " + " ".join(f"{k}={v}" for k, v in summary.items()))
    existing_code = _experiment_step(store, send, args, mode)
    market_code = _market_step(store, send, args, mode)
    partial_code = _partial_step(store, send, args, mode)
    return legacy_code or jackpot_code or existing_code or market_code or partial_code


def _jackpot_step(store: Any, send: Callable[[str], None], args: argparse.Namespace, mode: str) -> int:
    """One result message per jackpot card after its last game. A failure here never blocks the other reviews."""
    from proracle.jackpot_run import run_results

    if not callable(getattr(type(store), "jackpot_messages", None)):
        return 0
    try:
        summary = run_results(store, now=datetime.now(timezone.utc), send=None if args.dry_run else send,
                              dry_run=args.dry_run, show=print if args.show_text else None)
    except Exception as error:  # noqa: BLE001 - deliberate: no value may reach a public log
        label = getattr(error, "stop_label", None) or type(error).__name__
        print(f"PRORACLE jackpot result stopped: {label}", file=sys.stderr)
        return 4
    print(f"PRORACLE jackpot result complete ({mode}): " + " ".join(f"{k}={v}" for k, v in summary.items()))
    return 4 if summary.get("jackpot_errors") else 0


def _partial_step(store: Any, send: Callable[[str], None], args: argparse.Namespace, mode: str) -> int:
    from proracle.partial_review import run_partial_review

    if not callable(getattr(type(store), "partial_market_portfolios", None)):
        return 0
    try:
        summary = run_partial_review(
            store, now=datetime.now(timezone.utc), send=None if args.dry_run else send,
            dry_run=args.dry_run, show=print if args.show_text else None)
    except Exception as error:
        print(f"PRORACLE partial review stopped: {type(error).__name__}", file=sys.stderr)
        return 4
    print(f"PRORACLE partial review complete ({mode}): " + " ".join(f"{k}={v}" for k, v in summary.items()))
    return 4 if summary.get("market_errors") else 0


def _market_step(store: Any, send: Callable[[str], None], args: argparse.Namespace, mode: str) -> int:
    from proracle.market_review import run_market_review

    if not callable(getattr(type(store), "market_portfolios", None)):
        return 0
    try:
        summary = run_market_review(
            store, now=datetime.now(timezone.utc), send=None if args.dry_run else send,
            dry_run=args.dry_run, show=print if args.show_text else None)
    except Exception as error:
        print(f"PRORACLE market review stopped: {type(error).__name__}", file=sys.stderr)
        return 4
    print(f"PRORACLE market review complete ({mode}): " + " ".join(f"{k}={v}" for k, v in summary.items()))
    return 4 if summary.get("market_errors") else 0


def _experiment_step(store: Any, send: Callable[[str], None], args: argparse.Namespace, mode: str) -> int:
    """Settle the long-ticket experiment slates after the legacy review. A failure here never undoes or blocks the
    legacy review above, and prints the failure's class only (the logs are public)."""
    from proracle.longticket_review import run_experiment_review

    try:
        summary = run_experiment_review(
            store,
            now=datetime.now(timezone.utc),
            send=None if args.dry_run else send,
            dry_run=args.dry_run,
            show=print if args.show_text else None,
        )
    except Exception as error:  # noqa: BLE001 - deliberate: no value may reach a public log
        label = getattr(error, "stop_label", None) or type(error).__name__
        print(f"PRORACLE experiment review stopped: {label}", file=sys.stderr)
        _weekly_step(store, send, args, mode)
        return 4
    print(f"PRORACLE experiment review complete ({mode}): " + " ".join(f"{k}={v}" for k, v in summary.items()))
    weekly_code = _weekly_step(store, send, args, mode)
    return 4 if summary.get("experiment_slate_errors") or weekly_code else 0


def _weekly_step(store: Any, send: Callable[[str], None], args: argparse.Namespace, mode: str) -> int:
    """The Monday weekly message, after the per-slate step. A failure here never undoes what was sent above, and prints
    the failure's fixed label only (the logs are public). Returns 4 on a failure, 0 otherwise."""
    from proracle.jackpot_run import run_weekly as run_weekly_review

    try:
        summary = run_weekly_review(
            store,
            now=datetime.now(timezone.utc),
            send=None if args.dry_run else send,
            dry_run=args.dry_run,
            show=print if args.show_text else None,
        )
    except Exception as error:  # noqa: BLE001 - deliberate: no value may reach a public log
        label = getattr(error, "stop_label", None) or type(error).__name__
        print(f"PRORACLE weekly review stopped: {label}", file=sys.stderr)
        return 4
    print(f"PRORACLE weekly review complete ({mode}): " + " ".join(f"{k}={v}" for k, v in summary.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
