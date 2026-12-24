-- PRORACLE: results of jackpot card matches that the results provider does not give, and the log around them.
--
--   jackpot_found_results  insert-only: one row per card read, match number and source ('web' or 'screenshot').
--                          Kept apart from proracle.results on purpose: nothing here reaches training or grading.
--   jackpot_result_log     insert-only: what the first result message showed (FIRST), who has searched the web
--                          (SEARCHED_LOCAL, SEARCHED_JOB) and the single correction (CORRECTING, CORRECTED,
--                          CORRECTION_ALERTED).
--
-- Additive and repeatable: create ... if not exists only; nothing is updated or deleted.
-- Rollback: supabase/tests/rollback_jackpot_found_results.sql

create table if not exists proracle.jackpot_found_results (
    id uuid primary key default gen_random_uuid(),
    intake_id uuid not null references proracle.intake_tickets(id) on delete restrict,
    position integer not null check (position between 1 and 17),
    source text not null check (source in ('web', 'screenshot')),
    outcome text not null check (outcome in ('HOME_WIN', 'DRAW', 'AWAY_WIN')),
    home_score integer not null check (home_score between 0 and 99),
    away_score integer not null check (away_score between 0 and 99),
    pages jsonb not null default '[]'::jsonb,
    recorded_at timestamptz not null default now(),
    unique (intake_id, position, source),
    check (outcome = case when home_score > away_score then 'HOME_WIN'
                          when home_score < away_score then 'AWAY_WIN' else 'DRAW' end)
);

create table if not exists proracle.jackpot_result_log (
    id uuid primary key default gen_random_uuid(),
    intake_id uuid not null references proracle.intake_tickets(id) on delete restrict,
    state text not null check (state in ('FIRST', 'SEARCHED_LOCAL', 'SEARCHED_JOB', 'CORRECTING', 'CORRECTED',
                                         'CORRECTION_ALERTED')),
    outcomes text check (outcomes ~ '^[HDA?]{17}$'),
    recorded_at timestamptz not null default now(),
    unique (intake_id, state)
);

comment on table proracle.jackpot_found_results is
    'Insert-only results found by web search or a results screenshot, for jackpot card messages only.';
comment on table proracle.jackpot_result_log is
    'Insert-only log of the first result message, the web searches and the one correction of a jackpot card.';

revoke all privileges on table proracle.jackpot_found_results, proracle.jackpot_result_log
    from public, anon, authenticated, service_role, proracle_runtime;
grant select, insert on table proracle.jackpot_found_results, proracle.jackpot_result_log
    to proracle_runtime, service_role;

alter table proracle.jackpot_found_results enable row level security;
alter table proracle.jackpot_result_log enable row level security;

do $policies$
declare
    t text;
begin
    foreach t in array array['jackpot_found_results', 'jackpot_result_log'] loop
        if not exists (select 1 from pg_policies where schemaname = 'proracle' and tablename = t
                       and policyname = 'proracle_runtime_select_' || t) then
            execute format('create policy %I on proracle.%I for select to proracle_runtime using (true)',
                           'proracle_runtime_select_' || t, t);
        end if;
        if not exists (select 1 from pg_policies where schemaname = 'proracle' and tablename = t
                       and policyname = 'proracle_runtime_insert_' || t) then
            execute format('create policy %I on proracle.%I for insert to proracle_runtime with check (true)',
                           'proracle_runtime_insert_' || t, t);
        end if;
    end loop;
end
$policies$;

notify pgrst, 'reload schema';
