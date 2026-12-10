-- PRORACLE: write a ticket, its fixtures and its arm picks in one transaction (IMP-117).
--
-- Until now a ticket was written in three separate requests (ticket, fixtures, picks). A failure after the
-- first left a ticket head with missing fixtures or picks, and the existence check, which looked only for the
-- head row, told every retry that the ticket already existed, so it was never repaired.
--
-- proracle.write_ticket does all three inserts in ONE transaction, so a failure leaves nothing behind. It is
-- idempotent: a ticket that already exists and is complete returns 'EXISTS' and changes nothing; a ticket
-- that exists but is incomplete (written by the old path before this migration) raises an error instead of
-- being hidden or silently rewritten. Concurrent runs for the same ticket are serialised by an advisory lock.
--
-- "Complete" means: every fixture of the ticket is stored and arms A and C each hold one pick per fixture.
-- Arm B is NOT required to match, because a league-scoped rule writes fewer arm B rows by design.
--
-- Security: SECURITY INVOKER, so every insert runs with the caller's own privileges and policies; the
-- function adds no privilege. search_path is pinned. Execute goes only to the two roles that insert tickets
-- today (proracle_runtime and service_role). Additive: no table, column, view or grant is changed.
-- Old callers keep working (the adapter falls back to the three-request path while the function is absent).
-- Rollback: supabase/tests/rollback_write_ticket.sql

create or replace function proracle.write_ticket(p_ticket jsonb, p_fixtures jsonb, p_picks jsonb)
returns text
language plpgsql
security invoker
set search_path = pg_catalog, pg_temp
as $$
declare
    v_id uuid := (p_ticket ->> 'id')::uuid;
    v_intake uuid := nullif(p_ticket ->> 'intake_id', '')::uuid;
    v_count integer := (p_ticket ->> 'fixture_count')::integer;
    v_existing uuid;
    v_existing_count integer;
    n_fixtures integer;
    n_a integer;
    n_c integer;
begin
    if v_id is null or v_count is null or v_count < 1 then
        raise exception 'write_ticket: the ticket needs an id and a fixture_count' using errcode = '22023';
    end if;

    -- One writer per ticket at a time; a second run waits, then sees the first run's committed ticket.
    perform pg_advisory_xact_lock(hashtextextended('proracle.write_ticket:' || v_id::text, 0));
    -- The same intake under another id is the same ticket: serialise on the intake too (same lock order always).
    if v_intake is not null then
        perform pg_advisory_xact_lock(hashtextextended('proracle.write_ticket.intake:' || v_intake::text, 0));
    end if;

    select t.id, t.fixture_count into v_existing, v_existing_count
      from proracle.tickets t
     where t.id = v_id or (v_intake is not null and t.intake_id = v_intake)
     limit 1;

    if v_existing is not null then
        select count(*) into n_fixtures from proracle.ticket_fixtures f where f.ticket_id = v_existing;
        select count(*) filter (where p.arm = 'A'), count(*) filter (where p.arm = 'C')
          into n_a, n_c
          from proracle.ticket_arm_picks p
         where p.ticket_id = v_existing and p.arm in ('A', 'C');
        if n_fixtures = v_existing_count and n_a = v_existing_count and n_c = v_existing_count then
            return 'EXISTS';
        end if;
        raise exception 'write_ticket: ticket % exists but is incomplete (stranded by an earlier partial write)', v_existing
            using errcode = 'PR001';
    end if;

    insert into proracle.tickets (
        id, ticket_date, ticket_kind, design_version, seed, pool_size, fixture_count, frozen_at,
        intake_id, last_kickoff_at, review_due_at
    )
    select x.id, x.ticket_date, x.ticket_kind, x.design_version, x.seed, x.pool_size, x.fixture_count,
           x.frozen_at, x.intake_id, x.last_kickoff_at, x.review_due_at
      from jsonb_to_record(p_ticket) as x(
          id uuid, ticket_date date, ticket_kind text, design_version text, seed text, pool_size integer,
          fixture_count smallint, frozen_at timestamptz, intake_id uuid, last_kickoff_at timestamptz,
          review_due_at timestamptz
      );

    insert into proracle.ticket_fixtures (ticket_id, fixture_id, position)
    select v_id, x.fixture_id, x.position
      from jsonb_to_recordset(p_fixtures) as x(fixture_id uuid, position smallint);

    insert into proracle.ticket_arm_picks (
        ticket_id, fixture_id, arm, arm_version, pick, forced, score, source_prediction_id,
        kickoff_at, frozen_at, adjustment
    )
    select v_id, x.fixture_id, x.arm, x.arm_version, x.pick, coalesce(x.forced, false), x.score,
           x.source_prediction_id, x.kickoff_at, x.frozen_at, x.adjustment
      from jsonb_to_recordset(p_picks) as x(
          fixture_id uuid, arm text, arm_version text, pick text, forced boolean, score numeric,
          source_prediction_id uuid, kickoff_at timestamptz, frozen_at timestamptz, adjustment text
      );

    -- The payload must describe a complete ticket; otherwise the whole transaction is undone.
    select count(*) into n_fixtures from proracle.ticket_fixtures f where f.ticket_id = v_id;
    select count(*) filter (where p.arm = 'A'), count(*) filter (where p.arm = 'C')
      into n_a, n_c
      from proracle.ticket_arm_picks p
     where p.ticket_id = v_id and p.arm in ('A', 'C');
    if n_fixtures <> v_count or n_a <> v_count or n_c <> v_count then
        raise exception 'write_ticket: the payload is not a complete ticket (fixtures %, arm A %, arm C %, expected %)',
            n_fixtures, n_a, n_c, v_count using errcode = '22023';
    end if;

    return 'CREATED';
end;
$$;

comment on function proracle.write_ticket(jsonb, jsonb, jsonb) is
    'Writes a ticket, its fixtures and its arm picks in one transaction. Idempotent: CREATED, or EXISTS for a complete ticket; raises for a stranded incomplete one. SECURITY INVOKER (IMP-117).';

revoke all on function proracle.write_ticket(jsonb, jsonb, jsonb) from public, anon, authenticated;
grant execute on function proracle.write_ticket(jsonb, jsonb, jsonb) to proracle_runtime, service_role;

notify pgrst, 'reload schema';
