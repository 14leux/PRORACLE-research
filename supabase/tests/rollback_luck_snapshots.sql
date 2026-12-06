-- Rollback for the luck snapshots migration (20261206000000): drops the one table it added (its policies,
-- index and grants go with it). Run it with psql against a DATABASE COPY first (see docs/DATABASE.md),
-- never straight against production.
--
-- Snapshots can be worked out again by proracle.luck_snapshot, so no source data is lost; the guard still
-- refuses to drop a table that holds rows unless you add  -v allow_data_loss=1  to accept that. One
-- transaction.
--
--   psql -X -v ON_ERROR_STOP=1 -f supabase/tests/rollback_luck_snapshots.sql
\if :{?allow_data_loss}
select set_config('proracle.allow_data_loss', 'on', false);
\endif

begin;

do $guard$
begin
    if coalesce(current_setting('proracle.allow_data_loss', true), '') = 'on' then
        return;
    end if;
    if to_regclass('proracle.luck_snapshots') is not null and exists (select 1 from proracle.luck_snapshots) then
        raise exception 'rollback refused, proracle.luck_snapshots holds rows (add -v allow_data_loss=1 to accept that)';
    end if;
end
$guard$;

drop table if exists proracle.luck_snapshots;

commit;
select 'rollback_luck_snapshots: done' as result;
