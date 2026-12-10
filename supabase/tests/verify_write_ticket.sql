-- Run via psql against a disposable local Supabase database after `supabase db reset --local`.
-- Verifies the write-ticket migration (20261210000000, IMP-117). Rolls back everything it writes.
-- Any failed expectation raises an exception and stops psql (use -v ON_ERROR_STOP=1).
--
-- Proves: the function is SECURITY INVOKER with a pinned search_path and execute only for the two roles that
-- insert today; a fault in the middle of a write (a bad pick row) leaves no ticket, no fixtures and no picks;
-- a retry after that fault creates exactly one complete ticket; repeating the call returns EXISTS and changes
-- nothing; a stranded incomplete ticket (made by hand, as the old three-request path could) raises instead of
-- being hidden; a league-scoped arm B with fewer picks than fixtures is a complete ticket; the runtime role can
-- call it (row-level policies allow its inserts). The concurrent-run proof needs two sessions, so it is
-- not in this single-session script: the pull request reports a parallel run (8 simultaneous callers, one ticket).
begin;

do $verify$
declare
    g1 constant uuid := '00000000-0000-4000-8000-0000000000a1';
    g2 constant uuid := '00000000-0000-4000-8000-0000000000a2';
    pr1 constant uuid := '00000000-0000-4000-8000-0000000000a3';
    pr2 constant uuid := '00000000-0000-4000-8000-0000000000a4';
    tk1 constant uuid := '00000000-0000-4000-8000-0000000000b1';
    tk2 constant uuid := '00000000-0000-4000-8000-0000000000b2';
    tk3 constant uuid := '00000000-0000-4000-8000-0000000000b3';
    tk4 constant uuid := '00000000-0000-4000-8000-0000000000b4';
    tk5 constant uuid := '00000000-0000-4000-8000-0000000000b5';
    tk6 constant uuid := '00000000-0000-4000-8000-0000000000b6';
    i1 constant uuid := '00000000-0000-4000-8000-0000000000c1';
    i2 constant uuid := '00000000-0000-4000-8000-0000000000c2';
    frozen text := to_char(now() - interval '6 days', 'YYYY-MM-DD"T"HH24:MI:SS"Z"');
    kick text := to_char(now() - interval '5 days', 'YYYY-MM-DD"T"HH24:MI:SS"Z"');
    head jsonb;
    fixtures jsonb;
    picks jsonb;
    bad_picks jsonb;
    answer text;
    n int;
    failed boolean;
begin
    insert into proracle.fixtures (id, home_team, away_team, kickoff_at, source_name, source_event_key) values
        (g1, 'W1', 'X1', now() - interval '5 days', 'synthetic', 'wt-1'),
        (g2, 'W2', 'X2', now() - interval '5 days', 'synthetic', 'wt-2');
    insert into proracle.predictions (
        id, fixture_id, contract_version, predicted_at, kickoff_at, model_provider, model_name,
        model_version, prompt_version, input_schema_version, input_snapshot_hash,
        home_win_probability, draw_probability, away_win_probability
    ) values
        (pr1, g1, '1.0', now() - interval '7 days', now() - interval '5 days', 'synthetic', 'test-model', '1', 'p', 'features-v1', repeat('a', 64), 0.5, 0.3, 0.2),
        (pr2, g2, '1.0', now() - interval '7 days', now() - interval '5 days', 'synthetic', 'test-model', '1', 'p', 'features-v1', repeat('b', 64), 0.5, 0.3, 0.2);

    fixtures := jsonb_build_array(
        jsonb_build_object('fixture_id', g1, 'position', 1),
        jsonb_build_object('fixture_id', g2, 'position', 2));
    picks := jsonb_build_array(
        jsonb_build_object('fixture_id', g1, 'arm', 'A', 'arm_version', 'rating-v1', 'pick', 'HOME_WIN', 'forced', false, 'score', 0.5, 'source_prediction_id', pr1, 'kickoff_at', kick, 'frozen_at', frozen, 'adjustment', null),
        jsonb_build_object('fixture_id', g2, 'arm', 'A', 'arm_version', 'rating-v1', 'pick', 'HOME_WIN', 'forced', false, 'score', 0.5, 'source_prediction_id', pr2, 'kickoff_at', kick, 'frozen_at', frozen, 'adjustment', null),
        jsonb_build_object('fixture_id', g1, 'arm', 'C', 'arm_version', 'draw-score-v1', 'pick', 'DRAW', 'forced', true, 'score', 0.7, 'source_prediction_id', null, 'kickoff_at', kick, 'frozen_at', frozen, 'adjustment', null),
        jsonb_build_object('fixture_id', g2, 'arm', 'C', 'arm_version', 'draw-score-v1', 'pick', 'HOME_WIN', 'forced', false, 'score', 0.1, 'source_prediction_id', null, 'kickoff_at', kick, 'frozen_at', frozen, 'adjustment', null));
    head := jsonb_build_object('id', tk1, 'ticket_date', '2030-01-01', 'ticket_kind', 'SIMULATED', 'design_version', 'wt-v1',
                               'seed', 'wt-seed', 'pool_size', 2, 'fixture_count', 2, 'frozen_at', frozen);

    -- 1. SECURITY INVOKER with a pinned search_path, and who may execute it.
    if (select p.prosecdef from pg_proc p where p.oid = 'proracle.write_ticket(jsonb,jsonb,jsonb)'::regprocedure) then
        raise exception 'invoker check failed: the function is SECURITY DEFINER';
    end if;
    if not exists (select 1 from pg_proc p where p.oid = 'proracle.write_ticket(jsonb,jsonb,jsonb)'::regprocedure
                      and p.proconfig @> array['search_path=pg_catalog, pg_temp']) then
        raise exception 'invoker check failed: search_path is not pinned';
    end if;
    foreach answer in array array['anon', 'authenticated'] loop
        if has_function_privilege(answer, 'proracle.write_ticket(jsonb,jsonb,jsonb)', 'execute') then
            raise exception 'invoker check failed: % can execute the function', answer;
        end if;
    end loop;
    if has_function_privilege('public', 'proracle.write_ticket(jsonb,jsonb,jsonb)', 'execute') then
        raise exception 'invoker check failed: PUBLIC can execute the function';
    end if;
    foreach answer in array array['proracle_runtime', 'service_role'] loop
        if not has_function_privilege(answer, 'proracle.write_ticket(jsonb,jsonb,jsonb)', 'execute') then
            raise exception 'invoker check failed: % cannot execute the function', answer;
        end if;
    end loop;

    -- 2. A fault in the middle of the write (a pick whose arm is not allowed) leaves nothing behind.
    bad_picks := picks || jsonb_build_array(
        jsonb_build_object('fixture_id', g1, 'arm', 'Z', 'arm_version', 'x', 'pick', 'DRAW', 'forced', false, 'score', 0.5, 'source_prediction_id', null, 'kickoff_at', kick, 'frozen_at', frozen, 'adjustment', null));
    failed := false;
    begin
        perform proracle.write_ticket(head, fixtures, bad_picks);
    exception when others then
        failed := true;
        if sqlstate not in ('23514', '22P02') then
            raise exception 'fault check failed: wrong reason (% %)', sqlstate, sqlerrm;
        end if;
    end;
    if not failed then
        raise exception 'fault check failed: the bad payload was accepted';
    end if;
    select count(*) into n from proracle.tickets where id = tk1;
    if n <> 0 then raise exception 'fault check failed: a ticket head was left behind'; end if;
    select count(*) into n from proracle.ticket_fixtures where ticket_id = tk1;
    if n <> 0 then raise exception 'fault check failed: fixtures were left behind'; end if;
    select count(*) into n from proracle.ticket_arm_picks where ticket_id = tk1;
    if n <> 0 then raise exception 'fault check failed: picks were left behind'; end if;

    -- 3. The retry after the fault creates exactly one complete ticket, and repeating it changes nothing.
    answer := proracle.write_ticket(head, fixtures, picks);
    if answer <> 'CREATED' then raise exception 'retry check failed: expected CREATED, got %', answer; end if;
    answer := proracle.write_ticket(head, fixtures, picks);
    if answer <> 'EXISTS' then raise exception 'retry check failed: expected EXISTS, got %', answer; end if;
    select count(*) into n from proracle.tickets where id = tk1;
    if n <> 1 then raise exception 'retry check failed: % ticket rows', n; end if;
    select count(*) into n from proracle.ticket_fixtures where ticket_id = tk1;
    if n <> 2 then raise exception 'retry check failed: % fixture rows', n; end if;
    select count(*) into n from proracle.ticket_arm_picks where ticket_id = tk1;
    if n <> 4 then raise exception 'retry check failed: % pick rows', n; end if;

    -- 4. A payload that is not a complete ticket is refused and undone (arm C missing).
    failed := false;
    begin
        perform proracle.write_ticket(
            jsonb_set(jsonb_set(head, '{id}', to_jsonb(tk2::text)), '{ticket_date}', to_jsonb('2030-01-05'::text)),
            fixtures, jsonb_build_array(picks -> 0, picks -> 1));
    exception when others then
        failed := true;
        if sqlerrm not like '%not a complete ticket%' then
            raise exception 'completeness check failed: refused for the wrong reason (% %)', sqlstate, sqlerrm;
        end if;
    end;
    if not failed then raise exception 'completeness check failed: a ticket without arm C was accepted'; end if;
    select count(*) into n from proracle.tickets where id = tk2;
    if n <> 0 then raise exception 'completeness check failed: the refused ticket left a head row'; end if;

    -- 5. A stranded incomplete ticket (a head with no fixtures, as the old three-request path could leave)
    --    raises on a retry instead of being reported as existing.
    insert into proracle.tickets (id, ticket_date, ticket_kind, design_version, seed, pool_size, fixture_count, frozen_at)
    values (tk3, '2030-01-02', 'SIMULATED', 'wt-v1', 'wt-seed-2', 2, 2, now() - interval '6 days');
    failed := false;
    begin
        perform proracle.write_ticket(
            jsonb_set(jsonb_set(head, '{id}', to_jsonb(tk3::text)), '{ticket_date}', to_jsonb('2030-01-02'::text)),
            fixtures, picks);
    exception when others then
        failed := true;
        if sqlstate <> 'PR001' or sqlerrm not like '%stranded%' then
            raise exception 'stranded check failed: wrong error: % %', sqlstate, sqlerrm;
        end if;
    end;
    if not failed then raise exception 'stranded check failed: the incomplete ticket was reported as existing or rewritten'; end if;
    select count(*) into n from proracle.ticket_fixtures where ticket_id = tk3;
    if n <> 0 then raise exception 'stranded check failed: the stranded ticket was modified'; end if;

    -- 6. A league-scoped arm B with fewer picks than fixtures is still a complete ticket: write it, repeat it.
    delete from proracle.tickets where id = tk3;
    answer := proracle.write_ticket(
        jsonb_set(jsonb_set(head, '{id}', to_jsonb(tk3::text)), '{ticket_date}', to_jsonb('2030-01-03'::text)),
        fixtures,
        picks || jsonb_build_array(jsonb_build_object('fixture_id', g1, 'arm', 'B', 'arm_version', 'rule-v9', 'pick', 'DRAW', 'forced', false, 'score', null, 'source_prediction_id', null, 'kickoff_at', kick, 'frozen_at', frozen, 'adjustment', 'FORCED_DRAW')));
    if answer <> 'CREATED' then raise exception 'league-scoped check failed: expected CREATED, got %', answer; end if;
    answer := proracle.write_ticket(
        jsonb_set(jsonb_set(head, '{id}', to_jsonb(tk3::text)), '{ticket_date}', to_jsonb('2030-01-03'::text)),
        fixtures, picks);
    if answer <> 'EXISTS' then raise exception 'league-scoped check failed: expected EXISTS, got %', answer; end if;

    -- 7. The restricted runtime role can call it; its row-level policies allow the inserts.
    delete from proracle.ticket_arm_picks where ticket_id = tk3;
    delete from proracle.ticket_fixtures where ticket_id = tk3;
    delete from proracle.tickets where id = tk3;
    set local role proracle_runtime;
    answer := proracle.write_ticket(
        jsonb_set(jsonb_set(head, '{id}', to_jsonb(tk3::text)), '{ticket_date}', to_jsonb('2030-01-04'::text)),
        fixtures, picks);
    reset role;
    if answer <> 'CREATED' then raise exception 'runtime-role check failed: expected CREATED, got %', answer; end if;

    -- 8. A screenshot ticket is found by its intake as well as by its id: the same intake under another ticket id
    --    is EXISTS (one ticket for the intake), and a half-written head for an intake raises under any id.
    insert into proracle.intake_updates (update_id, kind) values (990001, 'IMAGE'), (990002, 'IMAGE');
    insert into proracle.intake_tickets (id, update_id, ticket_date, source_kind, vision_model, rows_read, rows_kept, rows_matched)
    values (i1, 990001, '2030-01-06', 'IMAGE', 'synthetic', 2, 2, 2),
           (i2, 990002, '2030-01-06', 'IMAGE', 'synthetic', 2, 2, 2);
    answer := proracle.write_ticket(
        head || jsonb_build_object('id', tk4, 'ticket_kind', 'SCREENSHOT', 'design_version', 'wt-shot', 'intake_id', i1),
        fixtures, picks);
    if answer <> 'CREATED' then raise exception 'intake check failed: expected CREATED, got %', answer; end if;
    answer := proracle.write_ticket(
        head || jsonb_build_object('id', tk5, 'ticket_kind', 'SCREENSHOT', 'design_version', 'wt-shot', 'intake_id', i1),
        fixtures, picks);
    if answer <> 'EXISTS' then raise exception 'intake check failed: same intake, other id: expected EXISTS, got %', answer; end if;
    select count(*) into n from proracle.tickets where intake_id = i1;
    if n <> 1 then raise exception 'intake check failed: % tickets for one intake', n; end if;
    select count(*) into n from proracle.tickets where id = tk5;
    if n <> 0 then raise exception 'intake check failed: a second ticket row was written for the intake'; end if;
    insert into proracle.tickets (id, ticket_date, ticket_kind, design_version, seed, pool_size, fixture_count, frozen_at, intake_id)
    values (tk6, '2030-01-07', 'SCREENSHOT', 'wt-shot', 'wt-seed-3', 2, 2, now() - interval '6 days', i2);
    failed := false;
    begin
        perform proracle.write_ticket(
            head || jsonb_build_object('id', tk5, 'ticket_kind', 'SCREENSHOT', 'design_version', 'wt-shot', 'intake_id', i2),
            fixtures, picks);
    exception when others then
        failed := true;
        if sqlstate <> 'PR001' then raise exception 'intake check failed: wrong error % %', sqlstate, sqlerrm; end if;
    end;
    if not failed then raise exception 'intake check failed: a stranded head for the intake was ignored'; end if;

    raise notice 'verify_write_ticket: all checks passed (invoker, fault, retry, completeness, stranded, league-scoped, runtime role, intake)';
end
$verify$;

rollback;
