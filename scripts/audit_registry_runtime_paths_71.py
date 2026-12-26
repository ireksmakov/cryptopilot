#!/usr/bin/env python3
"""CP71.3.2.4.2 read-only inventory of deployed service entry points."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys

NAMES=("activity","api","backfill","backup","execution","fx","history","htx-sync","market","monitor","rules")
ROOT=Path("/opt/cryptopilot/source/backend")
LIB=Path("/usr/local/lib/cryptopilot-execution")
EXPECTED={
 "main.py":"ec93478e9853ac5c593cb99eb95bbf7040102664",
 "history_auto.py":"37c3c9cabfabdd8f0c3ca2f1dca2b08429b1e209",
 "fx_worker.py":"eb6e740598c00e5325219a4f4729644c1876925f",
 "market_worker.py":"cedc66be9695b5e8fb82d443e3effa86d8c709e7",
 "state_api.py":"cb986b004d94a3b9df9627d2b1477d8a23af934c",
 "htx_sync.py":"671dd8ce45b8aaef3db26633f085edd27d66d0cb",
 "htx_execution_worker.py":"1500bb9f9d5679d4728086fe0769d565c791bada",
 "htx_plan_execution_preview.py":"2b7e4a6855dedfcf845dde445340d022e61e7167",
 "htx_private.py":"d83b242ad1d40834a28959d1f38e1433a496e2cc",
}
PATHS=re.compile(r"(?<![\w./-])/(?:opt/cryptopilot/|usr/local/(?:bin|sbin|lib)/)[A-Za-z0-9_./-]+")
REL=re.compile(r"(?<![\w./-])(?:backend/)?([A-Za-z_][A-Za-z0-9_]*\.(?:py|sh))(?![\w.-])")
FLAGS={
 "TEMP":r"\b(?:CREATE\s+TEMP(?:ORARY)?\s+TABLE|pg_temp)\b",
 "DDL":r"\b(?:CREATE\s+(?:TABLE|SCHEMA|INDEX|TEMP(?:ORARY)?\s+TABLE)|ALTER\s+TABLE|DROP\s+TABLE|GRANT\s+\w|REVOKE\s+\w)\b",
 "REGISTRY":r"\b(?:transactions|p2p_orders|portfolios|users|cryptopilot_registry)\b",
 "POSTGRES_SWITCH":r"(?:runuser|sudo)[^\n]{0,100}postgres",
 "PSQL":r"\bpsql\b",
 "PG_DUMP":r"\bpg_dump(?:all)?\b",
}
def call(args,inp=None):
    return subprocess.run(args,input=inp,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,check=True,timeout=45,cwd="/").stdout
def prop(unit,key):
    return call(["systemctl","show",unit,"--property="+key,"--value"]).strip()
def eligible(p):
    try:
        p=p.resolve(strict=True)
        allowed=p.is_relative_to(ROOT) or p.is_relative_to(LIB) or (
            p.is_relative_to("/usr/local/bin") or p.is_relative_to("/usr/local/sbin") or p.is_relative_to("/usr/local/lib")
        ) and ("cryptopilot" in str(p).lower() or p.suffix in (".py",".sh"))
        return p if allowed and p.is_file() and p.stat().st_size<=2_000_000 and not re.search(r"(?:secret|credential|password|token|\.env|\.key|\.pem)",str(p),re.I) else None
    except OSError:
        return None
def paths(txt,wd):
    out=set()
    for v in PATHS.findall(txt):
        p=eligible(Path(v))
        if p: out.add(p)
    for v in REL.findall(txt):
        for base in (wd,ROOT,LIB):
            p=eligible(base/v)
            if p: out.add(p)
    if re.search(r"\bmain:app\b",txt):
        p=eligible(ROOT/"main.py")
        if p: out.add(p)
    return out
def report(p):
    b=p.read_bytes()
    if b"\0" in b[:8192]:
        print("  BINARY ENTRY|"+p.name,flush=True)
        return ""
    src=b.decode("utf-8",errors="replace")
    digest=hashlib.sha1(("blob "+str(len(b))).encode()+b"\0"+b).hexdigest()
    match="MATCH" if EXPECTED.get(p.name)==digest else "DIFFERENT" if p.name in EXPECTED else "NOT_COMPARED"
    st=p.stat()
    flags=",".join(k for k,v in FLAGS.items() if re.search(v,src,re.I)) or "NONE"
    print("  FILE|"+str(p)+"|"+digest+"|"+match+"|UID="+str(st.st_uid)+"|MODE="+oct(st.st_mode & 0o777)+"|"+flags,flush=True)
    return src
def main():
    print("===== SERVICE ENTRY POINTS =====",flush=True)
    for n in NAMES:
        u="cryptopilot-"+n+".service"
        user=prop(u,"User") or "root"
        if not re.fullmatch(r"[A-Za-z0-9_.-]+",user): user="REVIEW"
        kind=prop(u,"Type")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+",kind): kind="REVIEW"
        print(u+"|USER="+user+"|TYPE="+kind,flush=True)
        cmd="\n".join(prop(u,k) for k in ("ExecStartPre","ExecStart","ExecStartPost"))
        wd=Path(prop(u,"WorkingDirectory") or "/")
        found=paths(cmd,wd)
        if n=="execution":
            for v in ("htx_execution_worker.py","htx_plan_execution_preview.py","htx_private.py"):
                p=eligible(LIB/v)
                if p: found.add(p)
        # Only report actual verified files, not command lines or file contents.
        if not found: print("  ENTRY_UNRESOLVED",flush=True)
        if re.search(r"/(?:usr/)?bin/(?:ba)?sh\b",cmd):
            print("  SHELL_WRAPPER_REVIEW",flush=True)
        seen=set()
        for level in range(2):
            nxt=set()
            for p in sorted(found-seen):
                seen.add(p)
                src=report(p)
                if level==0: nxt.update(paths(src,p.parent))
            found=nxt
    print("===== CORE SOURCE CHECK =====",flush=True)
    for name in sorted(EXPECTED):
        p=eligible(ROOT/name)
        if p: report(p)
        else: print("  CORE_MISSING|"+name,flush=True)
    print("===== TIMERS =====",flush=True)
    for n in NAMES:
        u="cryptopilot-"+n+".timer"
        if prop(u,"LoadState")=="loaded":
            print(u+"|"+prop(u,"ActiveState")+"|"+prop(u,"UnitFileState"),flush=True)
    print("===== DATABASE ROLES =====",flush=True)
    sql="""BEGIN READ ONLY;
SET LOCAL statement_timeout='10s';
SELECT 'ROLE|'||rolname||'|LOGIN='||rolcanlogin||'|SUPER='||rolsuper
FROM pg_roles WHERE rolname IN ('cryptopilot','cryptopilot-activity','nobody','postgres') ORDER BY rolname;
SELECT 'DB_OWNER|'||pg_get_userbyid(datdba) FROM pg_database WHERE datname=current_database();
SELECT 'REGISTRY_ABSENT|'||(to_regnamespace('cryptopilot_registry') IS NULL);
SELECT 'OWNER_STATE|'||revision||'|TX='||jsonb_array_length(payload->'tx') FROM public.owner_state WHERE id=1;
COMMIT;"""
    print(call(["runuser","-u","postgres","--","psql","-X","-w","-qAt","-v","ON_ERROR_STOP=1","-d","cryptopilot_db"],sql).strip(),flush=True)
    print("===== CP71.3.2.4.2 RUNTIME PATH AUDIT COMPLETE =====",flush=True)
    print("READ ONLY; NO SERVICE EXECUTION OR DATABASE CHANGES",flush=True)
    print("STATIC INDICATORS ONLY; ISOLATED RUNTIME TEST STILL REQUIRED",flush=True)
if __name__=="__main__":
    try: main()
    except Exception as e:
        print("STOP: "+type(e).__name__,file=sys.stderr)
        sys.exit(1)
