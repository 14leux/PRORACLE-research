-- One md5 per catalog facet of the luck snapshots migration's one table. Run before and after applying the
-- migration a second time: identical output means the second application changed nothing.
select facet, md5(coalesce(string_agg(item, E'\n' order by item), '')) as fingerprint, count(*) as items
from (
    select 'columns' as facet,
           format('%s.%s %s %s %s', c.table_name, c.column_name, c.data_type, c.is_nullable, coalesce(c.column_default, ''))
           as item
      from information_schema.columns c
     where c.table_schema = 'proracle' and c.table_name = 'luck_snapshots'
    union all
    select 'constraints', format('%s %s %s', cl.relname, con.conname, pg_get_constraintdef(con.oid))
      from pg_constraint con
      join pg_class cl on cl.oid = con.conrelid
      join pg_namespace n on n.oid = cl.relnamespace and n.nspname = 'proracle'
     where cl.relname = 'luck_snapshots'
    union all
    select 'indexes', indexdef from pg_indexes i where i.schemaname = 'proracle' and i.tablename = 'luck_snapshots'
    union all
    select 'policies',
           format('%s %s %s %s %s %s', p.tablename, p.policyname, p.cmd, p.roles::text, p.qual, p.with_check)
      from pg_policies p where p.schemaname = 'proracle' and p.tablename = 'luck_snapshots'
    union all
    select 'acl_rls_comment',
           format('%s %s %s %s', cl.relname, coalesce(cl.relacl::text, ''), cl.relrowsecurity,
                  coalesce(obj_description(cl.oid, 'pg_class'), ''))
      from pg_class cl
      join pg_namespace n on n.oid = cl.relnamespace and n.nspname = 'proracle'
     where cl.relname = 'luck_snapshots'
    union all
    select 'column_acl', format('%s.%s %s', cl.relname, a.attname, a.attacl::text)
      from pg_attribute a
      join pg_class cl on cl.oid = a.attrelid
      join pg_namespace n on n.oid = cl.relnamespace and n.nspname = 'proracle'
     where cl.relname = 'luck_snapshots' and a.attacl is not null and not a.attisdropped
) facets
group by facet
order by facet;
