#!/usr/bin/env python3
"""Read-only diagnostic of the production service worker route."""
import base64
import getpass
import hashlib
import http.client
from pathlib import Path
import re
import socket
import ssl
import subprocess

HOST="cryptopilot.fizmat-course.com"
HTML="b4465d51627f32d2fbc3570ae1c839eb5b476e13"
LIMIT=2_000_000

def blob(data):
    return hashlib.sha1(b"blob "+str(len(data)).encode()+b"\0"+data).hexdigest()

class LocalHTTPS(http.client.HTTPSConnection):
    def connect(self):
        raw=socket.create_connection(("127.0.0.1",443),timeout=10)
        try:
            self.sock=ssl.create_default_context().wrap_socket(raw,server_hostname=HOST)
        except BaseException:
            raw.close()
            raise

def check(path,auth=None):
    conn=LocalHTTPS(HOST,timeout=10)
    headers={"Accept-Encoding":"identity","Cache-Control":"no-cache","Connection":"close"}
    if auth: headers["Authorization"]=auth
    try:
        conn.request("GET",path,headers=headers)
        res=conn.getresponse()
        data=res.read(LIMIT+1)
        mime=res.getheader("Content-Type","").split(";")[0]
        print(path,"AUTH" if auth else "ANON","HTTP",res.status,"MIME",mime)
        if res.status==200 and len(data)<=LIMIT:
            print("  BLOB:",blob(data))
            print("  CACHE:",res.getheader("Cache-Control") or "not set")
    finally: conn.close()

def main():
    dump=subprocess.run(["nginx","-T"],capture_output=True,text=True,check=True).stdout
    roots=set()
    for m in re.finditer(r"(?m)^\s*root\s+([^;]+);",dump):
        value=m.group(1).strip().strip('"').strip("'")
        if value.startswith("/") and "$" not in value:
            p=Path(value).resolve()
            f=p/"index.html"
            if f.is_file() and f.stat().st_size<=LIMIT and blob(f.read_bytes())==HTML:
                roots.add(p)
    print("MATCHING HTML ROOTS:",len(roots))
    for root in sorted(roots):
        p=root/"sw.js"
        print("WORKER FILE:", "PRESENT" if p.is_file() else "ABSENT")
        if p.is_file() and p.stat().st_size<=LIMIT:
            print("  DISK BLOB:",blob(p.read_bytes()))
    sections=re.split(r"(?m)^# configuration file (.+):\s*$",dump)
    for i in range(1,len(sections),2):
        name,body=sections[i:i+2]
        if not re.search(r"(?m)^\s*server_name\s+"+re.escape(HOST)+r"\s*;",body):
            continue
        for m in re.finditer(r"(?m)^\s*location\s+([^{}\n]+)\{([^{}]*)\}",body):
            selector,block=m.groups()
            if "sw.js" not in selector: continue
            print("EXPLICIT WORKER LOCATION:",selector.strip())
            for code in re.findall(r"(?m)^\s*return\s+([0-9]{3})\b",block):
                print("  RETURN STATUS:",code)
            print("  AUTH OFF:",bool(re.search(r"(?m)^\s*auth_basic\s+off\s*;",block)))
            print("  OTHER ROUTING:",bool(re.search(r"(?m)^\s*(?:alias|proxy_pass|rewrite|include)\s+",block)))
    user=getpass.getpass("Website login (hidden): ")
    if not user or ":" in user: raise SystemExit("STOP: invalid login")
    password=getpass.getpass("Website password (hidden): ")
    auth="Basic "+base64.b64encode((user+":"+password).encode()).decode("ascii")
    del password
    check("/sw.js")
    check("/sw.js",auth)
    check("/index.html",auth)
    print("===== WORKER ROUTE DIAGNOSTICS COMPLETED =====")
    print("NO CONFIG, FILE OR DATABASE CHANGES")

if __name__=="__main__":
    try: main()
    except Exception as exc:
        print("STOP:",type(exc).__name__)
        raise SystemExit(1)
