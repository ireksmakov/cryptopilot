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

def parse_socket(line, proto, row):
    # ss may include Netid before State. Anchor on the two numeric queues,
    # not an absolute column index; -O keeps process details on one line.
    match = re.fullmatch(
        r"\s*(?:(tcp6?|udp6?)\s+)?([A-Z][A-Z0-9_-]*)\s+"
        r"([0-9]+)\s+([0-9]+)\s+(\S+)\s+(\S+)(?:\s+(.*))?\s*",
        line,
    )
    label = f"{proto} row {row}"
    require(match is not None, label + ": unrecognized ss layout")
    netid, state, _, _, endpoint, _, process = match.groups()
    require(netid is None or netid.startswith(proto.lower()),
            label + ": unexpected transport")
    require(":" in endpoint, label + ": missing port separator")
    host, port = endpoint.rsplit(":", 1)
    require(port.isascii() and port.isdigit() and 0 <= int(port) <= 65535,
            label + ": invalid numeric port")
    # Handle scoped IPv6 printed with the scope either inside or outside
    # brackets, and scoped IPv4 (for example the local DNS stub).
    if host.startswith("["):
        bracket = re.fullmatch(r"\[([^\[\]]+)\](?:%[^%\s\[\]]+)?", host)
        require(bracket is not None, label + ": invalid address brackets")
        host = bracket.group(1)
    require("[" not in host and "]" not in host, label + ": invalid address")
    host = host.split("%", 1)[0]
    if host == "*":
        loop = False
    else:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            raise SystemExit("STOP: " + label + ": unrecognized numeric address") from None
        mapped = getattr(ip, "ipv4_mapped", None)
        loop = ip.is_loopback or (mapped is not None and mapped.is_loopback)
    return int(port), bool(loop), process or ""

def sockets(proto):
    require(proto in ("TCP", "UDP"), "Unexpected transport")
    output = run(["ss", "-H", "-O", "-n", "-l",
                  "-t" if proto == "TCP" else "-u", "-p"])
    return [parse_socket(line, proto, i)
            for i, line in enumerate(output.splitlines(), 1) if line.strip()]

def parser_self_test():
    examples = [
        ("LISTEN 0 128 127.0.0.1:8000 0.0.0.0:* users:((\"python\",pid=7,fd=3))", "TCP", 8000, True),
        ("tcp LISTEN 0 128 0.0.0.0:443 0.0.0.0:*", "TCP", 443, False),
        ("LISTEN 0 128 [::1]:5432 [::]:*", "TCP", 5432, True),
        ("LISTEN 0 128 [::]:443 [::]:*", "TCP", 443, False),
        ("udp UNCONN 0 0 127.0.0.53%lo:53 0.0.0.0:*", "UDP", 53, True),
        ("UNCONN 0 0 [fe80::1%eth0]:546 [::]:*", "UDP", 546, False),
        ("udp6 UNCONN 0 0 [fe80::1]%eth0:546 [::]:*", "UDP", 546, False),
        ("UNCONN 0 0 *:68 *:*", "UDP", 68, False),
        ("LISTEN 0 128 [::ffff:127.0.0.1]:8000 [::]:*", "TCP", 8000, True),
        ("LISTEN 0 128 ::1:8000 :::*", "TCP", 8000, True),
    ]
    for i, (line, proto, port, loop) in enumerate(examples, 1):
        require(parse_socket(line, proto, i)[:2] == (port, loop),
                "Parser fixture mismatch")
    invalid = ["not a socket", "LISTEN 0 128 invalid:8000 *:*",
               "LISTEN 0 128 127.0.0.1:bad *:*"]
    for i, line in enumerate(invalid, 1):
        try:
            parse_socket(line, "TCP", i)
        except SystemExit:
            continue
        raise SystemExit("STOP: malformed parser fixture accepted")
    print("SOCKET PARSER SELF-TEST: 13/13 OK")

def main():
    parser_self_test()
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
