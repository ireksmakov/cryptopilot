#!/usr/bin/env python3
"""Read-only local network audit; no firewall changes or external scanning."""
import ipaddress
import os
import re
import subprocess

ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"}

def require(ok, message):
    if not ok:
        raise SystemExit("STOP: " + message)

def run(args):
    p = subprocess.run(args, env=ENV, capture_output=True, text=True, timeout=20)
    require(p.returncode == 0, "Command failed: " + args[0])
    return p.stdout

def sockets(proto):
    output = run(["ss", "-H", "-ltnp" if proto == "TCP" else "-lunp"])
    rows = []
    for line in output.splitlines():
        fields = line.split()
        require(len(fields) >= 5, "Unrecognized ss row")
        host, port = fields[3].rsplit(":", 1)
        host = host.strip("[]").split("%", 1)[0]
        require(port.isdigit(), "Unrecognized port")
        if host == "*":
            loop = False
        else:
            try:
                loop = ipaddress.ip_address(host).is_loopback
            except ValueError:
                raise SystemExit("STOP: Unrecognized local socket address")
        rows.append((int(port), loop, " ".join(fields[5:])))
    return rows

def main():
    require(os.geteuid() == 0, "Root needed for socket inspection")
    firewall = run(["ufw", "status", "verbose"])
    require(re.search(r"^Status:\s+active\s*$", firewall, re.M), "UFW not active")
    require(re.search(r"^Default:\s+(deny|reject)\s+\(incoming\)", firewall, re.M),
            "Incoming UFW default is not deny/reject")
    print("01 UFW ACTIVE AND DEFAULT INCOMING DENY/REJECT: OK")
    # Avoid logging source IPs, rule comments, or sensitive configuration.
    allows = len(re.findall(r"\bALLOW(?: IN)?\s+", firewall))
    print("   DISPLAYED ALLOW RULE COUNT:", allows)
    print("   Individual firewall rules and provider firewall require separate review")
    del firewall

    pid = run(["systemctl", "show", "cryptopilot-api.service", "-p", "MainPID", "--value"]).strip()
    require(pid.isdigit() and int(pid)>0, "Backend MainPID unavailable")
    tcp, udp = sockets("TCP"), sockets("UDP")
    backend = [r for r in tcp if re.search(r"\bpid=" + pid + r"(?:,|\))", r[2])]
    require(bool(backend) and all(r[1] for r in backend), "Backend MainPID not loopback-only")
    backend_ports = {r[0] for r in backend}
    require(not any(not r[1] and r[0] in backend_ports for r in tcp), "Backend port also has non-loopback listener")
    print("02 BACKEND TCP PORTS LOOPBACK ONLY: OK")
    print("   BACKEND PORTS:", ",".join(map(str, sorted(backend_ports))))

    pg_port = run(["sudo", "-u", "postgres", "env", "-i", "PATH=/usr/bin:/bin",
                   "PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=5000",
                   "psql", "-X", "-h", "/var/run/postgresql", "-d", "postgres",
                   "-v", "ON_ERROR_STOP=1", "-At", "-c", "SHOW port"]).strip()
    require(pg_port.isdigit(), "Invalid PostgreSQL port")
    pg = [r for r in tcp if r[0] == int(pg_port) or re.search(r'\("postgres(?:ql)?"', r[2])]
    require(all(r[1] for r in pg), "PostgreSQL has non-loopback TCP listener")
    print("03 POSTGRESQL TCP LOCAL ONLY OR UNIX SOCKET ONLY: OK")
    print("   POSTGRESQL PORT:", pg_port)

    https = [r for r in tcp if r[0] == 443 and '("nginx"' in r[2]]
    require(bool(https), "Nginx HTTPS listener not identified")
    print("04 NGINX HTTPS LISTENER: OK")

    tcp_nonlocal = sorted({r[0] for r in tcp if not r[1]})
    udp_nonlocal = sorted({r[0] for r in udp if not r[1]})
    print("05 NON-LOOPBACK LISTENER INVENTORY: COMPLETED")
    print("   TCP PORTS:", ",".join(map(str,tcp_nonlocal)) or "none")
    print("   UDP PORTS:", ",".join(map(str,udp_nonlocal)) or "none")
    print("   These are local bindings, not verified public reachability.")
    print("   External reachability and effective firewall rules NOT proven.")
    print("NO FIREWALL CHANGES; NO RESTARTS; NO EXTERNAL SCANS")
    print("===== 67.4.6.7.3 LOCAL NETWORK AUDIT COMPLETED =====")

if __name__ == "__main__":
    main()
