#!/usr/bin/env python3
"""Read-only IPv6 inventory. Do not print interface names or IP addresses."""
import ipaddress
import json
import subprocess
import sys

def run(*args):
    p = subprocess.run(args, capture_output=True, text=True, timeout=10)
    if p.returncode:
        sys.exit("STOP: command failed: " + args[0])
    return p.stdout

def main():
    rows = json.loads(run("ip", "-j", "-6", "addr", "show", "scope", "global"))
    addresses = []
    for row in rows:
        for info in row.get("addr_info", []):
            if info.get("family") == "inet6" and info.get("scope") == "global":
                addresses.append(ipaddress.IPv6Address(info["local"]))
    ula = ipaddress.IPv6Network("fc00::/7")
    gua = ipaddress.IPv6Network("2000::/3")
    unique_local = sum(a in ula for a in addresses)
    public_candidates = sum(a in gua and a.is_global for a in addresses)
    other = len(addresses) - unique_local - public_candidates
    routes = json.loads(run("ip", "-j", "-6", "route", "show", "default"))
    print("GLOBAL_SCOPE_IPV6:", len(addresses))
    print("UNIQUE_LOCAL_IPV6:", unique_local)
    print("PUBLIC_IPV6_CANDIDATES:", public_candidates)
    print("OTHER_IPV6_REQUIRING_REVIEW:", other)
    print("DEFAULT_IPV6_ROUTES_MAIN_TABLE:", len(routes))
    for port in (5432, 8767):
        output = run("ss", "-H", "-6", "-n", "-l", "-t", "sport = :" + str(port))
        print("IPV6 TCP", port, "LISTENER ROWS:", len(output.splitlines()))
    if public_candidates or other:
        print("DECISION: EXTERNAL IPV6 REVIEW REQUIRED")
    else:
        print("DECISION: NO PUBLIC IPV6 ADDRESS IDENTIFIED ON HOST")
    print("Provider forwarding, other network namespaces and external reachability not tested.")
    print("NO NETWORK CONFIGURATION CHANGES")
    print("===== 67.4.7.9 IPV6 INVENTORY COMPLETED =====")

if __name__ == "__main__":
    main()
