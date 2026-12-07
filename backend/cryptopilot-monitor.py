#!/usr/bin/python3
"""Read-only local health monitor. Logs status only; never prints account data."""
import json
import os
import re
import stat
import subprocess
import time
from pathlib import Path
from urllib.request import build_opener, ProxyHandler

DB = "cryptopilot_db"
BACKUPS = Path("/var/backups/cryptopilot")
UNITS = (
    "cryptopilot-api.service", "cryptopilot-market.service",
    "cryptopilot-fx.timer", "cryptopilot-history.timer",
    "cryptopilot-backfill.timer", "cryptopilot-htx-sync.timer",
    "cryptopilot-backup.timer", "nginx.service",
)
issues = []
pending = []


def report(label, ok, detail=""):
    print(f"{'OK' if ok else 'WARNING'}: {label}" +
          (f" ({detail})" if detail else ""), flush=True)
    if not ok:
        issues.append(label)


def command(*args):
    return subprocess.check_output(args, text=True, timeout=15,
                                   stderr=subprocess.DEVNULL).strip()


def check(label, fn):
    try:
        fn()
    except Exception as exc:
        report(label, False, type(exc).__name__)


def active(unit):
    report(unit, command("systemctl", "show", "-p", "ActiveState",
                         "--value", unit) == "active")


def health():
    opener = build_opener(ProxyHandler({}))
    with opener.open("http://127.0.0.1:8767/health", timeout=5) as response:
        data = json.loads(response.read(65536))
    report("Local API", data.get("status") == "ok" and data.get("database") == DB)


def database():
    sql = """SELECT
      (SELECT count(*) FROM market_prices WHERE exchange='HTX'
          AND observed_at BETWEEN now()-interval '120 seconds' AND now()+interval '10 seconds'),
      (SELECT extract(epoch FROM now()-max(observed_at)) FROM market_prices
          WHERE exchange='HTX' AND lower(symbol)='btcusdt'),
      (SELECT extract(epoch FROM now()-max(bucket_at)) FROM market_history
          WHERE exchange='HTX' AND lower(symbol)='btcusdt'),
      (SELECT extract(epoch FROM now()-max(checked_at)) FROM fx_rates
          WHERE source='CBR' AND pair='USD/RUB'),
      (SELECT count(*) FROM owner_state WHERE id=1 AND jsonb_typeof(payload->'tx')='array');"""
    out = command("runuser", "-u", "postgres", "--", "env",
                  "PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=5000",
                  "psql", "-X", "-w", "-At", "-F", "|",
                  "-v", "ON_ERROR_STOP=1", "-d", DB, "-c", sql)
    count, btc, hist, fx, portfolio = out.split("|")
    report("PostgreSQL portfolio", portfolio == "1")
    report("HTX fresh pairs", int(count) >= 1, count)
    for label, age, limit in (("BTC quotes", btc, 120),
                              ("BTC snapshots", hist, 2400),
                              ("CBR rate check", fx, 7800)):
        seconds = float(age) if age else float("inf")
        report(label, -10 <= seconds <= limit,
               f"age {seconds:.0f}s")


def last_job(unit, max_age):
    out = command("systemctl", "show", unit, "-p", "Result",
                  "-p", "ExecMainExitTimestampMonotonic", "-p", "ActiveState",
                  "-p", "ExecMainStartTimestampMonotonic")
    fields = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if fields.get("ActiveState") in ("activating", "active", "deactivating"):
        # A normal in-flight run is pending, not a confirmed success or failure.
        stamp = int(fields.get("ExecMainStartTimestampMonotonic", "0"))
        age = time.monotonic() - stamp / 1e6
        if stamp > 0 and 0 <= age <= 600:
            pending.append(unit)
            print(f"PENDING: {unit} (running {age:.0f}s)", flush=True)
        else:
            report(unit + " running", False, "missing start or exceeded 600s")
        return
    stamp = int(fields.get("ExecMainExitTimestampMonotonic", "0"))
    age = time.monotonic() - stamp / 1e6
    report(unit + " last run", fields.get("Result") == "success"
           and stamp > 0 and 0 <= age <= max_age,
           f"age {age:.0f}s" if stamp else "no completion since boot")


def disk():
    fs = os.statvfs("/")
    available = fs.f_bavail * fs.f_frsize
    free_pct = 100 * fs.f_bavail / fs.f_blocks
    report("Disk free", available >= 2 * 1024**3 and free_pct >= 15,
           f"{available / 1024**3:.2f} GiB; {free_pct:.1f}%")


def backup():
    directory = BACKUPS.stat(follow_symlinks=False)
    report("Backup directory permissions",
           stat.S_ISDIR(directory.st_mode) and directory.st_uid == 0
           and stat.S_IMODE(directory.st_mode) == 0o700)
    archives = []
    for path in BACKUPS.iterdir():
        if not re.fullmatch(r"cryptopilot_db-\d{8}T\d{6}Z\.dump", path.name):
            continue
        info = path.stat(follow_symlinks=False)
        if stat.S_ISREG(info.st_mode):
            archives.append((info.st_mtime, info))
    if not archives:
        report("Daily backup", False, "no archives")
        return
    stamp, info = max(archives, key=lambda x: x[0])
    age = time.time() - stamp
    report("Daily backup", 0 <= age <= 27 * 3600 and info.st_size > 0
           and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o600,
           f"age {age / 3600:.2f}h")


def main():
    for unit in UNITS:
        check(unit, lambda unit=unit: active(unit))
    check("Local API", health)
    check("PostgreSQL freshness", database)
    for unit, limit in (("cryptopilot-htx-sync.service", 4500),
                        ("cryptopilot-backfill.service", 2400)):
        check(unit, lambda unit=unit, limit=limit: last_job(unit, limit))
    check("Disk free", disk)
    check("Daily backup", backup)
    print("CRYPTOPILOT MONITOR: " +
          (f"WARNING ({len(issues)} checks)" if issues else
           f"PENDING ({len(pending)} jobs)" if pending else "OK"), flush=True)
    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
