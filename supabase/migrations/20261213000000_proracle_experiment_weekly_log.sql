-- PRORACLE: the send log of the weekly long-ticket message (design lt-v1, DECISION 280; pre-registration 18.1).
--
--   experiment_weekly_log   insert-only: one row per week and state. SENDING is written before the weekly message is sent,
--                           SENT after it, ALERTED once when a run finds SENDING with no SENT. Telegram has no idempotency
--                           key and the bot cannot list what it sent, so a run that finds SENDING never sends again; the
--                           operator checks Telegram, resends by hand if needed and records SENT.
--
-- Additive and repeatable: create ... if not exists only; nothing is updated or deleted.
-- Rollback: supabase/tests/rollback_experiment_weekly_log.sql

create table if not exists proracle.experiment_weekly_log (
    id uuid primary key default gen_random_uuid(),
    week_start date not null,
    state text not null check (state in ('SENDING', 'SENT', 'ALERTED')),
    recorded_at timestamptz not null default now(),
    unique (week_start, state),
    check (extract(isodow from week_start) = 1)
);

comment on table proracle.experiment_weekly_log is
    'Insert-only send log of the weekly long-ticket message. week_start is the Monday (EAT) of the week reported. SENDING before the send, SENT after, ALERTED once if a run finds SENDING without SENT.';

revoke all privileges on table proracle.experiment_weekly_log
    from public, anon, authenticated, service_role, proracle_runtime;
grant select, insert on table proracle.experiment_weekly_log to proracle_runtime, service_role;

alter table proracle.experiment_weekly_log enable row level security;

do $policies$
declare
    action text;
begin
    foreach action in array array['select', 'insert'] loop
        if not exists (
            select 1 from pg_policies
             where schemaname = 'proracle' and tablename = 'experiment_weekly_log'
               and policyname = 'proracle_runtime_' || action || '_experiment_weekly_log'
        ) then
            if action = 'select' then
                create policy proracle_runtime_select_experiment_weekly_log on proracle.experiment_weekly_log
                    for select to proracle_runtime using (true);
            else
                create policy proracle_runtime_insert_experiment_weekly_log on proracle.experiment_weekly_log
                    for insert to proracle_runtime with check (true);
            end if;
        end if;
    end loop;
end
$policies$;

notify pgrst, 'reload schema';
