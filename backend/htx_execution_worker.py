"""Scheduled HTX evidence collection. Root-owned deployment only.
Collector runs as cryptopilot; fixed SQL runs via postgres/psql.
No trading, plan links, cancellations or working-ledger writes.
"""
import argparse
import base64
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
from datetime import datetime, timezone

LIB = Path("/usr/local/lib/cryptopilot-execution")
APP_PY = "/opt/cryptopilot/venv/bin/python3"
RUNUSER = "/usr/sbin/runuser"
PSQL = "/usr/bin/psql"
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}
UTC = timezone.utc

HEADER = """
BEGIN;
SET LOCAL search_path = pg_catalog, pg_temp;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
DO $guard$
BEGIN
 IF current_user <> 'postgres'
 OR has_schema_privilege('cryptopilot','cryptopilot_execution','USAGE,CREATE')
 OR EXISTS (
   SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
   WHERE n.nspname='cryptopilot_execution' AND c.relkind='r'
   AND has_table_privilege('cryptopilot',c.oid,
      'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER'))
 THEN RAISE EXCEPTION 'execution isolation guard failed'; END IF;
END
$guard$;
"""
FIELDS = "execution_id,order_id,asset,executed_at,gross_qty,price_usdt,quote_amount_usdt,fee_qty,fee_asset"
COMPARE = FIELDS.split(",")+["source","exchange","account_kind","side","quote_asset"]


def merge_sql(test=False):
    target = "pg_temp.test_fills" if test else "cryptopilot_execution.fills"
    old = ",".join("f."+x for x in COMPARE)
    new = ",".join("i."+x for x in COMPARE[:9])+",'authenticated_htx_api','HTX','spot','buy','USDT'"
    return f"""
DO $conflict$
BEGIN
 IF EXISTS (SELECT 1 FROM pg_temp.incoming i JOIN {target} f USING(execution_id)
            WHERE ROW({old}) IS DISTINCT FROM ROW({new}))
 THEN RAISE EXCEPTION 'execution evidence conflict'; END IF;
END
$conflict$;
WITH added AS (
 INSERT INTO {target} ({FIELDS},source)
 SELECT {FIELDS},'authenticated_htx_api' FROM pg_temp.incoming WHERE true
 ON CONFLICT (execution_id) DO NOTHING RETURNING execution_id
)
SELECT 'INSERTED='||count(*)||' EXISTING='||
 ((SELECT count(*) FROM pg_temp.incoming)-count(*)) FROM added;
DO $verify$
BEGIN
 IF EXISTS (SELECT 1 FROM pg_temp.incoming i LEFT JOIN {target} f USING(execution_id)
            WHERE f.execution_id IS NULL OR ROW({old}) IS DISTINCT FROM ROW({new}))
 THEN RAISE EXCEPTION 'execution verification failed'; END IF;
END
$verify$;
"""


def psql(sql):
    return subprocess.run(
        [RUNUSER,"-u","postgres","--",PSQL,"-X","-w","-qAt",
         "-v","ON_ERROR_STOP=1","-v","VERBOSITY=terse","-h","/var/run/postgresql","-U","postgres","-d","cryptopilot_db"],
        input=sql.encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd="/", env=ENV, timeout=90, check=False)


class WorkerError(RuntimeError):
    pass


def need(ok, message):
    if not ok:
        raise WorkerError(message)


def self_test():
    fixture = HEADER+"""
CREATE TEMP TABLE test_fills (LIKE cryptopilot_execution.fills INCLUDING ALL);
CREATE TEMP TABLE incoming AS SELECT execution_id,order_id,asset,executed_at,
 gross_qty,price_usdt,quote_amount_usdt,fee_qty,fee_asset
 FROM pg_temp.test_fills WITH NO DATA;
INSERT INTO pg_temp.incoming VALUES
 ('1','2','BTC',clock_timestamp()-interval '1 minute',
  0.000123456789123456,50000,6.1728394561728,0.000000123456789123,'BTC');
"""
    result=psql(fixture+merge_sql(True)+merge_sql(True)+"ROLLBACK;")
    need(result.returncode==0 and result.stdout.decode().splitlines()==[
        "INSERTED=1 EXISTING=0","INSERTED=0 EXISTING=1"],"temporary insert/retry test failed")
    result=psql(fixture+merge_sql(True)+
        "UPDATE pg_temp.incoming SET fee_asset='USDT';"+merge_sql(True)+"ROLLBACK;")
    need(result.returncode!=0 and b"execution evidence conflict" in result.stderr,
         "temporary conflict test failed")
    print("EXECUTION WORKER SELF TEST: OK",flush=True)


def store(raw, commit):
    need(len(raw)<=8*1024*1024,"evidence size limit")
    doc=json.loads(raw)
    validator=runpy.run_path(str(LIB/"htx_plan_execution_preview.py"))
    cutoff, rows=validator["evidence_rows"](doc,datetime.now(UTC))
    normalized={"cutoff":cutoff.isoformat(),"started":doc["started"],
                "completed":doc["completed"],
                "fills":[[r[0],r[1],r[2],r[3].isoformat(),*[format(x,"f") for x in r[4:8]],r[8]] for r in rows]}
    # Only base64 ASCII is interpolated; data stays on stdin, never argv.
    encoded=base64.b64encode(json.dumps(normalized,separators=(",",":")).encode()).decode("ascii")
    sql=HEADER+f"""
LOCK TABLE cryptopilot_execution.fills IN SHARE ROW EXCLUSIVE MODE;
CREATE TEMP TABLE batch_meta AS
 SELECT convert_from(decode('{encoded}','base64'),'UTF8')::jsonb AS doc;
CREATE TEMP TABLE incoming AS
 SELECT item->>0 AS execution_id,item->>1 AS order_id,item->>2 AS asset,
 (item->>3)::timestamptz AS executed_at,(item->>4)::numeric AS gross_qty,
 (item->>5)::numeric AS price_usdt,(item->>6)::numeric AS quote_amount_usdt,
 (item->>7)::numeric AS fee_qty,item->>8 AS fee_asset
 FROM pg_temp.batch_meta b CROSS JOIN LATERAL jsonb_array_elements(b.doc->'fills') q(item);
DO $scope$
BEGIN
 IF EXISTS (SELECT 1 FROM pg_temp.batch_meta
  WHERE (doc->>'completed')::timestamptz > clock_timestamp()
   OR clock_timestamp()-(doc->>'completed')::timestamptz > interval '10 minutes')
 OR EXISTS (
  SELECT 1 FROM pg_temp.incoming i CROSS JOIN pg_temp.batch_meta b
  WHERE NOT EXISTS (
   SELECT 1 FROM cryptopilot_planning.topup_plans p
   CROSS JOIN LATERAL jsonb_array_elements(p.snapshot->'purchases') q(item)
   WHERE p.created_at >= (b.doc->>'cutoff')::timestamptz
     AND p.created_at <= i.executed_at AND q.item->>'asset'=i.asset))
 THEN RAISE EXCEPTION 'stale evidence or plan scope mismatch'; END IF;
END
$scope$;
"""+merge_sql()+"""
DO $fresh$
BEGIN
 IF EXISTS (SELECT 1 FROM pg_temp.batch_meta
  WHERE clock_timestamp()-(doc->>'completed')::timestamptz > interval '10 minutes')
 THEN RAISE EXCEPTION 'evidence expired before commit'; END IF;
END
$fresh$;
"""+("COMMIT;" if commit else "ROLLBACK;")
    result=psql(sql)
    need(result.returncode==0,"database batch failed; inspect privately before retry")
    counts=result.stdout.decode().strip()
    need(counts.startswith("INSERTED=") and len(counts.splitlines())==1,
         "database result unclear; inspect storage")
    print("Verified input fills:",len(rows),flush=True)
    print(counts,flush=True)
    print("EXECUTION WORKER COMMIT: OK" if commit else "EXECUTION WORKER ROLLBACK: OK",flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument("--self-test",action="store_true")
    mode.add_argument("--commit",action="store_true")
    args=parser.parse_args()
    need(os.geteuid()==0,"root-owned service required")
    if args.self_test:
        self_test()
        return 0
    result=subprocess.run([RUNUSER,"-u","cryptopilot","--",APP_PY,"-B","-E","-s",
        str(LIB/"htx_plan_execution_preview.py"),"--days","7","--evidence-json"],
        cwd=str(LIB),env=ENV,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=420,check=False)
    if result.returncode:
        # Private collector output may include trade details; do not put it in journald.
        print("EXECUTION SCAN INCOMPLETE; collector exit:",result.returncode,flush=True)
        return 2 if result.returncode==2 else 1
    store(result.stdout,args.commit)
    print("Scope: last 7 days of saved-plan pairs; not full account history.",flush=True)
    print("No plan attribution, working portfolio postings or exchange orders.",flush=True)
    return 0


if __name__=="__main__":
    try:
        raise SystemExit(main())
    except WorkerError as exc:
        print('EXECUTION WORKER STOPPED:',str(exc),flush=True)
        raise SystemExit(1)
    except Exception as exc:
        # Do not log SQL, evidence or signed requests.
        print("EXECUTION WORKER STOPPED:",type(exc).__name__,flush=True)
        raise SystemExit(1)
