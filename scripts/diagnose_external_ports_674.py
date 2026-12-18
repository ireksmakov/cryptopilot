#!/usr/bin/env python3
"""Read-only, local investigation of unexpected external TCP connections.
No packet contents, source addresses, credentials or raw firewall rules logged.
"""
import collections
import os
import re
import shutil
import subprocess

ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "LANG": "C"}
PORTS = (443, 5432, 8767)

def run(args):
    p = subprocess.run(args, env=ENV, capture_output=True, text=True, timeout=15)
    if p.returncode:
        raise SystemExit("STOP: command failed: " + args[0])
    return p.stdout

def main():
    if os.geteuid() != 0:
        raise SystemExit("STOP: run on VPS as root")
    for tool in ("ss", "iptables", "tcpdump", "timeout"):
        if not shutil.which(tool, path=ENV["PATH"]):
            raise SystemExit("STOP: missing local tool: " + tool + "; no packages installed")
    for port in PORTS:
        rows = run(["ss", "-H", "-n", "-l", "-t", "sport = :" + str(port)])
        print("TCP", port, "CURRENT LISTENER ROWS:", len(rows.splitlines()), flush=True)
    for tool in ("iptables", "ip6tables"):
        if not shutil.which(tool, path=ENV["PATH"]):
            print(tool, "NOT AVAILABLE")
            continue
        rules = run([tool, "-t", "nat", "-S"])
        forwarding = [line for line in rules.splitlines()
                      if re.search(r"\s-j\s+(DNAT|REDIRECT|NETMAP)\b", line)]
        print(tool, "NAT REDIRECTION RULE COUNT:", len(forwarding))
        for port in PORTS[1:]:
            count = sum(bool(re.search(r"(?<!\d)" + str(port) + r"(?!\d)", line))
                        for line in forwarding)
            print(tool, "NAT REDIRECTION RULES MENTIONING", port, ":", count)
        print("Counts do not exclude indirect or range-based rules.")
    if shutil.which("nft", path=ENV["PATH"]):
        rules = run(["nft", "list", "ruleset"])
        count = sum(bool(re.search(r"\b(dnat|redirect|tproxy)\b", line))
                    for line in rules.splitlines())
        print("NFT REDIRECTION KEYWORD ROWS:", count)
        print("Keyword counts are not a full rule analysis.")
    print("CAPTURE WINDOW: 60 SECONDS. RUN MAC CHECK NOW.", flush=True)
    # IPv4 control and suspect ports, only handshake/reset flags, no payload output.
    filt = ("ip and tcp and (port 443 or port 5432 or port 8767) "
            "and (tcp[tcpflags] & (tcp-syn|tcp-rst) != 0)")
    p = subprocess.run(["timeout", "--signal=INT", "60", "tcpdump", "-i", "any",
                        "-p", "-nn", "-l", "-s", "96", "-c", "1000", filt],
                       env=ENV, capture_output=True, text=True, timeout=70)
    if p.returncode not in (0, 124) or "listening on" not in p.stderr:
        raise SystemExit("STOP: capture unavailable")
    counts = collections.Counter()
    unparsed = 0
    for line in p.stdout.splitlines():
        m = re.search(r"\bIP\s+\S+\.(\d+)\s*>\s*\S+\.(\d+):\s+Flags\s+\[([^\]]+)\]", line)
        if not m:
            if line.strip():
                unparsed += 1
            continue
        src, dst, flags = m.groups()
        src, dst = int(src), int(dst)
        if dst in PORTS and "S" in flags and "." not in flags:
            counts[dst, "SYN_TO_PORT"] += 1
        if src in PORTS and "S" in flags and "." in flags:
            counts[src, "SYN_ACK_FROM_PORT"] += 1
        if src in PORTS and "R" in flags:
            counts[src, "RST_FROM_PORT"] += 1
    for port in PORTS:
        print("TCP", port, "SYN_TO_PORT:", counts[port, "SYN_TO_PORT"],
              "SYN_ACK_FROM_PORT:", counts[port, "SYN_ACK_FROM_PORT"],
              "RST_FROM_PORT:", counts[port, "RST_FROM_PORT"])
    print("UNPARSED CAPTURE ROWS:", unparsed)
    print("CAPTURE ENDED AT PACKET LIMIT:", "YES" if p.returncode == 0 else "NO")
    dropped = re.search(r"(\d+) packets dropped by kernel", p.stderr)
    print("KERNEL DROPS:", dropped.group(1) if dropped else "unknown")
    print("Aggregate counts include unrelated traffic and are not client attribution.")
    print("NO FIREWALL CHANGES; NO SERVICE RESTARTS; NO PACKET FILES SAVED")
    print("===== 67.4.6.7.5.1 EXTERNAL CONNECTION DIAGNOSTICS COLLECTED =====")

if __name__ == "__main__":
    main()
