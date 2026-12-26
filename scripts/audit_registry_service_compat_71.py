#!/usr/bin/env python3
"""CP71.3.2.4.1: read-only deployed service and database dependency inventory."""
import hashlib
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path("/opt/cryptopilot/source/backend")
SQL = """BEGIN READ ONLY;
SET LOCAL statement_timeout='15s';
SELECT 'DB_OWNER|'||pg_get_userbyid(datdba) FROM pg_database WHERE datname=current_database();
SELECT 'APP_CONNECT|'||has_database_privilege('cryptopilot',current_database(),'CONNECT');
SELECT 'APP_CREATE|'||has_database_privilege('cryptopilot',current_database(),'CREATE');
SELECT 'APP_TEMP|'||has_database_privilege('cryptopilot',current_database(),'TEMP');
SELECT 'PUBLIC_CREATE|'||has_schema_privilege('cryptopilot','public','CREATE');
SELECT 'APP_MEMBERSHIP|'||rolname FROM pg_roles
 WHERE rolname<>'cryptopilot' AND pg_has_role('cryptopilot',oid,'MEMBER') ORDER BY rolname;
SELECT 'DB_GRANT|'||CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END
 ||'|'||a.privilege_type
 FROM pg_database d CROSS JOIN LATERAL aclexplode(coalesce(d.datacl,acldefault('d',d.datdba))) a
 WHERE d.datname=current_database() ORDER BY 1;
SELECT 'ACTIVE_ROLE|'||coalesce(usename,'(none)')||'|'||count(*)
 FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()
 GROUP BY usename ORDER BY usename;
SELECT 'DB_ROLE_SETTINGS_COUNT|'||count(*) FROM pg_db_role_setting
 WHERE setdatabase IN (0,(SELECT oid FROM pg_database WHERE datname=current_database()))
 AND setrole IN (0,'cryptopilot'::regrole);
SELECT 'LIVE_REGISTRY_ABSENT|'||(to_regnamespace('cryptopilot_registry') IS NULL);
SELECT 'OWNER_STATE_REVISION|'||revision||'|TX_COUNT|'||jsonb_array_length(payload->'tx')
 FROM public.owner_state WHERE id=1;
COMMIT;
"""
# Conservative textual indicators, not a parser or evidence of actual execution.
PATTERNS = {
    "REGISTRY": re.compile(r"\b(?:transactions|p2p_orders|users|portfolios|cryptopilot_registry)\b",re.I),
    "DDL": re.compile(r"\b(?:CREATE\s+(?:(?:OR\s+REPLACE|TEMP(?:ORARY)?|UNLOGGED|UNIQUE)\s+)?(?:TABLE|SCHEMA|INDEX|FUNCTION|PROCEDURE|VIEW|TRIGGER|SEQUENCE|DATABASE|ROLE)|ALTER\s+(?:TABLE|SCHEMA|DATABASE|ROLE|FUNCTION|SEQUENCE)|DROP\s+(?:TABLE|SCHEMA|DATABASE|INDEX|FUNCTION|ROLE)|TRUNCATE|GRANT\s+\w|REVOKE\s+\w|create_all\s*\(|drop_all\s*\()",re.I),
    "TEMP": re.compile(r"\b(?:TEMP(?:ORARY)?\s+TABLE|pg_temp|TEMP(?:ORARY)?\s+VIEW)\b",re.I),
}
UNIT = re.compile(r"^cryptopilot-[A-Za-z0-9_.@-]+\.(?:service|timer)$")
SAFE = re.compile(r"^[A-Za-z0-9_.@\\-]+$")
def call(args, inp=None):
    return subprocess.run(args, input=inp, text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=True, timeout=60, cwd="/").stdout
def prop(unit, name):
    return call(["systemctl","show",unit,"--property="+name,"--value"]).strip()
def safe(value):
    return value if SAFE.fullmatch(value) else "(review)"
def main():
    if not ROOT.is_dir():
        raise RuntimeError("backend directory missing")
    installed = call(["systemctl","list-unit-files","cryptopilot-*.service","cryptopilot-*.timer","--no-legend","--no-pager"])
    loaded = call(["systemctl","list-units","--all","cryptopilot-*.service","cryptopilot-*.timer","--plain","--no-legend","--no-pager"])
    units = sorted({tok for line in (installed+"\n"+loaded).splitlines() for tok in line.split()[:2] if UNIT.fullmatch(tok)})
    services = [u for u in units if u.endswith(".service") and "@." not in u]
    timers = [u for u in units if u.endswith(".timer") and "@." not in u]
    if not services:
        raise RuntimeError("no CRYPTOPILOT services found")
    print("===== SERVICE INVENTORY =====",flush=True)
    for u in services:
        fields = [prop(u,k) for k in ("LoadState","ActiveState","SubState","Result","ExecMainStatus","User")]
        print(u+"|"+"|".join(safe(v or "default") for v in fields),flush=True)
        # Never print full ExecStart, environment, logs or command arguments.
        cmd = " ".join(prop(u,k) for k in ("ExecStartPre","ExecStart","ExecStartPost"))
        files = sorted(set(re.findall(r"(?<![\w./-])(?:/opt/cryptopilot/source/backend/|backend/)?([A-Za-z_][A-Za-z0-9_./-]*\.py)(?![\w./-])",cmd)))
        wd = prop(u,"WorkingDirectory")
        resolved = set()
        for f in files:
            for p in (ROOT/f,pathlib.Path(wd or "/")/f):
                p = p.resolve()
                if p.is_relative_to(ROOT.resolve()) and p.is_file():
                    resolved.add(str(p.relative_to(ROOT)))
        # Common Python module or uvicorn entry point (only emit a verified local file).
        for m in re.findall(r"(?:\s-m\s+|\s)([A-Za-z_][A-Za-z0-9_.]*)(?::[A-Za-z_][A-Za-z0-9_]*)?(?=\s|;|$)",cmd):
            p = ROOT / (m.replace(".","/")+".py")
            if p.is_file() and p.resolve().is_relative_to(ROOT.resolve()):
                resolved.add(str(p.relative_to(ROOT)))
        print("  ENTRY|" + (",".join(sorted(resolved)) if resolved else "MANUAL_REVIEW"),flush=True)
    print("===== TIMERS =====",flush=True)
    for u in timers:
        print(u+"|"+safe(prop(u,"ActiveState"))+"|"+safe(prop(u,"UnitFileState") or "unknown"),flush=True)
    print("===== DEPLOYED SOURCE INDICATORS =====",flush=True)
    count=0
    flagged=0
    for p in sorted(ROOT.rglob("*")):
        if p.suffix not in (".py",".sql") or not p.is_file() or p.is_symlink():
            continue
        rel=p.relative_to(ROOT)
        if any(x.startswith(".") or x in ("venv","__pycache__","node_modules","site-packages") for x in rel.parts):
            continue
        if not p.resolve().is_relative_to(ROOT.resolve()):
            continue
        if p.stat().st_size>2_000_000:
            print(str(rel)+"|MANUAL_REVIEW_LARGE_FILE",flush=True)
            continue
        b=p.read_bytes()
        src=b.decode("utf-8",errors="replace")
        count+=1
        labels=[k for k,v in PATTERNS.items() if v.search(src)]
        if labels:
            flagged+=1
            print(str(rel)+"|"+",".join(labels),flush=True)
    print("SOURCE_FILES_SCANNED|"+str(count)+"|FLAGGED|"+str(flagged),flush=True)
    for f in ("state_api.py","htx_sync.py"):
        b=(ROOT/f).read_bytes()
        print("SOURCE_BLOB|"+f+"|"+hashlib.sha1(("blob "+str(len(b))).encode()+b"\0"+b).hexdigest(),flush=True)
    print("===== DATABASE CONNECTION AND ACL =====",flush=True)
    print(call(["runuser","-u","postgres","--","psql","-X","-w","-qAt","-v","ON_ERROR_STOP=1","-d","cryptopilot_db"],SQL).strip(),flush=True)
    print("===== CP71.3.2.4.1 SERVICE PREFLIGHT COMPLETE =====",flush=True)
    print("READ ONLY; NO SERVICE START, RESTART, MIGRATION OR TRADING",flush=True)
    print("INDICATORS REQUIRE REVIEW; RUNTIME COMPATIBILITY NOT YET PROVEN",flush=True)
if __name__=="__main__":
    try:
        main()
    except Exception as e:
        # Exceptions may contain command arguments; never print them.
        print("STOP: "+type(e).__name__,file=sys.stderr)
        sys.exit(1)
