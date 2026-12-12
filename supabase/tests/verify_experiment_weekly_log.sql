-- Verifies 20261213000000_proracle_experiment_weekly_log.sql on a DISPOSABLE database that has the proracle schema and
-- the roles. One transaction, rolled back at the end: nothing is kept. Synthetic data only.
--   psql -X -v ON_ERROR_STOP=1 -f supabase/tests/verify_experiment_weekly_log.sql
-- Proves: row-level security is on; the runtime role can select and insert and cannot update or delete; anon and
-- authenticated can do nothing; each state is recorded once per week; only the three states are accepted; a week must
-- start on a Monday.
begin;

do $verify$
declare
    failed boolean;
begin
    if not (select relrowsecurity from pg_class where oid = 'proracle.experiment_weekly_log'::regclass) then
        raise exception 'check 1 failed: row-level security is off';
    end if;
    if not has_table_privilege('proracle_runtime', 'proracle.experiment_weekly_log', 'select')
       or not has_table_privilege('proracle_runtime', 'proracle.experiment_weekly_log', 'insert')
       or has_table_privilege('proracle_runtime', 'proracle.experiment_weekly_log', 'update')
       or has_table_privilege('proracle_runtime', 'proracle.experiment_weekly_log', 'delete')
       or has_table_privilege('anon', 'proracle.experiment_weekly_log', 'select')
       or has_table_privilege('authenticated', 'proracle.experiment_weekly_log', 'insert') then
        raise exception 'check 1 failed: table privileges';
    end if;

    insert into proracle.experiment_weekly_log (week_start, state) values ('2026-12-07', 'SENDING');
    failed := false;
    begin insert into proracle.experiment_weekly_log (week_start, state) values ('2026-12-07', 'SENDING');
    exception when unique_violation then failed := true; end;
    if not failed then raise exception 'check 2 failed: a second SENDING for one week'; end if;
    insert into proracle.experiment_weekly_log (week_start, state) values ('2026-12-07', 'SENT');
    insert into proracle.experiment_weekly_log (week_start, state) values ('2026-12-14', 'SENDING');

    failed := false;
    begin insert into proracle.experiment_weekly_log (week_start, state) values ('2026-12-21', 'DONE');
    exception when check_violation then failed := true; end;
    if not failed then raise exception 'check 3 failed: an unknown state was accepted'; end if;

    failed := false;
    begin insert into proracle.experiment_weekly_log (week_start, state) values ('2026-12-08', 'SENDING');
    exception when check_violation then failed := true; end;
    if not failed then raise exception 'check 4 failed: a week that does not start on a Monday was accepted'; end if;

    execute 'set local role proracle_runtime';
    insert into proracle.experiment_weekly_log (week_start, state) values ('2026-12-21', 'SENDING');
    if (select count(*) from proracle.experiment_weekly_log) <> 4 then raise exception 'check 5 failed: the runtime role cannot read what it wrote'; end if;
    failed := false;
    begin update proracle.experiment_weekly_log set state = 'SENT'; exception when insufficient_privilege then failed := true; end;
    if not failed then raise exception 'check 5 failed: the runtime role updated a row'; end if;
    failed := false;
    begin delete from proracle.experiment_weekly_log; exception when insufficient_privilege then failed := true; end;
    if not failed then raise exception 'check 5 failed: the runtime role deleted a row'; end if;
    execute 'reset role';

    raise notice 'verify_experiment_weekly_log: all checks passed';
end
$verify$;

rollback;
