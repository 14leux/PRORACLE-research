-- Rollback for the experiment-freeze migration (20261211000000): drops the two functions and the six tables it
-- added. Nothing else is touched: no existing table, view, grant or function. Run it with psql against a
-- DATABASE COPY first (see docs/DATABASE.md), never straight against production.
--
-- Frozen experiment rows cannot be worked out again (they are the record of what was frozen before kickoff), so
-- the guard refuses to drop a table that holds rows unless you add  -v allow_data_loss=1  to accept that.
-- After it, ticket intake keeps working: the adapter reports the experiment as "not deployed" and goes on.
-- One transaction.
--
--   psql -X -v ON_ERROR_STOP=1 -f supabase/tests/rollback_experiment_freeze.sql
\if :{?allow_data_loss}
select set_config('proracle.allow_data_loss', 'on', false);
\endif

begin;

do $guard$
declare
    name text;
    n bigint;
begin
    if coalesce(current_setting('proracle.allow_data_loss', true), '') = 'on' then
        return;
    end if;
    foreach name in array array[
        'experiment_entry_picks', 'experiment_entries', 'experiment_slate_legs', 'experiment_slates',
        'experiment_activation', 'experiment_switch_log'
    ] loop
        if to_regclass('proracle.' || name) is not null then
            execute format('select count(*) from proracle.%I', name) into n;
            if n > 0 then
                raise exception 'rollback refused, proracle.% holds % row(s) (add -v allow_data_loss=1 to accept that)', name, n;
            end if;
        end if;
    end loop;
end
$guard$;

drop function if exists proracle.write_experiment(jsonb, jsonb, jsonb, jsonb);
drop function if exists proracle.experiment_switch_state(timestamptz);
drop function if exists proracle.experiment_switch_log_immutable();
drop table if exists proracle.experiment_entry_picks;
drop table if exists proracle.experiment_entries;
drop table if exists proracle.experiment_slate_legs;
drop table if exists proracle.experiment_slates;
drop table if exists proracle.experiment_activation;
drop table if exists proracle.experiment_switch_log;

notify pgrst, 'reload schema';

commit;
select 'rollback_experiment_freeze: done' as result;
