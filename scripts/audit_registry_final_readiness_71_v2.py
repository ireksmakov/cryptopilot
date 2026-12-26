#!/usr/bin/env python3
"""CP71.3.2.4.4.1: read-only production readiness evidence; never a cutover."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import subprocess
from datetime import datetime, timezone

ROOT=Path("/opt/cryptopilot/source/backend")
SOURCE=Path("/root/cryptopilot-offsite-j3nyon")
EXPECTED={"main.py":"ec93478e9853ac5c593cb99eb95bbf7040102664","history_auto.py":"37c3c9cabfabdd8f0c3ca2f1dca2b08429b1e209","fx_worker.py":"eb6e740598c00e5325219a4f4729644c1876925f","market_worker.py":"cedc66be9695b5e8fb82d443e3effa86d8c709e7","state_api.py":"cb986b004d94a3b9df9627d2b1477d8a23af934c","htx_sync.py":"671dd8ce45b8aaef3db26633f085edd27d66d0cb","htx_execution_worker.py":"1500bb9f9d5679d4728086fe0769d565c791bada","htx_plan_execution_preview.py":"2b7e4a6855dedfcf845dde445340d022e61e7167","htx_private.py":"d83b242ad1d40834a28959d1f38e1433a496e2cc","planning_api.py":"b4bb9c29df6e068e1de2db0060e77263944d42db","htx_valuation.py":"b6fb66cb6d68da45eba6f0de80710342ed8aed58","htx_candles.py":"1bd20b37e13b15d9e8cb3f61dfb1a65f95294cf0","history_backfill.py":"8c336d6940a640021f7147c5c4e6794a17bbbdd1","market_history_snapshot.sql":"0cfc5355854e34f49c5348c7c4203d26ba255cca"}
REVIEW_SQL="BEGIN READ ONLY;\nSET LOCAL statement_timeout='30s';\nSET LOCAL lock_timeout='5s';\nDO $$ BEGIN\n IF (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname IN ('cryptopilot_planning','cryptopilot_execution') AND p.prokind IN ('f','p'))<>15 THEN RAISE EXCEPTION 'Function inventory changed'; END IF;\n IF EXISTS (\n SELECT 1 FROM (VALUES\n ('cryptopilot_execution.confirm_fill(text,uuid,text)','ba010d3e4819bdb9f89da205ea89a5fb'),\n ('cryptopilot_execution.guard_archived_plan()','5505b962514b06a50383d831ab95ac6d'),\n ('cryptopilot_execution.guard_completed_plan()','b019602d55ebe66b59e6b903e455bd5f'),\n ('cryptopilot_execution.lifecycle_status_base_671(uuid)','a7c0c618dd3b29fe8184f0bca7203014'),\n ('cryptopilot_execution.validate_plan_decision()','25b409905657b47ca67886c1800c042f'),\n ('cryptopilot_planning.archive_summary(uuid)','3f6ec857816fd92a3ff9e15992f8fd2a'),\n ('cryptopilot_planning.cancellation_summary(uuid)','f6731115528cdb1b82db407320379f99'),\n ('cryptopilot_planning.completion_summary(uuid)','2ffc6def1b4c63d7d55f6536149c823d'),\n ('cryptopilot_planning.execution_candidates(uuid,integer,integer)','a9e1605e6ae1ef308a2f42742bf61f07'),\n ('cryptopilot_planning.execution_summary(uuid)','321a39316fe3925f832813a226a5f14d'),\n ('cryptopilot_planning.lifecycle_status(uuid)','06aa48b564759e90431d89eef4cdc587'),\n ('cryptopilot_planning.owner_archive_plan(uuid,boolean)','11c6faea739093c3698758b60f681608'),\n ('cryptopilot_planning.owner_cancel_plan(uuid,text)','b500df9c7df2a02071a888f5433a049b'),\n ('cryptopilot_planning.owner_complete_plan(uuid,boolean)','ded793085a72f9360c1289fb447aa20b'),\n ('cryptopilot_planning.owner_confirm_execution(uuid,text,text)','5007fa219e6b18425f03c72d929a0870')\n ) v(sig,h) WHERE md5(pg_get_functiondef(to_regprocedure(v.sig))) IS DISTINCT FROM v.h\n ) THEN RAISE EXCEPTION 'Reviewed definition changed'; END IF;\n IF (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog','information_schema') AND has_schema_privilege('cryptopilot',n.oid,'USAGE') AND has_function_privilege('cryptopilot',p.oid,'EXECUTE'))<>10 THEN RAISE EXCEPTION 'Callable elevated inventory changed'; END IF;\n IF EXISTS(SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog','information_schema') AND has_schema_privilege('cryptopilot',n.oid,'USAGE') AND has_function_privilege('cryptopilot',p.oid,'EXECUTE') AND (n.nspname<>'cryptopilot_planning' OR p.proowner<>'postgres'::regrole OR NOT coalesce('search_path=pg_catalog'=ANY(p.proconfig),false) OR EXISTS(SELECT 1 FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a WHERE a.grantee=0 AND a.privilege_type='EXECUTE'))) THEN RAISE EXCEPTION 'Elevated ACL changed'; END IF;\nEND $$;\nSELECT 'REVIEWED FUNCTION DEFINITIONS: 15 / 15';\nSELECT 'CALLABLE ELEVATED ACL: 10 / 10';\nCOMMIT;\n"
CHECKS={}
def say(s):
    print(s,flush=True)
def require(cond,label):
    if not cond:
        raise RuntimeError(label)
def run(args,inp=None):
    return subprocess.run([str(x) for x in args],input=inp,text=True,stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,timeout=45,check=True,cwd="/",env={"PATH":"/usr/sbin:/usr/bin:/sbin:/bin","LANG":"C"}).stdout.strip()
def sql(q):
    return run(["runuser","-u","postgres","--","psql","-X","-w","-h","/var/run/postgresql","-p","5432",
        "-d","cryptopilot_db","-qAt","-v","ON_ERROR_STOP=1","-P","pager=off"],q)
def prop(unit,key):
    return run(["systemctl","show",unit,"-p",key,"--value"])
def digest(p,kind="sha256"):
    h=hashlib.new(kind)
    with p.open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""):
            h.update(chunk)
    return h.hexdigest()
def blob(p):
    data=p.read_bytes()
    return hashlib.sha1(("blob "+str(len(data))).encode()+b"\0"+data).hexdigest()
def private(p,directory=False):
    st=p.lstat()
    require(st.st_uid==0 and st.st_mode&0o077==0 and
        (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)),
        "Private path ownership or mode mismatch")
def check(name,fn):
    try:
        fn()
        CHECKS[name]=True
        say(name+": OK")
    except Exception as exc:
        CHECKS[name]=False
        detail=str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__
        say(name+": REVIEW REQUIRED ("+detail+")")
def evidence():
    candidates=sorted(Path("/root").glob("cryptopilot-down-api-report-*/result.json"),
        key=lambda p:p.stat().st_mtime,reverse=True)
    require(bool(candidates),"No successful report")
    p=candidates[0]
    private(p.parent,directory=True); private(p)
    d=json.loads(p.read_text())
    for k in ("separate_cluster","global_metadata_match","database_metadata_match","schema_dump_match",
              "archive_data_match","historical_clone_checked","historical_clone_hash_match"):
        require(d.get(k) is True,"Missing rehearsal result")
    r=d["rollback_checks"]
    for k in ("atomic_abort","atomic_commit","stale_backup_blocked","stale_revision_rejected",
              "reverse_guard_blocked","reverse_atomic_abort","committed_structural_down_migration_tested",
              "original_schema_acl_restored","latest_source_preserved","all_nonregistry_tables_preserved",
              "legacy_worker_sql_tested","legacy_asgi_api_tested","api_network_and_mount_isolation",
              "api_prior_five_preserved"):
        require(r.get(k) is True,"Missing rollback result")
    require(d.get("backup_revision")==164 and d.get("transactions")==4 and
        r.get("post_api_revision")==166 and r.get("post_api_transactions")==6 and
        d.get("production_cutover") is False,"Rehearsal scope mismatch")
    say("REHEARSAL REPORT: "+p.parent.name)
    say("REHEARSAL REVISION / TRANSACTIONS: 164/4 -> 166/6 (ISOLATED)")
    say("HISTORICAL CLONE HASH: MATCH")
    say("REPORT IS LOCAL EVIDENCE; NOT A SIGNED ATTESTATION")
def package():
    private(SOURCE,directory=True)
    m=SOURCE/"SHA256SUMS"
    private(m)
    expected={"cryptopilot-backup.tar.gpg","PLAINTEXT.sha256"}
    seen=set()
    for line in m.read_text(encoding="ascii").splitlines():
        match=re.fullmatch(r"([a-f0-9]{64}) [ *]([A-Za-z0-9_.-]+)",line)
        require(match is not None,"Bad manifest")
        h,n=match.groups()
        require(n in expected and n not in seen,"Unexpected manifest file")
        p=SOURCE/n
        private(p)
        require(digest(p)==h,"Digest mismatch")
        seen.add(n)
    require(seen==expected,"Incomplete manifest")
    require(re.fullmatch(r"[a-f0-9]{64}",(SOURCE/"PLAINTEXT.sha256").read_text().strip()) is not None,"Bad plaintext digest")
    p=SOURCE/"cryptopilot-backup.tar.gpg"
    age=(datetime.now(timezone.utc)-datetime.fromtimestamp(p.stat().st_mtime,timezone.utc)).total_seconds()
    say("LOCAL ENCRYPTED ARCHIVE BYTES: "+str(p.stat().st_size))
    say("ARCHIVE FILE AGE HOURS (NOT SNAPSHOT AGE): "+str(round(age/3600,1)))
    say("ENCRYPTED FILE HASH ONLY; NO NEW DECRYPTION OR OFFSITE PROOF")
def sources():
    ok=0
    for name,h in sorted(EXPECTED.items()):
        p=ROOT/name
        same=p.is_file() and blob(p)==h
        say("SOURCE|"+name+"|"+("MATCH" if same else "DIFFERS OR MISSING"))
        ok+=int(same)
    say("PINNED BACKEND FILES: "+str(ok)+"/"+str(len(EXPECTED)))
    require(ok==len(EXPECTED),"Source drift")
def runtime_copies():
    refs={
        "/usr/local/lib/cryptopilot-execution/htx_execution_worker.py":EXPECTED["htx_execution_worker.py"],
        "/usr/local/lib/cryptopilot-execution/htx_plan_execution_preview.py":EXPECTED["htx_plan_execution_preview.py"],
        "/usr/local/lib/cryptopilot-execution/htx_private.py":EXPECTED["htx_private.py"],
        "/usr/local/sbin/cryptopilot-monitor.py":"d2487bebd0ea40e4601aa7705ad4d1fac63fb933",
        "/usr/local/lib/cryptopilot-trade-activity.py":"2c517c8a4218ab763f00a8c6259138f0e70f7b63",
        "/usr/local/sbin/cryptopilot-backup":"a9a6b99bed941467956b634525358d6e979d4920",
        "/usr/local/lib/cryptopilot-rules.py":"48c984d18abf9882ea60e6e498048ff02204d3f8",
    }
    ok=0
    for name,h in refs.items():
        p=Path(name)
        same=p.is_file() and blob(p)==h
        say("RUNTIME|"+p.name+"|"+("MATCH" if same else "DIFFERS OR MISSING"))
        ok+=int(same)
    require(ok==len(refs),"Runtime copy drift")
def database():
    out=sql("""BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='15s';
SET LOCAL lock_timeout='3s';
SELECT 'STATE|'||revision||'|'||jsonb_array_length(payload->'tx') FROM public.owner_state WHERE id=1;
SELECT 'REGISTRY_ABSENT|'||(to_regnamespace('cryptopilot_registry') IS NULL);
SELECT 'LEGACY_TABLE_COUNTS|'||(SELECT count(*) FROM public.users)||'|'||(SELECT count(*) FROM public.portfolios)||'|'||(SELECT count(*) FROM public.transactions)||'|'||(SELECT count(*) FROM public.p2p_orders);
SELECT 'APP_ROLE_SAFE_ATTRIBUTES|'||(rolcanlogin AND NOT rolsuper AND NOT rolcreaterole AND NOT rolcreatedb AND NOT rolreplication AND NOT rolbypassrls) FROM pg_roles WHERE rolname='cryptopilot';
SELECT 'APP_DB_OWNER|'||pg_has_role('cryptopilot',datdba,'MEMBER') FROM pg_database WHERE datname=current_database();
SELECT 'APP_DB_CREATE|'||has_database_privilege('cryptopilot',current_database(),'CREATE');
SELECT 'APP_DB_TEMP|'||has_database_privilege('cryptopilot',current_database(),'TEMP');
SELECT 'APP_PUBLIC_CREATE|'||has_schema_privilege('cryptopilot','public','CREATE');
SELECT 'APP_OBJECT_OWNER|'||c.relname||'|'||pg_has_role('cryptopilot',c.relowner,'MEMBER') FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relname IN ('users','portfolios','transactions','p2p_orders') AND c.relkind='r' ORDER BY c.relname;
COMMIT;""").splitlines()
    for line in out:
        require(re.fullmatch(r"[A-Za-z_0-9|]+",line) is not None,"Unexpected SQL output")
        say(line)
    state=[l for l in out if l.startswith("STATE|")]
    require(len(state)==1,"Owner state missing")
    say("BACKUP REVISION / COUNT MATCH: "+("YES (NOT FULL FRESHNESS PROOF)" if state==["STATE|164|4"] else "NO; REFRESH REQUIRED"))
    require("REGISTRY_ABSENT|true" in out and "LEGACY_TABLE_COUNTS|0|0|0|0" in out
        and "APP_ROLE_SAFE_ATTRIBUTES|true" in out,"Unexpected production baseline")
    say("PRODUCTION ROLE TRANSITION: STILL REQUIRED; NO ACL CHANGES MADE")
def functions():
    lines=sql(REVIEW_SQL).splitlines()
    require(set(lines)=={"REVIEWED FUNCTION DEFINITIONS: 15 / 15","CALLABLE ELEVATED ACL: 10 / 10"},"Function review incomplete")
    for line in lines: say(line)
def services():
    required=("nginx","postgresql","cryptopilot-api","cryptopilot-market")
    jobs=("activity","backfill","backup","execution","fx","history","htx-sync","monitor","rules")
    ok=True
    for name in required:
        u=name+".service"
        active=prop(u,"ActiveState")
        say("SERVICE|"+u+"|"+("ACTIVE" if active=="active" else "REVIEW"))
        ok=ok and active=="active"
    for name in jobs:
        u="cryptopilot-"+name+".service"
        state=prop(u,"ActiveState")
        result=prop(u,"Result")
        good=prop(u,"LoadState")=="loaded" and state in ("inactive","active","activating") and result=="success"
        say("JOB|"+u+"|"+("OK" if good else "REVIEW"))
        timer="cryptopilot-"+name+".timer"
        good_timer=prop(timer,"ActiveState")=="active" and prop(timer,"UnitFileState")=="enabled"
        say("TIMER|"+timer+"|"+("ACTIVE ENABLED" if good_timer else "REVIEW"))
        ok=ok and good and good_timer
    require(ok,"Service or timer status changed")
def listeners():
    out=run(["ss","-H","-ltn"])
    ok=True
    for port in ("5432","8767"):
        found=[]
        for line in out.splitlines():
            cols=line.split()
            if len(cols)>=5 and cols[3].endswith(":"+port):
                addr=cols[3].rsplit(":",1)[0].strip("[]")
                found.append(addr.startswith("127.") or addr=="::1")
        say("TCP "+port+"|"+("NO LISTENER" if not found else "LOOPBACK ONLY" if all(found) else "NONLOOPBACK LISTENER"))
        ok=ok and all(found)
    require(ok,"Nonloopback sensitive listener")
    say("EXTERNAL IPV4/IPV6 REACHABILITY: NOT TESTED")
def resources():
    d=shutil.disk_usage("/root")
    t=shutil.disk_usage("/var/tmp")
    say("ROOT FREE MiB: "+str(d.free//1048576))
    say("VAR_TMP FREE MiB: "+str(t.free//1048576))
    say("RESTART REQUIRED: "+("YES" if Path("/run/reboot-required").exists() else "NO MARKER"))
    say("CAPACITY AND MAINTENANCE WINDOW: MANUAL REVIEW REQUIRED")
def private_selftest():
    # Only disposable empty objects; never change real backup permissions.
    with tempfile.TemporaryDirectory(prefix="cp71-private-test-") as tmp:
        folder=Path(tmp)
        f=folder/"sample"
        f.touch(mode=0o600)
        folder.chmod(0o700)
        f.chmod(0o600)
        private(folder,directory=True)
        private(f)
        def rejected(p,directory=False):
            try:
                private(p,directory=directory)
            except RuntimeError:
                return
            raise RuntimeError("Private path negative self-test failed")
        rejected(folder)
        rejected(f,directory=True)
        f.chmod(0o644)
        rejected(f)
        f.chmod(0o600)
        link=folder/"link"
        link.symlink_to(f)
        rejected(link)
        folder.chmod(0o755)
        rejected(folder,directory=True)
        folder.chmod(0o700)
    say("PRIVATE PATH SELF-TEST: 7 / 7 OK")
def main():
    require(os.geteuid()==0,"Root required")
    os.umask(0o077)
    private_selftest()
    say("===== CP71.3.2.4.4.1 READINESS AUDIT =====")
    check("LOCAL REHEARSAL EVIDENCE",evidence)
    check("LOCAL ENCRYPTED PACKAGE INTEGRITY",package)
    check("BACKEND SOURCE DRIFT",sources)
    check("INSTALLED RUNTIME COPY DRIFT",runtime_copies)
    check("PRODUCTION DATABASE BASELINE (READ ONLY)",database)
    check("REVIEWED DATABASE FUNCTIONS (READ ONLY)",functions)
    check("SERVICE / TIMER INVENTORY",services)
    check("LOCAL SENSITIVE TCP LISTENERS",listeners)
    check("RESOURCE INVENTORY",resources)
    say("AUDIT CHECK GROUPS OK: "+str(sum(CHECKS.values()))+"/"+str(len(CHECKS)))
    say("OPEN GATE: VERIFIED OFFSITE COPY AND PASSWORD RECOVERY")
    say("OPEN GATE: FRESH CONSISTENT PRE-CUTOVER BACKUP")
    say("OPEN GATE: LIVE ROLE TRANSITION AND CONTROLLED SERVICE WINDOW")
    say("OPEN GATE: LIVE HTTP / NGINX / HTX READ-ONLY AND EXTERNAL NETWORK VERIFICATION")
    say("OPEN GATE: ROLE PASSWORD RECOVERY AND FULL SERVER REBUILD NOT TESTED")
    say("PRODUCTION CUTOVER: NO-GO")
    say("===== CP71.3.2.4.4.1 READINESS AUDIT COMPLETE =====")
    say("NO PRODUCTION WRITES / ROLE CHANGES / SERVICE RESTARTS / EXCHANGE REQUESTS")
if __name__=="__main__":
    main()
