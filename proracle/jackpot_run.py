"""The two jackpot messages sent after the games: one result per card, and the Monday summary.

A card is a fully priced 17-row read received before its first printed kickoff. The same slate sent twice counts once
(the latest read before kickoff). Results come from the stored current results of the matched fixtures; a match with
no result shows as unknown and is never guessed. A card counts towards the card total only when all 17 are known.

A match the provider does not give may be filled from jackpot_found_results (web search, or a results screenshot);
the message says which. The result message goes on time with unknowns; when more arrive, exactly one corrected
message follows (when the card is complete, an hour after a screenshot, or 72 hours after the last kickoff).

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
SCREENSHOT_SETTLE = timedelta(hours=1)  # a results page may take several screenshots
CORRECTION_DEADLINE = timedelta(hours=72)  # after the last kickoff, correct with whatever has arrived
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
    names: tuple[tuple[str, str], ...] = ()
    kickoffs: tuple[datetime, ...] = ()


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
                    tuple(r.get("matched_fixture_id") for r in ordered), tuple(parsed[0]), tuple(kickoffs))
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


def found_for(card: Card, rows: Sequence[Mapping[str, Any]]) -> dict[int, tuple[str, str]]:
    """Match index -> (outcome, source) from the found results of this card. A screenshot of the bookmaker's own
    page wins over the web."""
    found: dict[int, tuple[str, str]] = {}
    for row in sorted(rows, key=lambda r: r["source"] == "screenshot"):
        if str(row["intake_id"]) == card.intake_id:
            found[int(row["position"]) - 1] = (str(row["outcome"]), str(row["source"]))
    return found


def outcome_string(card: Card, results: Mapping[str, str],
                   found: Mapping[int, tuple[str, str]] = {}) -> tuple[str, dict[str, list[int]]]:
    """The 17 outcomes (provider first, then found) and the match numbers filled by each found source."""
    codes, sources = [], {}
    for index, fixture in enumerate(card.fixture_ids):
        code = _CODES.get(results.get(fixture, "") if fixture else "", "?")
        if code == "?" and index in found:
            outcome, source = found[index]
            code = _CODES.get(outcome, "?")
            if code != "?":
                sources.setdefault(source, []).append(index + 1)
        codes.append(code)
    return "".join(codes), sources


def score(card: Card, results: Mapping[str, str], found: Mapping[int, tuple[str, str]] = {}) -> Scored:
    outcomes, _ = outcome_string(card, results, found)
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


def result_text(card: Card, scored: Scored, sources: Mapping[str, Sequence[int]] = {}) -> str:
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
    if sources.get("web"):
        lines.append("Found by web search (two agreeing pages): matches " + ", ".join(map(str, sources["web"])))
    if sources.get("screenshot"):
        lines.append("Read from your results screenshot: matches " + ", ".join(map(str, sources["screenshot"])))
    if not scored.complete:
        lines.append("Unknown results are not guessed, so this card does not count towards the card total.")
        lines.append("To fill them in, send a screenshot of the finished results page with the caption result.")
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


def _found_rows(store: Any) -> list[Mapping[str, Any]]:
    reader = getattr(store, "jackpot_found_results", None)
    return (reader() or []) if callable(reader) else []


def _result_log(store: Any) -> Optional[list[Mapping[str, Any]]]:
    reader = getattr(store, "jackpot_result_log", None)
    return reader() if callable(reader) else None


def _deliver(record: Callable[[str], bool], send: Callable[[str], None], text: str, attempts: int,
             sleep: Callable[[float], None], states: tuple[str, str, str] = (SENDING, SENT, ALERTED)) -> Optional[bool]:
    """None when another run holds the claim, else whether it was delivered."""
    sending, sent, alerted = states
    if not record(sending):
        return None
    try:
        for part in split_for_telegram(text):
            _send_with_retries(send, part, attempts=attempts, sleep=sleep)
    except Exception:  # noqa: BLE001 - never resent; recorded and counted
        record(alerted)
        return False
    record(sent)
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
    sent = {str(row["intake_id"]) for row in messages if row["state"] == SENT}
    log = _result_log(store)
    found_rows = _found_rows(store) if log is not None else []
    for card in cards_from(store):
        summary["jackpot_cards"] += 1
        if card.intake_id in sent and log is not None:
            delivered = _correct(store, card, log, found_rows, now=now, send=send, dry_run=dry_run, show=show,
                                 attempts=send_attempts, sleep=sleep)
            if delivered is True:
                summary["jackpot_corrected"] = summary.get("jackpot_corrected", 0) + 1
            elif delivered is False:
                summary["jackpot_errors"] += 1
        if card.intake_id in claimed or not any(card.fixture_ids):
            continue
        results = _results(store, card)
        followed_in = all(f in results for f in card.fixture_ids if f)
        since = now - card.last_kickoff
        if since < RESULT_WAIT or (not followed_in and since < RESULT_DEADLINE):
            summary["jackpot_waiting"] += 1
            continue
        found = found_for(card, found_rows)
        outcomes, sources = outcome_string(card, results, found)
        text = result_text(card, score(card, results, found), sources)
        if dry_run:
            if show is not None:
                show(text)
            continue
        if log is not None:
            store.record_jackpot_log(card.intake_id, "FIRST", outcomes)
        delivered = _deliver(lambda state, i=card.intake_id: store.record_jackpot_message(i, state), send, text,
                             send_attempts, sleep)
        if delivered is True:
            summary["jackpot_sent"] += 1
        elif delivered is False:
            summary["jackpot_errors"] += 1
    return summary


def _correct(store: Any, card: Card, log: Sequence[Mapping[str, Any]], found_rows: Sequence[Mapping[str, Any]], *,
             now: datetime, send: Optional[Callable[[str], None]], dry_run: bool,
             show: Optional[Callable[[str], None]], attempts: int,
             sleep: Callable[[float], None]) -> Optional[bool]:
    """The one corrected message of a card, once more results than the first message had have arrived."""
    mine = {str(row["state"]): row for row in log if str(row["intake_id"]) == card.intake_id}
    first = (mine.get("FIRST") or {}).get("outcomes")
    if not first or "CORRECTING" in mine or "?" not in first:
        return None
    results = _results(store, card)
    found = found_for(card, found_rows)
    outcomes, sources = outcome_string(card, results, found)
    added = [i for i in range(MATCHES) if first[i] == "?" and outcomes[i] != "?"]
    if not added:
        return None
    shots = [_time(r.get("recorded_at")) for r in found_rows
             if str(r["intake_id"]) == card.intake_id and r["source"] == "screenshot"]
    settled = bool(shots) and all(t is not None and now - t >= SCREENSHOT_SETTLE for t in shots)
    if "?" in outcomes and not settled and now - card.last_kickoff < CORRECTION_DEADLINE:
        return None
    text = "Corrected " + result_text(card, score(card, results, found), sources).replace("Jackpot", "jackpot", 1)
    if dry_run:
        if show is not None:
            show(text)
        return None
    assert send is not None
    return _deliver(lambda state: store.record_jackpot_log(card.intake_id, state), send, text, attempts, sleep,
                    ("CORRECTING", "CORRECTED", "CORRECTION_ALERTED"))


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
    found_rows = _found_rows(store)
    scored = [(c, score(c, _results(store, c), found_for(c, found_rows))) for c in cards]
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
