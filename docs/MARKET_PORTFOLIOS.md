# Market paper portfolios (v1)

This is a separate, default-off paper study for complete screenshot tickets. It does not alter the model, arm A/B/C, daily simulated tickets, or the long-ticket experiment. See [decision 0007](decisions/0007-market-paper-portfolios.md).

## Start the pilot

After the migration and code are released, use the existing operator-only Telegram bot:

| Command | Purpose |
| --- | --- |
| `/market` | Show current settings |
| `/market details` | Inspect the latest stored portfolio, every frozen line and its current settlement |
| `/market details ID` | Inspect an earlier portfolio by the eight-hex-digit ID shown in its report (or full UUID) |
| `/combine D U R` | Preview the default three changes per group |
| `/combine D 3 U 3 R 3 CONFIRM` | Enroll future eligible ticket uploads |
| `/combine D=2 U=4` | Preview a different complete configuration; omitted groups are disabled |
| `/rule create D market_draw_ratio 3` | Help with a D-only configuration; U uses market_margin, R runner_up |
| `/market off CONFIRM` | Stop enrollment; frozen entries continue to settle |

A confirmed setting creates an effective-dated cohort. Identical settings do not reset the current cohort. For the first pilot, retain D=3, U=3, R=3 through 30 distinct frozen cards. Other configurations get independent results. Nothing is automatically activated. The bot makes no changes to the legacy rules when it receives these commands.

## Before kickoff

Only a TICKET read with 15–19 original rows, all matched, with one persisted pre-kickoff rating pick per fixture, all three valid decimal prices greater than one, and the printed and stored kickoffs after freeze, can enter. Receipt and price observation must precede freeze. The config must be active before receipt and still active at write. Both the persisted ticket and the study must finish before kickoff. No historical backfill, no imputation, and no enrollment of SLATE reads. Exact fixture sets are deduplicated across configs, including reordered uploads. Enrollment caps at 30 frozen cards per config; exclusions remain in that count. A read that cannot supply sufficient team favourites for the configured groups is ineligible. The screenshot capture time is unknown.

Market picks the largest normalized reciprocal price, with fixed H, D, A tie order. Each rule selects distinct positions in the original upload.

| Group | Selection | Change |
| --- | --- | --- |
| D | Team favourites by descending draw probability divided by favourite probability | Draw |
| U | Remaining team favourites by ascending absolute difference between home and away probabilities | Other team |
| R | Remaining fixtures by smallest gap between two most probable outcomes | Runner-up |

Normalize reciprocal prices by their sum. Rank ties by original upload position. Reserve D then U then R, even for combinations omitting an earlier group. For the default, freeze Market, D, U, D+U, R, D+R, U+R, D+U+R. Also freeze a matched control with the same entry count and group sizes. Its pool consists of the tightest top-two gaps for the total number of changes, replacing the least-tight draw favourites with the next-tightest team favourites when necessary. A deterministic shuffle, seeded from the sorted fixture IDs and design version, allocates team favourites to D then U and remaining positions to R. The frozen lines, prices, seed and config reference are stored, with no recalculation after results.

For enrolled uploads, the bot sends one short freeze confirmation showing the number of fixtures, lines and target. Use /market details to inspect the stored H/D/A sequences in upload order and compare every combination. Original ticket and long-ticket study data still persist. The primary stored evidence is the database record. If that reply cannot be sent, the job reports failure and the portfolio remains frozen. Identical intake replay does not send a second freeze message.

## Evaluation

Score each whole line against accepted final results for all original positions. Exclude cancellations, a kickoff moved to/before freeze, and cards without complete finals available within 14 days after the latest kickoff. Pending cards stay pending until the deadline. Append revisions if authoritative result identity or eligibility changes. Excluded and pending cards never enter the accuracy denominator.

Report the best single entry, the unchanged market, the matched random portfolio, and the four-entry D+U subset (where present). Qualification means at least N-4 correct. The 90% threshold is ceil(0.9N). Compare the count of settled cards reaching each threshold with its denominator. Comparing portfolios with different entry counts is a coverage comparison; the equal-sized control is the primary placement comparison. A larger portfolio has an advantage from having more lines. No performance guarantee, profit claim or financial return calculation follows from these paper scores. Review after 30 frozen cards and after the final pending card resolves. Earlier exploratory cards informed the design and are not prospective evidence.

The scheduled review sends one compact per-card final or correction for a market-enrolled card with its best complete combination (ties named), market and matched-control results, qualification and 90% target, and cohort progress. Separate old per-card notices are omitted for successfully enrolled cards; their scores and evidence still persist. Other cards keep their original notifications, and the existing Monday weekly review continues. The final message claim is written before sending, so an ambiguous send cannot automatically duplicate. Investigate a job failure or a SENDING/ALERTED state without SENT using the stored score and Telegram history. The review can be run locally with `python -m proracle.review --dry-run --show-text` to inspect unsent reports without writes (private terminal only). Do not publish identifiers or picks in public logs.

## Release checklist

1. Review source and tests together. Run Python unittest discovery, Deno tests in the intake function, and the SQL verification on a clean disposable PostgreSQL database with the existing migrations applied.
2. Apply `supabase/migrations/20261216000000_proracle_market_portfolios.sql` through the normal migration process. Verify restricted role grants and empty market tables. The migration leaves enrollment off.
3. Release the reviewed branch and deploy the updated telegram-intake function. Use the existing runtime and service roles and existing workflows. No extra provider or secrets are needed. Confirm the original bot and review still work while the study is off.
4. Confirm the operator wants the pilot and send the default commands above. Monitor the first new complete eligible intake, checking that each of the eight lines and its control are immutable and that old collections remain unchanged. Watch the first final and any corrections.
5. To pause, confirm `/market off CONFIRM`. Revert code through the ordinary release process if needed. The rollback script refuses to drop tables containing evidence. Do not remove captured configs, picks, settlements or messages. Roll back an unused installation only.

Local concurrency check: with PGHOST set to a local disposable PostgreSQL server and the other PG connection settings pointing to that test cluster, run `python supabase/tests/verify_market_concurrency.py --disposable-template postgres` (use `--psql` to name the local binary if needed). It clones the empty, migrated test database, races two restricted-role writers for the last slot, proves rollback refuses stored evidence, and drops the temporary clone.

Local schema checks: `supabase/tests/verify_market_portfolios.sql` uses synthetic data and rolls back its transactions. `supabase/tests/rollback_market_portfolios.sql` is intentionally destructive only for empty market tables and refuses if evidence exists.

## Telegram message wording

Reviews use one set of names: **Original** (the model's own picks, arm A; shown for full-card tickets only),
**Market favourites** (the plain favourite on each match, the base line every D/U/R rule changes), **Control**
(the shuffled control matched to the best line), **Best line**, **N-4** (at most four wrong) and **matches**.

A ticket is reported as soon as it is certain, not only after the last result. Because more results can only add
wrong picks, that happens for a **miss**: once every line already has more than four wrong, the message says
`Missed N-4 (no line can reach it)`. A **reached** result waits for the last match. The early message holds the
ticket's first message slot, so the final result does not send a second one for the same miss. A later correction
still sends a message.

Partial-card reviews always end with `Subset only. Not a result for the N-match card.` The freeze reply for a partial
card carries no scores, because nothing has been played yet.

## Weekly message

One short message each Monday (07:00 East Africa Time) for the week before, built by `proracle/market_weekly.py`. It is no longer sent: the jackpot weekly summary (docs/JACKPOT_ODDS.md) replaced it. It replaces
the weekly message of the Draws/Underdogs experiment, uses the same send log and the same claim-then-send rule (a send that
could not be confirmed is never repeated; one alert is raised), and is not sent for a week in which no ticket became certain.

A ticket belongs to the week in which its result became certain: every result in, or no line able to reach N-4 any more.
Tickets still open at the week's end are counted as Pending, and results that arrive after the week ended never change what
that week said. The counts per line use the tickets decided that week; Original counts only full-card tickets, and Control is
the best of the shuffled controls, like for like with the best of the lines. Fewest wrong is taken from fully settled tickets only.
"Experiment to date" counts full-card tickets with every result in, out of 30.
