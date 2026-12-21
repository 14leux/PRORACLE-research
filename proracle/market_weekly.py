"""The Monday weekly message for the research portfolios (the D/U/R lines), in the wording Mailu approved.

It replaces the weekly message of the older Draws/Underdogs experiment (lt-v1): one Monday message, same send log
(`experiment_weekly_log`), same claim-then-send rule. Telegram has no idempotency key, so SENDING is written before the
send and SENT after it; a run that finds SENDING without SENT never sends again, it records ALERTED once and stops with an
error so the failure alert fires one time.

Counts, scores and wording only: no fixture name, no id. A ticket belongs to the week in which its result became certain,
either every result in or no line able to reach N-4 any more. Anything decided after the week ended counts as still pending
in that week's message, so a late run cannot change what a week said.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from proracle import ticket_messages as msg
from proracle.longticket_weekly import ALERTED, SENDING, SENT, WeeklyReviewError, target_week, week_label
from proracle.market_review import _OUTCOME_CODES, _date, _original_string
from proracle.review import SEND_ATTEMPTS, _send_with_retries, split_for_telegram

EARLY_RESULTS = "Early results; too few tickets to choose a winner."


@dataclass(frozen=True)
class WeekTicket:
    """One ticket as the week ended. `tally` is counted on the results known by then; `decided_at` is when it became certain."""

    full: bool
    tally: dict
    decided_at: datetime | None


def _known_at(leg: Any) -> datetime | None:
    if leg.kind != "FINAL":
        return None
    when = leg.available_at if leg.available_at is not None else leg.kickoff_at
    return None if when is None else _date(when)


def assess(card: dict, legs: Sequence[Any], original: str | None, end_utc: datetime, now: datetime, *, full: bool) -> WeekTicket | None:
    """The ticket as of `end_utc`, or None when it is excluded (cancelled, kickoff moved, not settled in 14 days) or not frozen yet."""
    frozen = _date(card["frozen_at"])
    kickoffs = [_date(leg.kickoff_at) for leg in legs if leg.kickoff_at is not None]
    if frozen >= end_utc or len(kickoffs) != len(legs) or any(k <= frozen for k in kickoffs):
        return None
    if any(leg.kind == "NONFINAL" and (leg.status or "").upper() == "CANCELLED" for leg in legs):
        return None
    if not all(leg.kind == "FINAL" for leg in legs) and now > max(kickoffs) + timedelta(days=14):
        return None
    times = [_known_at(leg) for leg in legs]

    def outcomes(limit: datetime, inclusive: bool) -> str:
        out = []
        for leg, at in zip(legs, times):
            known = at is not None and (at <= limit if inclusive else at < limit)
            out.append(_OUTCOME_CODES.get(leg.outcome, msg.UNSETTLED) if known else msg.UNSETTLED)
        return "".join(out)

    tally = msg.tally(card["portfolio"], outcomes(end_utc, False), original)
    decided_at = None
    if msg.decided(tally):
        for moment in sorted({t for t in times if t is not None and t < end_utc}):
            if msg.decided(msg.tally(card["portfolio"], outcomes(moment, True), original)):
                decided_at = moment
                break
    return WeekTicket(full, tally, decided_at)


def _plural(count: int, one: str, many: str) -> str:
    return one if count == 1 else many


def _label(line: str) -> str:
    return "Market favourites" if line == msg.MARKET else line


def weekly_message(start, week: Sequence[WeekTicket], pending: int, settled_full: int) -> str:
    """`week` holds the tickets that became certain during the week; `pending` the open ones at its end."""
    d = len(week)
    reached = sum(1 for t in week if msg.reached(t.tally))
    missed = d - reached
    total = d + pending

    def line_ok(t: dict, hits: int) -> bool:
        return t["pending"] == 0 and msg.wrong(t, hits) <= msg.MISS_ALLOWANCE

    best_n = sum(1 for t in week if msg.reached(t.tally))
    market_n = sum(1 for t in week if line_ok(t.tally, t.tally["entries"][msg.MARKET]))
    control_n = sum(1 for t in week if line_ok(t.tally, max(t.tally["control"].values())))
    with_original = [t.tally for t in week if t.tally["original"] is not None]
    original_n = sum(1 for t in with_original if line_ok(t, t["original"]))
    parts = [f"Best line {best_n}/{d}", f"Market favourites {market_n}/{d}"]
    if with_original:
        parts.append(f"Original {original_n}/{len(with_original)}")
    parts.append(f"Control {control_n}/{d}")

    lines = [
        f"Weekly ticket review · {week_label(start)}",
        f"This week: {total} {_plural(total, 'ticket', 'tickets')} · Reached N-4: {reached} · Missed: {missed} · Pending: {pending}",
        "Reached N-4 by: " + " · ".join(parts),
    ]
    finished = [t.tally for t in week if t.tally["pending"] == 0]
    if finished:
        low, line, n = min(
            ((msg.wrong(t, hits), name, t["n"]) for t in finished for name, hits in t["entries"].items()),
            key=lambda item: item[0],
        )
        lines.append(f"Fewest wrong: {low} ({_label(line)}, {n} matches)")
    names = [name for name in week[0].tally["entries"] if all(name in t.tally["entries"] for t in week)]
    hits = {name: sum(t.tally["entries"][name] for t in week) for name in names}
    legs = sum(t.tally["settled"] for t in week)
    top = max(hits, key=lambda name: hits[name])
    tickets = f"{d} {_plural(d, 'ticket', 'tickets')}"
    if top == msg.MARKET:
        lines.append(f"Best line this week: Market favourites (no rule beat it; {hits[top]} over {legs} matches, {tickets})")
    else:
        lines.append(f"Best line this week: {top} ({hits[top]} vs Market favourites {hits[msg.MARKET]} over {legs} matches, {tickets})")
    lines.append(f"Experiment to date: {settled_full}/{msg.EXPERIMENT_SIZE} settled")
    lines.append("Reading: " + (EARLY_RESULTS if settled_full < msg.EXPERIMENT_SIZE
                                else "30 or more tickets settled; compare the lines in /market details."))
    return "\n".join(lines)


def _gather(store: Any, now: datetime, end_utc: datetime, summary: dict) -> list[WeekTicket] | None:
    full_cards = store.market_portfolios()
    partial_cards = store.partial_market_portfolios()
    if full_cards is None and partial_cards is None:
        return None
    reader = getattr(type(store), "partial_market_exclusions", None)
    excluded = (reader(store) if callable(reader) else None) or set()
    out: list[WeekTicket] = []
    for full, cards in ((True, full_cards or []), (False, partial_cards or [])):
        for card in cards:
            if not full and str(card["intake_id"]) in excluded:
                continue
            try:
                ids = card["fixture_ids"]
                by_id = store.experiment_leg_results(ids)
                legs = [by_id[x] for x in ids]
                original = _original_string(store, card["ticket_id"], ids) if full else None
                ticket = assess(card, legs, original, end_utc, now, full=full)
            except Exception:  # per-ticket isolation; never log stored values or exception text
                summary["weekly_ticket_errors"] += 1
                continue
            if ticket is not None:
                out.append(ticket)
    return out


def run_market_weekly(
    store: Any,
    *,
    now: datetime,
    send: Callable[[str], None] | None,
    dry_run: bool,
    show: Callable[[str], None] | None = None,
    send_attempts: int = SEND_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, int]:
    """Counts only. `send` is None only in a dry run."""
    summary = {
        "weekly_not_deployed": 0, "weekly_already_sent": 0, "weekly_stuck_reported": 0, "weekly_stuck_alerted": 0,
        "weekly_quiet": 0, "weekly_claim_held": 0, "weekly_sent": 0, "weekly_ticket_errors": 0,
    }
    if not dry_run and send is None:
        raise WeeklyReviewError("a real run needs a way to send")
    states_reader = getattr(store, "experiment_weekly_states", None)
    if states_reader is None:
        summary["weekly_not_deployed"] = 1
        return summary
    start, start_utc, end_utc = target_week(now)
    states = states_reader(start)
    if states is None:
        summary["weekly_not_deployed"] = 1
        return summary
    if SENT in states:
        summary["weekly_already_sent"] = 1
        return summary
    if SENDING in states:
        # Claimed and never confirmed: it may or may not have reached Telegram. Never send again from here.
        if ALERTED in states:
            summary["weekly_stuck_reported"] = 1
            return summary
        if dry_run:
            summary["weekly_stuck_alerted"] = 1
            return summary
        try:
            store.record_experiment_weekly_state(start, ALERTED)
        except Exception:
            raise WeeklyReviewError("the weekly message is claimed but not confirmed, and that could not be recorded; stopping") from None
        raise WeeklyReviewError("the weekly message was claimed but not confirmed; it will not be resent (check Telegram, resend by hand, record SENT)")
    if not hasattr(store, "market_portfolios") or not hasattr(store, "partial_market_portfolios"):
        summary["weekly_not_deployed"] = 1
        return summary
    tickets = _gather(store, _date(now), end_utc, summary)
    if tickets is None:
        summary["weekly_not_deployed"] = 1
        return summary
    week = [t for t in tickets if t.decided_at is not None and start_utc <= t.decided_at < end_utc]
    if not week:
        summary["weekly_quiet"] = 1
        return summary
    pending = sum(1 for t in tickets if not msg.decided(t.tally))
    settled_full = sum(1 for t in tickets if t.full and t.tally["pending"] == 0)
    text = weekly_message(start, week, pending, settled_full)
    if dry_run:
        if show is not None:
            show(text)
        return summary
    assert send is not None
    try:
        claimed = store.record_experiment_weekly_state(start, SENDING)
    except Exception:
        raise WeeklyReviewError("the weekly message could not be claimed, so it was not sent; stopping") from None
    if not claimed:
        summary["weekly_claim_held"] = 1
        return summary
    try:
        for part in split_for_telegram(text):
            _send_with_retries(send, part, attempts=send_attempts, sleep=sleep)
    except Exception:
        try:
            store.record_experiment_weekly_state(start, ALERTED)  # this failure is the one alert; later runs stay quiet
        except Exception:  # noqa: BLE001 - the next run will raise the alert instead
            pass
        raise WeeklyReviewError("the weekly message was claimed but its send failed; it will not be retried") from None
    try:
        store.record_experiment_weekly_state(start, SENT)
    except Exception:
        raise WeeklyReviewError("the weekly message was sent but could not be confirmed; stopping") from None
    summary["weekly_sent"] = 1
    return summary
