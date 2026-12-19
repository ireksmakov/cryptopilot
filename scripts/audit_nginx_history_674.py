#!/usr/bin/env python3
"""Read-only production ingress preflight. Never print config or credentials.

The actual new history reader is not deployed; these checks establish only
the existing unauthenticated ingress boundary and local Backend binding.
"""
import ipaddress
import os
import re
import subprocess
import sys

HOST = "cryptopilot.fizmat-course.com"
PLAN_PATH = "/plans/ffffffff-0000-4000-8000-000000067470?history=true"
PROXY_PATH = "/api" + PLAN_PATH
FAKE = "synthetic-invalid-token-" + "0" * 64
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C"}

def require(ok, message):
    if not ok:
        raise SystemExit("STOP: " + message)

def run(args):
    p = subprocess.run(args, env=ENV, capture_output=True, text=True, timeout=30)
    require(p.returncode == 0, "Command failed: " + args[0])
    return p.stdout

def probe(url, tls=False, spoof=False):
    args = ["curl", "-q", "--noproxy", "*", "--silent", "--output", "/dev/null",
            "--connect-timeout", "3", "--max-time", "10",
            "--write-out", "%{http_code} %{ssl_verify_result}"]
    if tls:
        args += ["--resolve", HOST + ":443:127.0.0.1"]
    if spoof:
        args += ["--header", "x-cryptopilot-proxy: " + FAKE]
    status, verify = run(args + [url]).strip().split()
    if tls:
        require(verify == "0", "Local TLS certificate verification failed")
    return int(status)

def main():
    require(os.geteuid() == 0, "Root needed for read-only socket inspection")
    run(["nginx", "-t", "-q"])
    print("01 EXISTING NGINX CONFIG SYNTAX: OK")
    # Keep the effective configuration only in process memory; never print it.
    config = run(["nginx", "-T", "-q"])
    directives = re.findall(r"(?im)^\s*proxy_set_header\s+x-cryptopilot-proxy\s+([^;\n]+);", config)
    require(bool(directives), "Proxy token header directive not found; manual review required")
    direct_client = sum(bool(re.search(r"\$http_", value, re.I)) for value in directives)
    print("02 PROXY HEADER DIRECTIVES FOUND:", len(directives))
    print("   DIRECT CLIENT HEADER REFERENCES:", direct_client)
    require(direct_client == 0, "Client-derived proxy token directive; manual review required")
    print("   Scope and inheritance still require review")
    del config, directives

    pid = run(["systemctl", "show", "cryptopilot-api.service", "-p", "MainPID", "--value"]).strip()
    require(pid.isdigit() and int(pid)>0, "Backend MainPID unavailable")
    listeners = []
    for line in run(["ss", "-H", "-ltnp"]).splitlines():
        if not re.search(r"\bpid=" + pid + r"(?:,|\))", line):
            continue
        endpoint = line.split()[3]
        host, port = endpoint.rsplit(":", 1)
        host = host.strip("[]")
        require(host not in ("*", "0.0.0.0", "::"), "Backend listens on wildcard TCP address")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            raise SystemExit("STOP: Unrecognized Backend listen address")
        require(ip.is_loopback and port.isdigit(), "Backend has non-loopback TCP listener")
        listeners.append((host, port))
    require(bool(listeners), "No Backend MainPID TCP socket found; inspect workers or UNIX socket")
    print("03 BACKEND MAIN PROCESS TCP LISTENERS LOOPBACK ONLY: OK")
    print("   LISTENER COUNT:", len(set(listeners)))

    for host, port in sorted(set(listeners)):
        addr = "[" + host + "]" if ":" in host else host
        url = "http://" + addr + ":" + port + PLAN_PATH
        require(probe(url) == 403, "Direct Backend did not reject missing proxy token")
        require(probe(url, spoof=True) == 403, "Direct Backend did not reject invalid proxy token")
    print("04 DIRECT BACKEND MISSING AND INVALID TOKEN: OK")

    require(probe("https://" + HOST + "/", tls=True) in (401, 403),
            "Root HTTPS route did not reject unauthenticated request")
    require(probe("https://" + HOST + PROXY_PATH, tls=True) in (401, 403),
            "Planning HTTPS route did not reject unauthenticated request")
    require(probe("https://" + HOST + PROXY_PATH, tls=True, spoof=True) in (401, 403),
            "Planning HTTPS route did not reject unauthenticated spoof attempt")
    print("05 LOCAL HTTPS AND UNAUTHENTICATED ROUTE PROTECTION: OK")
    print("   Frontend planning path: /api/plans/{plan_id}")
    print("   Authenticated forwarding, header overwrite and external firewall NOT proven")
    print("NO CONFIG CHANGES; NO RESTARTS; NO EXCHANGE REQUESTS")
    print("===== 67.4.6.7.1 NGINX READ-ONLY PREFLIGHT PASSED =====")

if __name__ == "__main__":
    main()
