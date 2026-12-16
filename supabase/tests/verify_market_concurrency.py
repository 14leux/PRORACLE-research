"""Use only a fresh local test cluster. Creates and drops a temporary test database."""
from pathlib import Path
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
import json
import argparse

parser = argparse.ArgumentParser(description="Concurrency check on a disposable local PostgreSQL cluster")
parser.add_argument("--psql", default="psql")
parser.add_argument("--disposable-template", required=True, help="Local test database with migrations and empty market tables")
args = parser.parse_args()
if os.environ.get("PGHOST") not in ("127.0.0.1", "localhost", "::1"):
    parser.error("Set PGHOST to a disposable local PostgreSQL cluster; remote servers are refused")
psql = args.psql
def sql(db, query):
    p=subprocess.run([psql,"-X","-qAt","-v","ON_ERROR_STOP=1","-d",db],input=query,text=True,capture_output=True,check=False)
    if p.returncode: raise RuntimeError(p.stderr)
    return p.stdout.strip()
db="market_race_" + str(os.getpid())
if sql(args.disposable_template, "select count(*) from proracle.market_configs;") != "0":
    raise RuntimeError("The template already has market data")
# Quote the caller-supplied identifier. The generated DB name is process-local.
template = '"' + args.disposable_template.replace('"', '""') + '"'
sql("postgres", f"create database {db} template {template};")
try:
    source = Path(__file__).with_name("verify_market_portfolios.sql").read_text(encoding="utf-8")
    helpers=source[source.index("create function pg_temp.market_id"):source.index("create function pg_temp.expect_invalid")]
    setup=helpers+"""
    insert into proracle.market_configs(update_id,rules) values(-918273,'{"D":2}');
    do $$ declare i int; t uuid; c uuid; begin
      select id into c from proracle.market_configs;
      for i in 1..29 loop
        t := pg_temp.market_ticket(i,clock_timestamp());
        if proracle.write_market_portfolio(pg_temp.market_payload(t,c)) <> 'CREATED' then raise exception 'seed failed'; end if;
      end loop;
    end $$;
    select pg_temp.market_payload(pg_temp.market_ticket(30,clock_timestamp()),(select id from proracle.market_configs));
    select pg_temp.market_payload(pg_temp.market_ticket(31,clock_timestamp()),(select id from proracle.market_configs));
    """
    payloads=sql(db,setup).splitlines()
    assert len(payloads)==2, len(payloads)
    # Both transactions contend for the final available slot using the restricted role.
    def write(payload):
        json.loads(payload)
        safe=payload.replace("'","''")
        return sql(db,"begin; set role proracle_runtime; select proracle.write_market_portfolio('"+safe+"'::jsonb); select pg_sleep(0.3); commit;").strip()
    with ThreadPoolExecutor(max_workers=2) as executor:
        results=list(executor.map(write,payloads))
    assert sorted(results)==["CREATED","FULL"],results
    assert sql(db,"select count(*) from proracle.market_portfolios;")=="30"
    print("Concurrent quota: CREATED + FULL; exactly 30 portfolios")
    # Prove rollback refuses to discard captured data
    rb = Path(__file__).with_name("rollback_market_portfolios.sql").read_text(encoding="utf-8")
    try:
        sql(db,rb)
    except RuntimeError as exc:
        assert "rollback refused" in str(exc)
        print("Rollback refused on populated database")
    else: raise AssertionError("Rollback was accepted")
finally:
    sql("postgres",f"drop database {db};")
