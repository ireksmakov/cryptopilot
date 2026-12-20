#!/usr/bin/env python3
"""Scoped Nginx cache revalidation change with backup and HTTPS checks."""
import base64
import fcntl
import getpass
import hashlib
import http.client
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import ssl
import subprocess
import tempfile
import time

HOST = "cryptopilot.fizmat-course.com"
EXPECTED = "b4465d51627f32d2fbc3570ae1c839eb5b476e13"
LIMIT = 2_000_000

def require(ok, message):
    if not ok:
        raise RuntimeError(message)

def command(*args):
    p = subprocess.run(args, capture_output=True, text=True, timeout=30)
    require(p.returncode == 0, "Command failed: " + args[0] + " " + args[1])
    return p.stdout

def proposal(source):
    names = re.findall(r"(?m)^\s*server_name\s+([^;]+);", source)
    require(names and all(n.split() == [HOST] for n in names),
            "Site file contains unexpected server names")
    matches = [m for m in re.finditer(r"(?m)^[ \t]*location[ \t]+/[ \t]*\{([^{}]*)\}", source)
               if re.search(r"(?m)^\s*try_files\s+\$uri\s+\$uri/\s+=404\s*;", m.group(1))]
    require(len(matches) == 1, "Static location is not uniquely recognized")
    m = matches[0]
    body = m.group(1)
    require(not re.search(r"(?m)^\s*(include|proxy_pass|fastcgi_pass|return|rewrite)\b", body),
            "Unexpected static location directives")
    require(not re.search(r"(?im)^\s*add_header\s+Cache-Control\b", body),
            "Existing Cache-Control needs manual review")
    if re.search(r"(?m)^\s*expires\s+-1\s*;", body):
        return source
    require(not re.search(r"(?m)^\s*expires\b", body), "Existing expires needs manual review")
    pos = m.start(1)
    indent = re.match(r"[ \t]*", m.group(0)).group(0) + "    "
    return source[:pos] + "\n" + indent + "expires -1;" + source[pos:]

class LocalHTTPS(http.client.HTTPSConnection):
    def connect(self):
        raw = socket.create_connection(("127.0.0.1", 443), timeout=12)
        try:
            self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=HOST)
        except Exception:
            raw.close()
            raise

def request(path, auth=None):
    conn = LocalHTTPS(HOST, timeout=12)
    headers = {"Accept-Encoding": "identity", "Connection": "close"}
    if auth:
        headers["Authorization"] = auth
    try:
        conn.request("GET", path, headers=headers)
        res = conn.getresponse()
        data = res.read(LIMIT+1)
        require(len(data) <= LIMIT, "Unexpected response size")
        sha = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
        security = tuple(sorted((k.lower(), v) for k,v in res.getheaders()
          if k.lower() in {"strict-transport-security","content-security-policy",
                          "x-frame-options","x-content-type-options","referrer-policy",
                          "permissions-policy","www-authenticate"}))
        cache = ",".join(v for k,v in res.getheaders() if k.lower()=="cache-control")
        return res.status, sha, security, cache
    finally:
        conn.close()

def replace(target, data):
    fd, name = tempfile.mkstemp(prefix=".cp-revalidation-", dir=target.parent)
    os.close(fd)
    temp = Path(name)
    try:
        subprocess.run(["cp","-a","--",str(target),str(temp)],check=True)
        with temp.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp,target)
    finally:
        temp.unlink(missing_ok=True)

def interrupted(signum, frame):
    raise RuntimeError("Interrupted")

def main():
    require(os.geteuid()==0 and os.isatty(0),"Run as root in interactive Termius")
    os.umask(0o077)
    lock = open("/root/cryptopilot-nginx-revalidation.lock","a")
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    signal.signal(signal.SIGHUP,interrupted)
    signal.signal(signal.SIGTERM,interrupted)
    dump = command("nginx","-T")
    sections = re.split(r"(?m)^# configuration file (.+):\s*$",dump)
    files = set()
    for i in range(1,len(sections),2):
        name,body=sections[i:i+2]
        if name.startswith("/etc/nginx/sites-enabled/") and re.search(
            r"(?m)^\s*server_name\s+"+re.escape(HOST)+r"\s*;",body):
            files.add(Path(name).resolve())
    require(len(files)==1,"Could not identify unique enabled CRYPTOPILOT site")
    target=files.pop()
    require(target.is_file() and target.is_relative_to("/etc/nginx"),"Unexpected config path")
    original=target.read_bytes()
    source=original.decode("utf-8")
    new=proposal(source).encode("utf-8")
    # Verify the exact authenticated HTML and baseline security headers before changing config.
    login=getpass.getpass("Website login (hidden): ")
    require(bool(login) and ":" not in login,"Invalid login")
    password=getpass.getpass("Website password (hidden): ")
    auth="Basic "+base64.b64encode((login+":"+password).encode()).decode("ascii")
    del password
    paths=("/", "/index.html")
    before={}
    for path in paths:
        anon=request(path)
        authed=request(path,auth)
        require(anon[0]==401 and authed[0]==200 and authed[1]==EXPECTED,
                "Baseline authentication or HTML mismatch")
        before[path]=(anon,authed)
    print("AUTHENTICATION AND HTML BASELINE: OK",flush=True)
    out=Path(tempfile.mkdtemp(prefix="cryptopilot-nginx-backup-",dir="/root"))
    shutil.copy2(target,out/"site.before.conf")
    require((out/"site.before.conf").read_bytes()==original,"Backup mismatch")
    print("PRIVATE CONFIG BACKUP:",out,flush=True)
    changed=False
    try:
        require(target.read_bytes()==original,"Concurrent config change")
        if new!=original:
            changed=True
            replace(target,new)
            command("nginx","-t")
            command("systemctl","reload","nginx")
            time.sleep(2)
        for path in paths:
            anon=request(path)
            authed=request(path,auth)
            require(anon[0]==401 and authed[0]==200 and authed[1]==EXPECTED,
                    "Authentication or HTML changed")
            require(anon[2]==before[path][0][2] and authed[2]==before[path][1][2],
                    "Security response headers changed")
            require("no-cache" in {x.strip().lower() for x in authed[3].split(",")},
                    "Required Cache-Control not served")
            require(not re.search(r"\b(?:public|immutable|max-age|s-maxage)\b",authed[3],re.I),
                    "Conflicting cache directive")
            print(path,"HTTP 200; CACHE-CONTROL:",authed[3],flush=True)
        command("systemctl","is-active","nginx","cryptopilot-api.service")
    except BaseException:
        if changed and target.read_bytes()==new:
            replace(target,original)
            command("nginx","-t")
            command("systemctl","reload","nginx")
            print("NGINX CONFIG ROLLED BACK",flush=True)
        raise
    print("AUTHORIZATION AND SECURITY HEADERS PRESERVED")
    print("NO DATABASE OR BACKEND CHANGES")
    print("===== CRYPTOPILOT HTML REVALIDATION VERIFIED =====")

if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        print("STOP:",str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__)
        raise SystemExit(1)
