#!/usr/bin/env python3
"""Publish pinned HTML and worker; no backend, DB, or Nginx config modifications."""
import base64
import fcntl
import getpass
import hashlib
import http.client
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import subprocess
import tempfile
import urllib.request

HOST="cryptopilot.fizmat-course.com"
COMMIT="09d18ead64725ce894b5283b7bf12372c07640b6"
OLD={"index.html":"b4465d51627f32d2fbc3570ae1c839eb5b476e13",
     "sw.js":"852a9a9a4e3653213c7ce97225c13771eadcac30"}
NEW={"index.html":"910230299406b782a38dd690c4c66b6b8d47b546",
     "sw.js":"e9fd4431770dd8df07acdf15c71e01db2e9c3927"}
LIMIT=2_000_000

def require(ok,msg):
    if not ok: raise RuntimeError(msg)

def blob(data):
    return hashlib.sha1(b"blob "+str(len(data)).encode()+b"\0"+data).hexdigest()

class LocalHTTPS(http.client.HTTPSConnection):
    def connect(self):
        sock=socket.create_connection(("127.0.0.1",443),timeout=15)
        try:
            self.sock=ssl.create_default_context().wrap_socket(sock,server_hostname=HOST)
        except BaseException:
            sock.close()
            raise

def request(path,auth=None):
    conn=LocalHTTPS(HOST,timeout=15)
    headers={"Accept-Encoding":"identity","Cache-Control":"no-cache","Connection":"close"}
    if auth: headers["Authorization"]=auth
    try:
        conn.request("GET",path,headers=headers)
        res=conn.getresponse()
        data=res.read(LIMIT+1)
        require(len(data)<=LIMIT,"Unexpected response size")
        return (res.status,blob(data),res.getheader("Content-Type","").lower(),
                res.getheader("Cache-Control","").lower())
    finally: conn.close()

def replace(target,data):
    fd,name=tempfile.mkstemp(prefix=".cp-worker-",dir=target.parent)
    os.close(fd)
    tmp=Path(name)
    try:
        subprocess.run(["cp","-a","--",str(target),str(tmp)],check=True)
        with tmp.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp,target)
    finally: tmp.unlink(missing_ok=True)

def current_blob(target):
    require(not target.is_symlink(),"Unexpected symlink: "+target.name)
    if not target.exists():
        return None
    require(target.is_file() and target.stat().st_size<=LIMIT,"Unexpected file: "+target.name)
    return blob(target.read_bytes())

def install_missing(target,data):
    # Publish a complete readable static file, without overwriting an existing file.
    fd,name=tempfile.mkstemp(prefix=".cp-worker-",dir=target.parent)
    tmp=Path(name)
    try:
        with os.fdopen(fd,"wb") as stream:
            stream.write(data)
            os.fchmod(stream.fileno(),0o644)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(tmp,target)
    finally:
        tmp.unlink(missing_ok=True)

def interrupted(signum,frame):
    raise RuntimeError("Interrupted")

def main():
    require(os.geteuid()==0 and os.isatty(0),"Use interactive root Termius")
    os.umask(0o077)
    lock=open("/root/cryptopilot-frontend-release.lock","a")
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    signal.signal(signal.SIGHUP,interrupted)
    signal.signal(signal.SIGTERM,interrupted)
    out=Path(tempfile.mkdtemp(prefix="cryptopilot-worker-release-",dir="/root"))
    files={}
    for name in NEW:
        with urllib.request.urlopen("https://raw.githubusercontent.com/ireksmakov/cryptopilot/"+COMMIT+"/"+name,timeout=30) as res:
            data=res.read(LIMIT+1)
        require(len(data)<=LIMIT and blob(data)==NEW[name],"GitHub blob mismatch")
        files[name]=data
    print("GITHUB HTML AND WORKER VERIFIED",flush=True)
    config=subprocess.run(["nginx","-T"],capture_output=True,text=True,check=True).stdout
    user=getpass.getpass("Website login (hidden): ")
    require(bool(user) and ":" not in user,"Invalid login")
    password=getpass.getpass("Website password (hidden): ")
    auth="Basic "+base64.b64encode((user+":"+password).encode()).decode("ascii")
    del password
    observed={}
    anon={}
    for path,name in (("/","index.html"),("/index.html","index.html"),("/sw.js","sw.js")):
        anon[path]=request(path)[0]
        status,digest,mime,cache=request(path,auth)
        if name=="sw.js" and status==404:
            require(anon[path]==401,"Missing worker route is not protected")
            observed[name]=None
            print("WORKER ABSENT: first installation allowed",flush=True)
            continue
        require(status==200 and digest in (OLD[name],NEW[name]),"Unexpected served file: "+path)
        require(("text/html" in mime if name=="index.html" else "javascript" in mime),"Unexpected MIME: "+path)
        if name in observed: require(observed[name]==digest,"HTML route mismatch")
        observed[name]=digest
    require(anon["/"]==anon["/index.html"]==401,"HTML auth baseline not protected")
    candidates=set()
    for match in re.finditer(r"(?m)^\s*root\s+([^;]+);",config):
        root=match.group(1).strip().strip('"').strip("'")
        if not root.startswith("/") or "$" in root: continue
        p=Path(root).resolve()
        if all(not (p/n).is_symlink() and
               ((not (p/n).exists()) if observed[n] is None else
                ((p/n).is_file() and (p/n).stat().st_size<=LIMIT and
                 blob((p/n).read_bytes())==observed[n])) for n in NEW):
            candidates.add(p)
    require(len(candidates)==1,"Could not uniquely identify served frontend files")
    root=candidates.pop()
    original={}
    for n in NEW:
        target=root/n
        require(current_blob(target)==observed[n],"Concurrent file change")
        if observed[n] is None:
            require(n=="sw.js","Only missing worker may be installed")
            original[n]=None
            (out/"sw.js.was-absent").write_text("Worker absent before release\n")
        else:
            original[n]=target.read_bytes()
            require(blob(original[n])==observed[n],"Concurrent file change")
            subprocess.run(["cp","-a","--",str(target),str(out/(n+".before"))],check=True)
            require(blob((out/(n+".before")).read_bytes())==observed[n],"Backup mismatch")
    print("PRIVATE BACKUP:",out,flush=True)
    changed=[]
    try:
        for n in ("sw.js","index.html"):
            require(current_blob(root/n)==observed[n],"Concurrent file change")
            if observed[n]!=NEW[n]:
                if observed[n] is None:
                    install_missing(root/n,files[n])
                    changed.append(n)
                    print("WORKER FIRST INSTALLATION: OK",flush=True)
                else:
                    changed.append(n)
                    replace(root/n,files[n])
        for path,name in (("/","index.html"),("/index.html","index.html"),("/sw.js","sw.js")):
            require(request(path)[0]==anon[path],"Authorization status changed")
            status,digest,mime,cache=request(path,auth)
            require(status==200 and digest==NEW[name],"New file not served: "+path)
            require(("text/html" in mime if name=="index.html" else "javascript" in mime),"Unexpected MIME: "+path)
            require("no-cache" in cache or "no-store" in cache,"Revalidation missing: "+path)
            print(path,"NEW SOURCE: OK; CACHE:",cache or "not set",flush=True)
        subprocess.run(["systemctl","is-active","nginx","cryptopilot-api.service"],check=True)
    except BaseException:
        for n in reversed(changed):
            now=current_blob(root/n)
            if now==NEW[n]:
                if original[n] is None:
                    (root/n).unlink()
                else:
                    replace(root/n,original[n])
            elif now==observed[n]:
                continue
            else:
                print("REVIEW REQUIRED: unexpected current file",n)
        print("ROLLBACK ATTEMPTED; REVIEW BEFORE RETRY")
        raise
    print("RELEASE 20261220.2 SERVED")
    print("NO DATABASE, BACKEND OR NGINX CONFIG CHANGES")
    print("===== CRYPTOPILOT WORKER RELEASE VERIFIED =====")

if __name__=="__main__":
    try: main()
    except Exception as exc:
        print("STOP:",str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__)
        raise SystemExit(1)
