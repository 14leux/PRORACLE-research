"""Read-only check of the stored result chains: counts only, never an id or a name.

Run as the first step of the Runtime workflow so an inconsistent chain stops the run loudly, with the
real reason, before any cycle work (DECISION 260, IMP-072). The repository and its Actions logs are
public, so the output is fixed text and counts. To find the rows, an operator runs the SELECT-only
recipe in docs/MAINTAINING.md privately.

Exit codes: 0 consistent; 2 missing configuration; 3 the database could not be read; 5 the data failed
a check (a fork, a missing link, or a malformed row).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping

from proracle.retrospective import chain_integrity

MUST_BE_ZERO = ("orphan_links", "multi_head_fixtures")


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    from proracle.supabase_adapter import SupabaseRESTStore, SupabaseStoreError

    url, key = env.get("SUPABASE_URL", ""), env.get("SUPABASE_SERVICE_KEY", "")
    if not url or not key:
        print("PRORACLE integrity: SUPABASE_URL and SUPABASE_SERVICE_KEY are required", file=sys.stderr)
        return 2
    try:
        store = SupabaseRESTStore(
            url, key, schema=env.get("PRORACLE_DB_SCHEMA", "proracle"), api_key=env.get("SUPABASE_API_KEY") or None
        )
        counts = chain_integrity(store.result_versions())
    except SupabaseStoreError as error:
        print(f"PRORACLE integrity stopped: {error.stop_label}", file=sys.stderr)
        return error.exit_code
    print("PRORACLE integrity: " + " ".join(f"{name}={value}" for name, value in counts.items()))
    broken = [name for name in MUST_BE_ZERO if counts[name]]
    if broken:
        print("PRORACLE integrity FAILED: stored result chains are inconsistent (" + ", ".join(broken) + ")", file=sys.stderr)
        return 5
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
