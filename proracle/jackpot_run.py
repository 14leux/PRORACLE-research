"""The two jackpot messages sent after the games: one result per card, and the Monday summary.

A card is a fully priced 17-row read received before its first printed kickoff. The same slate sent twice counts once
(the latest read before kickoff). Results come from the stored current results of the matched fixtures; a match with
no result shows as unknown and is never guessed. A card counts towards the card total only when all 17 are known.

Both messages are claim-then-send: Telegram has no idempotency key, so SENDING is written before the send and SENT
after it, and a claimed message is never sent again. Logs carry counts only (they are public).
"""
from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from .jackpot_check import card_from_rows
from .jackpot_odds import MATCHES
from .jackpot_tickets import SIZES, TARGETS, build
from .longticket_weekly import ALERTED, SENDING, SENT, WeeklyReviewError, target_week, week_label
from .review import SEND_ATTEMPTS, _send_with_retries, split_for_telegram

# Cards whose last kickoff is before this are never announced: they predate these messages.
ACTIVATION = datetime(2026, 12, 25, tzinfo=timezone.utc)
RESULT_WAIT = timedelta(hours=3)  # after the last kickoff, when every followed result is in
RESULT_DEADLINE = timedelta(hours=36)  # after the last kickoff, send with whatever is known
CARD_REVIEWS = (10, 30)
BUDGET_ROWS = 128
_CODES = {"HOME_WIN": "H", "DRAW": "D", "AWAY_WIN": "A"}


@dataclass(frozen=True)
class Card:
    intake_id: str
    received_at: datetime
    last_kickoff: datetime
    prices: tuple[tuple[float, float, float], ...]
    fixture_ids: tuple[Optional[str], ...]


@dataclass(frozen=True)
class Scored:
    outcomes: str  # 17 characters, H, D, A or ? (unknown)
    one_row: Mapping[int, tuple[int, int, float, tuple[int, ...]]]  # size -> right, unknown, expected, missed numbers
    widened: Mapping[int, tuple[int, int]]  # size -> right, unknown on the BUDGET_ROWS ticket

    @property
    def complete(self) -> bool:
        return "?" not in self.outcomes


def _time(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


def cards_from(store: Any) -> list[Card]:
    """Every stored jackpot card, oldest first, one per slate."""
    by_slate: dict[frozenset, Card] = {}
    for header in store.jackpot_reads():
        received = _time(header.get("received_at"))
        if received is None or received < ACTIVATION - timedelta(days=14):
            continue  # too old to hold a game after activation; not read
        records = store.intake_rows(str(header["id"]))
        parsed = card_from_rows(records)
        if parsed is None:
            continue
        ordered = sorted(records, key=lambda r: int(r["position"]))
        kickoffs = [_time(r.get("kickoff_at")) for r in ordered]
        if any(k is None for k in kickoffs) or received >= min(kickoffs):
            continue
        slate = frozenset((h.upper(), a.upper()) for h, a in parsed[0])
        card = Card(str(header["id"]), received, max(kickoffs), tuple(parsed[1]),
                    tuple(r.get("matched_fixture_id") for r in ordered))
        if slate not in by_slate or card.received_at > by_slate[slate].received_at:
            by_slate[slate] = card
    return sorted((c for c in by_slate.values() if c.last_kickoff >= ACTIVATION),
                  key=lambda c: (c.last_kickoff, c.intake_id))


def quiet_ticket_ids(store: Any) -> set[str]:
    """Tickets whose older messages are replaced by the card result. Empty until the result log is deployed, so
    nothing goes quiet before its replacement can be sent, and empty when the read fails."""
    if not callable(getattr(type(store), "jackpot_messages", None)):
        return set()
    cached = getattr(store, "_quiet_ticket_ids", None)
    if cached is not None:
        return cached
    try:
        if store.jackpot_messages() is None:
            return set()
        intakes = [c.intake_id for c in cards_from(store)]
        quiet = set(store.ticket_ids_for_intakes(intakes)) if intakes else set()
        store._quiet_ticket_ids = quiet  # one run of the review reads this several times
        return quiet
    except Exception:  # noqa: BLE001 - a duplicate message is a smaller failure than none
        return set()


def score(card: Card, results: Mapping[str, str]) -> Scored:
    outcomes = "".join(_CODES.get(results.get(f, "") if f else "", "?") for f in card.fixture_ids)
    one_row, widened = {}, {}
    for size in SIZES:
        single = build(card.prices, size, 1)
        chosen = [i for i in range(MATCHES) if single.covers[i]]
        right = [i for i in chosen if outcomes[i] == single.picks(i)]
        unknown = [i for i in chosen if outcomes[i] == "?"]
        missed = tuple(i + 1 for i in chosen if i not in right and i not in unknown)
        one_row[size] = (len(right), len(unknown), single.expected_right, missed)
        wide = build(card.prices, size, BUDGET_ROWS)
        picked = [i for i in range(MATCHES) if wide.covers[i]]
        widened[size] = (sum(outcomes[i] != "?" and outcomes[i] in wide.picks(i) for i in picked),
                         sum(outcomes[i] == "?" for i in picked))
    return Scored(outcomes, one_row, widened)


def _unknown(count: int) -> str:
    return f", {count} unknown" if count else ""


def result_text(card: Card, scored: Scored) -> str:
    day = card.last_kickoff.astimezone(timezone(timedelta(hours=3)))
    known = MATCHES - scored.outcomes.count("?")
    lines = [f"Jackpot result: card of {day.day} {day.strftime('%B')} ({known} of {MATCHES} results known)"]
    for size in SIZES:
        right, unknown, expected, _ = scored.one_row[size]
        wide_right, wide_unknown = scored.widened[size]
        lines.append(f"{size} matches: {right}/{size} on one row{_unknown(unknown)} "
                     f"(prices expected {expected:.1f}; target {TARGETS[size]})")
        lines.append(f"   best of {BUDGET_ROWS} rows: {wide_right}/{size}{_unknown(wide_unknown)}")
    missed = scored.one_row[MATCHES][3]
    if missed:
        lines.append("Favourite missed on: " + ", ".join(f"{n} ({scored.outcomes[n - 1]})" for n in missed))
    if not scored.complete:
        lines.append("Unknown results are not guessed, so this card does not count towards the card total.")
    return "\n".join(lines)


def weekly_text(start: date, week: Sequence[Scored], complete_to_date: int) -> str:
    """`week` holds the cards whose last kickoff fell in the week; only complete ones are averaged."""
    full = [s for s in week if s.complete]
    partial = len(week) - len(full)
    goal = next((n for n in CARD_REVIEWS if complete_to_date < n), CARD_REVIEWS[-1])
    lines = [f"Jackpot week · {week_label(start)}",
             f"Cards this week: {len(week)} ({len(full)} complete, {partial} with results missing)",
             f"Complete cards to date: {complete_to_date}/{goal}"]
    if full:
        for size in SIZES:
            rights = [s.one_row[size][0] for s in full]
            expected = sum(s.one_row[size][2] for s in full) / len(full)
            wide = max(s.widened[size][0] for s in full)
            lines.append(f"{size} matches: one row best {max(rights)}/{size}, average {sum(rights) / len(full):.1f} "
                         f"(prices expected {expected:.1f}); best of {BUDGET_ROWS} rows {wide}/{size}; "
                         f"target {TARGETS[size]}")
    else:
        lines.append("No complete card this week, so no scores to compare.")
    return "\n".join(lines)


def _results(store: Any, card: Card) -> dict[str, str]:
    ids = [f for f in card.fixture_ids if f]
    return store.current_outcomes(ids) if ids else {}


def _deliver(record: Callable[[str], bool], send: Callable[[str], None], text: str, attempts: int,
             sleep: Callable[[float], None]) -> Optional[bool]:
    """None when another run holds the claim, else whether it was delivered."""
    if not record(SENDING):
        return None
    try:
        for part in split_for_telegram(text):
            _send_with_retries(send, part, attempts=attempts, sleep=sleep)
    except Exception:  # noqa: BLE001 - never resent; recorded and counted
        record(ALERTED)
        return False
    record(SENT)
    return True


def run_results(store: Any, *, now: datetime, send: Optional[Callable[[str], None]], dry_run: bool,
                show: Optional[Callable[[str], None]] = None, send_attempts: int = SEND_ATTEMPTS,
                sleep: Callable[[float], None] = time.sleep) -> dict[str, int]:
    """One result message per card, after its last game. Counts only."""
    summary = {"jackpot_not_deployed": 0, "jackpot_cards": 0, "jackpot_waiting": 0, "jackpot_sent": 0,
               "jackpot_errors": 0}
    messages = store.jackpot_messages()
    if messages is None:
        summary["jackpot_not_deployed"] = 1
        return summary
    if not dry_run and send is None:
        raise ValueError("a real run needs a way to send")
    claimed = {str(row["intake_id"]) for row in messages}
    for card in cards_from(store):
        summary["jackpot_cards"] += 1
        if card.intake_id in claimed or not any(card.fixture_ids):
            continue
        results = _results(store, card)
        followed_in = all(f in results for f in card.fixture_ids if f)
        since = now - card.last_kickoff
        if since < RESULT_WAIT or (not followed_in and since < RESULT_DEADLINE):
            summary["jackpot_waiting"] += 1
            continue
        text = result_text(card, score(card, results))
        if dry_run:
            if show is not None:
                show(text)
            continue
        delivered = _deliver(lambda state, i=card.intake_id: store.record_jackpot_message(i, state), send, text,
                             send_attempts, sleep)
        if delivered is True:
            summary["jackpot_sent"] += 1
        elif delivered is False:
            summary["jackpot_errors"] += 1
    return summary


def run_weekly(store: Any, *, now: datetime, send: Optional[Callable[[str], None]], dry_run: bool,
               show: Optional[Callable[[str], None]] = None, send_attempts: int = SEND_ATTEMPTS,
               sleep: Callable[[float], None] = time.sleep) -> dict[str, int]:
    """The Monday summary of last week's cards, sharing the weekly send log. Quiet weeks send nothing. Counts only."""
    summary = {"weekly_not_deployed": 0, "weekly_already_sent": 0, "weekly_stuck_reported": 0,
               "weekly_stuck_alerted": 0, "weekly_quiet": 0, "weekly_claim_held": 0, "weekly_sent": 0}
    if not dry_run and send is None:
        raise WeeklyReviewError("a real run needs a way to send")
    states_reader = getattr(store, "experiment_weekly_states", None)
    start, start_utc, end_utc = target_week(now)
    states = states_reader(start) if callable(states_reader) else None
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
        summary["weekly_stuck_alerted"] = 1
        if dry_run:
            return summary
        try:
            store.record_experiment_weekly_state(start, ALERTED)
        except Exception:
            raise WeeklyReviewError("the weekly message is claimed but not confirmed, and that could not be recorded; stopping") from None
        raise WeeklyReviewError("the weekly message was claimed but not confirmed; it will not be resent (check Telegram, resend by hand, record SENT)")
    if not callable(getattr(store, "jackpot_reads", None)):
        summary["weekly_not_deployed"] = 1
        return summary
    cards = [c for c in cards_from(store) if c.last_kickoff < end_utc]
    scored = [(c, score(c, _results(store, c))) for c in cards]
    week = [s for c, s in scored if c.last_kickoff >= start_utc]
    if not week:
        summary["weekly_quiet"] = 1
        return summary
    text = weekly_text(start, week, sum(1 for _, s in scored if s.complete))
    if dry_run:
        if show is not None:
            show(text)
        return summary
    assert send is not None
    delivered = _deliver(lambda state: store.record_experiment_weekly_state(start, state), send, text,
                         send_attempts, sleep)
    if delivered is None:
        summary["weekly_claim_held"] = 1
    elif delivered:
        summary["weekly_sent"] = 1
    else:
        raise WeeklyReviewError("the weekly message was claimed but its send failed; it will not be retried")
    return summary
