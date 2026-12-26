#!/usr/bin/env python3
"""CP71.3.2.4.2.1: isolated worker SQL and registry rehearsal.
Rehearsal only. Production application is deliberately disabled in this revision.
The bootstrap snapshot is NOT a second accounting source or a sync writer.
"""
import argparse
import hashlib
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import tempfile

LIVE = "cryptopilot_db"
API_CHILD = r"""
import asyncio
import copy
import hashlib
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
import psycopg

name, parent_net = sys.argv[1:]
if not re.fullmatch(r"cp_reg71_[0-9a-f]{12}", name):
    raise RuntimeError("Bad test database")
if os.readlink("/proc/self/ns/net") == parent_net:
    raise RuntimeError("Network isolation missing")
root = Path("/opt/cryptopilot/source/backend")
expected = {
    "main.py":"ec93478e9853ac5c593cb99eb95bbf7040102664",
    "state_api.py":"cb986b004d94a3b9df9627d2b1477d8a23af934c",
    "planning_api.py":"b4bb9c29df6e068e1de2db0060e77263944d42db",
    "htx_private.py":"d83b242ad1d40834a28959d1f38e1433a496e2cc",
    "htx_valuation.py":"b6fb66cb6d68da45eba6f0de80710342ed8aed58",
    "htx_candles.py":"1bd20b37e13b15d9e8cb3f61dfb1a65f95294cf0",
}
for fn, sha in expected.items():
    b=(root/fn).read_bytes()
    if hashlib.sha1(("blob "+str(len(b))).encode()+bytes([0])+b).hexdigest()!=sha:
        raise RuntimeError("API source mismatch: "+fn)
print("API SOURCE HASHES: 6 / 6",flush=True)
original_dsn="dbname=cryptopilot_db user=cryptopilot host=/var/run/postgresql connect_timeout=3"
test_dsn="dbname="+name+" user=cryptopilot host=/var/run/postgresql connect_timeout=3"
connect=psycopg.connect
def guarded_connect(dsn="", *args, **kwargs):
    if dsn!=original_dsn or args or set(kwargs)-{"row_factory"}:
        raise RuntimeError("Unexpected database connection blocked")
    c=connect(test_dsn, **kwargs)
    try:
        # Use a tuple cursor regardless of the caller's row_factory.
        from psycopg.rows import tuple_row
        with c.cursor(row_factory=tuple_row) as cur:
            cur.execute("SELECT current_database(),session_user,current_user,has_database_privilege(current_user,current_database(),'CREATE,TEMP'),has_schema_privilege(current_user,'public','CREATE')")
            if cur.fetchone()!=(name,"cryptopilot","cryptopilot",False,False):
                raise RuntimeError("Database identity or ACL mismatch")
        c.rollback()
        return c
    except BaseException:
        c.close()
        raise
psycopg.connect=guarded_connect
sys.path.insert(0,str(root))
import state_api
import main
import planning_api
import htx_private
import htx_valuation
import htx_candles
for mod in (state_api,main,planning_api,htx_private,htx_valuation,htx_candles):
    if Path(mod.__file__).resolve()!=root/mod.__name__.replace(".","/").__add__(".py"):
        raise RuntimeError("Unexpected module origin")
token="cp71-isolated-test-token-not-production-"+uuid.uuid4().hex
class SyntheticToken:
    def read_text(self):
        return token
state_api.TOKEN=SyntheticToken()
def no_external(*a,**kw):
    raise RuntimeError("External HTX path forbidden in this test")
main.spot_balances=no_external
main.official_htx_valuation=no_external
main.htx_candle_snapshot=no_external
htx_private.private_get=no_external
htx_valuation.read_currency=no_external
htx_candles.urlopen=no_external
origin=state_api.ORIGIN
async def request(method,path,body=None,query="",auth=True,site=origin):
    data=b"" if body is None else json.dumps(body).encode()
    headers=[(b"host",b"isolated.test"),(b"content-type",b"application/json"),(b"origin",site.encode())]
    if auth: headers.append((b"x-cryptopilot-proxy",token.encode()))
    scope={"type":"http","asgi":{"version":"3.0","spec_version":"2.3"},"http_version":"1.1",
           "method":method,"scheme":"https","path":path,"raw_path":path.encode(),"query_string":query.encode(),
           "root_path":"","headers":headers,"client":("127.0.0.1",12345),"server":("isolated.test",443)}
    sent=False
    output=[]
    async def receive():
        nonlocal sent
        if not sent:
            sent=True
            return {"type":"http.request","body":data,"more_body":False}
        return {"type":"http.disconnect"}
    async def send(message):
        output.append(message)
    await main.app(scope,receive,send)
    start=[x for x in output if x["type"]=="http.response.start"]
    if len(start)!=1: raise RuntimeError("Invalid ASGI response")
    raw=b"".join(x.get("body",b"") for x in output if x["type"]=="http.response.body")
    return start[0]["status"],json.loads(raw)
def check(label,method,path,code=200,**kw):
    status,result=asyncio.run(request(method,path,**kw))
    if status!=code:
        raise RuntimeError(label+" unexpected HTTP status "+str(status))
    print(label+": OK",flush=True)
    return result
def require(condition,label):
    if not condition: raise RuntimeError(label)
h=check("API HEALTH","GET","/health")
require(h=={"status":"ok","database":name,"user":"cryptopilot"},"Wrong API database")
check("AUTH REJECTION","GET","/state",403,auth=False)
old=check("STATE GET","GET","/state")
rev=old["revision"]
targets={a:"0" for a in sorted(state_api.DEFAULT_ASSETS)}
targets["BTC"]="100"
tx={"id":"cp71-"+uuid.uuid4().hex,"type":"buy","exchange":"HTX","asset":"BTC",
    "date":datetime.now(timezone.utc).isoformat(),"qty":"0.0002","amount":"10","fee":"0","feeCoin":"BTC","fx":None,"note":"isolated synthetic fixture"}
state={"currency":"USDT","targets":targets,"fx":None,"fx24":None,"quotes":{},"history":[],"tx":[tx]}
body={"revision":rev,"state":state}
check("WRITE ORIGIN REJECTION","PUT","/state",403,body=body,site="https://invalid.test")
dup=copy.deepcopy(body)
dup["state"]["tx"].append(copy.deepcopy(tx))
check("DUPLICATE TRANSACTION REJECTION","PUT","/state",422,body=dup)
saved=check("STATE PUT","PUT","/state",body=body)
require(saved["revision"]==rev+1,"Revision did not advance")
check("STALE REVISION REJECTION","PUT","/state",409,body=body)
persisted=check("STATE PERSISTENCE","GET","/state")
require(persisted==saved and persisted["state"]["tx"]==[tx],"Stored state differs")
for label,q,key in (("MARKET API","","quotes"),("HISTORY API","history_asset=BTC&days=1","points"),
                    ("OPENING BALANCES API","openings=true","opening_balances")):
    result=check(label,"GET","/market",query=q)
    require(key in result,label+" response shape")
check("PLANS LIST","GET","/plans")
stamp=datetime.now(timezone.utc).isoformat()
pid=str(uuid.uuid4())
plan={"plan_id":pid,"source_revision":rev+1,"balance_observed_at":stamp,"rules_observed_at":stamp,
      "funding_currency":"USDT","funding_amount":"10","funding_rate":None,"funding_rate_source":"not_applicable",
      "fee_percent":"0.2","additional_minimum_usdt":"0","targets":targets,
      "purchases":[{"asset":"BTC","amount_usdt":"9","price_usdt":"50000","min_usdt":"1","max_usdt":"100",
                    "value_precision":2,"amount_precision":8}]}
p=check("PLAN CREATE","POST","/plans",body=plan)
require(p["plan_id"]==pid,"Wrong plan")
p2=check("PLAN IDEMPOTENCY","POST","/plans",body=plan)
require(p==p2,"Plan retry differed")
changed=copy.deepcopy(plan);changed["funding_amount"]="11"
check("PLAN ID CONFLICT","POST","/plans",409,body=changed)
stale=copy.deepcopy(plan);stale["plan_id"]=str(uuid.uuid4());stale["source_revision"]=rev
check("PLAN STALE REVISION","POST","/plans",409,body=stale)
url="/plans/"+pid
details=check("PLAN DETAILS","GET",url,query="execution=true&candidates=true&lifecycle=true&completion=true&archive=true")
require(details["plan_id"]==pid,"Wrong plan details")
check("PREMATURE COMPLETION REJECTED","POST",url,409,body={"action":"complete","confirm":True})
check("PREMATURE ARCHIVE REJECTED","POST",url,409,body={"action":"archive","confirm":True})
cancel={"action":"cancel","reason":"isolated test","confirm":True}
r=check("PLAN CANCEL","POST",url,body=cancel)
require(r["result"]=="CANCELLED","Cancel result")
r=check("PLAN CANCEL RETRY","POST",url,body=cancel)
require(r["result"]=="ALREADY_CANCELLED","Cancel retry result")
archive={"action":"archive","confirm":True}
r=check("PLAN ARCHIVE","POST",url,body=archive)
require(r["result"]=="ARCHIVED","Archive result")
r=check("PLAN ARCHIVE RETRY","POST",url,body=archive)
require(r["result"]=="ALREADY_ARCHIVED","Archive retry result")
details=check("ARCHIVED PLAN READ","GET",url,query="lifecycle=true&archive=true")
require(details["lifecycle"]["status"]=="ARCHIVED","Archive lifecycle")
require(check("PLANNING DOES NOT MODIFY STATE","GET","/state")==saved,"Plan modified state")
print("ISOLATED ASGI API CHECKS: COMPLETE",flush=True)
"""
WORKER_SQL = r"""BEGIN;
SET LOCAL statement_timeout='45s';
SET LOCAL lock_timeout='5s';
DO $$ BEGIN
 IF current_database() !~ '^cp_reg71_[0-9a-f]{12}$' THEN RAISE EXCEPTION 'Isolated database required'; END IF;
 IF EXISTS(SELECT 1 FROM public.market_prices WHERE symbol='cp71testusdt') OR EXISTS(SELECT 1 FROM public.market_candles WHERE symbol='cp71testusdt') OR EXISTS(SELECT 1 FROM public.market_history WHERE symbol='cp71testusdt') THEN RAISE EXCEPTION 'Fixture collision'; END IF;
END $$;
SET SESSION AUTHORIZATION cryptopilot;
SET LOCAL search_path=public,pg_catalog;
DO $$ BEGIN
 IF current_user<>'cryptopilot' OR session_user<>'cryptopilot' OR has_database_privilege(current_user,current_database(),'CREATE,TEMP') OR has_schema_privilege(current_user,'public','CREATE') THEN RAISE EXCEPTION 'Role gate failed'; END IF;
END $$;
INSERT INTO market_prices(exchange, symbol, price, observed_at)
VALUES ('HTX', 'cp71testusdt', 123.45, now())
ON CONFLICT (exchange, symbol) DO UPDATE
SET price=EXCLUDED.price, observed_at=EXCLUDED.observed_at
WHERE market_prices.observed_at <= EXCLUDED.observed_at;
INSERT INTO market_prices(exchange, symbol, price, observed_at)
VALUES ('HTX', 'cp71testusdt', 125.50, now())
ON CONFLICT (exchange, symbol) DO UPDATE
SET price=EXCLUDED.price, observed_at=EXCLUDED.observed_at
WHERE market_prices.observed_at <= EXCLUDED.observed_at;
DO $$ BEGIN IF NOT EXISTS(SELECT 1 FROM market_prices WHERE exchange='HTX' AND symbol='cp71testusdt' AND price=125.50) THEN RAISE EXCEPTION 'Market upsert failed'; END IF; END $$;
SELECT 'MARKET WORKER SQL: OK';
INSERT INTO fx_rates(source,pair,rate_date,effective_date,rate)
                VALUES ('CBR','USD/RUB',current_date,current_date,90.12)
                ON CONFLICT (source,pair,rate_date) DO UPDATE
                SET effective_date=EXCLUDED.effective_date,
                    rate=EXCLUDED.rate,checked_at=now();
INSERT INTO fx_rates(source,pair,rate_date,effective_date,rate)
                VALUES ('CBR','USD/RUB',current_date,current_date,90.34)
                ON CONFLICT (source,pair,rate_date) DO UPDATE
                SET effective_date=EXCLUDED.effective_date,
                    rate=EXCLUDED.rate,checked_at=now();
DO $$ BEGIN IF NOT EXISTS(SELECT 1 FROM fx_rates WHERE source='CBR' AND pair='USD/RUB' AND rate_date=current_date AND rate=90.34) THEN RAISE EXCEPTION 'FX upsert failed'; END IF; END $$;
SELECT 'FX WORKER SQL: OK';
INSERT INTO market_candles(exchange,symbol,interval_minutes,opened_at,closed_at,close_price)
VALUES ('HTX','cp71testusdt',15,date_bin(interval '15 minutes',now(),timestamptz '2000-01-01')-interval '15 minutes',(date_bin(interval '15 minutes',now(),timestamptz '2000-01-01')-interval '15 minutes')+interval '15 minutes',124.5)
ON CONFLICT (exchange,symbol,interval_minutes,opened_at) DO NOTHING;
INSERT INTO market_candles(exchange,symbol,interval_minutes,opened_at,closed_at,close_price)
VALUES ('HTX','cp71testusdt',15,date_bin(interval '15 minutes',now(),timestamptz '2000-01-01')-interval '15 minutes',(date_bin(interval '15 minutes',now(),timestamptz '2000-01-01')-interval '15 minutes')+interval '15 minutes',999)
ON CONFLICT (exchange,symbol,interval_minutes,opened_at) DO NOTHING;
INSERT INTO market_candles(exchange,symbol,interval_minutes,opened_at,closed_at,close_price)
VALUES ('HTX','cp71testusdt',15,(date_bin(interval '15 minutes',now(),timestamptz '2000-01-01')-interval '15 minutes')-interval '31 days',((date_bin(interval '15 minutes',now(),timestamptz '2000-01-01')-interval '15 minutes')-interval '31 days')+interval '15 minutes',100)
ON CONFLICT (exchange,symbol,interval_minutes,opened_at) DO NOTHING;
SELECT m.symbol,
                       max(c.closed_at) FILTER (WHERE c.interval_minutes=15),
                       max(c.closed_at) FILTER (WHERE c.interval_minutes=30)
                FROM market_prices m
                LEFT JOIN market_candles c ON c.exchange=m.exchange AND c.symbol=m.symbol
                WHERE m.exchange='HTX' AND m.symbol=ANY(ARRAY['cp71testusdt']::text[])
                  AND m.observed_at BETWEEN now()-interval '60 seconds'
                                        AND now()+interval '5 seconds'
                GROUP BY m.symbol;
DELETE FROM market_candles WHERE closed_at < now() - interval '30 days';
DO $$ BEGIN
 IF (SELECT count(*) FROM market_candles WHERE symbol='cp71testusdt')<>1 OR NOT EXISTS(SELECT 1 FROM market_candles WHERE symbol='cp71testusdt' AND close_price=124.5) THEN RAISE EXCEPTION 'Candle import or retention failed'; END IF;
END $$;
SELECT 'BACKFILL SQL: OK';
SET LOCAL statement_timeout = '30s';

WITH inserted AS (
    INSERT INTO market_history(exchange,symbol,bucket_at,observed_at,price)
    SELECT exchange,symbol,
           date_bin(interval '15 minutes',observed_at,timestamptz '2000-01-01 00:00:00+00'),
           observed_at,price
    FROM market_prices
    WHERE exchange='HTX'
      AND symbol ~ '^[a-z0-9]{1,40}usdt$'
      AND price > 0
      AND observed_at >= now() - interval '60 seconds'
      AND observed_at <= now() + interval '5 seconds'
    ON CONFLICT (exchange,symbol,bucket_at) DO NOTHING
    RETURNING 1
)
SELECT count(*) AS inserted_points FROM inserted;

DELETE FROM market_history WHERE bucket_at < now() - interval '30 days';
DO $$ BEGIN IF NOT EXISTS(SELECT 1 FROM market_history WHERE symbol='cp71testusdt' AND price=125.50) THEN RAISE EXCEPTION 'History snapshot failed'; END IF; END $$;
SELECT 'HISTORY SNAPSHOT SQL: OK';
SELECT revision,payload IS NOT NULL FROM owner_state WHERE id=1;
SELECT asset FROM opening_balances WHERE exchange='HTX';
UPDATE owner_state SET payload=(SELECT payload FROM owner_state WHERE id=1), revision=revision+1,
                           updated_at=now() WHERE id=1 AND revision=(SELECT revision FROM owner_state WHERE id=1) RETURNING revision;
SELECT 'HTX SYNC STATE SQL: OK';
ROLLBACK;
DO $$ BEGIN
 IF current_user<>'postgres' OR EXISTS(SELECT 1 FROM public.market_prices WHERE symbol='cp71testusdt') OR EXISTS(SELECT 1 FROM public.market_candles WHERE symbol='cp71testusdt') OR EXISTS(SELECT 1 FROM public.market_history WHERE symbol='cp71testusdt') THEN RAISE EXCEPTION 'Rollback verification failed'; END IF;
END $$;
SELECT 'WORKER FIXTURE ROLLBACK: OK';
"""
PLANNING_SQL = r"""BEGIN;
SET LOCAL statement_timeout='30s';
SET LOCAL lock_timeout='5s';
DO $$ BEGIN
 IF current_database() !~ '^cp_reg71_[0-9a-f]{12}$' THEN RAISE EXCEPTION 'Isolated database required'; END IF;
 IF has_database_privilege('cryptopilot',current_database(),'CREATE,TEMP') OR has_schema_privilege('cryptopilot','public','CREATE') THEN RAISE EXCEPTION 'Excess creation rights'; END IF;
 IF (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname IN ('cryptopilot_planning','cryptopilot_execution') AND p.prokind IN ('f','p'))<>15 THEN RAISE EXCEPTION 'Function inventory changed'; END IF;
 IF EXISTS (
 SELECT 1 FROM (VALUES
 ('cryptopilot_execution.confirm_fill(text,uuid,text)','ba010d3e4819bdb9f89da205ea89a5fb'),
 ('cryptopilot_execution.guard_archived_plan()','5505b962514b06a50383d831ab95ac6d'),
 ('cryptopilot_execution.guard_completed_plan()','b019602d55ebe66b59e6b903e455bd5f'),
 ('cryptopilot_execution.lifecycle_status_base_671(uuid)','a7c0c618dd3b29fe8184f0bca7203014'),
 ('cryptopilot_execution.validate_plan_decision()','25b409905657b47ca67886c1800c042f'),
 ('cryptopilot_planning.archive_summary(uuid)','3f6ec857816fd92a3ff9e15992f8fd2a'),
 ('cryptopilot_planning.cancellation_summary(uuid)','f6731115528cdb1b82db407320379f99'),
 ('cryptopilot_planning.completion_summary(uuid)','2ffc6def1b4c63d7d55f6536149c823d'),
 ('cryptopilot_planning.execution_candidates(uuid,integer,integer)','a9e1605e6ae1ef308a2f42742bf61f07'),
 ('cryptopilot_planning.execution_summary(uuid)','321a39316fe3925f832813a226a5f14d'),
 ('cryptopilot_planning.lifecycle_status(uuid)','06aa48b564759e90431d89eef4cdc587'),
 ('cryptopilot_planning.owner_archive_plan(uuid,boolean)','11c6faea739093c3698758b60f681608'),
 ('cryptopilot_planning.owner_cancel_plan(uuid,text)','b500df9c7df2a02071a888f5433a049b'),
 ('cryptopilot_planning.owner_complete_plan(uuid,boolean)','ded793085a72f9360c1289fb447aa20b'),
 ('cryptopilot_planning.owner_confirm_execution(uuid,text,text)','5007fa219e6b18425f03c72d929a0870')
 ) v(sig,h) WHERE md5(pg_get_functiondef(to_regprocedure(v.sig))) IS DISTINCT FROM v.h
 ) THEN RAISE EXCEPTION 'Reviewed definition changed'; END IF;
 IF (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog','information_schema') AND has_schema_privilege('cryptopilot',n.oid,'USAGE') AND has_function_privilege('cryptopilot',p.oid,'EXECUTE'))<>10 THEN RAISE EXCEPTION 'Callable elevated inventory changed'; END IF;
 IF EXISTS(SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog','information_schema') AND has_schema_privilege('cryptopilot',n.oid,'USAGE') AND has_function_privilege('cryptopilot',p.oid,'EXECUTE') AND (n.nspname<>'cryptopilot_planning' OR p.proowner<>'postgres'::regrole OR NOT coalesce('search_path=pg_catalog'=ANY(p.proconfig),false) OR EXISTS(SELECT 1 FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a WHERE a.grantee=0 AND a.privilege_type='EXECUTE'))) THEN RAISE EXCEPTION 'Elevated ACL changed'; END IF;
END $$;
SELECT 'REVIEWED FUNCTION DEFINITIONS: 15 / 15';
SELECT 'CALLABLE ELEVATED ACL: 10 / 10';
INSERT INTO cryptopilot_planning.topup_plans
(plan_id,created_at,source_revision,balance_observed_at,rules_observed_at,funding_currency,funding_amount,funding_rate_source,fee_percent,additional_minimum_usdt,budget_usdt,planned_spend_usdt,estimated_fee_usdt,remaining_usdt,snapshot)
SELECT id,clock_timestamp()-interval '2 minutes',0,clock_timestamp()-interval '3 minutes',clock_timestamp()-interval '3 minutes','USDT',10,'not_applicable',0.2,0,10,9,0.018,1,
'{"format":"cryptopilot.htx.topup-plan.v1","targets":{"BTC":"100"},"purchases":[{"asset":"BTC","amount_usdt":"9"}]}'::jsonb
FROM (VALUES ('f0710000-0000-4000-8000-000000000001'::uuid),('f0710000-0000-4000-8000-000000000002'::uuid)) v(id);
INSERT INTO cryptopilot_execution.fills
(execution_id,order_id,asset,executed_at,gross_qty,price_usdt,quote_amount_usdt,fee_qty,fee_asset,source)
VALUES ('710000000000000000000000000000000001','710000000000000000000000000000000010','BTC',clock_timestamp()-interval '1 minute',0.00018,50000,9,0,NULL,'authenticated_htx_api'),
('710000000000000000000000000000000002','710000000000000000000000000000000011','BTC',clock_timestamp()-interval '1 minute',0.00002,50000,1,0,NULL,'authenticated_htx_api');
SET SESSION AUTHORIZATION cryptopilot;
DO $$ DECLARE
 a uuid:='f0710000-0000-4000-8000-000000000001';
 b uuid:='f0710000-0000-4000-8000-000000000002';
 f text:='710000000000000000000000000000000001';
 g text:='710000000000000000000000000000000002';
 j jsonb;
BEGIN
 IF current_user<>'cryptopilot' OR session_user<>'cryptopilot' THEN RAISE EXCEPTION 'Unexpected test role'; END IF;
 IF cryptopilot_planning.lifecycle_status(a)->>'status' IS DISTINCT FROM 'AWAITING_CONFIRMATION' THEN RAISE EXCEPTION 'Initial state'; END IF;
 j:=cryptopilot_planning.execution_candidates(a,100,0);
 IF NOT EXISTS(SELECT 1 FROM jsonb_array_elements(j->'candidates') e WHERE e->>'execution_id'=f) THEN RAISE EXCEPTION 'Missing candidate'; END IF;
 BEGIN PERFORM cryptopilot_planning.owner_complete_plan(a,true); RAISE EXCEPTION 'Premature completion allowed'; EXCEPTION WHEN check_violation THEN NULL; END;
 BEGIN PERFORM cryptopilot_planning.owner_archive_plan(a,true); RAISE EXCEPTION 'Premature archive allowed'; EXCEPTION WHEN check_violation THEN NULL; END;
 IF cryptopilot_planning.owner_confirm_execution(a,f,'isolated rehearsal') IS DISTINCT FROM 'OWNER_CONFIRMED' THEN RAISE EXCEPTION 'Confirmation failed'; END IF;
 IF cryptopilot_planning.owner_confirm_execution(a,f,'isolated rehearsal') IS DISTINCT FROM 'ALREADY_CONFIRMED' THEN RAISE EXCEPTION 'Repeat confirmation'; END IF;
 IF (cryptopilot_planning.execution_summary(a)->>'confirmed_quote_usdt')::numeric IS DISTINCT FROM 9::numeric THEN RAISE EXCEPTION 'Summary mismatch'; END IF;
 IF cryptopilot_planning.lifecycle_status(a)->>'status' IS DISTINCT FROM 'AMOUNTS_COVERED' THEN RAISE EXCEPTION 'Coverage mismatch'; END IF;
 IF cryptopilot_planning.owner_complete_plan(a,true)->>'result' IS DISTINCT FROM 'COMPLETED' THEN RAISE EXCEPTION 'Completion failed'; END IF;
 IF cryptopilot_planning.owner_complete_plan(a,true)->>'result' IS DISTINCT FROM 'ALREADY_COMPLETED' THEN RAISE EXCEPTION 'Repeat completion'; END IF;
 IF cryptopilot_planning.completion_summary(a) IS NULL THEN RAISE EXCEPTION 'Missing completion summary'; END IF;
 BEGIN PERFORM cryptopilot_planning.owner_cancel_plan(a,'isolated rehearsal'); RAISE EXCEPTION 'Completed cancellation allowed'; EXCEPTION WHEN check_violation THEN NULL; END;
 IF cryptopilot_planning.owner_archive_plan(a,true)->>'result' IS DISTINCT FROM 'ARCHIVED' THEN RAISE EXCEPTION 'Archive failed'; END IF;
 IF cryptopilot_planning.owner_archive_plan(a,true)->>'result' IS DISTINCT FROM 'ALREADY_ARCHIVED' THEN RAISE EXCEPTION 'Repeat archive'; END IF;
 IF cryptopilot_planning.archive_summary(a) IS NULL OR cryptopilot_planning.lifecycle_status(a)->>'status' IS DISTINCT FROM 'ARCHIVED' THEN RAISE EXCEPTION 'Archive summary mismatch'; END IF;
 BEGIN PERFORM cryptopilot_planning.owner_confirm_execution(a,g,'isolated rehearsal'); RAISE EXCEPTION 'Archived link allowed'; EXCEPTION WHEN check_violation THEN NULL; END;
 IF cryptopilot_planning.owner_cancel_plan(b,'isolated rehearsal')->>'result' IS DISTINCT FROM 'CANCELLED' THEN RAISE EXCEPTION 'Cancellation failed'; END IF;
 IF cryptopilot_planning.cancellation_summary(b) IS NULL THEN RAISE EXCEPTION 'Missing cancellation summary'; END IF;
 BEGIN PERFORM cryptopilot_planning.owner_confirm_execution(b,g,'isolated rehearsal'); RAISE EXCEPTION 'Cancelled link allowed'; EXCEPTION WHEN check_violation THEN NULL; END;
 IF cryptopilot_planning.owner_archive_plan(b,true)->>'result' IS DISTINCT FROM 'ARCHIVED' THEN RAISE EXCEPTION 'Cancelled archive failed'; END IF;
END $$;
SELECT 'PLANNING LIFECYCLE AND GUARDS: OK';
ROLLBACK;
DO $$ BEGIN
 IF current_user<>'postgres' OR EXISTS(SELECT 1 FROM cryptopilot_planning.topup_plans WHERE plan_id IN ('f0710000-0000-4000-8000-000000000001','f0710000-0000-4000-8000-000000000002')) OR EXISTS(SELECT 1 FROM cryptopilot_execution.fills WHERE execution_id IN ('710000000000000000000000000000000001','710000000000000000000000000000000002')) THEN RAISE EXCEPTION 'Fixture rollback not verified'; END IF;
END $$;
SELECT 'PLANNING FIXTURE ROLLBACK: OK';
"""
ROLE_SQL = r"""BEGIN;
SET LOCAL statement_timeout='30s';
SET LOCAL lock_timeout='5s';
DO $$ BEGIN
 IF current_database() !~ '^cp_reg71_[0-9a-f]{12}$' THEN RAISE EXCEPTION 'Isolated DB required'; END IF;
 IF (SELECT datdba FROM pg_database WHERE datname=current_database()) <> 'postgres'::regrole THEN RAISE EXCEPTION 'Unexpected database owner'; END IF;
 IF EXISTS(SELECT 1 FROM pg_roles WHERE pg_has_role('cryptopilot',oid,'MEMBER') AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)) THEN RAISE EXCEPTION 'Elevated role membership'; END IF;
END $$;
ALTER TABLE public.users OWNER TO postgres;
REVOKE ALL PRIVILEGES ON TABLE public.users FROM PUBLIC, cryptopilot;
ALTER TABLE public.portfolios OWNER TO postgres;
REVOKE ALL PRIVILEGES ON TABLE public.portfolios FROM PUBLIC, cryptopilot;
ALTER TABLE public.transactions OWNER TO postgres;
REVOKE ALL PRIVILEGES ON TABLE public.transactions FROM PUBLIC, cryptopilot;
ALTER TABLE public.p2p_orders OWNER TO postgres;
REVOKE ALL PRIVILEGES ON TABLE public.p2p_orders FROM PUBLIC, cryptopilot;
ALTER TABLE cryptopilot_registry.bootstrap OWNER TO postgres;
REVOKE ALL PRIVILEGES ON TABLE cryptopilot_registry.bootstrap FROM PUBLIC, cryptopilot;
ALTER TABLE cryptopilot_registry.events OWNER TO postgres;
REVOKE ALL PRIVILEGES ON TABLE cryptopilot_registry.events FROM PUBLIC, cryptopilot;
ALTER SCHEMA cryptopilot_registry OWNER TO postgres;
REVOKE ALL ON SCHEMA cryptopilot_registry FROM PUBLIC, cryptopilot;
REVOKE ALL ON FUNCTION cryptopilot_registry.freeze_bootstrap() FROM PUBLIC, cryptopilot;
REVOKE CREATE ON SCHEMA public FROM PUBLIC, cryptopilot;
DO $$ BEGIN
 IF has_database_privilege('cryptopilot',current_database(),'CREATE') THEN RAISE EXCEPTION 'Application can create schemas'; END IF;
 IF has_schema_privilege('cryptopilot','public','CREATE') OR has_schema_privilege('cryptopilot','cryptopilot_registry','USAGE,CREATE') THEN RAISE EXCEPTION 'Excessive schema privileges'; END IF;
 IF has_table_privilege('cryptopilot','public.users','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','public.users','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: public.users'; END IF;
 IF has_table_privilege('cryptopilot','public.portfolios','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','public.portfolios','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: public.portfolios'; END IF;
 IF has_table_privilege('cryptopilot','public.transactions','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','public.transactions','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: public.transactions'; END IF;
 IF has_table_privilege('cryptopilot','public.p2p_orders','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','public.p2p_orders','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: public.p2p_orders'; END IF;
 IF has_table_privilege('cryptopilot','cryptopilot_registry.bootstrap','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','cryptopilot_registry.bootstrap','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: cryptopilot_registry.bootstrap'; END IF;
 IF has_table_privilege('cryptopilot','cryptopilot_registry.events','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','cryptopilot_registry.events','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: cryptopilot_registry.events'; END IF;
 IF EXISTS(SELECT 1 FROM pg_class c WHERE c.oid IN ('public.users'::regclass,'public.portfolios'::regclass,'public.transactions'::regclass,'public.p2p_orders'::regclass,'cryptopilot_registry.bootstrap'::regclass,'cryptopilot_registry.events'::regclass) AND (c.relowner <> 'postgres'::regrole OR pg_has_role('cryptopilot',c.relowner,'MEMBER'))) THEN RAISE EXCEPTION 'Protected table owner mismatch'; END IF;
 IF EXISTS(SELECT 1 FROM pg_class c JOIN pg_depend d ON d.objid=c.oid AND d.classid='pg_class'::regclass AND d.refclassid='pg_class'::regclass WHERE c.relkind='S' AND d.deptype IN ('a','i') AND d.refobjid IN ('public.users'::regclass,'public.portfolios'::regclass,'public.transactions'::regclass,'public.p2p_orders'::regclass,'cryptopilot_registry.bootstrap'::regclass,'cryptopilot_registry.events'::regclass) AND (c.relowner <> 'postgres'::regrole OR has_sequence_privilege('cryptopilot',c.oid,'USAGE,SELECT,UPDATE'))) THEN RAISE EXCEPTION 'Protected sequence privileges remain'; END IF;
END $$;
COMMIT;
SELECT 'PROTECTED TABLE AND SEQUENCE ACL: OK';
SELECT 'DATABASE AND SCHEMA OWNER GATE: OK';
"""
ALLOW_SQL = r"""BEGIN;
SET LOCAL statement_timeout='20s';
SET SESSION AUTHORIZATION cryptopilot;
DO $$ BEGIN
 IF session_user <> 'cryptopilot' OR current_user <> 'cryptopilot' OR current_database() !~ '^cp_reg71_[0-9a-f]{12}$' THEN RAISE EXCEPTION 'Invalid test identity'; END IF;
END $$;
SELECT revision FROM public.owner_state WHERE id=1;
WITH changed AS (UPDATE public.owner_state SET revision=revision+1, payload=payload, updated_at=now() WHERE id=1 RETURNING id)
SELECT 'STATE READ AND UPDATE: OK' WHERE (SELECT count(*) FROM changed)=1;
SELECT 1 FROM public.market_prices LIMIT 1;
SELECT 1 FROM public.market_history LIMIT 1;
SELECT 1 FROM public.market_candles LIMIT 1;
SELECT 1 FROM public.fx_rates LIMIT 1;
SELECT 1 FROM public.opening_balances LIMIT 1;
SELECT 'MARKET AND OPENING BALANCE READ: OK';
ROLLBACK;
"""
DENIED = [
    ("CREATE TEMP TABLE", "CREATE TEMP TABLE cp71_denied_temp(id int);"),
    ("public.users SELECT", "SELECT * FROM public.users LIMIT 1;"),
    ("public.users INSERT", "INSERT INTO public.users DEFAULT VALUES;"),
    ("public.users DELETE", "DELETE FROM public.users WHERE false;"),
    ("public.users TRUNCATE", "TRUNCATE TABLE public.users;"),
    ("public.users ALTER", "ALTER TABLE public.users DISABLE TRIGGER ALL;"),
    ("public.users DROP", "DROP TABLE public.users;"),
    ("public.portfolios SELECT", "SELECT * FROM public.portfolios LIMIT 1;"),
    ("public.portfolios INSERT", "INSERT INTO public.portfolios DEFAULT VALUES;"),
    ("public.portfolios DELETE", "DELETE FROM public.portfolios WHERE false;"),
    ("public.portfolios TRUNCATE", "TRUNCATE TABLE public.portfolios;"),
    ("public.portfolios ALTER", "ALTER TABLE public.portfolios DISABLE TRIGGER ALL;"),
    ("public.portfolios DROP", "DROP TABLE public.portfolios;"),
    ("public.transactions SELECT", "SELECT * FROM public.transactions LIMIT 1;"),
    ("public.transactions INSERT", "INSERT INTO public.transactions DEFAULT VALUES;"),
    ("public.transactions DELETE", "DELETE FROM public.transactions WHERE false;"),
    ("public.transactions TRUNCATE", "TRUNCATE TABLE public.transactions;"),
    ("public.transactions ALTER", "ALTER TABLE public.transactions DISABLE TRIGGER ALL;"),
    ("public.transactions DROP", "DROP TABLE public.transactions;"),
    ("public.p2p_orders SELECT", "SELECT * FROM public.p2p_orders LIMIT 1;"),
    ("public.p2p_orders INSERT", "INSERT INTO public.p2p_orders DEFAULT VALUES;"),
    ("public.p2p_orders DELETE", "DELETE FROM public.p2p_orders WHERE false;"),
    ("public.p2p_orders TRUNCATE", "TRUNCATE TABLE public.p2p_orders;"),
    ("public.p2p_orders ALTER", "ALTER TABLE public.p2p_orders DISABLE TRIGGER ALL;"),
    ("public.p2p_orders DROP", "DROP TABLE public.p2p_orders;"),
    ("cryptopilot_registry.bootstrap SELECT", "SELECT * FROM cryptopilot_registry.bootstrap LIMIT 1;"),
    ("cryptopilot_registry.bootstrap INSERT", "INSERT INTO cryptopilot_registry.bootstrap DEFAULT VALUES;"),
    ("cryptopilot_registry.bootstrap DELETE", "DELETE FROM cryptopilot_registry.bootstrap WHERE false;"),
    ("cryptopilot_registry.bootstrap TRUNCATE", "TRUNCATE TABLE cryptopilot_registry.bootstrap;"),
    ("cryptopilot_registry.bootstrap ALTER", "ALTER TABLE cryptopilot_registry.bootstrap DISABLE TRIGGER ALL;"),
    ("cryptopilot_registry.bootstrap DROP", "DROP TABLE cryptopilot_registry.bootstrap;"),
    ("cryptopilot_registry.events SELECT", "SELECT * FROM cryptopilot_registry.events LIMIT 1;"),
    ("cryptopilot_registry.events INSERT", "INSERT INTO cryptopilot_registry.events DEFAULT VALUES;"),
    ("cryptopilot_registry.events DELETE", "DELETE FROM cryptopilot_registry.events WHERE false;"),
    ("cryptopilot_registry.events TRUNCATE", "TRUNCATE TABLE cryptopilot_registry.events;"),
    ("cryptopilot_registry.events ALTER", "ALTER TABLE cryptopilot_registry.events DISABLE TRIGGER ALL;"),
    ("cryptopilot_registry.events DROP", "DROP TABLE cryptopilot_registry.events;"),
    ("transactions UPDATE", "UPDATE public.transactions SET fee=fee WHERE false;"),
    ("p2p_orders UPDATE", "UPDATE public.p2p_orders SET fee=fee WHERE false;"),
    ("users UPDATE", "UPDATE public.users SET telegram_id=telegram_id WHERE false;"),
    ("portfolios UPDATE", "UPDATE public.portfolios SET name=name WHERE false;"),
    ("journal UPDATE", "UPDATE cryptopilot_registry.events SET source_record=source_record WHERE false;"),
    ("bootstrap UPDATE", "UPDATE cryptopilot_registry.bootstrap SET source_count=source_count WHERE false;"),
    ("CREATE SCHEMA", "CREATE SCHEMA cp71_denied_probe;"),
    ("CREATE PUBLIC TABLE", "CREATE TABLE public.cp71_denied_probe(id int);"),
    ("REPLICATION ROLE", "SET session_replication_role=replica;"),
    ("ADMIN ROLE", "SET ROLE postgres;"),
]
SQL = r"""BEGIN;
SET LOCAL statement_timeout='60s';
SET LOCAL lock_timeout='5s';
SET LOCAL TIME ZONE 'UTC';
LOCK TABLE public.owner_state IN SHARE ROW EXCLUSIVE MODE;
LOCK TABLE public.users, public.portfolios, public.transactions, public.p2p_orders IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
 IF NOT EXISTS(SELECT 1 FROM public.owner_state WHERE id=1 AND revision=__EXPECTED_REVISION__ AND encode(sha256(convert_to((payload->'tx')::text,'UTF8')),'hex')='__EXPECTED_HASH__') THEN RAISE EXCEPTION 'Source changed after backup'; END IF;
END $$;
DO $$ BEGIN
 IF current_database() <> '__EXPECTED_DATABASE__' THEN RAISE EXCEPTION 'Wrong database'; END IF;
 IF EXISTS(SELECT 1 FROM public.users) THEN RAISE EXCEPTION 'Owner identity requires review'; END IF;
 IF (SELECT count(*) FROM public.owner_state WHERE id=1 AND jsonb_typeof(payload->'tx')='array')<>1
 THEN RAISE EXCEPTION 'Missing source state'; END IF;
 IF EXISTS(SELECT 1 FROM public.portfolios) OR EXISTS(SELECT 1 FROM public.transactions)
 OR EXISTS(SELECT 1 FROM public.p2p_orders) THEN RAISE EXCEPTION 'Registry no longer empty; redesign required'; END IF;
END $$;
SELECT 'EXISTING USERS (COPY): '||count(*) FROM public.users;
CREATE TEMP TABLE cp_source AS
SELECT s.revision, x.ord, x.d,
 CASE WHEN x.d->>'date' ~ 'T.*(Z|[+-][0-9]{2}:[0-9]{2})$'
 THEN (x.d->>'date')::timestamptz ELSE NULL::timestamptz END AS ts
FROM public.owner_state s CROSS JOIN LATERAL jsonb_array_elements(s.payload->'tx') WITH ORDINALITY AS x(d,ord)
WHERE s.id=1;
DO $$ BEGIN
 IF EXISTS(SELECT 1 FROM cp_source WHERE jsonb_typeof(d) IS DISTINCT FROM 'object'
 OR NOT (d ?& ARRAY['id','type','exchange','asset','date','qty','amount','fee','feeCoin','note'])
 OR NULLIF(d->>'id','') IS NULL OR NULLIF(d->>'exchange','') IS NULL
 OR NULLIF(d->>'date','') IS NULL OR NULLIF(d->>'feeCoin','') IS NULL
 OR d->>'note' IS NULL OR d->>'type' IS NULL OR d->>'type' NOT IN ('buy','sell','p2p')
 OR (d->>'type'='p2p' AND d->>'asset' IS DISTINCT FROM 'USDT')
 OR (d->>'qty')::numeric IS NULL OR (d->>'qty')::numeric <= 0
 OR (d->>'amount')::numeric IS NULL OR (d->>'amount')::numeric <= 0
 OR (d->>'fee')::numeric IS NULL OR (d->>'fee')::numeric < 0
 OR (d->>'fx')::numeric <= 0)
 THEN RAISE EXCEPTION 'Unexpected source record'; END IF;
 IF EXISTS(SELECT 1 FROM cp_source GROUP BY d->>'exchange',d->>'id' HAVING count(*)>1)
 THEN RAISE EXCEPTION 'Duplicate source identity'; END IF;
END $$;
SELECT 'SOURCE REVISION: '||revision FROM public.owner_state WHERE id=1;
SELECT 'SOURCE RECORDS: '||count(*) FROM cp_source;
ALTER TABLE public.transactions
  ALTER COLUMN executed_at DROP NOT NULL,
  ADD COLUMN source_kind text,
  ADD COLUMN source_id text,
  ADD COLUMN source_revision bigint,
  ADD COLUMN source_ordinal bigint,
  ADD COLUMN source_record jsonb,
  ADD COLUMN source_date text,
  ADD COLUMN time_status text,
  ADD COLUMN source_fx numeric(38,18),
  ADD COLUMN source_note text,
  ADD COLUMN exchange_account_id text,
  ADD CONSTRAINT cp71_time_guard CHECK (executed_at IS NOT NULL OR
    (source_kind IS NOT DISTINCT FROM 'legacy_owner_state' AND
     time_status IS NOT DISTINCT FROM 'unresolved' AND source_date IS NOT NULL));
CREATE UNIQUE INDEX cp71_transactions_legacy_identity
 ON public.transactions(portfolio_id, exchange, source_id)
 WHERE source_kind='legacy_owner_state';
ALTER TABLE public.p2p_orders
  ALTER COLUMN executed_at DROP NOT NULL,
  ADD COLUMN source_kind text,
  ADD COLUMN source_id text,
  ADD COLUMN source_revision bigint,
  ADD COLUMN source_ordinal bigint,
  ADD COLUMN source_record jsonb,
  ADD COLUMN source_date text,
  ADD COLUMN time_status text,
  ADD COLUMN source_fx numeric(38,18),
  ADD COLUMN source_note text,
  ADD COLUMN exchange_account_id text,
  ADD COLUMN fee numeric(38,18), ADD COLUMN fee_currency text,
  ADD CONSTRAINT cp71_time_guard CHECK (executed_at IS NOT NULL OR
    (source_kind IS NOT DISTINCT FROM 'legacy_owner_state' AND
     time_status IS NOT DISTINCT FROM 'unresolved' AND source_date IS NOT NULL));
CREATE UNIQUE INDEX cp71_p2p_orders_legacy_identity
 ON public.p2p_orders(portfolio_id, exchange, source_id)
 WHERE source_kind='legacy_owner_state';
WITH u AS (INSERT INTO public.users DEFAULT VALUES RETURNING id)
INSERT INTO public.portfolios(user_id,name) SELECT id,'CRYPTOPILOT owner' FROM u;
CREATE TEMP TABLE cp_portfolio AS SELECT id FROM public.portfolios WHERE name='CRYPTOPILOT owner';
INSERT INTO public.transactions (portfolio_id,exchange,external_id,executed_at,side,asset,quantity,quote_amount,quote_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)
SELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,d->>'type',d->>'asset',(d->>'qty')::numeric,(d->>'amount')::numeric,'USDT',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p
WHERE d->>'type' IN ('buy','sell')
ON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;
INSERT INTO public.p2p_orders (portfolio_id,exchange,external_id,executed_at,side,usdt_amount,fiat_amount,fiat_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)
SELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,'buy',(d->>'qty')::numeric,(d->>'amount')::numeric,'RUB',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p
WHERE d->>'type' = 'p2p'
ON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;
DO $$ BEGIN
 IF (SELECT count(*) FROM public.transactions) <>
    (SELECT count(*) FROM cp_source WHERE d->>'type' IN ('buy','sell')) THEN
    RAISE EXCEPTION 'Count mismatch: transactions';
  END IF;
  IF EXISTS (SELECT 1 FROM cp_source CROSS JOIN cp_portfolio p
    LEFT JOIN public.transactions r ON r.portfolio_id=p.id
       AND r.exchange=d->>'exchange' AND r.external_id='legacy-owner-state:' || (d->>'id')
    WHERE (d->>'type' IN ('buy','sell')) AND (r.id IS NULL OR
     r.portfolio_id IS DISTINCT FROM (p.id) OR
     r.exchange IS DISTINCT FROM (d->>'exchange') OR
     r.external_id IS DISTINCT FROM ('legacy-owner-state:' || (d->>'id')) OR
     r.executed_at IS DISTINCT FROM (ts) OR
     r.side IS DISTINCT FROM (d->>'type') OR
     r.asset IS DISTINCT FROM (d->>'asset') OR
     r.quantity IS DISTINCT FROM ((d->>'qty')::numeric) OR
     r.quote_amount IS DISTINCT FROM ((d->>'amount')::numeric) OR
     r.quote_currency IS DISTINCT FROM ('USDT') OR
     r.fee IS DISTINCT FROM ((d->>'fee')::numeric) OR
     r.fee_currency IS DISTINCT FROM (d->>'feeCoin') OR
     r.source_kind IS DISTINCT FROM ('legacy_owner_state') OR
     r.source_id IS DISTINCT FROM (d->>'id') OR
     r.source_revision IS DISTINCT FROM (revision) OR
     r.source_ordinal IS DISTINCT FROM (ord) OR
     r.source_record IS DISTINCT FROM (d) OR
     r.source_date IS DISTINCT FROM (d->>'date') OR
     r.time_status IS DISTINCT FROM (CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END) OR
     r.source_fx IS DISTINCT FROM ((d->>'fx')::numeric) OR
     r.source_note IS DISTINCT FROM (d->>'note') OR
     r.exchange_account_id IS DISTINCT FROM (NULL::text)))
  THEN RAISE EXCEPTION 'Field preservation failed: transactions'; END IF;
  IF (SELECT count(*) FROM public.p2p_orders) <>
    (SELECT count(*) FROM cp_source WHERE d->>'type' = 'p2p') THEN
    RAISE EXCEPTION 'Count mismatch: p2p_orders';
  END IF;
  IF EXISTS (SELECT 1 FROM cp_source CROSS JOIN cp_portfolio p
    LEFT JOIN public.p2p_orders r ON r.portfolio_id=p.id
       AND r.exchange=d->>'exchange' AND r.external_id='legacy-owner-state:' || (d->>'id')
    WHERE (d->>'type' = 'p2p') AND (r.id IS NULL OR
     r.portfolio_id IS DISTINCT FROM (p.id) OR
     r.exchange IS DISTINCT FROM (d->>'exchange') OR
     r.external_id IS DISTINCT FROM ('legacy-owner-state:' || (d->>'id')) OR
     r.executed_at IS DISTINCT FROM (ts) OR
     r.side IS DISTINCT FROM ('buy') OR
     r.usdt_amount IS DISTINCT FROM ((d->>'qty')::numeric) OR
     r.fiat_amount IS DISTINCT FROM ((d->>'amount')::numeric) OR
     r.fiat_currency IS DISTINCT FROM ('RUB') OR
     r.fee IS DISTINCT FROM ((d->>'fee')::numeric) OR
     r.fee_currency IS DISTINCT FROM (d->>'feeCoin') OR
     r.source_kind IS DISTINCT FROM ('legacy_owner_state') OR
     r.source_id IS DISTINCT FROM (d->>'id') OR
     r.source_revision IS DISTINCT FROM (revision) OR
     r.source_ordinal IS DISTINCT FROM (ord) OR
     r.source_record IS DISTINCT FROM (d) OR
     r.source_date IS DISTINCT FROM (d->>'date') OR
     r.time_status IS DISTINCT FROM (CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END) OR
     r.source_fx IS DISTINCT FROM ((d->>'fx')::numeric) OR
     r.source_note IS DISTINCT FROM (d->>'note') OR
     r.exchange_account_id IS DISTINCT FROM (NULL::text)))
  THEN RAISE EXCEPTION 'Field preservation failed: p2p_orders'; END IF;
 IF (SELECT coalesce(jsonb_agg(source_record ORDER BY source_ordinal),'[]'::jsonb)
 FROM (SELECT source_record,source_ordinal FROM public.transactions UNION ALL
       SELECT source_record,source_ordinal FROM public.p2p_orders) q)
 IS DISTINCT FROM (SELECT payload->'tx' FROM public.owner_state WHERE id=1)
 THEN RAISE EXCEPTION 'Original array/order not preserved'; END IF;
END $$;
SELECT 'FIRST IMPORT: '||count(*) FROM (SELECT id FROM public.transactions UNION ALL SELECT id FROM public.p2p_orders) q;
INSERT INTO public.transactions (portfolio_id,exchange,external_id,executed_at,side,asset,quantity,quote_amount,quote_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)
SELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,d->>'type',d->>'asset',(d->>'qty')::numeric,(d->>'amount')::numeric,'USDT',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p
WHERE d->>'type' IN ('buy','sell')
ON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;
INSERT INTO public.p2p_orders (portfolio_id,exchange,external_id,executed_at,side,usdt_amount,fiat_amount,fiat_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)
SELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,'buy',(d->>'qty')::numeric,(d->>'amount')::numeric,'RUB',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p
WHERE d->>'type' = 'p2p'
ON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;
DO $$ BEGIN IF (SELECT count(*) FROM public.transactions) <>
    (SELECT count(*) FROM cp_source WHERE d->>'type' IN ('buy','sell')) THEN
    RAISE EXCEPTION 'Count mismatch: transactions';
  END IF;
  IF EXISTS (SELECT 1 FROM cp_source CROSS JOIN cp_portfolio p
    LEFT JOIN public.transactions r ON r.portfolio_id=p.id
       AND r.exchange=d->>'exchange' AND r.external_id='legacy-owner-state:' || (d->>'id')
    WHERE (d->>'type' IN ('buy','sell')) AND (r.id IS NULL OR
     r.portfolio_id IS DISTINCT FROM (p.id) OR
     r.exchange IS DISTINCT FROM (d->>'exchange') OR
     r.external_id IS DISTINCT FROM ('legacy-owner-state:' || (d->>'id')) OR
     r.executed_at IS DISTINCT FROM (ts) OR
     r.side IS DISTINCT FROM (d->>'type') OR
     r.asset IS DISTINCT FROM (d->>'asset') OR
     r.quantity IS DISTINCT FROM ((d->>'qty')::numeric) OR
     r.quote_amount IS DISTINCT FROM ((d->>'amount')::numeric) OR
     r.quote_currency IS DISTINCT FROM ('USDT') OR
     r.fee IS DISTINCT FROM ((d->>'fee')::numeric) OR
     r.fee_currency IS DISTINCT FROM (d->>'feeCoin') OR
     r.source_kind IS DISTINCT FROM ('legacy_owner_state') OR
     r.source_id IS DISTINCT FROM (d->>'id') OR
     r.source_revision IS DISTINCT FROM (revision) OR
     r.source_ordinal IS DISTINCT FROM (ord) OR
     r.source_record IS DISTINCT FROM (d) OR
     r.source_date IS DISTINCT FROM (d->>'date') OR
     r.time_status IS DISTINCT FROM (CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END) OR
     r.source_fx IS DISTINCT FROM ((d->>'fx')::numeric) OR
     r.source_note IS DISTINCT FROM (d->>'note') OR
     r.exchange_account_id IS DISTINCT FROM (NULL::text)))
  THEN RAISE EXCEPTION 'Field preservation failed: transactions'; END IF;
  IF (SELECT count(*) FROM public.p2p_orders) <>
    (SELECT count(*) FROM cp_source WHERE d->>'type' = 'p2p') THEN
    RAISE EXCEPTION 'Count mismatch: p2p_orders';
  END IF;
  IF EXISTS (SELECT 1 FROM cp_source CROSS JOIN cp_portfolio p
    LEFT JOIN public.p2p_orders r ON r.portfolio_id=p.id
       AND r.exchange=d->>'exchange' AND r.external_id='legacy-owner-state:' || (d->>'id')
    WHERE (d->>'type' = 'p2p') AND (r.id IS NULL OR
     r.portfolio_id IS DISTINCT FROM (p.id) OR
     r.exchange IS DISTINCT FROM (d->>'exchange') OR
     r.external_id IS DISTINCT FROM ('legacy-owner-state:' || (d->>'id')) OR
     r.executed_at IS DISTINCT FROM (ts) OR
     r.side IS DISTINCT FROM ('buy') OR
     r.usdt_amount IS DISTINCT FROM ((d->>'qty')::numeric) OR
     r.fiat_amount IS DISTINCT FROM ((d->>'amount')::numeric) OR
     r.fiat_currency IS DISTINCT FROM ('RUB') OR
     r.fee IS DISTINCT FROM ((d->>'fee')::numeric) OR
     r.fee_currency IS DISTINCT FROM (d->>'feeCoin') OR
     r.source_kind IS DISTINCT FROM ('legacy_owner_state') OR
     r.source_id IS DISTINCT FROM (d->>'id') OR
     r.source_revision IS DISTINCT FROM (revision) OR
     r.source_ordinal IS DISTINCT FROM (ord) OR
     r.source_record IS DISTINCT FROM (d) OR
     r.source_date IS DISTINCT FROM (d->>'date') OR
     r.time_status IS DISTINCT FROM (CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END) OR
     r.source_fx IS DISTINCT FROM ((d->>'fx')::numeric) OR
     r.source_note IS DISTINCT FROM (d->>'note') OR
     r.exchange_account_id IS DISTINCT FROM (NULL::text)))
  THEN RAISE EXCEPTION 'Field preservation failed: p2p_orders'; END IF; END $$;
SELECT 'AFTER REIMPORT: '||count(*) FROM (SELECT id FROM public.transactions UNION ALL SELECT id FROM public.p2p_orders) q;
SELECT 'UNRESOLVED TIME: '||count(*) FROM cp_source WHERE ts IS NULL;
SELECT 'SPOT RECORDS: '||count(*) FROM public.transactions;
SELECT 'P2P RECORDS: '||count(*) FROM public.p2p_orders;
SELECT 'ORIGINAL JSON, ORDER, DECIMALS, FX, NOTES: OK';
SELECT 'OWNER FOREIGN KEY CHAIN: OK';

-- Registry is a frozen bootstrap snapshot, not an active accounting source.
CREATE SCHEMA cryptopilot_registry AUTHORIZATION postgres;
REVOKE ALL ON SCHEMA cryptopilot_registry FROM PUBLIC;
CREATE TABLE cryptopilot_registry.bootstrap (
 id smallint PRIMARY KEY CHECK(id=1),
 portfolio_id bigint NOT NULL REFERENCES public.portfolios(id),
 source_revision bigint NOT NULL,
 source_hash text NOT NULL CHECK(source_hash ~ '^[0-9a-f]{64}$'),
 source_count bigint NOT NULL CHECK(source_count>=0),
 mode text NOT NULL CHECK(mode='bootstrap_frozen'),
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE cryptopilot_registry.events (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 registry_kind text NOT NULL CHECK(registry_kind IN ('spot','p2p')),
 registry_id bigint NOT NULL,
 event_type text NOT NULL CHECK(event_type='legacy_bootstrap'),
 source_revision bigint NOT NULL,
 source_record jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE(registry_kind,registry_id,event_type)
);
ALTER TABLE public.transactions
 ADD COLUMN registry_status text NOT NULL DEFAULT 'legacy_unverified'
 CHECK(registry_status='legacy_unverified');
ALTER TABLE public.p2p_orders
 ADD COLUMN registry_status text NOT NULL DEFAULT 'legacy_unverified'
 CHECK(registry_status='legacy_unverified');
INSERT INTO cryptopilot_registry.bootstrap(id,portfolio_id,source_revision,source_hash,source_count,mode)
SELECT 1,p.id,__EXPECTED_REVISION__,'__EXPECTED_HASH__',(SELECT count(*) FROM cp_source),'bootstrap_frozen' FROM cp_portfolio p;
INSERT INTO cryptopilot_registry.events(registry_kind,registry_id,event_type,source_revision,source_record)
SELECT 'spot',id,'legacy_bootstrap',source_revision,source_record FROM public.transactions
UNION ALL
SELECT 'p2p',id,'legacy_bootstrap',source_revision,source_record FROM public.p2p_orders;
DO $$ BEGIN
 IF (SELECT count(*) FROM cryptopilot_registry.events)<>(SELECT count(*) FROM cp_source)
 THEN RAISE EXCEPTION 'Journal count mismatch'; END IF;
END $$;
CREATE FUNCTION cryptopilot_registry.freeze_bootstrap() RETURNS trigger
 LANGUAGE plpgsql SET search_path=pg_catalog AS $$
 BEGIN
  RAISE EXCEPTION 'CP71 bootstrap is frozen; writer not activated' USING ERRCODE='55000';
 END $$;
REVOKE ALL ON FUNCTION cryptopilot_registry.freeze_bootstrap() FROM PUBLIC;
CREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.users
 FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();
ALTER TABLE public.users ENABLE ALWAYS TRIGGER cp71_frozen;
CREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.portfolios
 FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();
ALTER TABLE public.portfolios ENABLE ALWAYS TRIGGER cp71_frozen;
CREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.transactions
 FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();
ALTER TABLE public.transactions ENABLE ALWAYS TRIGGER cp71_frozen;
CREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.p2p_orders
 FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();
ALTER TABLE public.p2p_orders ENABLE ALWAYS TRIGGER cp71_frozen;
CREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON cryptopilot_registry.bootstrap
 FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();
ALTER TABLE cryptopilot_registry.bootstrap ENABLE ALWAYS TRIGGER cp71_frozen;
CREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON cryptopilot_registry.events
 FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();
ALTER TABLE cryptopilot_registry.events ENABLE ALWAYS TRIGGER cp71_frozen;
-- Check frozen write paths in subtransactions; no actual rows are modified.
DO $$ BEGIN
 BEGIN INSERT INTO public.transactions DEFAULT VALUES; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN UPDATE public.transactions SET fee=fee; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN DELETE FROM public.transactions; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN TRUNCATE public.transactions; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN INSERT INTO public.p2p_orders DEFAULT VALUES; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN UPDATE public.p2p_orders SET fee=fee; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN DELETE FROM public.p2p_orders; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN TRUNCATE public.p2p_orders; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN UPDATE public.portfolios SET name=name; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN UPDATE public.users SET telegram_id=telegram_id; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN DELETE FROM cryptopilot_registry.events; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN UPDATE cryptopilot_registry.bootstrap SET source_count=source_count; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
END $$;
DO $$ BEGIN
 IF NOT EXISTS(SELECT 1 FROM public.owner_state WHERE id=1 AND revision=__EXPECTED_REVISION__ AND encode(sha256(convert_to((payload->'tx')::text,'UTF8')),'hex')='__EXPECTED_HASH__') THEN RAISE EXCEPTION 'Source changed'; END IF;
END $$;
SELECT 'BOOTSTRAP JOURNAL RECORDS: '||count(*) FROM cryptopilot_registry.events;
SELECT 'FROZEN WRITE GUARDS: OK';
SELECT 'SOURCE STATE UNCHANGED: OK';
COMMIT;
"""
SOURCE = """SELECT revision||'|'||encode(sha256(convert_to((payload->'tx')::text,'UTF8')),'hex')
 FROM public.owner_state WHERE id=1 AND jsonb_typeof(payload->'tx')='array'"""
ROLE_GATE = """
WITH app AS (SELECT oid,rolsuper,rolcreaterole,rolcreatedb,rolreplication,rolbypassrls
 FROM pg_roles WHERE rolname='cryptopilot'),
 objects AS (
 SELECT 'database' AS name,datdba AS owner FROM pg_database WHERE datname=current_database()
 UNION ALL SELECT 'schema public',nspowner FROM pg_namespace WHERE nspname='public'
 UNION ALL SELECT 'table '||relname,relowner FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname='public' AND relname IN ('users','portfolios','transactions','p2p_orders')
 )
SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM app) THEN 'APP ROLE MISSING'
 WHEN EXISTS(SELECT 1 FROM app WHERE rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)
 THEN 'APP ROLE ELEVATED' ELSE 'APP ROLE ATTRIBUTES OK' END
UNION ALL SELECT name||' owner='||pg_get_userbyid(owner)||' app_owner_member='||
 CASE WHEN EXISTS(SELECT 1 FROM app WHERE pg_has_role(app.oid,objects.owner,'MEMBER')) THEN 'YES' ELSE 'NO' END
 FROM objects
"""
MARKERS = ("ORIGINAL JSON, ORDER, DECIMALS, FX, NOTES: OK",
           "OWNER FOREIGN KEY CHAIN: OK", "FROZEN WRITE GUARDS: OK",
           "SOURCE STATE UNCHANGED: OK")
COUNTERS = ("EXISTING USERS (COPY): ", "SOURCE REVISION: ", "SOURCE RECORDS: ",
            "FIRST IMPORT: ", "AFTER REIMPORT: ", "UNRESOLVED TIME: ",
            "SPOT RECORDS: ", "P2P RECORDS: ", "BOOTSTRAP JOURNAL RECORDS: ")
def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda: f.read(1024*1024), b""):
            h.update(b)
    return h.hexdigest()
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    if re.search(r"(?m)^(?:DO \$(?!\$)|END \$;)", SQL) or SQL.count("$$") % 2:
        raise SystemExit("STOP: malformed SQL dollar quoting")
    print("SQL DELIMITER PREFLIGHT: OK", flush=True)
    if os.geteuid() != 0:
        raise SystemExit("STOP: root required")
    os.umask(0o077)
    folder = pathlib.Path(tempfile.mkdtemp(prefix="cryptopilot-registry-api-",dir="/root"))
    name = "cp_reg71_" + secrets.token_hex(6)
    dump = folder / "cryptopilot_db.dump"
    log = folder / "private.log"
    print("PRIVATE BACKUP DIRECTORY:",folder,flush=True)
    created = False
    ok = False
    with log.open("ab") as err:
        def run(cmd, **kw):
            return subprocess.run(["runuser","-u","postgres","--",*cmd],
                    cwd="/",stderr=err,check=True,timeout=900,**kw)
        def query(db, sql):
            return run(["psql","-X","-w","-qAt","-v","ON_ERROR_STOP=1","-v","VERBOSITY=verbose","-d",db],
                    input=sql.encode(),stdout=subprocess.PIPE).stdout.decode().strip()
        def admin(sql):
            return run(["psql","-X","-w","-v","ON_ERROR_STOP=1","-d","postgres","-c",sql],
                    stdout=err)
        def fingerprint(db):
            value = query(db,SOURCE)
            if not re.fullmatch(r"[0-9]+\|[0-9a-f]{64}",value):
                raise RuntimeError("Invalid source fingerprint")
            return value.split("|")
        def migrate(db, rev, h):
            if not re.fullmatch(r"cp_reg71_[0-9a-f]{12}",db):
                raise RuntimeError("Invalid database")
            script = SQL.replace("__EXPECTED_DATABASE__",db).replace("__EXPECTED_REVISION__",rev).replace("__EXPECTED_HASH__",h)
            output = query(db,script)
            lines = output.splitlines()
            if any(m not in lines for m in MARKERS):
                raise RuntimeError("Missing validation markers")
            for line in lines:
                if line in MARKERS or any(line.startswith(p) and line[len(p):].isdigit() for p in COUNTERS):
                    print(line,flush=True)
            result = query(db,"SELECT mode||'|'||source_revision||'|'||source_hash FROM cryptopilot_registry.bootstrap WHERE id=1")
            if result != "bootstrap_frozen|"+rev+"|"+h:
                raise RuntimeError("Committed bootstrap verification failed")
        try:
            if query(LIVE,"SELECT to_regnamespace('cryptopilot_registry') IS NULL")!="t":
                raise RuntimeError("Existing registry requires review; no changes made")
            # Refuse logical replication subscriptions and foreign tables in rehearsal.
            if query(LIVE,"SELECT count(*) FROM pg_subscription WHERE subdbid=(SELECT oid FROM pg_database WHERE datname=current_database())")!="0" or query(LIVE,"SELECT count(*) FROM pg_foreign_table")!="0":
                raise RuntimeError("External database dependencies require review")
            roles=query(LIVE,ROLE_GATE).splitlines()
            for line in roles:
                print("ROLE PREFLIGHT:",line,flush=True)
            role_ok=("APP ROLE ATTRIBUTES OK" in roles and len(roles)==7
                     and all(x.endswith("app_owner_member=NO") for x in roles if x!="APP ROLE ATTRIBUTES OK"))
            print("PRODUCTION ROLE GATE:", "OK" if role_ok else "REVIEW REQUIRED",flush=True)
            if query(LIVE,"SELECT count(*) FROM public.users")!="0" or query(LIVE,"SELECT count(*) FROM public.portfolios")!="0" or query(LIVE,"SELECT count(*) FROM public.transactions")!="0" or query(LIVE,"SELECT count(*) FROM public.p2p_orders")!="0":
                raise RuntimeError("Nonempty registry requires identity review")
            for file,expected in (("state_api.py","cb986b004d94a3b9df9627d2b1477d8a23af934c"),
                                  ("htx_sync.py","671dd8ce45b8aaef3db26633f085edd27d66d0cb")):
                data=(pathlib.Path("/opt/cryptopilot/source/backend")/file).read_bytes()
                if hashlib.sha1(("blob "+str(len(data))).encode()+bytes([0])+data).hexdigest()!=expected:
                    raise RuntimeError("Deployed source differs: "+file)
            print("DEPLOYED STATE AND SYNC SOURCE: OK",flush=True)
            for file,expected in (("market_worker.py","cedc66be9695b5e8fb82d443e3effa86d8c709e7"),
                                  ("fx_worker.py","eb6e740598c00e5325219a4f4729644c1876925f"),
                                  ("history_auto.py","37c3c9cabfabdd8f0c3ca2f1dca2b08429b1e209"),
                                  ("history_backfill.py","8c336d6940a640021f7147c5c4e6794a17bbbdd1"),
                                  ("market_history_snapshot.sql","0cfc5355854e34f49c5348c7c4203d26ba255cca"),
                                  ("htx_sync.py","671dd8ce45b8aaef3db26633f085edd27d66d0cb"),):
                data=(pathlib.Path("/opt/cryptopilot/source/backend")/file).read_bytes()
                if hashlib.sha1(("blob "+str(len(data))).encode()+bytes([0])+data).hexdigest()!=expected:
                    raise RuntimeError("Deployed worker source differs: "+file)
            print("WORKER SQL SOURCE HASHES: 6 / 6",flush=True)
            for file in ("planning_api.py","htx_valuation.py","htx_candles.py"):
                p=pathlib.Path("/opt/cryptopilot/source/backend")/file
                if p.is_file():
                    data=p.read_bytes()
                    print("API DEPENDENCY BLOB:",file,hashlib.sha1(("blob "+str(len(data))).encode()+bytes([0])+data).hexdigest(),flush=True)
                else:
                    print("API DEPENDENCY MISSING:",file,flush=True)
            size=int(query(LIVE,"SELECT pg_database_size(current_database())"))
            data_dir=query(LIVE,"SHOW data_directory")
            needed=3*size+512*1024*1024
            if min(shutil.disk_usage(folder).free,shutil.disk_usage(data_dir).free)<needed:
                raise RuntimeError("Insufficient disk headroom")
            with dump.open("wb") as out:
                run(["pg_dump","-w","-Fc","-d",LIVE],stdout=out)
                out.flush()
                os.fsync(out.fileno())
            if dump.stat().st_size==0:
                raise RuntimeError("Empty backup")
            h=digest(dump)
            checksum=folder/"cryptopilot_db.dump.sha256"
            with checksum.open("w") as f:
                f.write(h+"  cryptopilot_db.dump\n")
                f.flush()
                os.fsync(f.fileno())
            with dump.open("rb") as inp:
                run(["pg_restore","--list"],stdin=inp,stdout=err)
            print("FULL DATABASE BACKUP AND SHA256: OK",flush=True)
            admin("CREATE DATABASE "+name+" WITH TEMPLATE template0 ALLOW_CONNECTIONS false")
            created=True
            admin("REVOKE CONNECT, TEMPORARY ON DATABASE "+name+" FROM PUBLIC")
            admin("ALTER DATABASE "+name+" ALLOW_CONNECTIONS true")
            with dump.open("rb") as inp:
                run(["pg_restore","-w","--exit-on-error","--single-transaction","-d",name],stdin=inp,stdout=err)
            if digest(dump)!=h:
                raise RuntimeError("Backup digest changed")
            print("FULL ISOLATED RESTORE: OK (object owners and ACL restored; database ACL not copied)",flush=True)
            rev,source_hash=fingerprint(name)
            print("ISOLATED REGISTRY MIGRATION:",flush=True)
            migrate(name,rev,source_hash)
            if fingerprint(name)!=[rev,source_hash]:
                raise RuntimeError("Isolated source changed")
            if not re.fullmatch(r"cp_reg71_[0-9a-f]{12}",name) or name==LIVE:
                raise RuntimeError("Invalid isolated name")
            result=query(name,ROLE_SQL).splitlines()
            for marker in ("PROTECTED TABLE AND SEQUENCE ACL: OK","DATABASE AND SCHEMA OWNER GATE: OK"):
                if marker not in result:
                    raise RuntimeError("Missing role validation marker")
                print(marker,flush=True)
            test_roles=query(name,ROLE_GATE).splitlines()
            if "APP ROLE ATTRIBUTES OK" not in test_roles or len(test_roles)!=7 or any(not x.endswith("app_owner_member=NO") for x in test_roles if x!="APP ROLE ATTRIBUTES OK"):
                raise RuntimeError("Isolated role gate failed")
            print("ISOLATED ROLE GATE: OK",flush=True)
            output=query(name,ALLOW_SQL).splitlines()
            for marker in ("STATE READ AND UPDATE: OK","MARKET AND OPENING BALANCE READ: OK"):
                if marker not in output:
                    raise RuntimeError("Missing application access marker")
                print(marker,flush=True)
            if fingerprint(name)!=[rev,source_hash]:
                raise RuntimeError("State rollback failed")
            print("STATE WRITE ROLLBACK: OK",flush=True)
            for label,statement in DENIED:
                # A separate transaction per probe; successful unexpected writes are rolled back.
                test="BEGIN;\nSET LOCAL statement_timeout='10s';\nSET SESSION AUTHORIZATION cryptopilot;\n"+statement+"\nROLLBACK;\n"
                probe=subprocess.run(["runuser","-u","postgres","--","psql","-X","-w","-qAt","-v","ON_ERROR_STOP=1","-v","VERBOSITY=verbose","-d",name],cwd="/",input=test.encode(),stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=30)
                err.write(probe.stderr)
                if probe.returncode!=3 or not re.search(rb"ERROR:\s+42501:",probe.stderr):
                    raise RuntimeError("Expected permission denial: "+label)
            print("DIRECT ACCESS DENIED: "+str(len(DENIED))+" / "+str(len(DENIED)),flush=True)
            plan_output=query(name,PLANNING_SQL).splitlines()
            for marker in ("REVIEWED FUNCTION DEFINITIONS: 15 / 15","CALLABLE ELEVATED ACL: 10 / 10","PLANNING LIFECYCLE AND GUARDS: OK","PLANNING FIXTURE ROLLBACK: OK"):
                if marker not in plan_output:
                    raise RuntimeError("Planning rehearsal marker missing")
                print(marker,flush=True)
            worker_output=query(name,WORKER_SQL).splitlines()
            for marker in ("MARKET WORKER SQL: OK","FX WORKER SQL: OK","BACKFILL SQL: OK","HISTORY SNAPSHOT SQL: OK","HTX SYNC STATE SQL: OK","WORKER FIXTURE ROLLBACK: OK"):
                if marker not in worker_output:
                    raise RuntimeError("Worker SQL rehearsal marker missing: "+marker)
                print(marker,flush=True)
            if fingerprint(name)!=[rev,source_hash]:
                raise RuntimeError("Worker state rollback failed")

            # The live service remains running. Only the verified modules are imported
            # in a separate process with a private network namespace and a guarded DSN.
            pid_text=subprocess.check_output(["systemctl","show","cryptopilot-api.service","-p","MainPID","--value"],text=True,timeout=10).strip()
            if not pid_text.isdigit() or int(pid_text)<2:
                raise RuntimeError("API process not available")
            argv=(pathlib.Path("/proc")/pid_text/"cmdline").read_bytes().split(bytes([0]))
            # uvicorn may be an executable script or a Python module.
            first=pathlib.Path(os.fsdecode(argv[0]))
            if not first.is_absolute():
                raise RuntimeError("API interpreter path unresolved")
            if first.name.startswith("python"):
                interpreter=first
            else:
                interpreter=first.parent/"python"
            if not interpreter.is_file() or not (interpreter.is_relative_to("/opt/cryptopilot") or interpreter.is_relative_to("/usr/bin")):
                raise RuntimeError("API interpreter requires review")
            # No production token or environment is inherited by the child.
            # The network namespace blocks IP access but not local Unix sockets;
            # every psycopg connection is guarded in the test process.
            if name==LIVE or not re.fullmatch(r"cp_reg71_[0-9a-f]{12}",name):
                raise RuntimeError("Invalid API test database")
            admin("GRANT CONNECT ON DATABASE "+name+" TO cryptopilot")
            query(name,"CREATE TABLE cryptopilot_registry.cp71_api_fixture_state AS SELECT * FROM public.owner_state WHERE id=1")
            if query(name,"SELECT count(*) FROM cryptopilot_registry.cp71_api_fixture_state")!="1":
                raise RuntimeError("API state snapshot missing")
            child_result=subprocess.run(
                ["unshare","--net","--","runuser","-u","cryptopilot","--","env","-i","PATH=/usr/bin:/bin",
                 str(interpreter),"-I","-B","-c",API_CHILD,name,os.readlink("/proc/self/ns/net")],
                cwd="/",stdout=subprocess.PIPE,stderr=err,timeout=180)
            # Output contains only fixed test labels. Unexpected output stays private.
            err.write(child_result.stdout)
            err.flush()
            allowed={"API SOURCE HASHES: 6 / 6","ISOLATED ASGI API CHECKS: COMPLETE"}
            allowed.update(x+": OK" for x in (
              "API HEALTH","AUTH REJECTION","STATE GET","WRITE ORIGIN REJECTION",
              "DUPLICATE TRANSACTION REJECTION","STATE PUT","STALE REVISION REJECTION",
              "STATE PERSISTENCE","MARKET API","HISTORY API","OPENING BALANCES API",
              "PLANS LIST","PLAN CREATE","PLAN IDEMPOTENCY","PLAN ID CONFLICT",
              "PLAN STALE REVISION","PLAN DETAILS","PREMATURE COMPLETION REJECTED",
              "PREMATURE ARCHIVE REJECTED","PLAN CANCEL","PLAN CANCEL RETRY","PLAN ARCHIVE",
              "PLAN ARCHIVE RETRY","ARCHIVED PLAN READ","PLANNING DOES NOT MODIFY STATE"))
            lines=child_result.stdout.decode(errors="replace").splitlines()
            for line in lines:
                if line in allowed: print(line,flush=True)
            if child_result.returncode or not allowed.issubset(set(lines)):
                raise RuntimeError("Isolated API checks incomplete; private log retained")
            result=query(name,"""BEGIN;
            UPDATE public.owner_state s SET revision=b.revision,payload=b.payload,updated_at=b.updated_at
              FROM cryptopilot_registry.cp71_api_fixture_state b WHERE s.id=b.id;
            SELECT 'API SOURCE RESTORED: OK' WHERE EXISTS(
              SELECT 1 FROM public.owner_state s JOIN cryptopilot_registry.cp71_api_fixture_state b USING(id)
              WHERE s.revision=b.revision AND s.payload IS NOT DISTINCT FROM b.payload AND s.updated_at=b.updated_at);
            DROP TABLE cryptopilot_registry.cp71_api_fixture_state;
            COMMIT;""")
            if "API SOURCE RESTORED: OK" not in result.splitlines() or fingerprint(name)!=[rev,source_hash]:
                raise RuntimeError("API fixture restore failed")
            print("API SOURCE RESTORED: OK",flush=True)
            # Inventory potential indirect elevated paths; no body or data output.
            sec_count=query(name,"SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog','information_schema') AND has_schema_privilege('cryptopilot',n.oid,'USAGE') AND has_function_privilege('cryptopilot',p.oid,'EXECUTE')")
            print("APP EXECUTABLE NONSYSTEM SECURITY DEFINER ROUTINES:",sec_count,flush=True)
            if sec_count!="10":
                raise RuntimeError("Callable routine inventory changed")
            if query(name,"SELECT count(*) FROM cryptopilot_registry.events")!=query(name,"SELECT source_count FROM cryptopilot_registry.bootstrap WHERE id=1"):
                raise RuntimeError("Journal count changed")
            if fingerprint(name)!=[rev,source_hash]:
                raise RuntimeError("Source changed during role probes")
            print("REGISTRY JOURNAL AND SOURCE STATE: OK",flush=True)
            admin("DROP DATABASE "+name)
            created=False
            print("ISOLATED DATABASE REMOVED: OK",flush=True)
            if fingerprint(LIVE)!=[rev,source_hash]:
                raise RuntimeError("Live source changed after backup; rerun")
            if query(LIVE,ROLE_GATE).splitlines()!=roles:
                raise RuntimeError("Live role gate changed during rehearsal")
            if query(LIVE,"SELECT to_regnamespace('cryptopilot_registry') IS NULL")!="t":
                raise RuntimeError("Live registry appeared during rehearsal")
            print("LIVE ROLE OWNERSHIP GATE UNCHANGED: OK",flush=True)
            print("===== CRYPTOPILOT REGISTRY 71.3.2.4.2.3 API REHEARSAL COMPLETE =====",flush=True)
            print("PRODUCTION DATABASE UNCHANGED",flush=True)
            ok=True
        except Exception as exc:
            # Database output, including records in error details, is private.
            print("STOP:",str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__,flush=True)
            err.flush()
            codes = re.findall(r"(?m)^.*?ERROR:\s+([0-9A-Z]{5}):", log.read_text(errors="replace"))
            if codes:
                print("SQLSTATE:", ", ".join(sorted(set(codes))), flush=True)
            print("Private diagnostic log retained; do not share unredacted",flush=True)
        finally:
            if created:
                try:
                    admin("DROP DATABASE "+name)
                    print("ISOLATED DATABASE REMOVED: OK",flush=True)
                except Exception:
                    ok=False
                    print("STOP: isolated cleanup required:",name,flush=True)
    if not ok:
        raise SystemExit(1)
    print("OWNER_STATE REMAINS ACCOUNTING SOURCE; NO API OR SYNC CHANGES")
    print("BACKUP IS DATABASE-ONLY, NOT OFFSITE OR GLOBAL ROLE BACKUP")

if __name__=="__main__":
    main()
