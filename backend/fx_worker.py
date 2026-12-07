"""Fetch the official USD/RUB reference rate for the Moscow calendar date."""
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo
from urllib.request import Request, urlopen
from urllib.parse import urlencode
import xml.etree.ElementTree as ET
import psycopg

DSN = "dbname=cryptopilot_db user=cryptopilot host=/var/run/postgresql connect_timeout=3"
MOSCOW = ZoneInfo("Europe/Moscow")

def parse_rate(raw, requested):
    root = ET.fromstring(raw)
    if root.tag != "ValCurs":
        raise ValueError("Unexpected CBR response")
    effective = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
    if not 0 <= (requested - effective).days <= 14:
        raise ValueError("CBR effective date invalid")
    for item in root.findall("Valute"):
        if item.findtext("CharCode") == "USD":
            value = Decimal(item.findtext("Value").replace(",", "."))
            nominal = Decimal(item.findtext("Nominal"))
            if not value.is_finite() or not nominal.is_finite() or value <= 0 or nominal <= 0:
                raise ValueError("Invalid USD rate")
            rate = value / nominal
            if not 0 < rate < Decimal("1e16"):
                raise ValueError("USD rate outside range")
            return effective, rate
    raise ValueError("USD not found")

def main():
    requested = datetime.now(MOSCOW).date()
    url = "https://www.cbr.ru/scripts/XML_daily.asp?" + urlencode({"date_req": requested.strftime("%d/%m/%Y")})
    with urlopen(Request(url, headers={"User-Agent": "CRYPTOPILOT/2.0"}), timeout=20) as response:
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("CBR response too large")
    effective, rate = parse_rate(raw, requested)
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '10s'")
            cur.execute("""
                INSERT INTO fx_rates(source,pair,rate_date,effective_date,rate)
                VALUES ('CBR','USD/RUB',%s,%s,%s)
                ON CONFLICT (source,pair,rate_date) DO UPDATE
                SET effective_date=EXCLUDED.effective_date,
                    rate=EXCLUDED.rate,checked_at=now()
            """, (requested, effective, rate))
    print(f"CBR USD/RUB: {rate}; requested={requested}; effective={effective}")

if __name__ == "__main__":
    main()
