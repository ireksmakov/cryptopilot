#!/usr/bin/env python3
"""Read-only macOS transport diagnostics for the owner's VPS.
No credentials, configuration changes, raw response bodies or addresses logged.
"""
import ipaddress
import re
import socket
import struct
import subprocess
import sys

def inspect(args):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=5)
        return p.stdout if p.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""

def probe(ip, port, payload):
    try:
        with socket.create_connection((str(ip), port), timeout=5) as sock:
            print("TCP", port, "CONNECTED", flush=True)
            sock.settimeout(5)
            sock.sendall(payload)
            if port == 5432:
                response = sock.recv(1)
                if response in (b"S", b"N"):
                    print("5432: POSTGRESQL-COMPATIBLE SSL RESPONSE")
                elif not response:
                    print("5432: CONNECTION CLOSED WITHOUT RESPONSE")
                else:
                    print("5432: OTHER RESPONSE (NOT PRINTED)")
            else:
                response = sock.recv(4096)
                match = re.match(rb"HTTP/1\.[01] ([0-9]{3}) ", response)
                if match:
                    print("8767: HTTP STATUS", match.group(1).decode("ascii"))
                elif not response:
                    print("8767: CONNECTION CLOSED WITHOUT RESPONSE")
                else:
                    print("8767: NON-HTTP OR INCOMPLETE RESPONSE (NOT PRINTED)")
    except TimeoutError:
        print("TCP", port, "CONNECT OR RESPONSE TIMEOUT")
    except ConnectionRefusedError:
        print("TCP", port, "REFUSED")
    except ConnectionResetError:
        print("TCP", port, "RESET")
    except OSError:
        print("TCP", port, "OTHER TRANSPORT ERROR")

def main():
    if sys.platform != "darwin":
        raise SystemExit("STOP: run on the external Mac, not the VPS")
    try:
        ip = ipaddress.IPv4Address(input("Confirmed public VPS IPv4: ").strip())
    except ValueError:
        raise SystemExit("STOP: invalid IPv4")
    if not ip.is_global or ip.is_multicast:
        raise SystemExit("STOP: expected public unicast IPv4")
    if input("This is my VPS and this Mac is external. Type YES: ") != "YES":
        raise SystemExit("STOP: target not confirmed")
    route = inspect(["/sbin/route", "-n", "get", str(ip)])
    m = re.search(r"(?m)^\s*interface:\s*([A-Za-z0-9_-]+)\s*$", route)
    print("TARGET ROUTE INTERFACE:", m.group(1) if m else "UNKNOWN")
    proxy = inspect(["/usr/sbin/scutil", "--proxy"])
    for key in ("HTTPEnable", "HTTPSEnable", "SOCKSEnable", "ProxyAutoConfigEnable", "ProxyAutoDiscoveryEnable"):
        m = re.search(r"(?m)^\s*" + key + r"\s*:\s*([01])\s*$", proxy)
        print(key + ":", m.group(1) if m else "NOT REPORTED")
    vpns = inspect(["/usr/sbin/scutil", "--nc", "list"])
    print("SCUTIL CONNECTED VPN ENTRIES:", len(re.findall(r"\(Connected\)", vpns)) if vpns else "UNKNOWN")
    print("VPN and transparent network extensions may not appear in these settings.")
    # Standard PostgreSQL SSLRequest, no startup message, username or password.
    probe(ip, 5432, struct.pack("!II", 8, 80877103))
    # Read-only GET, no authorization or application proxy token.
    probe(ip, 8767, b"GET /plans/ffffffff-0000-4000-8000-000000067475 HTTP/1.1\r\nHost: cryptopilot.fizmat-course.com\r\nConnection: close\r\n\r\n")
    print("Protocol-compatible responses alone do not prove endpoint identity.")
    print("===== 67.4.6.7.5.3 MAC TRANSPORT DIAGNOSTICS COLLECTED =====")

if __name__ == "__main__":
    main()
