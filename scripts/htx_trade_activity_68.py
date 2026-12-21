#!/usr/bin/env python3
"""Read only public HTX spot ticker counts; never read accounts or keys."""
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import urllib.request

URL = 'https://api.huobi.pro/market/tickers'
LIMIT = 4_000_000

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def nonnegative(value):
    return type(value) in (int, float) and 0 <= value <= 1e100 and math.isfinite(value)

def normalize(data, now):
    if not isinstance(data, dict) or data.get('status') != 'ok':
        raise ValueError('HTX response unsuccessful')
    stamp = data.get('ts')
    if type(stamp) is not int or not now - 90000 <= stamp <= now + 30000:
        raise ValueError('HTX snapshot is not fresh')
    rows = data.get('data')
    if not isinstance(rows, list) or not 1 <= len(rows) <= 20000:
        raise ValueError('Invalid ticker list')
    counts, seen = {}, set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        symbol = row.get('symbol')
        if not isinstance(symbol, str) or not re.fullmatch(r'[a-z0-9]{1,40}usdt', symbol):
            continue
        asset = symbol[:-4].upper()
        if asset in ('USDT', 'RUB'):
            continue
        if asset in seen:
            raise ValueError('Duplicate spot symbol')
        seen.add(asset)
        n, amount, vol = (row.get(k) for k in ('count', 'amount', 'vol'))
        if type(n) is not int or not 0 <= n <= 9007199254740991:
            continue
        if not nonnegative(amount) or not nonnegative(vol):
            continue
        if (n == 0 and amount == 0 and vol == 0) or (n > 0 and amount > 0 and vol > 0):
            counts[asset] = n
    if not counts:
        raise ValueError('No valid USDT spot counts')
    return {'version': 1, 'exchange': 'HTX', 'observed_ms': stamp, 'counts': counts}

def publish(target, value):
    target = Path(target)
    if target.is_symlink():
        raise ValueError('Unexpected output symlink')
    fd, name = tempfile.mkstemp(prefix='.activity-', dir=target.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            os.fchmod(stream.fileno(), 0o644)
            json.dump(value, stream, separators=(',', ':'), allow_nan=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, target)
    finally:
        if os.path.exists(name):
            os.unlink(name)

def self_test():
    now = 1800000000000
    rows = [dict(symbol='zrousdt', count=0, amount=0, vol=0),
            dict(symbol='btcusdt', count=100, amount=1, vol=10),
            dict(symbol='gramusdt', count=0, amount=1, vol=10),
            dict(symbol='ethusdt', count=None, amount=0, vol=0),
            dict(symbol='abusdt', count=False, amount=0, vol=0),
            dict(symbol='abcusdt', count='0', amount=0, vol=0),
            dict(symbol='xyzusdt', count=0, amount=None, vol=0),
            dict(symbol='badusdt', count=0, amount=0, vol=float('nan')),
            dict(symbol='btceth', count=0, amount=0, vol=0)]
    sample = dict(status='ok', ts=now, data=rows)
    result = normalize(sample, now)
    assert result['counts'] == {'ZRO': 0, 'BTC': 100}
    for bad in [dict(sample, ts=now-90001), dict(sample, ts=now+30001),
                dict(sample, status='error'), dict(sample, data=[]),
                dict(sample, data=rows+[rows[0]]), dict(sample, data=[rows[2]])]:
        try:
            normalize(bad, now)
        except ValueError:
            pass
        else:
            raise AssertionError('Invalid snapshot accepted')
    with tempfile.TemporaryDirectory() as directory:
        p = Path(directory, 'spot.json')
        publish(p, result)
        assert json.loads(p.read_text()) == result and p.stat().st_mode & 0o777 == 0o644
        publish(p, dict(result, counts={'ZRO': 1}))
        assert json.loads(p.read_text())['counts']['ZRO'] == 1
    print('TRADE ACTIVITY SELF-TEST: OK')

def main():
    if sys.argv[1:] == ['--self-test']:
        self_test()
        return
    if len(sys.argv) != 2:
        raise ValueError('Expected output path')
    opener = urllib.request.build_opener(NoRedirect())
    request = urllib.request.Request(URL, headers={'Accept': 'application/json', 'Cache-Control': 'no-cache', 'User-Agent': 'CRYPTOPILOT-activity/1'})
    with opener.open(request, timeout=15) as response:
        raw = response.read(LIMIT+1)
    if len(raw) > LIMIT:
        raise ValueError('Oversized HTX response')
    value = normalize(json.loads(raw), int(time.time()*1000))
    publish(sys.argv[1], value)
    print('TRADE ACTIVITY SNAPSHOT: OK, symbols:', len(value['counts']))

if __name__ == '__main__':
    main()
