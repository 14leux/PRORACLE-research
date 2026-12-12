"""The weekly long-ticket message (design lt-v1, DECISION 280): one Monday summary of the slates that settled last week.

Pure functions give the week, the counts and the text; `run_weekly_review` sends it once, after the per-slate step.
Counts, scores and wording only: no fixture name, no id, no money claim, and no change to a pick or to the primary test.

The send is claim-then-send with three recorded states (pre-registration 18.1), because Telegram has no idempotency key and
the bot cannot list what it sent. SENDING is written before the send and SENT after it. A run that finds SENDING with no
SENT does not send again: it records ALERTED once, stops with an error so the failure alert fires one time, and the
operator resends by hand and records SENT (docs/LONG_TICKET_EXPERIMENT.md).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from typing import Any

from proracle.longticket_score import MAX_CHANGES, cutoff
from proracle.review import SEND_ATTEMPTS, _send_with_retries, split_for_telegram

EAT = timezone(timedelta(hours=3))
SEND_HOUR_EAT = 7
MIN_SETTLED_IN_TOTAL = 3  # nothing is sent before this many slates have settled (pre-registration 18.1)
PLANNED_SLATES = 30  # the experiment's stop rule counts eligible slates (pre-registration 14)
SENDING, SENT, ALERTED = "SENDING", "SENT", "ALERTED"
_WORDS = {1: "one", 2: "two", 3: "three"}
_MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")


class WeeklyReviewError(Exception):
    """A step that must stop the weekly message; the text never carries a value."""


@dataclass(frozen=True)
class WeekSlate:
    """One eligible slate as the weekly message needs it. `settled_at` is when it first settled (it fixes the week)."""

    n: int
    status: str  # latest revision: SETTLED, PENDING or EXCLUDED; no revision yet counts as PENDING
    hits: Mapping[str, int]  # DRAWS, UNDERDOGS, ORIGINAL of the latest settled revision; empty unless SETTLED
    informative: bool
    portfolio_qualified: bool
    p_random: float
    settled_at: datetime | None


def slates_from_rows(rows: Sequence[Mapping[str, Any]]) -> list[WeekSlate]:
    out: list[WeekSlate] = []
    for row in rows:
        status = str(row.get("latest_status") or "PENDING")
        settled = status == "SETTLED"
        scores = row.get("latest_scores") or {}
        out.append(
            WeekSlate(
                n=int(row["original_count"]),
                status=status,
                hits={k: int(scores[k]) for k in ("DRAWS", "UNDERDOGS", "ORIGINAL")} if settled else {},
                informative=bool(row.get("latest_informative")) if settled else False,
                portfolio_qualified=bool(row.get("latest_portfolio_qualified")) if settled else False,
                p_random=float(row["latest_p_random"]) if settled and row.get("latest_p_random") is not None else 0.0,
                settled_at=_instant(row.get("first_settled_at")),
            )
        )
    return out


def _instant(value: Any) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)


# --- the week ----------------------------------------------------------------------------------------------


def target_week(now: datetime) -> tuple[date, datetime, datetime]:
    """The latest week whose message is due: (Monday date in EAT, start UTC, end UTC), Monday to Sunday in EAT.

    A week is due from the Monday after it at 07:00 EAT. Only that latest week is ever sent, so a long gap never
    produces a burst of old weeks."""
    local = now.astimezone(EAT)
    this_monday = (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    due_monday = this_monday if local >= this_monday + timedelta(hours=SEND_HOUR_EAT) else this_monday - timedelta(days=7)
    start = due_monday - timedelta(days=7)
    return start.date(), start.astimezone(timezone.utc), due_monday.astimezone(timezone.utc)


def week_label(start: date) -> str:
    end = start + timedelta(days=6)
    if start.month == end.month:
        return f"{start.day}–{end.day} {_MONTHS[end.month - 1]}"
    return f"{start.day} {_MONTHS[start.month - 1]} – {end.day} {_MONTHS[end.month - 1]}"


def as_of(slates: Sequence[WeekSlate], end_utc: datetime) -> list[WeekSlate]:
    """The slates as they stood when the week ended: one that first settled later counts as still pending.

    The message for a week is built from that week alone, however late it goes out, so a slate that settles after the
    week cannot lift the three-slate minimum or change the "to date" line (a missed Monday is not made up on Wednesday)."""
    return [
        WeekSlate(s.n, "PENDING", {}, False, False, 0.0, None) if s.status == "SETTLED" and (s.settled_at is None or s.settled_at >= end_utc) else s
        for s in slates
    ]


def in_week(slate: WeekSlate, start_utc: datetime, end_utc: datetime) -> bool:
    return slate.status == "SETTLED" and slate.settled_at is not None and start_utc <= slate.settled_at < end_utc


# --- the text ----------------------------------------------------------------------------------------------


def _plural(count: Fraction | int, one: str, many: str) -> str:
    return one if count == 1 else many


def _number(value: Fraction | int) -> str:
    value = Fraction(value)
    return str(value.numerator) if value.denominator == 1 else f"{float(value):g}"


def _picks(count: int) -> str:
    return f"{_WORDS.get(count, str(count))} {_plural(count, 'pick', 'picks')}"


def _best(slate: WeekSlate) -> int:
    return max(slate.hits.values())


def _order(slate: WeekSlate) -> tuple:
    return (slate.settled_at or datetime.max.replace(tzinfo=timezone.utc), slate.n)


def _extra_credit(week: Sequence[WeekSlate]) -> dict[str, Fraction]:
    """Extra qualifications per alternative (pre-registration 12.3): the original missed and the alternative reached the
    cutoff; when both alternatives rescue the same slate each gets one half, so a slate is never counted twice."""
    credit = {"DRAWS": Fraction(0), "UNDERDOGS": Fraction(0)}
    for s in week:
        t = cutoff(s.n)
        if s.hits["ORIGINAL"] >= t:
            continue
        rescued = [name for name in ("DRAWS", "UNDERDOGS") if s.hits[name] >= t]
        for name in rescued:
            credit[name] += Fraction(1, len(rescued))
    return credit


def weekly_message(start: date, week: Sequence[WeekSlate], everything: Sequence[WeekSlate]) -> str:
    """The weekly text. `week` holds the slates that settled in the week, `everything` every eligible slate."""
    k = len(week)
    reached = sum(1 for s in week if _best(s) >= cutoff(s.n))
    original = sum(1 for s in week if s.hits["ORIGINAL"] >= cutoff(s.n))
    credit = _extra_credit(week)

    def entry(label: str, name: str) -> str:
        c = credit[name]
        if c == 0:
            return f"The {label} entry added none."
        return f"The {label} entry earned {_number(c)} extra {_plural(c, 'qualification', 'qualifications')}."

    original_text = (
        "The original did not qualify on any."
        if original == 0
        else "The original qualified once."
        if original == 1
        else "The original qualified twice."
        if original == 2
        else f"The original qualified {original} times."
    )
    head = [
        f"PRORACLE weekly ticket review · {week_label(start)}",
        f"Reached the prize cutoff on {reached} of {k} settled {_plural(k, 'ticket', 'tickets')}.",
        f"{original_text} {entry('draw', 'DRAWS')} {entry('underdog', 'UNDERDOGS')}",
    ]

    detail: list[str] = []
    qualified = [s for s in week if _best(s) >= cutoff(s.n)]
    missed = [s for s in week if _best(s) < cutoff(s.n)]
    if qualified:
        top = min(qualified, key=lambda s: (-(_best(s) - cutoff(s.n)), _order(s)))
        margin = _best(top) - cutoff(top.n)
        where = "exactly on the cutoff" if margin == 0 else f"{_picks(margin)} above the cutoff"
        detail.append(f"Best finish: {_best(top)}/{top.n} · {top.n - _best(top)} wrong · {where}.")
    if missed:
        near = min(missed, key=lambda s: (cutoff(s.n) - _best(s), _order(s)))
        short = cutoff(near.n) - _best(near)
        detail.append(f"Closest miss: {_best(near)}/{near.n} · needed {cutoff(near.n)} · {_picks(short)} short.")
    close = [s for s in week if s.informative]
    if close:
        expected = sum(s.p_random for s in close)
        won = sum(1 for s in close if s.portfolio_qualified)
        detail.append(
            f"Same-budget luck check: randomly placing the same changes would qualify on about {expected:.1f} of the "
            f"{len(close)} close {_plural(len(close), 'ticket', 'tickets')} (the original missed by one to {_WORDS[MAX_CHANGES]} picks). "
            f"We qualified on {won}."
        )
    else:
        detail.append("Same-budget luck check: no ticket this week was close enough to test (the original missed by one to three picks).")

    settled_total = sum(1 for s in everything if s.status == "SETTLED")
    excluded = sum(1 for s in everything if s.status == "EXCLUDED")
    pending = sum(1 for s in everything if s.status not in ("SETTLED", "EXCLUDED"))
    tail = f"Experiment to date: {settled_total} of {PLANNED_SLATES} planned slates settled. "
    tail += "No tickets pending." if pending == 0 else f"{pending} {_plural(pending, 'ticket', 'tickets')} still pending."
    if excluded:
        tail += f" {excluded} excluded."
    return "\n".join([*head, "", *detail, "", tail])


# --- the run -----------------------------------------------------------------------------------------------


def run_weekly_review(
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
        "weekly_quiet": 0, "weekly_below_minimum": 0, "weekly_claim_held": 0, "weekly_sent": 0,
    }
    if not dry_run and send is None:
        raise WeeklyReviewError("a real run needs a way to send")
    states_reader = getattr(store, "experiment_weekly_states", None)
    inputs_reader = getattr(store, "experiment_weekly_inputs", None)
    if states_reader is None or inputs_reader is None:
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
    rows = inputs_reader()
    if rows is None:
        summary["weekly_not_deployed"] = 1
        return summary
    everything = as_of(slates_from_rows(rows), end_utc)
    week = [s for s in everything if in_week(s, start_utc, end_utc)]
    if not week:
        summary["weekly_quiet"] = 1
        return summary
    if sum(1 for s in everything if s.status == "SETTLED") < MIN_SETTLED_IN_TOTAL:
        summary["weekly_below_minimum"] = 1
        return summary
    text = weekly_message(start, week, everything)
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
