-- PRORACLE: one place in the database decides which result is the current one (DECISION 260, IMP-072).
--
-- The rule, the same as proracle/retrospective.py classify_chain (docs/MAINTAINING.md, "A result that looks
-- available before kickoff"):
--   * every version of a fixture's result is kept; corrections form a chain through supersedes_result_id;
--   * the current version is the single version nothing supersedes (the head of the chain);
--   * it counts only if it became available at or after kickoff, where "available" is
--     coalesce(source_retrieved_at, observed_at); a head available before kickoff is quarantined and the
--     fixture has NO current result: the view never falls back to an older version;
--   * a head that is not FINAL (VOID, ABANDONED, CANCELLED) means no outcome is counted;
--   * a fixture with more than one head has no current result (the index in step 3 makes that impossible;
--     the Python side refuses such a chain).
--
-- What changes: a new view proracle.current_results, the six result-reading views below now read results
-- only through it, and a partial unique index allows one first version (supersedes_result_id is null) per
-- fixture. Same columns, same options (security_invoker), same owner, comments and grants on the six views:
-- create or replace keeps all of them. On the data at the time of writing no fixture is quarantined and none
-- has two first versions, so every view returns exactly what it returned before.
--
-- No companion view for quarantined heads: the integrity report already counts them in Python from the raw
-- rows (proracle.retrospective), and a view that publishes them would be one more object to grant and roll
-- back. Find them privately with the SELECT-only query in docs/MAINTAINING.md if needed.
--
-- Additive and repeatable: create or replace and create ... if not exists only; nothing is updated or
-- deleted. Applying this file a second time changes nothing.
-- Rollback: supabase/tests/rollback_current_results.sql

-- 1. The current result of each fixture, valid FINAL results only. Runs as the caller (security_invoker);
--    only service_role (the intake function, which reads the six views below) is granted it.
create or replace view proracle.current_results with (security_invoker = true) as
select r.fixture_id,
       r.id as result_id,
       r.status,
       r.actual_outcome,
       coalesce(r.source_retrieved_at, r.observed_at) as available_at,
       f.kickoff_at
  from proracle.results r
  join proracle.fixtures f on f.id = r.fixture_id
 -- the head: no version supersedes it
 where not exists (select 1 from proracle.results s where s.supersedes_result_id = r.id)
   -- and it is the only head of its fixture
   and not exists (select 1 from proracle.results o
                    where o.fixture_id = r.fixture_id and o.id <> r.id
                      and not exists (select 1 from proracle.results s2 where s2.supersedes_result_id = o.id))
   -- available at or after kickoff; otherwise quarantined, and no older version stands in for it
   and coalesce(r.source_retrieved_at, r.observed_at) >= f.kickoff_at
   -- a head that is not FINAL counts no outcome
   and r.status = 'FINAL'
   and r.actual_outcome is not null;

comment on view proracle.current_results is
    'The current result per fixture: the single head of its correction chain, FINAL, available (coalesce(source_retrieved_at, observed_at)) at or after kickoff. A head available before kickoff gives no current result; no fallback to an older version.';

revoke all privileges on table proracle.current_results from public, anon, authenticated, service_role, proracle_runtime;
grant select on table proracle.current_results to service_role;

-- 2. The six views that count settled picks now read results only through proracle.current_results.
--    Bodies are otherwise exactly the current ones (20261127, 20261201, 20261130, 20261202).
create or replace view proracle.intake_arm_scoreboard with (security_invoker = true) as
with current_results as (
    select c.fixture_id, c.actual_outcome
      from proracle.current_results c
)
select t.ticket_kind, p.arm,
       count(distinct p.ticket_id) as tickets,
       count(*) as picks_settled,
       count(*) filter (where p.pick = c.actual_outcome) as picks_right
  from proracle.ticket_arm_picks p
  join proracle.tickets t on t.id = p.ticket_id
  join current_results c on c.fixture_id = p.fixture_id
 where (select count(*) from proracle.ticket_fixtures f where f.ticket_id = t.id) = t.fixture_count
 group by t.ticket_kind, p.arm;

create or replace view proracle.intake_scoreboard with (security_invoker = true) as
with current_results as (
    select c.fixture_id, c.actual_outcome
      from proracle.current_results c
),
complete_tickets as (
    select t.id, t.ticket_kind
      from proracle.tickets t
     where (select count(*) from proracle.ticket_fixtures f where f.ticket_id = t.id) = t.fixture_count
       -- every arm present holds exactly one pick per fixture, and arms A and C are both there: a stopped
       -- append that left some arm short must not count (IMP-065)
       and not exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id
                        group by p.arm, p.arm_version having count(*) <> t.fixture_count)
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'A')
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'C')
),
settled as (
    select t.ticket_kind, p.ticket_id, p.fixture_id, p.arm, p.arm_version, p.pick,
           (p.adjustment is not null or p.forced) as adjusted, c.actual_outcome
      from proracle.ticket_arm_picks p
      join complete_tickets t on t.id = p.ticket_id
      join current_results c on c.fixture_id = p.fixture_id
)
select s.ticket_kind, s.arm, s.arm_version,
       count(distinct s.ticket_id) as tickets,
       count(*) as picks_settled,
       count(*) filter (where s.pick = s.actual_outcome) as picks_right,
       count(*) filter (where a.pick = s.actual_outcome) as a_right_same_fixtures,
       count(*) filter (where c.pick = s.actual_outcome) as c_right_same_fixtures,
       count(*) filter (where s.adjusted) as adjusted_settled,
       count(*) filter (where s.adjusted and s.pick = s.actual_outcome) as adjusted_right,
       count(*) filter (where s.adjusted and a.pick = s.actual_outcome) as a_right_on_adjusted
  from settled s
  left join settled a on a.ticket_id = s.ticket_id and a.fixture_id = s.fixture_id and a.arm = 'A'
  left join settled c on c.ticket_id = s.ticket_id and c.fixture_id = s.fixture_id and c.arm = 'C'
 group by s.ticket_kind, s.arm, s.arm_version;

create or replace view proracle.intake_recent_window with (security_invoker = true) as
with current_results as (
    select c.fixture_id, c.actual_outcome
      from proracle.current_results c
),
complete_tickets as (
    select t.id, t.ticket_kind
      from proracle.tickets t
     where (select count(*) from proracle.ticket_fixtures f where f.ticket_id = t.id) = t.fixture_count
       -- every arm present holds exactly one pick per fixture, and arms A and C are both there: a stopped
       -- append that left some arm short must not count (IMP-065)
       and not exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id
                        group by p.arm, p.arm_version having count(*) <> t.fixture_count)
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'A')
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'C')
),
settled as (
    select t.ticket_kind, p.ticket_id, p.fixture_id, p.arm, p.arm_version, p.pick, c.actual_outcome,
           case when p.kickoff_at >= now() - interval '28 days' then 'RECENT'
                when p.kickoff_at >= now() - interval '56 days' then 'PRIOR'
           end as window_name
      from proracle.ticket_arm_picks p
      join complete_tickets t on t.id = p.ticket_id
      join current_results c on c.fixture_id = p.fixture_id
     where p.kickoff_at >= now() - interval '56 days'
)
select s.ticket_kind, s.arm, s.arm_version, s.window_name,
       count(*) as picks_settled,
       count(*) filter (where s.pick = s.actual_outcome) as picks_right,
       count(*) filter (where a.pick = s.actual_outcome) as a_right_same_fixtures
  from settled s
  left join settled a on a.ticket_id = s.ticket_id and a.fixture_id = s.fixture_id and a.arm = 'A'
 group by s.ticket_kind, s.arm, s.arm_version, s.window_name;

create or replace view proracle.intake_slate_score with (security_invoker = true) as
with slate_rows as (
    select r.matched_fixture_id as fixture_id, r.home_odds, r.draw_odds, r.away_odds,
           i.id as read_id, i.received_at, r.position
      from proracle.intake_ticket_rows r
      join proracle.intake_tickets i on i.id = r.intake_id
     where i.kind = 'SLATE' and r.read_kind = 'SLATE' and r.matched_fixture_id is not null
),
-- each fixture once; it keeps the earliest upload that printed all three prices, else the earliest upload
fixtures_once as (
    select distinct on (fixture_id) fixture_id, home_odds, draw_odds, away_odds
      from slate_rows
     order by fixture_id, (home_odds is null), received_at, read_id, position
),
-- the rating model's earliest prediction made before kickoff (the model name the Python side scores)
model_pick as (
    select distinct on (p.fixture_id) p.fixture_id,
           case when p.home_win_probability >= p.draw_probability and p.home_win_probability >= p.away_win_probability then 'HOME_WIN'
                when p.draw_probability >= p.away_win_probability then 'DRAW'
                else 'AWAY_WIN' end as pick
      from proracle.predictions p
      join fixtures_once f on f.fixture_id = p.fixture_id
     where p.model_name = 'elo_davidson_recalibrated' and p.predicted_at < p.kickoff_at
     order by p.fixture_id, p.predicted_at, p.id
),
current_results as (
    select c.fixture_id, c.actual_outcome
      from proracle.current_results c
),
settled as (
    select f.fixture_id, m.pick, c.actual_outcome,
           (f.home_odds is not null) as has_prices,
           case when f.home_odds is null then null
                when f.home_odds <= f.draw_odds and f.home_odds <= f.away_odds then 'HOME_WIN'
                when f.draw_odds <= f.away_odds then 'DRAW'
                else 'AWAY_WIN' end as market_pick
      from fixtures_once f
      join model_pick m on m.fixture_id = f.fixture_id
      join current_results c on c.fixture_id = f.fixture_id
)
select (select count(distinct read_id) from slate_rows) as slate_reads,
       (select count(*) from fixtures_once) as fixtures,
       count(*) as settled,
       count(*) filter (where pick = actual_outcome) as model_hits,
       count(*) filter (where has_prices) as compared,
       count(*) filter (where has_prices and pick = actual_outcome) as compared_model_hits,
       count(*) filter (where has_prices and market_pick = actual_outcome) as compared_market_hits
  from settled;

create or replace view proracle.intake_window_summary with (security_invoker = true) as
with current_results as (
    select c.fixture_id, c.actual_outcome
      from proracle.current_results c
),
complete_tickets as (
    select t.id, t.ticket_kind
      from proracle.tickets t
     where (select count(*) from proracle.ticket_fixtures f where f.ticket_id = t.id) = t.fixture_count
       and not exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id
                        group by p.arm, p.arm_version having count(*) <> t.fixture_count)
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'A')
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'C')
),
settled as (
    select t.ticket_kind, p.ticket_id, p.fixture_id, p.arm, p.arm_version, p.pick, p.kickoff_at, c.actual_outcome
      from proracle.ticket_arm_picks p
      join complete_tickets t on t.id = p.ticket_id
      join current_results c on c.fixture_id = p.fixture_id
     where p.kickoff_at >= now() - interval '56 days'
),
windows(window_name, from_at, until_at) as (
    values ('LAST7', now() - interval '7 days', 'infinity'::timestamptz),
           ('LAST28', now() - interval '28 days', 'infinity'::timestamptz),
           ('PRIOR28', now() - interval '56 days', now() - interval '28 days')
)
select s.ticket_kind, s.arm, s.arm_version, w.window_name,
       count(*) as picks_settled,
       count(*) filter (where s.pick = s.actual_outcome) as picks_right,
       count(*) filter (where a.pick = s.actual_outcome) as a_right_same_fixtures
  from settled s
  join windows w on s.kickoff_at >= w.from_at and s.kickoff_at < w.until_at
  left join settled a on a.ticket_id = s.ticket_id and a.fixture_id = s.fixture_id and a.arm = 'A'
 group by s.ticket_kind, s.arm, s.arm_version, w.window_name;

create or replace view proracle.intake_ticket_hits with (security_invoker = true) as
with current_results as (
    select c.fixture_id, c.actual_outcome
      from proracle.current_results c
),
complete_tickets as (
    select t.id, t.ticket_kind, t.ticket_date, t.fixture_count
      from proracle.tickets t
     where (select count(*) from proracle.ticket_fixtures f where f.ticket_id = t.id) = t.fixture_count
       and not exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id
                        group by p.arm, p.arm_version having count(*) <> t.fixture_count)
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'A')
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'C')
)
select t.id as ticket_id, t.ticket_kind, t.ticket_date, p.arm, p.arm_version, t.fixture_count,
       count(*) as picks_settled,
       count(*) filter (where p.pick = c.actual_outcome) as picks_right,
       max(p.kickoff_at) as last_kickoff_at
  from proracle.ticket_arm_picks p
  join complete_tickets t on t.id = p.ticket_id
  join current_results c on c.fixture_id = p.fixture_id
 where p.kickoff_at >= now() - interval '56 days'
 group by t.id, t.ticket_kind, t.ticket_date, p.arm, p.arm_version, t.fixture_count;

-- 3. At most one first version per fixture. With results_one_successor_per_version_idx (at most one successor
--    per version) every fixture's versions form one straight chain with exactly one head. Production had no
--    fixture with two first versions when this was written (checked by SELECT on 2026-12-09); if one appears
--    before this is applied, the statement fails and the whole migration is refused, which is the intent.
create unique index if not exists results_one_first_version_per_fixture_idx
    on proracle.results (fixture_id)
    where supersedes_result_id is null;
