#!/usr/bin/env python3
"""Run from a trusted external computer, NOT from the VPS.
Only probe explicitly supplied public IP addresses belonging to this VPS.
No credentials, exchange calls, configuration edits or broad port scans.
"""
import errno
import ipaddress
import socket
import ssl
import sys

HOST = "cryptopilot.fizmat-course.com"
BLOCKED = (5432, 8767)
TIMEOUT = 4

def probe(ip, port):
    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    endpoint = (str(ip), port, 0, 0) if ip.version == 6 else (str(ip), port)
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.settimeout(TIMEOUT)
            sock.connect(endpoint)
            if port == 443:
                with ssl.create_default_context().wrap_socket(sock, server_hostname=HOST):
                    return "TLS_OK"
            return "CONNECTED"
    except (TimeoutError, socket.timeout):
        return "TIMEOUT"
    except ConnectionRefusedError:
        return "REFUSED"
    except ssl.SSLError:
        return "TLS_ERROR"
    except OSError as exc:
        if exc.errno in (errno.ECONNREFUSED, 10061):
            return "REFUSED"
        return "NETWORK_ERROR"

def main():
    print("Run only from a separate computer outside the VPS network.")
    print("Use public VPS addresses from your hosting control panel, not a CDN.")
    raw = input("Public VPS IPv4 and/or IPv6 (separate with spaces): ").split()
    try:
        addresses = list(dict.fromkeys(ipaddress.ip_address(s) for s in raw))
    except ValueError:
        raise SystemExit("STOP: Invalid IP address") from None
    if not addresses or len(addresses) > 2 or not all(a.is_global and not a.is_multicast for a in addresses):
        raise SystemExit("STOP: Supply one or two public unicast IP addresses")
    if len({a.version for a in addresses}) != len(addresses):
        raise SystemExit("STOP: Supply at most one address per IP family")
    if input("Confirmed these are your VPS addresses and this computer is external? Type YES: ") != "YES":
        raise SystemExit("STOP: Target or vantage point not confirmed")
    failed = False
    for ip in addresses:
        label = "IPv" + str(ip.version)
        positive = probe(ip, 443)
        print(label + " 443:", positive, flush=True)
        if positive != "TLS_OK":
            print(label + " INCONCLUSIVE: HTTPS positive control did not pass")
            failed = True
            continue
        for port in BLOCKED:
            results = [probe(ip, port) for _ in range(2)]
            print(label, port, ": " + ", ".join(results), flush=True)
            if any(r == "CONNECTED" for r in results):
                print("FAIL: Direct TCP connection succeeded")
                failed = True
            elif not all(r in ("REFUSED", "TIMEOUT") for r in results):
                print("INCONCLUSIVE: Network or transport error")
                failed = True
    if failed:
        raise SystemExit("STOP: External checks failed or are inconclusive")
    print("TESTED ADDRESSES: HTTPS VERIFIED; PRIVATE TCP PORTS NOT REACHABLE FROM THIS CLIENT")
    print("Untested addresses, other networks and provider firewall are not verified.")
    print("===== 67.4.6.7.5 EXTERNAL PORT CHECK PASSED =====")

if __name__ == "__main__":
    main()
