-- Run via psql against a disposable local database (after `supabase db reset --local`, or a throwaway
-- cluster with every migration applied, see docs/DATABASE.md). It expects no tickets and no intake reads of
-- its own beforehand, like the other verify scripts.
-- Verifies the current results migration (20261209000000):
--   1. proracle.current_results on the correction matrix: valid->valid (the correction wins), invalid->valid
--      (the successor wins), valid->invalid head (no current result; the predecessor is NOT used), invalid
--      alone (none), invalid->invalid->valid (the last wins), valid->VOID (not final: nothing counted), a head
--      available exactly at kickoff (counts), and source_retrieved_at taking precedence over observed_at;
--   2. a second first version for a fixture is refused by the new unique index;
--   3. each of the six result-reading views, on a ticket and a slate: with nothing quarantined its output is
--      identical to the pre-migration rule (status FINAL and not superseded), and once a fixture's head is
--      quarantined that fixture is left out (and only that fixture);
--   4. structure and privileges: the six views read results only through proracle.current_results, all seven
--      run as the caller, service_role reads them and nobody else does.
-- Rolls back everything it writes. Any failed expectation raises an exception and stops psql
-- (use -v ON_ERROR_STOP=1).
begin;

do $verify$
declare
    k1 constant uuid := '00000000-0000-4000-8000-00000000e001';  -- valid -> valid
    k2 constant uuid := '00000000-0000-4000-8000-00000000e002';  -- invalid -> valid (the production case)
    k3 constant uuid := '00000000-0000-4000-8000-00000000e003';  -- valid -> invalid head
    k4 constant uuid := '00000000-0000-4000-8000-00000000e004';  -- invalid alone
    k5 constant uuid := '00000000-0000-4000-8000-00000000e005';  -- invalid -> invalid -> valid
    k6 constant uuid := '00000000-0000-4000-8000-00000000e006';  -- valid -> VOID
    k7 constant uuid := '00000000-0000-4000-8000-00000000e007';  -- available exactly at kickoff
    g1 constant uuid := '00000000-0000-4000-8000-00000000e101';  -- view scenario: stays valid
    g2 constant uuid := '00000000-0000-4000-8000-00000000e102';  -- view scenario: head quarantined later
    t1 constant uuid := '00000000-0000-4000-8000-00000000e201';
    pg1 constant uuid := '00000000-0000-4000-8000-00000000e301';
    pg2 constant uuid := '00000000-0000-4000-8000-00000000e302';
    six constant text[] := array['intake_arm_scoreboard', 'intake_scoreboard', 'intake_recent_window',
                                 'intake_slate_score', 'intake_window_summary', 'intake_ticket_hits'];
    ko timestamptz := date_trunc('minute', now()) - interval '10 days';
    a uuid;
    b uuid;
    c uuid;
    head2 uuid;
    read_s uuid;
    new_body text;
    old_body constant text :=
        'select r.fixture_id, r.id as result_id, r.status, r.actual_outcome, '
        || 'coalesce(r.source_retrieved_at, r.observed_at) as available_at, f.kickoff_at '
        || 'from proracle.results r join proracle.fixtures f on f.id = r.fixture_id '
        || 'where r.status = ''FINAL'' '
        || 'and not exists (select 1 from proracle.results s where s.supersedes_result_id = r.id)';
    snap_new_clean jsonb;
    snap_old_clean jsonb;
    snap_new_q jsonb;
    snap_old_q jsonb;
    got record;
    j jsonb;
    n int;
    v text;

begin
    if exists (select 1 from proracle.tickets) or exists (select 1 from proracle.intake_tickets) then
        raise exception 'run this on a disposable database with no tickets or intake reads';
    end if;

    -- 1. The matrix --------------------------------------------------------------------------------------
    insert into proracle.fixtures (id, home_team, away_team, kickoff_at, source_name, source_event_key)
    select x.id, 'H' || x.n, 'A' || x.n, ko, 'synthetic', 'cr-' || x.n
      from (values (k1, 1), (k2, 2), (k3, 3), (k4, 4), (k5, 5), (k6, 6), (k7, 7)) as x(id, n);

    -- k1: valid -> valid: the correction wins
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name)
    values (k1, 'FINAL', 'HOME_WIN', ko + interval '3 hours', ko + interval '3 hours', 'synthetic') returning id into a;
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name, supersedes_result_id)
    values (k1, 'FINAL', 'AWAY_WIN', ko + interval '1 day', ko + interval '1 day', 'synthetic', a) returning id into b;
    -- k2: invalid (stored before kickoff) -> valid: the successor wins
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name)
    values (k2, 'FINAL', 'HOME_WIN', ko - interval '1 hour', ko - interval '1 hour', 'synthetic') returning id into a;
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name, supersedes_result_id)
    values (k2, 'FINAL', 'DRAW', ko + interval '3 hours', ko + interval '3 hours', 'synthetic', a);
    -- k3: valid -> invalid head (observed after kickoff, but retrieved from the source before it): no current
    --     result, and the valid predecessor must NOT stand in
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name)
    values (k3, 'FINAL', 'HOME_WIN', ko + interval '3 hours', ko + interval '3 hours', 'synthetic') returning id into a;
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name, source_retrieved_at, supersedes_result_id)
    values (k3, 'FINAL', 'AWAY_WIN', ko + interval '1 day', ko + interval '1 day', 'synthetic', ko - interval '2 hours', a);
    -- k4: invalid alone
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name)
    values (k4, 'FINAL', 'DRAW', ko - interval '1 hour', ko - interval '1 hour', 'synthetic');
    -- k5: invalid -> invalid -> valid: the last wins
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name)
    values (k5, 'FINAL', 'HOME_WIN', ko - interval '3 hours', ko - interval '3 hours', 'synthetic') returning id into a;
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name, supersedes_result_id)
    values (k5, 'FINAL', 'DRAW', ko - interval '2 hours', ko - interval '2 hours', 'synthetic', a) returning id into b;
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name, supersedes_result_id)
    values (k5, 'FINAL', 'AWAY_WIN', ko + interval '4 hours', ko + interval '4 hours', 'synthetic', b) returning id into c;
    -- k6: valid FINAL -> VOID: the head is not final, nothing is counted (and the FINAL predecessor is not used)
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name)
    values (k6, 'FINAL', 'HOME_WIN', ko + interval '3 hours', ko + interval '3 hours', 'synthetic') returning id into a;
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name, supersedes_result_id)
    values (k6, 'VOID', null, ko + interval '1 day', null, 'synthetic', a);
    -- k7: source_retrieved_at exactly at kickoff (observed_at earlier): available at kickoff, so it counts
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name, source_retrieved_at)
    values (k7, 'FINAL', 'DRAW', ko - interval '1 hour', ko + interval '2 hours', 'synthetic', ko);

    execute 'set local role service_role';
    select count(*) into n from proracle.current_results where fixture_id in (k1, k2, k3, k4, k5, k6, k7);
    if n <> 4 then raise exception 'expected current results for k1, k2, k5, k7 only, got %', n; end if;
    select count(*) into n from proracle.current_results where fixture_id = k1 and actual_outcome = 'AWAY_WIN' and status = 'FINAL'
       and available_at = ko + interval '1 day' and kickoff_at = ko;
    if n <> 1 then raise exception 'k1: valid -> valid must give the correction'; end if;
    select count(*) into n from proracle.current_results where fixture_id = k2 and actual_outcome = 'DRAW';
    if n <> 1 then raise exception 'k2: invalid -> valid must give the successor'; end if;
    select count(*) into n from proracle.current_results where fixture_id = k3;
    if n <> 0 then raise exception 'k3: an invalid head must give no current result (no fallback to the predecessor)'; end if;
    select count(*) into n from proracle.current_results where fixture_id = k4;
    if n <> 0 then raise exception 'k4: an invalid lone result must give no current result'; end if;
    select count(*) into n from proracle.current_results where fixture_id = k5 and result_id = c and actual_outcome = 'AWAY_WIN';
    if n <> 1 then raise exception 'k5: invalid -> invalid -> valid must give the last version'; end if;
    select count(*) into n from proracle.current_results where fixture_id = k6;
    if n <> 0 then raise exception 'k6: a VOID head must count nothing'; end if;
    select count(*) into n from proracle.current_results where fixture_id = k7 and available_at = ko;
    if n <> 1 then raise exception 'k7: a result available exactly at kickoff counts (source_retrieved_at first)'; end if;
    execute 'reset role';

    -- 2. A second first version for a fixture is refused -------------------------------------------------
    begin
        insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name)
        values (k4, 'FINAL', 'HOME_WIN', ko + interval '5 hours', ko + interval '5 hours', 'synthetic');
        raise exception 'a second first version for one fixture was accepted';
    exception when unique_violation then null;
    end;

    -- 3. The six views -------------------------------------------------------------------------------------
    -- one complete ticket (arms A and C) on g1 and g2, kicked off 2 days ago; one slate that prints both
    insert into proracle.fixtures (id, home_team, away_team, kickoff_at, source_name, source_event_key) values
        (g1, 'G1', 'J1', now() - interval '2 days', 'synthetic', 'cr-g1'),
        (g2, 'G2', 'J2', now() - interval '2 days', 'synthetic', 'cr-g2');
    insert into proracle.predictions (
        id, fixture_id, contract_version, predicted_at, kickoff_at, model_provider, model_name,
        model_version, prompt_version, input_schema_version, input_snapshot_hash,
        home_win_probability, draw_probability, away_win_probability
    ) select x.pid, x.fid, '1.0', f.kickoff_at - interval '1 day', f.kickoff_at, 'synthetic', 'elo_davidson_recalibrated',
             '1', 'p', 'features-v1', repeat(x.h, 64), 0.5, 0.3, 0.2
        from (values (pg1, g1, 'a'), (pg2, g2, 'b')) as x(pid, fid, h)
        join proracle.fixtures f on f.id = x.fid;
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name) values
        (g1, 'FINAL', 'HOME_WIN', now() - interval '2 days' + interval '3 hours', now() - interval '2 days' + interval '3 hours', 'synthetic');
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name)
    values (g2, 'FINAL', 'HOME_WIN', now() - interval '2 days' + interval '3 hours', now() - interval '2 days' + interval '3 hours', 'synthetic')
    returning id into head2;
    insert into proracle.tickets (id, ticket_date, ticket_kind, design_version, seed, pool_size, fixture_count, frozen_at)
    values (t1, current_date - 200, 'SIMULATED', 'verify-cr', 's', 2, 2, now() - interval '5 days');
    insert into proracle.ticket_fixtures (ticket_id, fixture_id, position) values (t1, g1, 1), (t1, g2, 2);
    insert into proracle.ticket_arm_picks (ticket_id, fixture_id, arm, arm_version, pick, source_prediction_id, kickoff_at, frozen_at) values
        (t1, g1, 'A', 'cr-a', 'HOME_WIN', pg1, now() - interval '2 days', now() - interval '4 days'),
        (t1, g2, 'A', 'cr-a', 'HOME_WIN', pg2, now() - interval '2 days', now() - interval '4 days');
    insert into proracle.ticket_arm_picks (ticket_id, fixture_id, arm, arm_version, pick, forced, kickoff_at, frozen_at) values
        (t1, g1, 'C', 'cr-c', 'DRAW', false, now() - interval '2 days', now() - interval '4 days'),
        (t1, g2, 'C', 'cr-c', 'DRAW', false, now() - interval '2 days', now() - interval '4 days');
    insert into proracle.intake_updates (update_id, kind) values (920000001, 'PDF');
    insert into proracle.intake_tickets (update_id, ticket_date, source_kind, vision_model, rows_read, rows_kept, rows_matched, kind)
    values (920000001, current_date, 'PDF', 'm', 2, 2, 2, 'SLATE') returning id into read_s;
    insert into proracle.intake_ticket_rows (intake_id, read_kind, position, home_team, away_team, home_odds, draw_odds, away_odds, matched_fixture_id) values
        (read_s, 'SLATE', 1, 'G1', 'J1', 1.80, 3.50, 4.50, g1),
        (read_s, 'SLATE', 2, 'G2', 'J2', 1.80, 3.50, 4.50, g2);

    new_body := pg_get_viewdef('proracle.current_results'::regclass);

    -- 3a. Nothing quarantined: the new rule and the pre-migration rule give identical output in all six views
    execute 'set local role service_role';
    snap_new_clean := '{}'::jsonb;
    foreach v in array six loop
        execute format('select coalesce(jsonb_agg(to_jsonb(x) order by to_jsonb(x)::text), ''[]''::jsonb) from proracle.%I x', v)
           into j;
        snap_new_clean := snap_new_clean || jsonb_build_object(v, j);
    end loop;
    execute 'reset role';
    execute 'create or replace view proracle.current_results with (security_invoker = true) as ' || old_body;
    execute 'set local role service_role';
    snap_old_clean := '{}'::jsonb;
    foreach v in array six loop
        execute format('select coalesce(jsonb_agg(to_jsonb(x) order by to_jsonb(x)::text), ''[]''::jsonb) from proracle.%I x', v)
           into j;
        snap_old_clean := snap_old_clean || jsonb_build_object(v, j);
    end loop;
    execute 'reset role';
    if snap_new_clean is distinct from snap_old_clean then
        raise exception 'with nothing quarantined the six views must match the pre-migration rule: new % old %', snap_new_clean, snap_old_clean;
    end if;
    -- and the counts are the expected ones: arm A 2 settled 2 right, arm C 2 settled 0 right, slate 2 settled 2 hits
    if jsonb_array_length(snap_new_clean->'intake_scoreboard') <> 2 then raise exception 'scoreboard rows: %', snap_new_clean->'intake_scoreboard'; end if;

    -- 3b. Quarantine g2: its head is corrected by a version retrieved from the source before kickoff
    insert into proracle.results (fixture_id, status, actual_outcome, observed_at, finalized_at, source_name, source_retrieved_at, supersedes_result_id)
    values (g2, 'FINAL', 'AWAY_WIN', now() - interval '1 day', now() - interval '1 day', 'synthetic', now() - interval '2 days' - interval '1 hour', head2);
    -- the pre-migration rule (still installed) counts g2 with the quarantined AWAY_WIN
    execute 'set local role service_role';
    snap_old_q := '{}'::jsonb;
    foreach v in array six loop
        execute format('select coalesce(jsonb_agg(to_jsonb(x) order by to_jsonb(x)::text), ''[]''::jsonb) from proracle.%I x', v)
           into j;
        snap_old_q := snap_old_q || jsonb_build_object(v, j);
    end loop;
    execute 'reset role';
    execute 'create or replace view proracle.current_results with (security_invoker = true) as ' || new_body;
    execute 'set local role service_role';
    snap_new_q := '{}'::jsonb;
    foreach v in array six loop
        execute format('select coalesce(jsonb_agg(to_jsonb(x) order by to_jsonb(x)::text), ''[]''::jsonb) from proracle.%I x', v)
           into j;
        snap_new_q := snap_new_q || jsonb_build_object(v, j);
    end loop;

    -- every view changes, and in exactly the expected way: g2 is gone, g1 stays
    foreach v in array six loop
        if snap_new_q->v = snap_old_q->v then raise exception '% did not leave the quarantined fixture out', v; end if;
    end loop;
    -- intake_arm_scoreboard: per arm, clean 2 settled -> 1 settled
    select count(*) into n from proracle.intake_arm_scoreboard where ticket_kind = 'SIMULATED'
       and ((arm = 'A' and (tickets, picks_settled, picks_right) = (1, 1, 1)) or (arm = 'C' and (tickets, picks_settled, picks_right) = (1, 1, 0)));
    if n <> 2 then raise exception 'intake_arm_scoreboard after quarantine: %', snap_new_q->'intake_arm_scoreboard'; end if;
    select count(*) into n from proracle.intake_scoreboard where arm_version = 'cr-a' and (picks_settled, picks_right, a_right_same_fixtures, c_right_same_fixtures) = (1, 1, 1, 0);
    if n <> 1 then raise exception 'intake_scoreboard after quarantine: %', snap_new_q->'intake_scoreboard'; end if;
    select count(*) into n from proracle.intake_recent_window where arm_version = 'cr-a' and window_name = 'RECENT' and (picks_settled, picks_right) = (1, 1);
    if n <> 1 then raise exception 'intake_recent_window after quarantine: %', snap_new_q->'intake_recent_window'; end if;
    select count(*) into n from proracle.intake_window_summary where arm_version = 'cr-c' and window_name in ('LAST7', 'LAST28')
       and (picks_settled, picks_right, a_right_same_fixtures) = (1, 0, 1);
    if n <> 2 then raise exception 'intake_window_summary after quarantine: %', snap_new_q->'intake_window_summary'; end if;
    select count(*) into n from proracle.intake_ticket_hits where ticket_id = t1 and arm = 'A' and (picks_settled, picks_right) = (1, 1);
    if n <> 1 then raise exception 'intake_ticket_hits after quarantine: %', snap_new_q->'intake_ticket_hits'; end if;
    select count(*) into n from proracle.intake_slate_score where (slate_reads, fixtures, settled, model_hits, compared, compared_model_hits, compared_market_hits) = (1, 2, 1, 1, 1, 1, 1);
    if n <> 1 then raise exception 'intake_slate_score after quarantine: %', snap_new_q->'intake_slate_score'; end if;
    -- and before quarantine the same views had both fixtures (checked on the clean snapshot)
    if not (snap_new_clean->'intake_slate_score'->0->>'settled' = '2' and snap_new_clean->'intake_slate_score'->0->>'model_hits' = '2') then
        raise exception 'intake_slate_score before quarantine: %', snap_new_clean->'intake_slate_score';
    end if;
    execute 'reset role';

    -- 4. Structure and privileges --------------------------------------------------------------------------
    if pg_get_viewdef('proracle.current_results'::regclass) is distinct from new_body then
        raise exception 'the current results view was not restored';
    end if;
    foreach v in array six loop
        -- reads proracle.current_results, and proracle.results not at all
        if not exists (select 1 from pg_depend d join pg_rewrite rw on rw.oid = d.objid
                        where rw.ev_class = ('proracle.' || v)::regclass and d.refobjid = 'proracle.current_results'::regclass) then
            raise exception '% does not read proracle.current_results', v;
        end if;
        if exists (select 1 from pg_depend d join pg_rewrite rw on rw.oid = d.objid
                    where rw.ev_class = ('proracle.' || v)::regclass and d.refobjid = 'proracle.results'::regclass) then
            raise exception '% still reads proracle.results directly', v;
        end if;
    end loop;
    foreach v in array six || array['current_results'] loop
        if not coalesce((select 'security_invoker=true' = any (cl.reloptions) from pg_class cl where cl.oid = ('proracle.' || v)::regclass), false) then
            raise exception '% must run as the caller', v;
        end if;
        if not has_table_privilege('service_role', 'proracle.' || v, 'SELECT') then raise exception 'service_role cannot read %', v; end if;
        if has_table_privilege('service_role', 'proracle.' || v, 'INSERT') or has_table_privilege('service_role', 'proracle.' || v, 'UPDATE')
           or has_table_privilege('service_role', 'proracle.' || v, 'DELETE') then raise exception 'service_role may write %', v; end if;
        if has_table_privilege('anon', 'proracle.' || v, 'SELECT') or has_table_privilege('authenticated', 'proracle.' || v, 'SELECT')
           or has_table_privilege('public', 'proracle.' || v, 'SELECT') or has_table_privilege('proracle_runtime', 'proracle.' || v, 'SELECT') then
            raise exception 'a role that should not read % can', v;
        end if;
    end loop;
    execute 'set local role proracle_runtime';
    begin
        perform 1 from proracle.current_results;
        raise exception 'the runtime role read proracle.current_results';
    exception when insufficient_privilege then null;
    end;
    execute 'reset role';
end
$verify$;

rollback;
select 'verify_current_results: all checks passed' as result;
