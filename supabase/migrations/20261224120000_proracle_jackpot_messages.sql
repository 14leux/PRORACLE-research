-- PRORACLE: the send log of the jackpot card result message (one per card).
--
--   jackpot_messages   insert-only: one row per card read and state. SENDING is written before the send, SENT after it,
--                      ALERTED when the send failed. A card with any row is never sent again.
--
-- Additive and repeatable: create ... if not exists only; nothing is updated or deleted.
-- Rollback: supabase/tests/rollback_jackpot_messages.sql

create table if not exists proracle.jackpot_messages (
    id uuid primary key default gen_random_uuid(),
    intake_id uuid not null references proracle.intake_tickets(id) on delete restrict,
    state text not null check (state in ('SENDING', 'SENT', 'ALERTED')),
    recorded_at timestamptz not null default now(),
    unique (intake_id, state)
);

comment on table proracle.jackpot_messages is
    'Insert-only send log of the jackpot card result message. SENDING before the send, SENT after, ALERTED if it failed.';

revoke all privileges on table proracle.jackpot_messages
    from public, anon, authenticated, service_role, proracle_runtime;
grant select, insert on table proracle.jackpot_messages to proracle_runtime, service_role;

alter table proracle.jackpot_messages enable row level security;

do $policies$
begin
    if not exists (select 1 from pg_policies where schemaname = 'proracle' and tablename = 'jackpot_messages'
                   and policyname = 'proracle_runtime_select_jackpot_messages') then
        create policy proracle_runtime_select_jackpot_messages on proracle.jackpot_messages
            for select to proracle_runtime using (true);
    end if;
    if not exists (select 1 from pg_policies where schemaname = 'proracle' and tablename = 'jackpot_messages'
                   and policyname = 'proracle_runtime_insert_jackpot_messages') then
        create policy proracle_runtime_insert_jackpot_messages on proracle.jackpot_messages
            for insert to proracle_runtime with check (true);
    end if;
end
$policies$;

notify pgrst, 'reload schema';
