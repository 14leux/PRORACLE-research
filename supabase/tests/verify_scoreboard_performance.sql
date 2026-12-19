-- Run only in a disposable database after applying the draft migration.
-- Seed the correction/completeness fixture matrix first. Uses one transaction snapshot.
begin isolation level repeatable read;
create temporary view scoreboard_baseline with (security_invoker = true) as
with current_results as (
    select c.fixture_id, c.actual_outcome
      from proracle.current_results c
),
complete_tickets as (
    select t.id, t.ticket_kind
      from proracle.tickets t
     where (select count(*) from proracle.ticket_fixtures f where f.ticket_id = t.id) = t.fixture_count
       -- every arm present holds exactly one pick per fixture, and arms A and C are both there: a stopped
       -- append that left some arm short must not count (IMP-065)
       and not exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id
                        group by p.arm, p.arm_version having count(*) <> t.fixture_count)
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'A')
       and exists (select 1 from proracle.ticket_arm_picks p where p.ticket_id = t.id and p.arm = 'C')
),
settled as (
    select t.ticket_kind, p.ticket_id, p.fixture_id, p.arm, p.arm_version, p.pick,
           (p.adjustment is not null or p.forced) as adjusted, c.actual_outcome
      from proracle.ticket_arm_picks p
      join complete_tickets t on t.id = p.ticket_id
      join current_results c on c.fixture_id = p.fixture_id
)
select s.ticket_kind, s.arm, s.arm_version,
       count(distinct s.ticket_id) as tickets,
       count(*) as picks_settled,
       count(*) filter (where s.pick = s.actual_outcome) as picks_right,
       count(*) filter (where a.pick = s.actual_outcome) as a_right_same_fixtures,
       count(*) filter (where c.pick = s.actual_outcome) as c_right_same_fixtures,
       count(*) filter (where s.adjusted) as adjusted_settled,
       count(*) filter (where s.adjusted and s.pick = s.actual_outcome) as adjusted_right,
       count(*) filter (where s.adjusted and a.pick = s.actual_outcome) as a_right_on_adjusted
  from settled s
  left join settled a on a.ticket_id = s.ticket_id and a.fixture_id = s.fixture_id and a.arm = 'A'
  left join settled c on c.ticket_id = s.ticket_id and c.fixture_id = s.fixture_id and c.arm = 'C'
 group by s.ticket_kind, s.arm, s.arm_version;

do $$
declare mismatches bigint; definition text; invoker text[];
begin
 select pg_get_viewdef('proracle.intake_scoreboard'::regclass, true), c.reloptions
 into definition, invoker from pg_class c where c.oid = 'proracle.intake_scoreboard'::regclass;
 if definition not ilike '%complete_tickets AS MATERIALIZED%' then
   raise exception 'Optimized materialized CTE missing';
 end if;
 if not ('security_invoker=true' = any(coalesce(invoker,array[]::text[]))) then
   raise exception 'security_invoker missing';
 end if;
 select count(*) into mismatches from (
   (select * from scoreboard_baseline except all select * from proracle.intake_scoreboard)
   union all
   (select * from proracle.intake_scoreboard except all select * from scoreboard_baseline)
 ) difference;
 if mismatches <> 0 then raise exception 'scoreboard mismatch: % rows', mismatches; end if;
 if has_table_privilege('anon','proracle.intake_scoreboard','SELECT')
    or has_table_privilege('authenticated','proracle.intake_scoreboard','SELECT')
    or not has_table_privilege('service_role','proracle.intake_scoreboard','SELECT') then
   raise exception 'scoreboard select privilege mismatch';
 end if;
end $$;
rollback;
