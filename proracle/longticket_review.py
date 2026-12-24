"""Settle the long-ticket experiment slates and send the one short message per slate (design lt-v1).

Runs after the legacy ticket review (proracle/review.py), never instead of it and never blocking it. For every
eligible slate it reads the accepted results through the project's current-result chain, decides whether the slate
is settled, pending or excluded (proracle/longticket_score.py), records each new result revision (a correction is
the next revision of the same slate; it is never counted twice) and sends one message when the slate first settles.

The message follows the same convention as the legacy review: the claim row is written first and the send second,
so a rerun cannot send it twice; if the send fails after the claim the run stops loudly and the message is not
repeated. Nothing here edits a pick, computes the primary test, or prints a name or id.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from proracle.longticket_score import (
    SlateScore,
    excluded_message,
    score_slate,
    settlement_decision,
    slate_message,
)
from proracle.review import SEND_ATTEMPTS, SETTLE_WAIT, _send_with_retries, split_for_telegram

MAX_MESSAGES_PER_RUN = 3


class ExperimentReviewError(Exception):
    """A step that must stop the experiment review; the text never carries a value."""


def _z(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def settlement_payload(slate_id: str, decision: Any, score: SlateScore | None) -> dict[str, Any]:
    if decision.status == "EXCLUDED":
        return {"slate_id": slate_id, "status": "EXCLUDED", "reason": decision.reason}
    if decision.status == "PENDING":
        return {"slate_id": slate_id, "status": "PENDING"}
    assert score is not None and score.p_random is not None
    return {
        "slate_id": slate_id,
        "status": "SETTLED",
        "settled_at": _z(decision.settled_at),
        "result_key": decision.result_key,
        "results": {f: {"outcome": decision.outcomes[f], "result_id": decision.results[f]} for f in decision.outcomes},
        "scores": dict(score.hits),
        "informative": bool(score.informative),
        "portfolio_qualified": bool(score.portfolio_qualified),
        "p_random": float(score.p_random),
    }


def run_experiment_review(
    store: Any,
    *,
    now: datetime,
    send: Callable[[str], None] | None,
    dry_run: bool,
    show: Callable[[str], None] | None = None,
    max_messages: int = MAX_MESSAGES_PER_RUN,
    send_attempts: int = SEND_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, int]:
    """Counts only. `send` is None only in a dry run."""
    now = now.astimezone(timezone.utc)
    summary = {
        "experiment_slates": 0, "experiment_settled": 0, "experiment_pending": 0, "experiment_excluded": 0,
        "experiment_not_informative": 0, "experiment_quarantined_legs": 0, "experiment_revisions_written": 0,
        "experiment_corrections": 0, "experiment_messages_sent": 0, "experiment_left_for_next_run": 0,
        "experiment_not_deployed": 0, "experiment_waiting": 0, "experiment_slate_errors": 0,
    }
    if not dry_run and send is None:
        raise ExperimentReviewError("a real run needs a way to send")
    slates = store.experiment_slates_to_settle()
    if slates is None:
        summary["experiment_not_deployed"] = 1
        return summary
    for slate in slates:
        try:
            _one(store, slate, now, send, dry_run, show, max_messages, send_attempts, sleep, summary)
        except ExperimentReviewError:
            raise
        except Exception:  # noqa: BLE001 - one bad slate must not starve the others; counted, class never printed here
            summary["experiment_slate_errors"] += 1
    return summary


def _one(store, slate, now, send, dry_run, show, max_messages, send_attempts, sleep, summary) -> None:
    from proracle.jackpot_run import quiet_ticket_ids
    from proracle.review import market_ticket_ids
    market_enrolled = str(slate.get("ticket_id")) in (market_ticket_ids(store) | quiet_ticket_ids(store))
    slate_id = str(slate["id"])
    summary["experiment_slates"] += 1
    if slate["latest_status"] == "EXCLUDED":
        summary["experiment_excluded"] += 1
        if slate["message_claimed"]:
            return
        # Excluded for good, but its one message was never claimed (a cap, a crash): send it now from the stored reason.
        slate_input, last_kickoff = store.experiment_scoring_input(slate_id)
        decision = None
        score = None
        text = excluded_message(slate_input.n, last_kickoff, str(slate.get("latest_reason") or "not counted"))
        changed = False
    else:
        slate_input, last_kickoff = store.experiment_scoring_input(slate_id)
        fixture_ids = [p.fixture_id for p in slate_input.original.picks]
        legs = list(store.experiment_leg_results(fixture_ids).values())
        frozen_at = datetime.fromisoformat(str(slate["frozen_at"]).replace("Z", "+00:00"))
        decision = settlement_decision(legs, frozen_at=frozen_at, last_printed_kickoff=last_kickoff, now=now)
        summary["experiment_quarantined_legs"] += decision.quarantined
        score = score_slate(slate_input, decision.outcomes) if decision.status == "SETTLED" else None
        if decision.status == "PENDING":
            summary["experiment_pending"] += 1
        elif decision.status == "EXCLUDED":
            summary["experiment_excluded"] += 1
        else:
            summary["experiment_settled"] += 1
            if not score.informative:  # type: ignore[union-attr]
                summary["experiment_not_informative"] += 1
        changed = (
            (decision.status == "SETTLED" and (slate["latest_status"] != "SETTLED" or slate["latest_result_key"] != decision.result_key))
            or (decision.status == "PENDING" and slate["latest_status"] == "SETTLED")
            or decision.status == "EXCLUDED"
        )
        text = None
        if decision.status == "SETTLED":
            text = slate_message(score, last_kickoff)  # type: ignore[arg-type]
        elif decision.status == "EXCLUDED":
            text = excluded_message(slate_input.n, last_kickoff, str(decision.reason))
    if dry_run:
        if text and show is not None and not slate["message_claimed"] and not market_enrolled:
            show(text)
        return
    if changed:
        outcome = store.write_experiment_settlement(settlement_payload(slate_id, decision, score))
        if outcome is None:
            summary["experiment_not_deployed"] = 1
            return
        if outcome == "CREATED":
            summary["experiment_revisions_written"] += 1
            if decision.status == "SETTLED" and slate["latest_status"] == "SETTLED":
                summary["experiment_corrections"] += 1
    if market_enrolled or text is None or slate["message_claimed"]:
        return
    if decision is not None and decision.status == "SETTLED" and now < decision.settled_at + SETTLE_WAIT:
        summary["experiment_waiting"] += 1  # same hold as the legacy review: let a quick correction land first
        return
    if summary["experiment_messages_sent"] >= max_messages:
        summary["experiment_left_for_next_run"] += 1
        return
    settlement_id = store.experiment_latest_settlement_id(slate_id)
    if settlement_id is None:
        raise ExperimentReviewError("a settlement could not be found, so nothing was sent; stopping")
    try:
        claimed = store.claim_experiment_message(slate_id, settlement_id)
    except Exception:
        raise ExperimentReviewError("a message could not be claimed, so it was not sent; stopping") from None
    if not claimed:
        return  # another run holds it
    assert send is not None
    try:
        for part in split_for_telegram(text):
            _send_with_retries(send, part, attempts=send_attempts, sleep=sleep)
    except Exception:
        raise ExperimentReviewError("a message was claimed but its send failed; it will not be retried") from None
    summary["experiment_messages_sent"] += 1
