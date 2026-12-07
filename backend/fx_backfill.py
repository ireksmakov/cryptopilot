"""Fill missing historical CBR reference rates, without touching portfolio state."""
from datetime import datetime, timedelta
from time import sleep
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import psycopg
from fx_worker import DSN, MOSCOW, parse_rate


def main():
    today = datetime.now(MOSCOW).date()
    dates = [today - timedelta(days=i) for i in range(30, 0, -1)]
    with psycopg.connect(DSN) as conn:
        existing = {row[0] for row in conn.execute(
            "SELECT rate_date FROM fx_rates WHERE source='CBR' AND pair='USD/RUB' AND rate_date BETWEEN %s AND %s",
            (dates[0], dates[-1])
        ).fetchall()}
    missing = [d for d in dates if d not in existing]
    print(f"Historical dates: {len(dates)}; missing: {len(missing)}", flush=True)
    for requested in missing:
        url = "https://www.cbr.ru/scripts/XML_daily.asp?" + urlencode(
            {"date_req": requested.strftime("%d/%m/%Y")}
        )
        req = Request(url, headers={"User-Agent": "CRYPTOPILOT/2.0"})
        with urlopen(req, timeout=20) as response:
            raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("CBR response too large")
        effective, rate = parse_rate(raw, requested)
        with psycopg.connect(DSN) as conn:
            conn.execute("SET LOCAL statement_timeout = '10s'")
            conn.execute("""
                INSERT INTO fx_rates(source,pair,rate_date,effective_date,rate)
                VALUES ('CBR','USD/RUB',%s,%s,%s)
                ON CONFLICT (source,pair,rate_date) DO NOTHING
            """, (requested, effective, rate))
        print(f"{requested}: {rate} RUB/USD (effective {effective})", flush=True)
        sleep(0.5)
    with psycopg.connect(DSN) as conn:
        count = conn.execute("""
            SELECT count(*) FROM fx_rates
            WHERE source='CBR' AND pair='USD/RUB'
              AND rate_date BETWEEN %s AND %s
        """, (dates[0], dates[-1])).fetchone()[0]
    if count != len(dates):
        raise SystemExit(f"Incomplete FX history: {count}/{len(dates)}")
    print(f"CBR historical rates: {count}/{len(dates)}; OK")


if __name__ == "__main__":
    main()
