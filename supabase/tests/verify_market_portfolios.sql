-- Synthetic, transaction-scoped smoke tests. Run after the migration.
begin;
do $$
declare v_time timestamptz; v_id uuid; role_name text; table_name text;
begin
 if (select count(*) from pg_class where relnamespace='proracle'::regnamespace
     and relname in ('market_configs','market_portfolios','market_settlements','market_messages')
     and relrowsecurity) <> 4 then raise exception 'market RLS not enabled'; end if;
 if has_table_privilege('anon','proracle.market_portfolios','select') or
    has_table_privilege('authenticated','proracle.market_configs','select') or
    has_table_privilege('proracle_runtime','proracle.market_portfolios','insert') or
    has_table_privilege('proracle_runtime','proracle.market_configs','insert') or
    not has_table_privilege('service_role','proracle.market_configs','insert') then
   raise exception 'unexpected market grants';
 end if;
 foreach role_name in array array['proracle_runtime','service_role'] loop
  foreach table_name in array array['market_configs','market_portfolios','market_settlements','market_messages'] loop
   if not has_table_privilege(role_name,'proracle.'||table_name,'select') or
      has_table_privilege(role_name,'proracle.'||table_name,'update') or
      has_table_privilege(role_name,'proracle.'||table_name,'delete') or
      has_table_privilege(role_name,'proracle.'||table_name,'truncate') or
      has_table_privilege('anon','proracle.'||table_name,'select') or
      has_table_privilege('authenticated','proracle.'||table_name,'select') then
    raise exception 'bad grants for % on %',role_name,table_name;
   end if;
  end loop;
  if not has_function_privilege(role_name,'proracle.write_market_portfolio(jsonb)','execute') then raise exception 'missing writer execute'; end if;
 end loop;
 if has_function_privilege('anon','proracle.write_market_portfolio(jsonb)','execute') or
    has_function_privilege('authenticated','proracle.write_market_portfolio(jsonb)','execute') then raise exception 'public writer execute'; end if;
 if not (select prosecdef and proconfig @> array['search_path=pg_catalog, pg_temp'] from pg_proc where oid='proracle.write_market_portfolio(jsonb)'::regprocedure) then raise exception 'writer security settings'; end if;
 insert into proracle.market_configs(update_id,effective_at,rules)
 values(-9223372036854775807,'2000-01-01','{"D":2,"U":5}') returning id,effective_at into v_id,v_time;
 if v_time < statement_timestamp() then raise exception 'backdated config accepted'; end if;
 insert into proracle.market_configs(update_id,rules) values(-9223372036854775805,'{"U":5,"D":2}');
 if (select count(*) from proracle.market_configs) <> 1 then raise exception 'identical reactivation created'; end if;
 begin
  insert into proracle.market_configs(update_id,rules) values(-9223372036854775806,'{"D":6}');
  raise exception 'invalid rules accepted';
 exception when sqlstate '22023' then null; end;
 begin
  update proracle.market_configs set rules='{}' where id=v_id;
  raise exception 'config update accepted';
 exception when raise_exception then
  if sqlerrm = 'config update accepted' then raise; end if;
 end;
end $$;
rollback;
begin;
-- Test data are installation-local and are rolled back.
create function pg_temp.market_id(p_group int, p_n int) returns uuid language sql immutable as
$$ select format('77777777-7777-4777-8%s-%s',lpad(p_group::text,3,'0'),lpad(p_n::text,12,'0'))::uuid $$;
create function pg_temp.market_ticket(p_tag int, p_frozen timestamptz, p_fixture_tag int default null,
                                      p_reverse boolean default false, p_kick timestamptz default null,
                                      p_read int default 15) returns uuid language plpgsql as $$
declare i int; j int; ft int := coalesce(p_fixture_tag,p_tag); k timestamptz := coalesce(p_kick,clock_timestamp()+interval '5 hours');
        iid uuid := pg_temp.market_id(900,p_tag); tid uuid := pg_temp.market_id(901,p_tag);
begin
 insert into proracle.intake_updates(update_id,kind) values(-8000000-p_tag,'IMAGE');
 insert into proracle.intake_tickets(id,update_id,received_at,ticket_date,source_kind,vision_model,rows_read,rows_kept,rows_matched,kind)
 values(iid,-8000000-p_tag,p_frozen,current_date,'IMAGE','synthetic',p_read,15,15,'TICKET');
 insert into proracle.tickets(id,ticket_date,ticket_kind,design_version,seed,pool_size,fixture_count,frozen_at,intake_id,last_kickoff_at,review_due_at)
 values(tid,current_date,'SCREENSHOT','test','synthetic-'||p_tag,15,15,p_frozen,iid,k,k+interval '36 hours');
 for i in 1..15 loop
  j := case when p_reverse then 16-i else i end;
  insert into proracle.fixtures(id,home_team,away_team,kickoff_at,source_name,source_event_key)
   values(pg_temp.market_id(ft,j),'H'||ft||'-'||j,'A'||ft||'-'||j,k,'synthetic','market-'||ft||'-'||j) on conflict(id) do nothing;
  insert into proracle.intake_ticket_rows(intake_id,position,home_team,away_team,kickoff_at,home_odds,draw_odds,away_odds,matched_fixture_id,observed_at)
   values(iid,i,'H'||ft||'-'||j,'A'||ft||'-'||j,k,3.0,3.3,2.0,pg_temp.market_id(ft,j),p_frozen);
  insert into proracle.ticket_fixtures(ticket_id,fixture_id,position) values(tid,pg_temp.market_id(ft,j),i);
 end loop;
 return tid;
end $$;
create function pg_temp.market_payload(p_ticket uuid, p_config uuid) returns jsonb language sql as $$
 select jsonb_build_object('ticket_id',t.id,'config_id',p_config,'frozen_at',t.frozen_at,
 'fixture_ids',(select jsonb_agg(f.fixture_id order by f.position) from proracle.ticket_fixtures f where f.ticket_id=t.id),
 'prices',(select jsonb_agg(jsonb_build_array(r.home_odds,r.draw_odds,r.away_odds) order by r.position) from proracle.intake_ticket_rows r where r.intake_id=t.intake_id),
 'portfolio',jsonb_build_object('entries',jsonb_build_object('Market',repeat('H',15),'D',repeat('D',15)),'control',jsonb_build_object('Market',repeat('H',15),'D',repeat('D',15)),'blocks',jsonb_build_object('D',jsonb_build_array(1,2)),'seed','synthetic'))
 from proracle.tickets t where t.id=p_ticket
$$;
create function pg_temp.expect_invalid(p jsonb, p_fragment text) returns void language plpgsql as $$
begin
 begin
  perform proracle.write_market_portfolio(p);
 exception when sqlstate '22023' then
  if position(p_fragment in sqlerrm)=0 then raise exception 'wrong failure: %',sqlerrm; end if;
  return;
 end;
 raise exception 'expected invalid payload failure: %',p_fragment;
end $$;
do $$
declare c uuid; t uuid; p jsonb; frozen timestamptz; i int; actual text;
begin
 if exists(select 1 from proracle.market_configs) then raise exception 'run market test on a clean database'; end if;
 t := pg_temp.market_ticket(1,clock_timestamp()-interval '1 second');
 if proracle.write_market_portfolio(pg_temp.market_payload(t,null)) <> 'OFF' then raise exception 'default OFF failed'; end if;
 insert into proracle.market_configs(update_id,rules) values(-8000000,'{"D":2}') returning id into c;
 frozen := clock_timestamp();
 t := pg_temp.market_ticket(2,frozen);
 p := pg_temp.market_payload(t,c);
 perform pg_temp.expect_invalid(jsonb_set(p,'{prices,0,0}','9'::jsonb),'invalid portfolio shape');
 perform pg_temp.expect_invalid(jsonb_set(p,'{portfolio,entries,D}','"INVALID"'::jsonb),'invalid portfolio entries');
 perform pg_temp.expect_invalid(p #- '{portfolio,control,D}','invalid portfolio entries');
 perform pg_temp.expect_invalid(jsonb_set(p,'{fixture_ids}',(select jsonb_agg(x order by n desc) from jsonb_array_elements(p->'fixture_ids') with ordinality a(x,n))),'complete original');
 if proracle.write_market_portfolio(p) <> 'CREATED' or proracle.write_market_portfolio(p) <> 'EXISTS' then raise exception 'create/retry failed'; end if;
 t := pg_temp.market_ticket(3,frozen,2,true);
 if proracle.write_market_portfolio(pg_temp.market_payload(t,c)) <> 'REPEAT' then raise exception 'reordered repeat failed'; end if;
 t := pg_temp.market_ticket(4,frozen,null,false,clock_timestamp()-interval '1 second');
 if proracle.write_market_portfolio(pg_temp.market_payload(t,c)) <> 'LATE' then raise exception 'late failed'; end if;
 t := pg_temp.market_ticket(5,frozen,null,false,null,16);
 perform pg_temp.expect_invalid(pg_temp.market_payload(t,c),'complete original');
 for i in 10..38 loop
  t := pg_temp.market_ticket(i,frozen);
  actual := proracle.write_market_portfolio(pg_temp.market_payload(t,c));
  if actual <> 'CREATED' then raise exception 'quota fill % returned %',i,actual; end if;
 end loop;
 t := pg_temp.market_ticket(39,frozen);
 if proracle.write_market_portfolio(pg_temp.market_payload(t,c)) <> 'FULL' then raise exception 'quota failed'; end if;
 if (select count(*) from proracle.market_portfolios where config_id=c) <> 30 then raise exception 'quota count failed'; end if;
 insert into proracle.market_configs(update_id,rules) values(-7999999,'{"D":3}') returning id into c;
 if proracle.write_market_portfolio(pg_temp.market_payload(t,c)) <> 'OFF' then raise exception 'old config still active'; end if;
 t := pg_temp.market_ticket(40,clock_timestamp(),2,true);
 if proracle.write_market_portfolio(pg_temp.market_payload(t,c)) <> 'REPEAT' then raise exception 'repeat across settings failed'; end if;
 t := pg_temp.market_id(901,2);
 insert into proracle.market_settlements(ticket_id,revision,result_key,summary) values(t,1,'synthetic','{}');
 insert into proracle.market_messages(ticket_id,revision,state) values(t,1,'SENDING');
 begin
  insert into proracle.market_messages(ticket_id,revision,state) values(t,1,'INVALID');
  raise exception 'invalid state accepted';
 exception when check_violation then null; end;
 begin
  insert into proracle.market_settlements(ticket_id,revision,result_key,summary) values(t,1,'synthetic','{}');
  raise exception 'duplicate settlement accepted';
 exception when unique_violation then null; end;
end $$;
rollback;
