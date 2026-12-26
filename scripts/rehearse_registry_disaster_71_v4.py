#!/usr/bin/env python3
"""CP71.3.2.4.3.3: restore an encrypted backup into a disposable PostgreSQL cluster.
Never connects to the production cluster. No service or trading changes.
Only use the trusted CP71 backup produced on this VPS.
"""
import getpass
import io
import sys
import hashlib
import json
import os
import pathlib
import pwd
import re
import shutil
import subprocess
import tarfile
import tempfile
import warnings

SOURCE = pathlib.Path("/root/cryptopilot-offsite-j3nyon")
DB = "cryptopilot_db"
PORT = "55471"
FILES = {"cryptopilot_db.dump", "globals-no-passwords.sql", "database-create-schema.sql"}
MEMBERS = FILES | {"SHA256SUMS", "recovery-report.json"}
ENV = {"PATH":"/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL":"C", "PGCONNECT_TIMEOUT":"5"}

def require(ok, label):
    if not ok:
        raise RuntimeError(label)

def say(label):
    print(label, flush=True)

def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024), b""):
            h.update(chunk)
    return h.hexdigest()

def verify_manifest(folder, names):
    actual = {}
    for line in (folder/"SHA256SUMS").read_text(encoding="ascii").splitlines():
        m = re.fullmatch(r"([0-9a-f]{64}) [ *]([A-Za-z0-9_.-]+)",line)
        require(m is not None, "Invalid manifest line")
        h, name = m.groups()
        require(name in names and name not in actual, "Unexpected manifest entry")
        p = folder/name
        require(p.is_file() and not p.is_symlink() and digest(p)==h, "Backup checksum mismatch")
        actual[name] = h
    require(set(actual)==names, "Incomplete manifest")
    return actual

def normalize_globals(data):
    lines=[]
    for line in data.decode("utf-8").splitlines():
        x=line.strip()
        if not x or x.startswith("--") or re.fullmatch(r"\\(?:un)?restrict [A-Za-z0-9]+",x):
            continue
        lines.append(x)
    return sorted(lines)

def database_metadata(data):
    lines=[]
    for line in data.decode("utf-8").splitlines():
        x=line.strip()
        if re.match(r"^(?:CREATE DATABASE |ALTER DATABASE |COMMENT ON DATABASE |SECURITY LABEL .* ON DATABASE )",x) or re.match(r"^(?:GRANT|REVOKE) .* ON DATABASE ",x) or re.match(r"^ALTER ROLE .* IN DATABASE ",x):
            lines.append(x)
    require(any(re.match(r'^CREATE DATABASE "?cryptopilot_db"? ',x) for x in lines),
            "Database creation metadata missing")
    return sorted(lines)

def logical_hash(stream):
    h=hashlib.sha256()
    in_copy=False
    for line in stream:
        if not in_copy and re.fullmatch(rb"\\(?:un)?restrict [A-Za-z0-9]+\r?\n",line):
            continue
        h.update(line)
        if not in_copy and line.startswith(b"COPY ") and line.rstrip().endswith(b" FROM stdin;"):
            in_copy=True
        elif in_copy and line.rstrip(b"\r\n")==b"\\.":
            in_copy=False
    require(not in_copy,"Incomplete COPY data")
    return h.hexdigest()

def sort_space_guard(folder, row_count):
    # Input spool, external-sort runs and output may coexist.
    # Preserve 1 GiB of free space for the host, with a conservative
    # allowance for the sort's additional scratch files.
    size = 65 * row_count
    require(shutil.disk_usage(folder).free >= 1024**3 + 3*size,
            "Insufficient free disk space for safe data comparison")

def sorted_row_digest(rows, row_count, folder, sort_memory):
    sort_space_guard(folder, row_count)
    rows.flush()
    require(os.fstat(rows.fileno()).st_size == 65*row_count,
            "Incomplete row hash spool")
    rows.seek(0)
    with tempfile.TemporaryFile(dir=folder) as sorted_rows:
        subprocess.run(["sort","--buffer-size="+sort_memory,"--parallel=1",
                        "--temporary-directory="+str(folder)],
                       stdin=rows,stdout=sorted_rows,stderr=subprocess.PIPE,
                       cwd="/",env=ENV,check=True,timeout=900)
        require(os.fstat(sorted_rows.fileno()).st_size == 65*row_count,
                "Incomplete sorted row hashes")
        sorted_rows.seek(0)
        h=hashlib.sha256()
        for block in iter(lambda:sorted_rows.read(1024*1024),b""):
            h.update(block)
        return h.hexdigest()

def data_manifest(stream, workdir=None, sort_memory="16M"):
    """Exact COPY row multiset comparison via external sorting of SHA256.
    Each duplicate contributes a separate digest. Only one table's fixed-size
    row hashes are spooled at a time; no row-count limit or in-memory row list.
    Unknown data-bearing statements are a hard stop.
    """
    tables, sequences, orders = {}, {}, {}
    header = None
    row_count = 0
    order = None
    setup = re.compile(rb"SET (?:statement_timeout|lock_timeout|idle_in_transaction_session_timeout|transaction_timeout|client_encoding|standard_conforming_strings|check_function_bodies|xmloption|client_min_messages|row_security|default_table_access_method|default_tablespace|escape_string_warning|DateStyle|IntervalStyle|extra_float_digits|TimeZone) = [^;\r\n]+;")
    seq = re.compile(rb"SELECT pg_catalog\.setval\(('(?:[^']|'')+'), (-?[0-9]+), (true|false)\);")
    with tempfile.TemporaryDirectory(prefix="cp71-sort-",dir=workdir) as folder:
        with tempfile.TemporaryFile(dir=folder) as rows:
            for raw in stream:
                if header is not None:
                    if raw == b"\\.\n":
                        require(header not in tables, "Repeated COPY target")
                        digest_value=sorted_row_digest(rows,row_count,folder,sort_memory)
                        tables[header]=(row_count,digest_value)
                        orders[header]=order.hexdigest()
                        header=None
                        rows.seek(0)
                        rows.truncate(0)
                        row_count=0
                        continue
                    require(raw.endswith(b"\n"), "Incomplete COPY row")
                    if row_count % 4096 == 0:
                        sort_space_guard(folder,row_count+4096)
                    h=hashlib.sha256(raw).digest()
                    rows.write(h.hex().encode("ascii")+b"\n")
                    order.update(h)
                    row_count+=1
                    continue
                x=raw.rstrip(b"\r\n")
                if not x or x.startswith(b"--") or re.fullmatch(rb"\\(?:un)?restrict [A-Za-z0-9]+",x):
                    continue
                if setup.fullmatch(x) or x==b"SELECT pg_catalog.set_config('search_path', '', false);":
                    continue
                if x.startswith(b"COPY ") and x.endswith(b" FROM stdin;"):
                    require(x not in tables, "Repeated COPY target")
                    header=x
                    order=hashlib.sha256()
                    sort_space_guard(folder,0)
                    continue
                m=seq.fullmatch(x)
                if m:
                    require(m[1] not in sequences, "Repeated sequence state")
                    sequences[m[1]]=(int(m[2]),m[3])
                    continue
                raise RuntimeError("Unsupported data dump statement; manual review required")
            require(header is None,"Unterminated COPY block")
    require(bool(tables),"No COPY tables in data dump")
    return tables,sequences,orders

def data_compare(a,b):
    at,asq,ao=a
    bt,bsq,bo=b
    bad_tables=sum(at.get(k)!=bt.get(k) for k in at.keys()|bt.keys())
    bad_seq=sum(asq.get(k)!=bsq.get(k) for k in asq.keys()|bsq.keys())
    reordered=sum(ao[k]!=bo[k] for k in at.keys()&bt.keys() if at[k]==bt[k])
    return bad_tables,bad_seq,reordered

def comparison_selftest():
    h=b"COPY public.test (a, b) FROM stdin;\n"
    q=b"SELECT pg_catalog.setval('public.test_id_seq', 7, true);\n"
    def sample(rows,tail=q):
        return data_manifest(io.BytesIO(b"-- header\nSET row_security = off;\n"+h+rows+b"\\.\n"+tail))
    a=sample(b"1\tA\n2\tB\n2\tB\n")
    require(data_compare(a,sample(b"2\tB\n1\tA\n2\tB\n"))==(0,0,1),"Row order self-test failed")
    require(data_compare(a,sample(b"1\tA\n2\tB\n"))[0]==1,"Missing duplicate self-test failed")
    require(data_compare(a,sample(b"1\tX\n2\tB\n2\tB\n"))[0]==1,"Changed row self-test failed")
    require(data_compare(a,sample(b"1\tA\n2\tB\n2\tB\n",q.replace(b", 7,",b", 8,")))[1]==1,"Sequence value self-test failed")
    require(data_compare(a,sample(b"1\tA\n2\tB\n2\tB\n",q.replace(b"true",b"false")))[1]==1,"Sequence is_called self-test failed")
    for bad in (b"INSERT INTO public.test VALUES (1);\n",b"SELECT pg_catalog.lo_create(1);\n",h+b"1\n"):
        try:
            data_manifest(io.BytesIO(bad))
        except RuntimeError:
            pass
        else:
            raise RuntimeError("Unsupported statement self-test failed")
    # Force many sort runs with a tiny buffer, and verify order independence
    # and multiplicity through the same external-sort implementation.
    large=[str(i%4096).encode()+b"\tvalue\n" for i in range(32768)]
    def spill(values):
        return data_manifest(io.BytesIO(h+b"".join(values)+b"\\.\n"+q),sort_memory="64K")
    aa=spill(large)
    require(data_compare(aa,spill(reversed(large)))==(0,0,1),
            "External sort order self-test failed")
    require(data_compare(aa,spill(large[:-1]))[0]==1,
            "External sort multiplicity self-test failed")
    say("DATA COMPARISON SELF-TEST: 10 / 10 OK")

def main():
    os.umask(0o077)
    comparison_selftest()
    if sys.argv[1:]==["--self-test"]:
        return
    require(not sys.argv[1:],"Unexpected argument")
    require(os.geteuid()==0,"Run as root")
    os.umask(0o077)
    require(shutil.which("sort",path=ENV["PATH"]) is not None,"GNU sort unavailable")
    require(SOURCE.is_dir() and not SOURCE.is_symlink(),"Backup directory missing")
    verify_manifest(SOURCE,{"cryptopilot-backup.tar.gpg","PLAINTEXT.sha256"})
    say("ENCRYPTED PACKAGE SHA256: OK")
    encrypted=SOURCE/"cryptopilot-backup.tar.gpg"
    need=2*1024**3+20*encrypted.stat().st_size
    require(min(shutil.disk_usage("/root").free,shutil.disk_usage("/var/tmp").free)>=need,
            "Insufficient disk space for separate cluster")
    report_dir=pathlib.Path(tempfile.mkdtemp(prefix="cryptopilot-disaster-report-",dir="/root"))
    say("PRIVATE REPORT DIRECTORY: "+str(report_dir))
    cluster=None
    data=None
    binpath=None
    completed=False
    historical_hash_match=False
    historical_clone_checked=False
    historical_clone_match=False
    data_checks=[]
    archive_data_match=False
    cleanup_ok=True
    with (report_dir/"private.log").open("ab") as log:
        def run(args, *, check=True, **kwargs):
            return subprocess.run([str(x) for x in args],cwd="/",env=ENV,
                stderr=log,check=check,timeout=900,**kwargs)
        def as_pg(args,**kwargs):
            return run(["runuser","-u","postgres","--",*args],**kwargs)
        try:
            with tempfile.TemporaryDirectory(prefix="cryptopilot-disaster-plain-",dir="/root") as plain_name, \
                 tempfile.TemporaryDirectory(prefix="cp71-gpg-",dir="/tmp") as gh:
                plain=pathlib.Path(plain_name)
                tar=plain/"backup.tar"
                with warnings.catch_warnings():
                    warnings.simplefilter("error",getpass.GetPassWarning)
                    password=getpass.getpass("Backup decryption password (hidden): ")
                require(bool(password),"Empty password")
                try:
                    with tar.open("xb") as out:
                        run(["gpg","--no-options","--homedir",gh,"--batch",
                             "--pinentry-mode","loopback","--no-symkey-cache",
                             "--passphrase-fd","0","--decrypt",encrypted],
                             input=(password+"\n").encode("utf-8"),stdout=out)
                finally:
                    del password
                    run(["gpgconf","--homedir",gh,"--kill","gpg-agent"],
                        stdout=log,check=False)
                expected=(SOURCE/"PLAINTEXT.sha256").read_text(encoding="ascii").strip()
                require(re.fullmatch(r"[0-9a-f]{64}",expected) and digest(tar)==expected,
                        "Decrypted tar checksum mismatch")
                say("DECRYPTION AND PLAINTEXT SHA256: OK")
                with tarfile.open(tar,mode="r:") as tf:
                    seen=set()
                    for item in tf:
                        require(item.name in MEMBERS and item.name not in seen and item.isfile(),
                                "Unexpected tar member")
                        require(0<item.size<=tar.stat().st_size,"Invalid tar member size")
                        with tf.extractfile(item) as inp, (plain/item.name).open("xb") as out:
                            shutil.copyfileobj(inp,out)
                        seen.add(item.name)
                    require(seen==MEMBERS,"Incomplete tar members")
                tar.unlink()
                manifest=verify_manifest(plain,FILES)
                record=json.loads((plain/"recovery-report.json").read_text())
                require(record["database"]==DB and record["files"]==manifest and
                        record["global_passwords_included"] is False,
                        "Recovery report mismatch")
                for k in ("clone_schema_sha256","clone_data_sha256"):
                    require(re.fullmatch(r"[0-9a-f]{64}",record[k]),"Invalid recovery digest")
                require(record["revision"]==164 and record["transaction_count"]==4,
                        "Unexpected recovery point")
                say("INTERNAL BACKUP MANIFEST: 3 / 3 OK")
                archive=plain/"cryptopilot_db.dump"
                listing=run(["pg_restore","--list",archive],stdout=subprocess.PIPE).stdout.decode()
                server=re.search(r"Dumped from database version:\s*(\d+)",listing)
                client=re.search(r"Dumped by pg_dump version:\s*(\d+)",listing)
                require(server and client and server[1]==client[1],"PostgreSQL major version review required")
                binpath=pathlib.Path("/usr/lib/postgresql")/server[1]/"bin"
                for tool in ("initdb","pg_ctl","psql","pg_restore","pg_dump","pg_dumpall"):
                    require((binpath/tool).is_file(),"Matching PostgreSQL binaries unavailable")
                require(not re.search(r"\b(?:SUBSCRIPTION|FOREIGN TABLE|FOREIGN SERVER)\b",listing),
                        "External database dependencies require review")
                globals_bytes=(plain/"globals-no-passwords.sql").read_bytes()
                require(not re.search(rb"(?im)^\s*CREATE\s+TABLESPACE\b",globals_bytes),
                        "Global custom tablespaces require review")
                # initdb already creates postgres. Replay only the authenticated
                # password-free global metadata; skip its duplicate CREATE ROLE.
                role_line=rb"(?m)^CREATE ROLE postgres;\r?$"
                require(len(re.findall(role_line,globals_bytes))<=1,"Unexpected bootstrap role")
                roles_sql=re.sub(role_line,b"",globals_bytes)
                expected_db=database_metadata((plain/"database-create-schema.sql").read_bytes())
                # New data directory and socket, neither is a live cluster path.
                cluster=pathlib.Path(tempfile.mkdtemp(prefix="cp71-disaster-",dir="/var/tmp"))
                require(cluster.parent==pathlib.Path("/var/tmp") and cluster.name.startswith("cp71-disaster-"),
                        "Invalid isolated cluster directory")
                account=pwd.getpwnam("postgres")
                os.chown(cluster,account.pw_uid,account.pw_gid)
                cluster.chmod(0o700)
                data=cluster/"data"
                sock=cluster/"socket"
                sock.mkdir(mode=0o700)
                os.chown(sock,account.pw_uid,account.pw_gid)
                as_pg([binpath/"initdb","-D",data,"--username=postgres",
                       "--auth-local=peer","--auth-host=scram-sha-256",
                       "--encoding=UTF8","--locale=C.UTF-8"],stdout=log)
                options="-c listen_addresses='' -c unix_socket_directories="+str(sock)+ \
                        " -c unix_socket_permissions=0700 -p "+PORT+ \
                        " -c max_connections=12 -c shared_buffers=32MB -c max_worker_processes=4"
                run(["unshare","--net","--","runuser","-u","postgres","--",
                     binpath/"pg_ctl","-D",data,"-l",cluster/"postgres.log","-o",options,
                     "-w","-t","60","start"],stdout=log)
                pid=int((data/"postmaster.pid").read_text().splitlines()[0])
                require(os.readlink("/proc/"+str(pid)+"/ns/net")!=os.readlink("/proc/self/ns/net"),
                        "Network namespace isolation missing")
                # Every database client uses this explicit private socket and port.
                conn=["-h",str(sock),"-p",PORT,"-U","postgres","-w"]
                def pg(tool,args,**kwargs):
                    return as_pg([binpath/tool,*conn,*args],**kwargs)
                def query(db,sql):
                    return pg("psql",["-X","-qAt","-v","ON_ERROR_STOP=1","-d",db],
                              input=sql.encode(),stdout=subprocess.PIPE).stdout.decode().strip()
                identity=query("postgres","SELECT current_setting('data_directory')||'|'||current_setting('unix_socket_directories')||'|'||current_setting('port')||'|'||current_setting('listen_addresses')||'|'||session_user")
                require(identity==str(data)+"|"+str(sock)+"|"+PORT+"||postgres","Wrong PostgreSQL instance")
                require(query("postgres","SELECT count(*) FROM pg_database WHERE datname='cryptopilot_db'")=="0",
                        "Recovery database already exists in target")
                say("SEPARATE CLUSTER IDENTITY AND NETWORK ISOLATION: OK")
                pg("psql",["-X","-v","ON_ERROR_STOP=1","-d","postgres"],
                   input=roles_sql,stdout=log)
                restored_globals=pg("pg_dumpall",["--globals-only","--no-role-passwords","-l","postgres"],
                                     stdout=subprocess.PIPE).stdout
                require(normalize_globals(globals_bytes)==normalize_globals(restored_globals),
                        "Restored global metadata differs")
                say("GLOBAL ROLES / MEMBERSHIPS / SETTINGS: MATCH")
                with archive.open("rb") as inp:
                    pg("pg_restore",["--create","--exit-on-error","-d","postgres"],stdin=inp,stdout=log)
                require(query(DB,"SELECT current_setting('data_directory')||'|'||current_database()")
                        ==str(data)+"|"+DB,"Wrong restored database")
                require(query(DB,"SELECT to_regnamespace('cryptopilot_registry') IS NULL")=="t",
                        "Unexpected registry in pre-migration archive")
                state=query(DB,"SELECT revision||'|'||jsonb_array_length(payload->'tx') FROM public.owner_state WHERE id=1 AND jsonb_typeof(payload->'tx')='array'")
                require(state==str(record["revision"])+"|"+str(record["transaction_count"]),
                        "Recovered owner_state mismatch")
                say("RECOVERED STATE REVISION: "+str(record["revision"]))
                say("RECOVERED TRANSACTIONS: "+str(record["transaction_count"]))
                with tempfile.TemporaryFile(dir=plain) as tmp:
                    pg("pg_dump",["-Fp","--schema-only","-d",DB],stdout=tmp)
                    tmp.seek(0)
                    require(logical_hash(tmp)==record["clone_schema_sha256"],
                            "LOGICAL SCHEMA / OBJECT OWNER / ACL mismatch")
                say("LOGICAL SCHEMA / OBJECT OWNER / ACL: EXACT MATCH")
                # Use the authenticated original archive as an independent
                # reference for COPY payloads and sequence values.
                with tempfile.TemporaryFile(dir=plain) as tmp:
                    with archive.open("rb") as inp:
                        run([binpath/"pg_restore","--data-only","--file=-"],stdin=inp,stdout=tmp)
                    tmp.seek(0)
                    original=data_manifest(tmp,workdir=plain)
                say("ARCHIVE COPY TABLES: "+str(len(original[0])))
                say("ARCHIVE SEQUENCES: "+str(len(original[1])))
                say("ARCHIVE COPY ROWS: "+str(sum(x[0] for x in original[0].values())))
                say("LARGEST COPY TABLE ROWS: "+str(max(x[0] for x in original[0].values())))
                say("EXTERNAL SORT MEMORY BUFFER: 16 MiB")
                # pg_dump textual timestamps may depend on the session zone.
                # Try only explicit settings of this isolated cluster and UTC,
                # never connect to the production database.
                zones=list(dict.fromkeys(["Etc/UTC","UTC",query(DB,"SHOW TimeZone"),query("postgres","SHOW TimeZone"),"Europe/Moscow"]))
                attempts=zones
                for zone in attempts:
                    if zone is not None:
                        require(re.fullmatch(r"[A-Za-z0-9_+./:-]{1,80}",zone),"Unexpected TimeZone setting")
                    with tempfile.TemporaryFile(dir=plain) as tmp:
                        if zone is None:
                            pg("pg_dump",["-Fp","--data-only","-d",DB],stdout=tmp)
                        else:
                            as_pg(["env","PGOPTIONS=-c TimeZone="+zone,binpath/"pg_dump",*conn,
                                   "-Fp","--data-only","-d",DB],stdout=tmp)
                        tmp.seek(0)
                        exact=logical_hash(tmp)==record["clone_data_sha256"]
                        tmp.seek(0)
                        restored=data_manifest(tmp,workdir=plain)
                    bad_tables,bad_seq,reordered=data_compare(original,restored)
                    data_checks.append({"zone":zone,"table_mismatch":bad_tables,
                        "sequence_mismatch":bad_seq,"row_order_differences":reordered,
                        "historical_hash_match":exact})
                    say("DATA CHECK ["+(zone or "default")+"]: TABLE MISMATCH="+str(bad_tables)+
                        " SEQUENCE MISMATCH="+str(bad_seq)+" ROW ORDER DIFFERENCES="+str(reordered)+
                        " HISTORICAL SHA256="+("MATCH" if exact else "DIFFERS"))
                    if bad_tables:
                        for k in sorted(original[0].keys()|restored[0].keys()):
                            if original[0].get(k)!=restored[0].get(k):
                                before=original[0].get(k,(None,None))[0]
                                after=restored[0].get(k,(None,None))[0]
                                say("COPY DIFFERENCE: "+k.decode("utf-8",errors="replace")[:200]+" ROWS="+str(before)+"/"+str(after))
                    if not bad_tables and not bad_seq:
                        archive_data_match=True
                        historical_hash_match=exact
                        break
                require(archive_data_match,"Archive data or sequence comparison failed")
                say("ARCHIVE COPY CONTENT / DUPLICATES / SEQUENCE STATES: EXACT MATCH")
                say("HISTORICAL TEXT SHA256: "+("EXACT MATCH" if historical_hash_match else "DIFFERS; REVIEW REQUIRED"))
                # Compare database CREATE/OWNER/ACL/settings SQL from the new dump
                # to the matching metadata saved from the original archive.
                with tempfile.TemporaryFile(dir=plain) as tmp:
                    pg("pg_dump",["-Fc","--schema-only","-d",DB],stdout=tmp)
                    tmp.seek(0)
                    dbmeta=run([binpath/"pg_restore","--schema-only","--create","--file=-"],
                               stdin=tmp,stdout=subprocess.PIPE).stdout
                require(database_metadata(dbmeta)==expected_db,"Database owner / ACL / settings differ")
                say("DATABASE CREATION / OWNER / ACL / SETTINGS: MATCH")
                require(query(DB,"SELECT count(*) FROM pg_roles WHERE rolname='cryptopilot' AND rolcanlogin AND NOT rolsuper")=="1",
                        "Application role attributes mismatch")
                say("APPLICATION ROLE ATTRIBUTES: OK")
                say("ISOLATED DATABASE RECOVERY: OK")
                # Reproduce the historical backup's template0 clone procedure
                # only in this already verified, private, disposable cluster.
                # Preserve the independent --create restore and its ACL checks.
                if not historical_hash_match:
                    clone_name="cp_reg71_hash_review"
                    require(query("postgres","SELECT count(*) FROM pg_database WHERE datname='"+clone_name+"'")=="0",
                            "Historical comparison clone already exists")
                    query("postgres","CREATE DATABASE "+clone_name+" WITH TEMPLATE template0 ALLOW_CONNECTIONS false")
                    query("postgres","REVOKE CONNECT, TEMPORARY ON DATABASE "+clone_name+" FROM PUBLIC")
                    query("postgres","ALTER DATABASE "+clone_name+" ALLOW_CONNECTIONS true")
                    require(query(clone_name,"SELECT current_setting('data_directory')||'|'||current_database()")
                            ==str(data)+"|"+clone_name,"Wrong historical comparison clone")
                    with archive.open("rb") as inp:
                        pg("pg_restore",["--exit-on-error","--single-transaction","-d",clone_name],stdin=inp,stdout=log)
                    with tempfile.TemporaryFile(dir=plain) as tmp:
                        as_pg(["env","PGOPTIONS=-c TimeZone=Etc/UTC",binpath/"pg_dump",*conn,
                               "-Fp","--data-only","-d",clone_name],stdout=tmp)
                        tmp.seek(0)
                        historical_clone_match=logical_hash(tmp)==record["clone_data_sha256"]
                        tmp.seek(0)
                        clone_manifest=data_manifest(tmp,workdir=plain)
                    bad_tables,bad_seq,reordered=data_compare(original,clone_manifest)
                    say("HISTORICAL CLONE DATA CHECK: TABLE MISMATCH="+str(bad_tables)+
                        " SEQUENCE MISMATCH="+str(bad_seq)+" ROW ORDER DIFFERENCES="+str(reordered))
                    data_checks.append({"zone":"Etc/UTC","mode":"template0_without_create",
                        "table_mismatch":bad_tables,"sequence_mismatch":bad_seq,
                        "row_order_differences":reordered,"historical_hash_match":historical_clone_match})
                    require(not bad_tables and not bad_seq,"Historical clone archive comparison failed")
                    historical_clone_checked=True
                    say("HISTORICAL CLONE TEXT SHA256: "+("MATCH" if historical_clone_match else "DIFFERS"))
                    query("postgres","DROP DATABASE "+clone_name)
                    say("HISTORICAL COMPARISON CLONE REMOVED: OK")
                completed=True
        except Exception as exc:
            say("STOP: "+(str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__))
            say("Private diagnostic log retained; do not share unredacted")
        finally:
            if cluster is not None:
                try:
                    if data is not None and (data/"postmaster.pid").exists():
                        stopped=as_pg([binpath/"pg_ctl","-D",data,"status"],stdout=log,check=False)
                        if stopped.returncode==0:
                            as_pg([binpath/"pg_ctl","-D",data,"-m","fast","-w","-t","60","stop"],stdout=log)
                            stopped=as_pg([binpath/"pg_ctl","-D",data,"status"],stdout=log,check=False)
                        require(stopped.returncode==3,"Unable to confirm isolated cluster stopped")
                    if not completed and (cluster/"postgres.log").is_file():
                        with (cluster/"postgres.log").open("rb") as inp:
                            shutil.copyfileobj(inp,log)
                    shutil.rmtree(cluster)
                    say("ISOLATED CLUSTER STOPPED AND REMOVED: OK")
                except Exception:
                    cleanup_ok=False
                    say("STOP: isolated cluster cleanup requires review: "+str(cluster))
    if not completed or not cleanup_ok:
        raise SystemExit(1)
    say("TEMPORARY PLAINTEXT DIRECTORY REMOVED: OK")
    (report_dir/"result.json").write_text(json.dumps({
        "backup_revision":164,"transactions":4,"separate_cluster":True,
        "global_metadata_match":True,"database_metadata_match":True,
        "schema_dump_match":True,"archive_data_match":archive_data_match,
        "historical_data_dump_match":historical_hash_match,
        "historical_clone_checked":historical_clone_checked,
        "historical_clone_hash_match":historical_clone_match,
        "data_checks":data_checks,"offsite_verified":False,
        "role_passwords_restored":False,"production_cutover":False
    },indent=2)+"\n")
    if historical_hash_match:
        say("===== CP71.3.2.4.3.3 DISASTER RECOVERY REHEARSAL COMPLETE =====")
    elif historical_clone_checked and historical_clone_match:
        say("===== CP71.3.2.4.3.3 CONTENT VERIFIED; HISTORICAL CLONE HASH MATCH =====")
    else:
        say("===== CP71.3.2.4.3.3 CONTENT VERIFIED; HISTORICAL HASH REVIEW REQUIRED =====")
    say("NO PRODUCTION CONNECTION OR SERVICE CHANGES")
    say("ROLE PASSWORDS, OFFSITE COPY AND FULL SERVER REBUILD NOT TESTED")
    if not (historical_hash_match or (historical_clone_checked and historical_clone_match)):
        raise SystemExit(2)

if __name__=="__main__":
    try:
        main()
    except RuntimeError as exc:
        say("STOP: "+str(exc))
        raise SystemExit(1)
