-- Rolls back 20261213000000_proracle_experiment_weekly_log.sql: drops the weekly send log.
-- Nothing else changes. Refuses when the table holds rows unless run with  -v allow_data_loss=1.
-- Run:  psql -v ON_ERROR_STOP=1 [-v allow_data_loss=1] -f supabase/tests/rollback_experiment_weekly_log.sql

\if :{?allow_data_loss}
select set_config('proracle.allow_data_loss', 'on', false);
\endif

begin;

do $guard$
declare
    n bigint;
begin
    if coalesce(current_setting('proracle.allow_data_loss', true), '') = 'on' then
        return;
    end if;
    if to_regclass('proracle.experiment_weekly_log') is not null then
        select count(*) into n from proracle.experiment_weekly_log;
        if n > 0 then
            raise exception 'rollback refused, proracle.experiment_weekly_log holds % row(s) (add -v allow_data_loss=1 to accept that)', n;
        end if;
    end if;
end
$guard$;

drop table if exists proracle.experiment_weekly_log;

notify pgrst, 'reload schema';
commit;

select 'rollback_experiment_weekly_log: done' as result;
