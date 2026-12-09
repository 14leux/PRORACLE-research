"""Store a luck snapshot for the Telegram bot to show (docs/TICKETS.md, "The luck check").

The pooled ticket luck check, the paired check of each rule against the model pick, and the slate luck check
are worked out here with the existing ``proracle.luck`` module (unchanged), turned into a small summary of
fixed-template sentences and counts, and stored as one row in ``proracle.luck_snapshots``. The intake function
only reads and shows that row, so no statistics code lives in TypeScript.

A row is written only when the inputs changed: the summary carries running totals (settled picks per arm), so
its SHA-256 digest never repeats and the latest row is always the newest numbers. Counts only: no fixture
name, price or stake is ever stored or printed.

    python -m proracle.luck_snapshot [--dry-run]

``--dry-run`` works the snapshot out and prints the counts but writes nothing. Exit codes: 0 done (written or
unchanged), 2 setting missing, 3 database error, 5 anything unexpected (the exception's type only is printed;
this repository's logs are public).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Mapping, Sequence
from typing import Any

from proracle import luck, slate

SNAPSHOT_VERSION = 1
AHEAD_PHRASE = "ahead of the model pick"
BEHIND_PHRASE = "behind the model pick"


def _arm_entry(label: str, rows: Sequence[luck.Row]) -> dict[str, Any]:
    return {"name": luck.arm_name(label), "settled": len(rows), "line": luck.arm_line(label, rows)}


def build_payload(
    pooled: Mapping[str, Sequence[luck.Row]],
    slate_model: Sequence[luck.Row],
    slate_market: Sequence[luck.Row],
) -> dict[str, Any]:
    """The summary stored in a snapshot: one sentence per arm, one per rule against the model pick, the slate
    sentences and a one-line summary. Every sentence comes from the luck module."""
    arms = {label: _arm_entry(label, rows) for label, rows in pooled.items()}
    paired: dict[str, str] = {}
    for label, rows in pooled.items():
        if label == "A":
            continue
        text = luck.rule_line(label, rows)
        if text:
            paired[label] = text
    ahead = sum(AHEAD_PHRASE in text for text in paired.values())
    behind = sum(BEHIND_PHRASE in text for text in paired.values())
    if "A" in pooled:
        summary = arms["A"]["line"]
        if paired:
            summary += f" Of {len(paired)} paired checks against the model pick, {ahead} ahead and {behind} behind."
    else:
        summary = "No settled ticket picks yet."
    slate_text = luck.slate_lines(slate_model, slate_market)
    return {
        "version": SNAPSHOT_VERSION,
        "arms": arms,
        "paired": paired,
        # lines[0] is the heading and lines[1] the model pick's sentence: the one the summary message shows
        "slate": {"lines": slate_text, "line": slate_text[1], "model": len(slate_model), "market": len(slate_market)},
        "summary": summary,
    }


def digest_of(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def gather(store: Any) -> dict[str, Any]:
    """Read the stored picks, results and slates, and build the payload."""
    comparison = store.comparison_inputs()
    pooled = luck.build_rows(comparison["picks"], comparison["outcomes"], comparison["probabilities"])
    fixtures = slate.distinct_fixtures(store.slate_reads())
    model: list[luck.Row] = []
    market: list[luck.Row] = []
    if fixtures:
        ids = [f.fixture_id for f in fixtures]
        candidates = store.earliest_predictions_any_status(ids, slate.RATING_MODEL_NAME)
        outcomes = store.current_outcomes(ids)
        model, market = slate.luck_rows(fixtures, candidates, outcomes)
    return build_payload(pooled, model, market)


def run_snapshot(store: Any, *, dry_run: bool) -> dict[str, int]:
    """Work out the snapshot and store it when it differs from the latest one. Counts only."""
    payload = gather(store)
    digest = digest_of(payload)
    counts = {
        "arms": len(payload["arms"]),
        "rules": len(payload["paired"]),
        "slate_model": payload["slate"]["model"],
        "written": 0,
        "unchanged": 0,
    }
    if dry_run:
        return counts
    if store.latest_luck_digest() == digest:
        counts["unchanged"] = 1
        return counts
    store.append_luck_snapshot(digest, payload)
    counts["written"] = 1
    return counts


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    """Run the snapshot. Any error not expected here is reported by its type alone (exit 5)."""
    try:
        return _main(argv, env)
    except Exception as error:  # noqa: BLE001 - deliberate: no traceback or message may reach a public log
        print(f"PRORACLE luck snapshot stopped: unexpected {type(error).__name__}", file=sys.stderr)
        return 5


def _main(argv: list[str] | None, env: Mapping[str, str] | None) -> int:
    parser = argparse.ArgumentParser(description="Store a luck snapshot for the bot (prints counts only).")
    parser.add_argument("--dry-run", action="store_true", help="work the snapshot out and print counts, write nothing")
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    from proracle.supabase_adapter import SupabaseRESTStore, SupabaseStoreError

    url, key = env.get("SUPABASE_URL", ""), env.get("SUPABASE_SERVICE_KEY", "")
    if not url or not key:
        print("PRORACLE luck snapshot: SUPABASE_URL and SUPABASE_SERVICE_KEY are required", file=sys.stderr)
        return 2
    try:
        store = SupabaseRESTStore(
            url, key, schema=env.get("PRORACLE_DB_SCHEMA", "proracle"), api_key=env.get("SUPABASE_API_KEY") or None
        )
        counts = run_snapshot(store, dry_run=args.dry_run)
    except SupabaseStoreError as error:
        print(f"PRORACLE luck snapshot stopped: {error.stop_label}", file=sys.stderr)
        return error.exit_code
    mode = "dry-run" if args.dry_run else "real"
    print(f"PRORACLE luck snapshot complete ({mode}): " + " ".join(f"{k}={v}" for k, v in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
