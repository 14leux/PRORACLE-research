# P0 capture and the daily simulated ticket

Three optional additions that collect evidence going forward. Nothing here changes a prediction, and every step is **off by default**: until you switch it on, the scheduled run behaves exactly as before.

## What is captured

| What | Where | When |
|---|---|---|
| Final regulation-time score of a finished match | `proracle.match_scores` (one row per fixture) | With a result the run adds, when `PRORACLE_CAPTURE_SCORES=1`. Older results by the manual backfill below. |
| League country as the provider labels it (a country, or a region such as `Africa`) | `proracle.competition_countries` (one row per competition id) | Once per run, with the scores switch. Rows already stored are left as they are. |
| A simulated ticket of 20 fixtures with the arms' picks | `proracle.tickets`, `ticket_fixtures`, `ticket_arm_picks` | Once per UTC date, when `PRORACLE_DAILY_TICKET=1` |

All five tables are append-only for the restricted runtime role (read and insert only; [RESTRICTED_ROLE.md](RESTRICTED_ROLE.md)). They hold no odds, stakes, images or raw provider payloads. Apply `supabase/migrations/20261126000000_proracle_p0_capture.sql` first: with a switch on and the tables missing, the run counts the failed writes (and stops trying after five in one run) instead of failing, but nothing is captured.

## The daily simulated ticket

A ticket is a record of what each arm would have picked on a seeded sample of the day's fixtures. It is a measurement tool for later reports, not betting advice, and it uses no odds.

1. **Pool.** Stored fixtures that are still scheduled and kick off in the 24 hours after the run, each with the rating model's earliest pre-kickoff prediction (`elo_davidson_recalibrated`). A pool of fewer than 10 skips the day. A pool of 10 to 19 gives a shorter ticket holding every fixture in it (its `fixture_count` says how many); arm C still forces up to five draws, so on a short ticket a larger share of its picks are draws. Read arm C's hit rate with that in mind.
2. **Selection.** Up to 20 fixtures: the ones with the smallest `sha256("proracle-sim-ticket:sim-v1:<UTC date>:<fixture id>")`. This is a hash order, not a random generator, so the same pool and date always give the same ticket on any Python version, and the choice can be recomputed.
3. **Arm A** is the rating model's pick (its most probable outcome; ties resolve home, draw, away) and links to the prediction row it came from.
4. **Arm C** (`draw-score-v1`) forces the five fixtures with the highest draw score to a draw and otherwise follows arm A. The score is the competition's draw rate over all settled history, pulled toward the global draw rate by a prior of 40 matches, plus the rating model's own draw probability for that fixture. Ties go to the lower fixture id. No team-level draw tendency is used: the research found none that persists.
5. **Arm B** is one pick set per active rule (up to five at once, `arm_version = rule-v<N>`), written only when a rule is active. A rule that needs odds (`N upsets by odds`) gets no pick set on a simulated ticket, which has none; every other active rule does, on the same fixtures as arms A and C. With no rule active a ticket holds arms A and C only. See [INTAKE.md](INTAKE.md) for how rules are proposed, confirmed and stopped, and for reading the scoreboard.
6. **Frozen before kickoff.** Every pick carries `frozen_at`, and the database rejects a row whose `frozen_at` is not before its `kickoff_at`. Only fixtures that have not kicked off are in the pool.
7. **One per day.** The unique key (`ticket_date`, `ticket_kind`, `design_version`) means a rerun creates nothing. The ticket id is derived from the date.

**Atomic write.** The write-ticket migration (`20261210000000_proracle_write_ticket.sql`) adds `proracle.write_ticket(jsonb, jsonb, jsonb)`, which writes the ticket, its fixtures and its picks in one transaction: all of it or nothing. It is `SECURITY INVOKER` (it adds no privilege), has a pinned `search_path`, and only `proracle_runtime` and `service_role` can execute it. A rerun of a complete ticket returns `EXISTS` and changes nothing; concurrent runs for the same ticket are serialised. A ticket counts as present only when it is **complete**: every fixture stored and arms A and C each holding one pick per fixture. Arm B is not required to match, because a league-scoped rule writes fewer arm B picks on purpose. A ticket left incomplete by the old path is not hidden: writing over it raises a data-inconsistency error (exit code 5, not "database unavailable") and nothing is changed (it is counted, not repaired, because a rewrite at a later time would not be the frozen ticket).

The adapter uses the function when `atomic_ticket_write=True` (the ticket-mode and runtime entry points set it). If the function is not there yet (PostgREST error `PGRST202`; any other error is raised, never papered over) it falls back to the old three requests (ticket, its fixtures, its picks), which are not one transaction: if a later one fails the ticket row stays with fewer `ticket_fixtures` rows than its `fixture_count`; treat such a ticket as incomplete and ignore it when scoring. **Order:** apply the migration first, then merge and deploy the code; code deployed before the migration keeps working through the fallback, and a database migrated before the code keeps working with the old writer. Proof: `supabase/tests/verify_write_ticket.sql` (invoker and privileges, fault leaves nothing behind, retry creates one ticket, stranded ticket raises, league-scoped arm B is complete, runtime role), rollback `supabase/tests/rollback_write_ticket.sql` (drops only the function).

## Tickets, slates and the review

A **ticket** sent through the Telegram intake ([INTAKE.md](INTAKE.md)) is a declared slip of at most 20 rows with frozen arms A, B and C. A **slate** is any size (up to 100 stored rows), matched and kept for testing models; it freezes nothing, creates no ticket, and so can never appear in the arm scoreboard.

**Times.** A ticket stores its last kickoff and its review due time (last kickoff plus 36 hours) in `proracle.tickets`, and the freeze reply shows both in UTC and EAT (UTC+3).

**Where results come from.** Results are captured by the runtime workflow's two daily runs (05:37 and 17:37 UTC; a scheduled run reads the last two days). A result therefore reaches the database up to about 12 hours after a match ends, which is why the review waits 36 hours at most and a "fully settled" ticket can be noticed up to 12 hours late. A 30-minute review check cannot see results sooner than the next run, and "settled" means the time the result was stored here, not the final whistle.

**The review** (`python -m proracle.review`, workflow `ticket_review.yml`) looks at screenshot tickets frozen after its activation time. A ticket is reviewed 3 hours after the last of its fixtures has a result (so a quick correction can land first), or, if a fixture never settles, once its due time has passed (36 hours after the last kickoff). With the workflow running on time that puts the report between 3 and 24 hours after the last result is stored; a late or failed run only delays it, and the review is never skipped. For each one it sends one Telegram report, kept short: the ticket's correct picks out of settled picks for each arm (model pick, draw-forced, each rule arm), how each arm's hit rate sits against the pooled rate of every other stored ticket and where this ticket ranks (an arm needs 8 settled picks on a ticket before it is compared or ranked), the three tickets with the highest model-pick hit rate with a plain "why" (the mix of results, how the arm did on its home, draw and away picks, and how that mix compares with the other tickets), the best ticket for each other arm, a luck check (below), the rating model against the de-vigged market where all three prices were printed, and, for a partial review, what is still unsettled. The "why" describes what happened and does not claim a cause. If the other tickets cannot be read, the report says so and is still sent and stored once. Every report states the time its results were read, because results can be corrected later.

- It runs on its own every 30 minutes (`schedule`, at minutes 11 and 41; GitHub may start a run late) and sends and records for real. Started by hand (`workflow_dispatch`) it defaults to a dry run, which prints counts and sends and records nothing. A failed run sends a Telegram failure notice. Report text is never printed to the workflow log, because this repository's logs are public.
- At most three reviews per run, oldest first; the rest wait for the next run. Runs go one at a time.
- Each review is stored in `proracle.ticket_reviews` (one row per ticket, enforced by the database), so a rerun finds it and sends nothing. The row is written first and the message sent second, so the row is the claim. If the row cannot be stored, nothing is sent and the run stops. If a send still fails after three tries the run stops loudly and the row stays, so the schedule never repeats a message; that review is lost until its row is deleted with the service role (`delete from proracle.ticket_reviews where ticket_id = '<id>'`), after which the next run sends it.
- **Activation time.** Only tickets frozen after it are reviewed, so there is no backlog burst. It comes from the repository variable `PRORACLE_REVIEW_FROZEN_AFTER` (or the `frozen_after` input of a manual run). With neither set, nothing is reviewed.
- A ticket counts as complete only when every fixture is stored and every arm present holds exactly one pick per fixture, with arms A and C both there. A ticket whose picks stopped short is counted as `incomplete`, never reviewed and never recorded. The scoreboard and the `/eli5` recent window use the same rule (migration `20261201000000_proracle_complete_tickets.sql`).
- If the review hits an error it did not expect, it prints only the error's class name and exits with code 5; no traceback or stored value ever reaches this repository's public logs.
- Only screenshot tickets are reviewed. The daily simulated ticket has its own summary.
- **A ticket with an eligible long-ticket slate is not reviewed here.** Its short prize-tier message (docs/LONG_TICKET_EXPERIMENT.md) replaces this review, so the run counts it as `replaced_by_slate` and writes no review row. A ticket without an eligible slate (frozen before the experiment switch, ineligible, a repeat) and any ticket with fewer than 10 fixtures keep this review exactly as before. If the slate list cannot be read, the old review goes out (`replacement_unknown`): a repeated message is a smaller failure than a ticket nobody hears about. Known limit: the slate message is claimed before it is sent, so if that send fails the slate's message is lost (as the old review's would be) and the old review stays suppressed for that ticket; the run then exits 4 once. The recovery is to delete that slate's row in `proracle.experiment_slate_messages` with the service role; the next run then sends it.

**The luck check** (`proracle/luck.py`). Football results are noisy enough that a hit rate near 50% says little on its own, so the review and the slate command put every hit rate next to what luck alone would give. It answers two different questions, over distinct fixtures (a fixture counts once per arm however many tickets or slates hold it, the first pick seen being kept):

- **The luck band.** If the model's own probabilities are right, how many hits would luck give? It is an exact calculation, not a simulation: the expected hits, a 95% band, and whether the actual count is within, above or below it. For arms other than the model pick, the probability is the model's probability of that arm's pick on the same fixture; a pick with no stored prediction is left out of the band, never guessed.
- **The shuffle test.** The real results are reassigned among the same fixtures 10,000 times with a fixed seed (a few lines of splitmix64 in `luck.py`, so a rerun prints the same numbers and the same generator can be ported to another language and checked against the same test vectors). It reports the average hits under shuffling and how often luck matched or beat the arm. A verdict ("better than chance", "worse than chance", "not distinguishable from chance") needs 30 settled picks; below that it says too early to tell. A pick set that mostly picks one outcome cannot beat a shuffle, which the test shows plainly.
- **The paired check.** For arm C and each rule, on the fixtures where its pick differs from the model pick: how often each was right and neither, with an exact two-sided sign test. A verdict ("ahead of", "behind", "no difference we can see") needs 20 such picks.

The review shows the check for the reviewed ticket and for every ticket together, then the paired lines, then a note that about 1 in 20 checks look good or bad by luck alone. `python -m proracle.slate` prints the check for the model pick and, where prices were printed, the market favourite. Counts and percentages only, so it is safe in a public log. Seeing a 3-point edge with 80% power needs about 1,700 distinct settled picks; with a few hundred, no verdict is expected, and that is the honest result. Not betting advice.

**The luck snapshot.** `python -m proracle.luck_snapshot` works out the pooled ticket check, the paired check of each rule and the slate check with `luck.py`, turns them into a small summary of fixed sentences and counts, and stores it as one row in `proracle.luck_snapshots` (migration `20261206000000_proracle_luck_snapshots.sql`; the runtime role reads and inserts, `service_role` reads, nobody updates or deletes). A row is written only when the numbers changed, so a repeat writes nothing. It runs as a last step of the Ticket review workflow on every run, scheduled or by hand (even a dry-run review), cannot fail that job, and prints counts only (`--dry-run` works it out and writes nothing). The Telegram function only reads the newest row: `/rules` adds how each active rule fares against the model pick, `/scoreboard` adds one luck line per arm as a last message, and `/eli5` adds a summary line and the slate line, each with how old the numbers are. With no snapshot they say it is not computed yet, and if the row cannot be read the rest of the reply still goes out. The snapshot is pooled over all tickets (each fixture once per arm), so a ticket's own 7 picks never get a verdict on their own.

**Scoring slates** (`python -m proracle.slate`, counts only, writes nothing; it also prints the luck check). Each distinct matched fixture counts once however many slates hold it. After settlement the rating model's earliest pre-kickoff pick is scored against the result, and on fixtures where all three prices were printed the model is set against the de-vigged market (its favourite, and the probability each gave the result that happened). Calibration tracking only, not betting advice.

**Where the slate score is stored.** The read-only view `proracle.intake_slate_score` (migration `20261130000000_proracle_slate_score.sql`) gives the same counts in one row: slate reads, distinct matched fixtures, settled ones, the rating model's hits, and on settled fixtures with all three prices the model's and the market favourite's hits. Only the intake function's role reads it; it holds no names, prices or stakes. It feeds the one slate line of `/eli5` ([INTAKE.md](INTAKE.md#reading-eli5)). The `python -m proracle.slate` command stays as the way to read the numbers from a terminal.

**Reading the arms in plain words.** `/eli5` reads the scoreboard, the window summary (the last 7 days, the last 28 days and the 28 days before those; `proracle.intake_window_summary`) and the per-ticket hits (`proracle.intake_ticket_hits`). It judges each window by one rule (an arm is working or dropping only with at least 20 settled picks in that window and a gap from arm A larger than the scoreboard's margin of error, otherwise too early to tell), compares the two windows, and points out a ticket arm whose hit rate sits more than 2 standard errors above or below the same arm's other tickets of that kind over the last 28 days (it needs 8 settled picks on the ticket and a baseline of 3 other tickets with 40 settled picks). Details in [INTAKE.md](INTAKE.md#reading-eli5).

## Switching it on

Set the switch in the runtime's environment to exactly `1` (any other value leaves the step off):

| Variable | Effect |
|---|---|
| `PRORACLE_CAPTURE_SCORES` | Capture scores with new results and the league countries each run. |
| `PRORACLE_DAILY_TICKET` | Build the day's ticket after the predictions. It never raises and never alters a prediction. |

When on, the run summary gains the counters `scores_captured`, `countries_captured`, `capture_errors` and `ticket_created` / `ticket_exists` / `ticket_skipped` / `ticket_errors`.

## Backfilling scores

Scores for results stored before the switch was on are filled in by hand:

```powershell
python -m proracle.score_backfill --days 30
```

This is a dry run: it reads the provider's finished events and counts them. Writing needs both the flag and an explicit environment switch:

```powershell
$env:PRORACLE_ALLOW_SCORE_BACKFILL = "1"
python -m proracle.score_backfill --days 30 --execute
```

`--days` is 1 to 365 (default 30) and is read in 30-day chunks. Fixtures that already have a score are skipped, so it is safe to rerun. The run stops after five failed writes. It needs `BSD_API_TOKEN`, and with `--execute` the same `SUPABASE_*` variables as the main run.

## Checking the migration locally

With Docker running, from the repository root (the same disposable local database as in [DATABASE.md](DATABASE.md)):

```powershell
supabase start
supabase db reset --local
$container = docker ps --filter 'name=supabase_db_proracle' --format '{{.Names}}'
docker cp supabase/tests/verify_p0_capture.sql "${container}:/tmp/verify_p0.sql"
docker exec $container psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres -f /tmp/verify_p0.sql
```

`verify_p0_capture.sql` checks that the runtime role can insert into every new table but cannot update, delete or truncate any of them, that `anon` and `authenticated` see nothing, and that each constraint fires (one ticket per day, frozen before kickoff, arm rules, one score per fixture). It rolls back everything it writes. To check that applying the migration a second time changes nothing, run `supabase/tests/p0_catalog_fingerprint.sql` before and after re-running the migration file; the output must be identical.

## The long-ticket experiment

Screenshot tickets of 10 to 20 rows also get two frozen paper entries, Draws and Underdogs, stored in separate additive tables and switched off by default. They never change the arms above. See [LONG_TICKET_EXPERIMENT.md](LONG_TICKET_EXPERIMENT.md).


## Independent market paper study

See [Market paper portfolios](MARKET_PORTFOLIOS.md) for the opt-in research protocol, permitted price use, rollout and pause instructions. Commands: `/market [off] [CONFIRM]` and `/combine [D n] [U n] [R n] [CONFIRM]`. Existing ticket and model rules are unchanged.
