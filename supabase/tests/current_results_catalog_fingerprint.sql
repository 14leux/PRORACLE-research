-- One md5 per catalog facet the current results migration (20261209000000) touches: the six result-reading
-- views and proracle.current_results (definitions and options), their owner, grants and comments, and the
-- indexes on proracle.results. Run it before the migration, after it, after the rollback, and after a second
-- application:
--   * before == after rollback proves the rollback returns the catalog to where it started;
--   * after == after a second application proves applying the migration twice changes nothing.
-- It also prints each view's definition md5 on its own, to compare with production (see docs/DATABASE.md).
select facet, md5(coalesce(string_agg(item, E'\n' order by item), '')) as fingerprint, count(*) as items
from (
    select 'views' as facet,
           format('%s %s %s', c.relname, pg_get_viewdef(c.oid), coalesce(array_to_string(c.reloptions, ','), '')) as item
      from pg_class c
      join pg_namespace n on n.oid = c.relnamespace and n.nspname = 'proracle'
     where c.relkind = 'v'
       and c.relname in ('current_results', 'intake_arm_scoreboard', 'intake_scoreboard', 'intake_recent_window',
                         'intake_slate_score', 'intake_window_summary', 'intake_ticket_hits')
    union all
    select 'owner_acl_comment',
           format('%s %s %s %s', c.relname, pg_get_userbyid(c.relowner), coalesce(c.relacl::text, ''),
                  coalesce(obj_description(c.oid, 'pg_class'), ''))
      from pg_class c
      join pg_namespace n on n.oid = c.relnamespace and n.nspname = 'proracle'
     where c.relname in ('current_results', 'intake_arm_scoreboard', 'intake_scoreboard', 'intake_recent_window',
                         'intake_slate_score', 'intake_window_summary', 'intake_ticket_hits', 'results', 'fixtures')
    union all
    select 'results_indexes', indexdef
      from pg_indexes
     where schemaname = 'proracle' and tablename = 'results'
    union all
    select 'view_def_' || c.relname, pg_get_viewdef(c.oid)
      from pg_class c
      join pg_namespace n on n.oid = c.relnamespace and n.nspname = 'proracle'
     where c.relkind = 'v'
       and c.relname in ('current_results', 'intake_arm_scoreboard', 'intake_scoreboard', 'intake_recent_window',
                         'intake_slate_score', 'intake_window_summary', 'intake_ticket_hits')
) facets
group by facet
order by facet;
