# The long-ticket experiment: frozen entries

This page describes how PRORACLE freezes the two experimental paper entries (**Draws** and **Underdogs**) for a long ticket, where they are stored, and how to switch the capture on, off and back after a failure. The design version is `lt-v1` and the team-name normaliser version is `lt-norm-v1`. The odds rules are in [decision 0006](decisions/0006-odds-policy-for-the-ticket-experiment.md).

The entries are paper only. Nothing here places a bet, changes arm A or arm C, or changes any prediction. Existing tickets keep their original arms and render as before.

## What is frozen

A slate is a ticket read from a screenshot (`kind` TICKET, source SCREENSHOT) with 10 to 20 rows read. For each such ticket the freeze records:

- **The slate** (`experiment_slates`): the number of rows the read found, how many of them were covered, the stored freeze time, whether the slate is `ELIGIBLE`, `INELIGIBLE` or a `REPEAT`, the reason, the design and normaliser versions, the switch state, and the keys used to spot repeats and overlaps.
- **The legs** (`experiment_slate_legs`): one row per ticket row with its status (OK, unmapped, duplicate fixture, no arm A row, no prediction, kickoff not after the freeze, prediction or price after the freeze, arm A pick mismatch) and the kickoff times compared.
- **The entries** (`experiment_entries`, `experiment_entry_picks`): for an eligible slate, two entries with one pick per fixture: the pick, whether it changed, the change type, the rank and rank input, whether the leg was in the eligible set, the source prediction id, and the price snapshot with the upload's received time as provenance.

The original entry is arm A and is not copied. Both entries start from the stored arm A pick and the stored prediction for each leg.

## The two entries

- **Draws**: of the legs where arm A picked a team, rank by the stored draw probability (highest first, ties by fixture id ascending) and change up to three to DRAW (`team_to_draw`).
- **Underdogs**: needs three valid decimal prices (finite, above 1) for the leg. The underdog is the side with the longer price. Equal or missing prices make the leg ineligible. Legs where arm A already picked the underdog are left out. Rank by the model's stored probability that the underdog wins. Up to three are changed (`draw_to_team` or `favourite_to_underdog`), never topped up.

Both entries change `least(3, eligible legs)` picks.

## The freeze point

The freeze point is the ticket's stored `frozen_at`. No clock is read when the freeze is computed, so a retry later produces the same entries. A slate is **ineligible** if any leg's earliest known kickoff is not strictly after `frozen_at`, if a prediction was made after it, if a price or row was observed after it, or if the upload was received after it. A late prediction or price therefore changes nothing.

Coverage is `k/n`: `n` is the number of rows the read found, `k` the rows mapped to a distinct fixture on the ticket with an arm A row and a stored prediction. Anything less than all of them is recorded as `incomplete coverage k/n` and the slate is ineligible. Exactly 20 rows read before the truncation fix (2026-11-27T23:02:53Z) is recorded as possibly truncated.

## Repeats and overlaps

A later slate with the same fixture set (or the same normalised names and printed kickoffs) is a `REPEAT`: kept with its legs, no entries. A re-upload of an incomplete slate is ineligible, not a second chance. Overlapping slates that are not identical stay separate, and the shared fixtures are stored.

## The switch

`experiment_switch_log` is append-only and its default state is **OFF**. The state is read as of the ticket's stored `frozen_at`, never as of now, so a ticket frozen while OFF is never back-filled by switching ON later. The runtime roles can only read the log. Only the database owner can change it:

```sql
insert into proracle.experiment_switch_log (state, note) values ('ON', 'why');
```

The first eligible slate written records the activation. An eligible slate frozen before the activation is stored as ineligible, `frozen before activation`. The kill switch is OFF when this change is merged. Do not turn it ON before the migration is applied and the checks below pass.

## Writing and recovery

`proracle.write_experiment` writes a slate with its legs, entries and picks in one transaction, one per (ticket, design version). It returns `CREATED`, `EXISTS` or `SWITCH_OFF`. Locks are taken in a fixed order, so concurrent or retried runs return the same frozen portfolio.

`python -m proracle.ticket_mode` runs the freeze after the ticket and its reply. The reply does not wait for it, and a failure in it does not undo or delay the ticket. A failed freeze sets the exit code to 4 and is counted in `experiment_errors`.

**Recovery:** run the `Ticket intake` workflow again for the same intake. The ticket already exists, so only the freeze runs, from the stored ticket and its stored freeze time. Rerunning is safe at any time.

If the migration has not been applied the freeze reports `experiment_not_deployed` and does nothing. Apply the migration first, then deploy the code.

## Applying and rolling back

- Apply `supabase/migrations/20261211000000_proracle_experiment_freeze.sql`.
- Check with `supabase/tests/verify_experiment_freeze.sql` (rolled back, run on a disposable database).
- Roll back with `supabase/tests/rollback_experiment_freeze.sql`. It refuses if any experiment table holds rows unless you pass `-v allow_data_loss=1`. It leaves the ticket tables untouched.

## Known limits

- **Write order decides repeats.** If two uploads of one printed slate both froze while the switch was ON and the later one is written first (the earlier one's freeze failed), the later one is the eligible slate and the earlier one, when retried, is stored as a repeat. One eligible slate per printed slate either way. Activation is likewise the first eligible slate written.
- **The runtime key can write the experiment tables directly.** `write_experiment` runs as the caller, like `write_ticket`, so a holder of the runtime key could insert rows without going through it. Keep that key private. The function is the only writer in the code, and the database owner is trusted with the switch.
- **The switch log is append-only** (a trigger refuses update and delete), but its `changed_at` is set by the writer. Insert ON rows with the current time and never back-date them.
- A ticket frozen while ON whose freeze never ran is not found by any scheduled sweep yet. Re-dispatch the intake (see Recovery).
