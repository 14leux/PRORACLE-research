"""Two independent-session race test for the full-card vs subset market cohorts.

Use only a disposable local PostgreSQL cluster whose template database already has
the full migration chain applied and empty market tables. Each scenario creates and
drops its own database from the template. Every writer is a separate psql process
(a separate backend session) running as the restricted proracle_runtime role, the
same role PostgREST uses.

  python verify_cross_cohort_race.py --psql "docker exec -i oracle-pgtest psql -U postgres" \
      --disposable-template tmpl --admin-db postgres --i-understand-this-is-disposable
"""
import argparse
import json
import shlex
import subprocess
import threading
import time
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--psql", default="psql", help="psql command line, may include docker exec")
ap.add_argument("--disposable-template", required=True)
ap.add_argument("--admin-db", default="postgres")
ap.add_argument("--i-understand-this-is-disposable", action="store_true", required=True)
args = ap.parse_args()
PSQL = shlex.split(args.psql)
HOLD = 2.5       # winner keeps its transaction open this long (seconds)
STAGGER = 0.8    # loser starts this long after the winner


def psql(db, query, verbose=False):
    pre = "\\set VERBOSITY verbose\n" if verbose else ""
    p = subprocess.run(PSQL + ["-X", "-qAt", "-d", db], input=pre + query, text=True, capture_output=True)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def must(db, query):
    rc, out, err = psql(db, "\\set ON_ERROR_STOP on\n" + query)
    if rc:
        raise RuntimeError(err)
    return out


source = (Path(__file__).with_name("verify_market_portfolios.sql")).read_text(encoding="utf-8")
HELPERS = source[source.index("create function pg_temp.market_id"):source.index("create function pg_temp.expect_invalid")]

SETUP = HELPERS + """
insert into proracle.market_configs(update_id,rules) values(-918273,'{"D":2}');
select pg_temp.market_ticket(1, clock_timestamp());
update proracle.intake_ticket_rows set source_position = position;
select jsonb_build_object('full', pg_temp.market_payload(pg_temp.market_id(901,1),(select id from proracle.market_configs)),
 'partial', jsonb_build_object('intake_id', pg_temp.market_id(900,1), 'config_id', (select id from proracle.market_configs),
   'original_count', 15,
   'fixture_ids', (select jsonb_agg(matched_fixture_id order by position) from proracle.intake_ticket_rows),
   'original_positions', (select jsonb_agg(position order by position) from proracle.intake_ticket_rows),
   'omitted', '[]'::jsonb,
   'prices', (select jsonb_agg(jsonb_build_array(home_odds,draw_odds,away_odds) order by position) from proracle.intake_ticket_rows),
   'portfolio', jsonb_build_object('entries', jsonb_build_object('Market',repeat('H',15),'D',repeat('D',15)),
     'control', jsonb_build_object('Market',repeat('H',15),'D',repeat('D',15)),
     'blocks', jsonb_build_object('D', jsonb_build_array(1,2)), 'seed','synthetic')));
"""

CALL = {
    "full": "select proracle.write_market_portfolio('{p}'::jsonb);",
    "partial": "select proracle.write_partial_market_portfolio('{p}'::jsonb);",
}


def session(db, kind, payload, iso, tail, hold, out, key):
    t0 = time.time()
    body = payload.replace("'", "''")
    q = (f"begin isolation level {iso}; set role proracle_runtime; "
         + CALL[kind].format(p=body) + (f" select pg_sleep({hold});" if hold else "") + f" {tail};")
    rc, so, se = psql(db, q, verbose=True)
    code = ""
    for line in se.splitlines():
        if line.startswith("ERROR:"):
            code = line.split()[1].rstrip(":")
    result = [x for x in so.splitlines() if x.strip() and x.strip() not in ("COMMIT", "ROLLBACK")]
    out[key] = {"kind": kind, "result": result[0] if result else None, "sqlstate": code or None,
                "rc": rc, "secs": round(time.time() - t0, 2), "stderr": se.splitlines()[0] if se else ""}


def scenario(name, first, second, first_tail="commit", second_iso="read committed", first_iso="read committed"):
    db = f"race_{abs(hash(name)) % 10**8}"
    must(args.admin_db, f'create database {db} template "{args.disposable_template}";')
    try:
        payloads = json.loads(must(db, SETUP).splitlines()[-1])
        out = {}
        a = threading.Thread(target=session, args=(db, first, json.dumps(payloads[first]), first_iso, first_tail, HOLD, out, "first"))
        b = threading.Thread(target=session, args=(db, second, json.dumps(payloads[second]), second_iso, "commit", 0, out, "second"))
        a.start(); time.sleep(STAGGER); b.start(); a.join(); b.join()
        counts = must(db, "select (select count(*) from proracle.market_portfolios), (select count(*) from proracle.partial_market_portfolios);")
        full_n, part_n = (int(x) for x in counts.split("|"))
        return {"name": name, "first": out["first"], "second": out["second"], "full_rows": full_n, "partial_rows": part_n}
    finally:
        must(args.admin_db, f"drop database {db};")


failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
    return "PASS" if cond else "FAIL"


def run(name, first, second, **kw):
    r = scenario(name, first, second, **kw)
    print(json.dumps(r))
    return r


# 1+2: either cohort first, committed; the later writer must wait and then be refused with P7501.
for first, second in (("full", "partial"), ("partial", "full")):
    r = run(f"{first}-wins-commit", first, second)
    ok = (r["first"]["result"] == "CREATED" and r["second"]["sqlstate"] == "P7501" and r["second"]["secs"] >= HOLD - STAGGER - 0.3
          and r["full_rows"] + r["partial_rows"] == 1)
    print(check(ok, f"{first} first, {second} second (read committed)"), r["first"]["result"], r["second"]["sqlstate"], f"waited {r['second']['secs']}s")

# 3: the winner rolls back; the waiting loser must then succeed (no stuck lock, no false refusal).
for first, second in (("full", "partial"), ("partial", "full")):
    r = run(f"{first}-rolls-back", first, second, first_tail="rollback")
    ok = r["second"]["result"] == "CREATED" and r["full_rows"] + r["partial_rows"] == 1
    print(check(ok, f"{first} rolled back, {second} must succeed"), r["second"]["result"], r["second"]["sqlstate"])

# 4: stricter isolation levels for the second writer. The guard cannot see the other cohort's commit
# there, so it must refuse (P7502) rather than fail open. Never both cohorts.
for iso in ("repeatable read", "serializable"):
    for first, second in (("full", "partial"), ("partial", "full")):
        r = run(f"{first}-wins-{second}-{iso.replace(' ','-')}", first, second, second_iso=iso)
        ok = r["full_rows"] + r["partial_rows"] == 1 and r["second"]["sqlstate"] == "P7502"
        print(check(ok, f"{iso}: {first} then {second} must be refused with P7502 and never double-capture"), r["second"]["result"], r["second"]["sqlstate"],
              f"rows full={r['full_rows']} partial={r['partial_rows']}")

# 5: same-cohort duplicate on the same intake stays idempotent under contention.
r = run("partial-twice", "partial", "partial")
ok = r["first"]["result"] == "CREATED" and r["second"]["result"] == "EXISTS" and r["partial_rows"] == 1
print(check(ok, "partial twice -> CREATED + EXISTS"), r["first"]["result"], r["second"]["result"])

print("FAILURES:" if failures else "ALL CHECKS PASSED", *failures, sep="\n  " if failures else " ")
raise SystemExit(1 if failures else 0)
