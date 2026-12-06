-- PRORACLE luck snapshots (docs/TICKETS.md, "The luck check"): the pooled luck check, the paired rule check
-- and the slate luck check, worked out in Python by proracle.luck_snapshot and stored as one small summary
-- row, so the intake function only reads and shows it (no statistics code in TypeScript).
--
-- Additive and safe to apply before the code that uses it: one new table, its policies and grants, nothing
-- else. Nothing the deployed function or the workflows read is changed. Idempotent: applying this file a
-- second time changes nothing. Rollback: supabase/tests/rollback_luck_snapshots.sql
--
-- Append-only: the restricted runtime role can read and insert; service_role (the intake function) can read
-- only; nobody can update or delete. One row per distinct set of inputs (input_digest is unique), so a
-- repeat of the same numbers writes nothing. The payload holds counts and fixed-template sentences only:
-- no names, no prices, no stakes.
create table if not exists proracle.luck_snapshots (
    id uuid primary key default gen_random_uuid(),
    computed_at timestamptz not null default now(),
    input_digest text not null unique check (input_digest ~ '^[0-9a-f]{64}$'),
    payload jsonb not null check (jsonb_typeof(payload) = 'object' and octet_length(payload::text) <= 30000)
);

create index if not exists luck_snapshots_computed_at_idx on proracle.luck_snapshots (computed_at desc);

comment on table proracle.luck_snapshots is
    'Append-only luck-check snapshots (counts and fixed sentences only), one per distinct set of inputs; written by proracle.luck_snapshot, read by the intake function.';

revoke all privileges on table proracle.luck_snapshots from public, anon, authenticated, service_role, proracle_runtime;
grant select on table proracle.luck_snapshots to service_role;
grant select, insert on table proracle.luck_snapshots to proracle_runtime;

alter table proracle.luck_snapshots enable row level security;

do $policies$
declare
    rule record;
begin
    for rule in
        select * from (values ('select'), ('insert')) as v(command)
    loop
        if not exists (
            select 1 from pg_policies
             where schemaname = 'proracle' and tablename = 'luck_snapshots'
               and policyname = 'proracle_runtime_' || rule.command || '_luck_snapshots'
        ) then
            if rule.command = 'select' then
                create policy proracle_runtime_select_luck_snapshots on proracle.luck_snapshots
                    for select to proracle_runtime using (true);
            else
                create policy proracle_runtime_insert_luck_snapshots on proracle.luck_snapshots
                    for insert to proracle_runtime with check (true);
            end if;
        end if;
    end loop;
end
$policies$;
