#!/usr/bin/env python3
"""Read-only UFW rule review. Never print source addresses or raw firewall rules."""
import os
import re
import subprocess

ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C", "LC_ALL": "C"}
EXPECTED = {22, 80, 443}

def require(ok, message):
    if not ok:
        raise SystemExit("STOP: " + message)

def run(*args):
    p = subprocess.run(args, env=ENV, capture_output=True, text=True, timeout=20)
    require(p.returncode == 0, "Command failed: " + args[0])
    return p.stdout

def parse_ports(spec):
    ports = set()
    for part in spec.split("|"):
        match = re.fullmatch(r"([0-9]+(?:,[0-9]+)*)/tcp", part.strip())
        require(match is not None, "Rule uses unsupported protocol or destination; manual review required")
        ports.update(int(n) for n in match.group(1).split(","))
    require(bool(ports) and ports <= EXPECTED, "Unexpected allowed TCP port")
    return ports

def destination_ports(destination):
    destination = re.sub(r"\s+\(v6\)$", "", destination).strip()
    if re.fullmatch(r"[0-9,]+/tcp", destination):
        return parse_ports(destination)
    require(re.fullmatch(r"[A-Za-z][A-Za-z0-9 _.-]{0,80}", destination) is not None,
            "Unsupported destination; manual review required")
    info = run("ufw", "app", "info", destination)
    # UFW reports either 'Port:' or 'Ports:' followed by the profile spec.
    match = re.search(r"(?m)^Ports?:\s*\n\s*([^\n]+)\s*$", info)
    require(match is not None, "Unable to resolve UFW application profile")
    return parse_ports(match.group(1))

def chain_checks(command, label):
    inp = run(command, "-S", "INPUT")
    require(re.search(r"(?m)^-P INPUT (DROP|REJECT)$", inp) is not None,
            label + ": unexpected INPUT default policy")
    require(re.search(r"(?m)^-A INPUT -j ufw-before-input$", inp) is not None,
            label + ": expected UFW chain not linked")
    before = run(command, "-S", "ufw-before-input")
    require(re.search(r"(?m)^-A ufw-before-input -j ufw-user-input$", before) is not None,
            label + ": user chain not linked")
    user = run(command, "-S", "ufw-user-input")
    count = sum(line.startswith("-A ufw-user-input ") for line in user.splitlines())
    print(label + " INPUT POLICY AND UFW CHAIN LINKS: OK")
    print(label + " USER CHAIN RULE COUNT:", count)

def main():
    require(os.geteuid() == 0, "Root needed for firewall inspection")
    status = run("ufw", "status", "verbose")
    require(re.search(r"(?m)^Status:\s+active\s*$", status) is not None, "UFW inactive")
    require(re.search(r"(?m)^Default:\s+(deny|reject)\s+\(incoming\)", status) is not None,
            "UFW default incoming is not deny/reject")
    print("01 UFW DEFAULT INCOMING PROTECTION: OK")
    rules = run("ufw", "status", "numbered")
    rows = [line for line in rules.splitlines() if re.match(r"^\s*\[", line)]
    require(bool(rows), "No numbered UFW rules found")
    allowed = {"IPv4": set(), "IPv6": set()}
    permits = 0
    for line in rows:
        m = re.fullmatch(r"\s*\[\s*(\d+)\]\s+(.+?)\s{2,}(ALLOW|LIMIT|DENY|REJECT)\s+(IN|OUT|FWD)\s+(.+)", line)
        require(m is not None, "Unexpected UFW rule layout; manual review required")
        number, destination, action, direction, source = m.groups()
        family = "IPv6" if "(v6)" in destination else "IPv4"
        if action in ("ALLOW", "LIMIT") and direction in ("IN", "FWD"):
            require(direction == "IN", "Forwarding allow rule requires manual review")
            ports = destination_ports(destination)
            allowed[family].update(ports)
            permits += 1
            scope = "any" if re.fullmatch(r"Anywhere(?: \(v6\))?", source.strip()) else "restricted or annotated"
            print("RULE", number, family, action, "IN", "TCP",
                  ",".join(map(str, sorted(ports))), "SOURCE:", scope)
        else:
            print("RULE", number, family, action, direction, "(not an incoming permit)")
    require(permits > 0, "No inbound permits found")
    print("02 DISPLAYED INBOUND PERMITS LIMITED TO EXPECTED TCP PORTS: OK")
    for family, ports in allowed.items():
        print(family + " DISPLAYED ALLOWED TCP PORTS:", ",".join(map(str, sorted(ports))) or "none")
    chain_checks("iptables", "IPv4")
    config = run("cat", "/etc/default/ufw")
    v6 = re.search(r"(?m)^\s*IPV6\s*=\s*(yes|no)\s*$", config)
    require(v6 is not None, "IPv6 UFW setting not identified")
    if v6.group(1) == "yes":
        # UFW uses ufw6-prefixed chains for IPv6.
        inp = run("ip6tables", "-S", "INPUT")
        require(re.search(r"(?m)^-P INPUT DROP$", inp) is not None, "IPv6 INPUT policy needs review")
        require(re.search(r"(?m)^-A INPUT -j ufw6-before-input$", inp) is not None,
                "IPv6 UFW chain not linked")
        before = run("ip6tables", "-S", "ufw6-before-input")
        require(re.search(r"(?m)^-A ufw6-before-input -j ufw6-user-input$", before) is not None,
                "IPv6 user chain not linked")
        print("IPv6 INPUT POLICY AND UFW CHAIN LINKS: OK")
    else:
        print("IPv6 UFW DISABLED: external IPv6 protection requires separate review")
    print("03 KERNEL INPUT POLICY AND EXPECTED CHAIN LINKS REVIEWED")
    print("Displayed rules and selected chain links only; not a full netfilter proof.")
    print("External reachability, custom chains, and provider firewall NOT tested.")
    print("NO FIREWALL CHANGES; NO RESTARTS; NO EXTERNAL SCANS")
    print("===== 67.4.6.7.4 FIREWALL RULE REVIEW COMPLETED =====")

if __name__ == "__main__":
    main()
