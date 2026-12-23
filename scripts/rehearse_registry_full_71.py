#!/usr/bin/env python3
"""71.3.2.1: isolated full-field registry rehearsal; never installs a production migration."""
import os
import pathlib
import secrets
import subprocess
import tempfile

SQL = r"""BEGIN;
SET LOCAL statement_timeout='60s';
SET LOCAL lock_timeout='5s';
SET LOCAL TIME ZONE 'UTC';
DO $$ BEGIN
 IF current_database() !~ '^cp_reg71_[0-9a-f]{12}$' THEN RAISE EXCEPTION 'Isolated DB required'; END IF;
 IF (SELECT count(*) FROM public.owner_state WHERE id=1 AND jsonb_typeof(payload->'tx')='array')<>1
 THEN RAISE EXCEPTION 'Missing source state'; END IF;
 IF EXISTS(SELECT 1 FROM public.portfolios) OR EXISTS(SELECT 1 FROM public.transactions)
 OR EXISTS(SELECT 1 FROM public.p2p_orders) THEN RAISE EXCEPTION 'Registry no longer empty; redesign required'; END IF;
END $$;
SELECT 'EXISTING USERS (COPY): '||count(*) FROM public.users;
CREATE TEMP TABLE cp_source AS
SELECT s.revision, x.ord, x.d,
 CASE WHEN x.d->>'date' ~ 'T.*(Z|[+-][0-9]{2}:[0-9]{2})$'
 THEN (x.d->>'date')::timestamptz ELSE NULL::timestamptz END AS ts
FROM public.owner_state s CROSS JOIN LATERAL jsonb_array_elements(s.payload->'tx') WITH ORDINALITY AS x(d,ord)
WHERE s.id=1;
DO $$ BEGIN
 IF EXISTS(SELECT 1 FROM cp_source WHERE jsonb_typeof(d) IS DISTINCT FROM 'object'
 OR NOT (d ?& ARRAY['id','type','exchange','asset','date','qty','amount','fee','feeCoin','note'])
 OR NULLIF(d->>'id','') IS NULL OR NULLIF(d->>'exchange','') IS NULL
 OR NULLIF(d->>'date','') IS NULL OR NULLIF(d->>'feeCoin','') IS NULL
 OR d->>'note' IS NULL OR d->>'type' IS NULL OR d->>'type' NOT IN ('buy','sell','p2p')
 OR (d->>'type'='p2p' AND d->>'asset' IS DISTINCT FROM 'USDT')
 OR (d->>'qty')::numeric IS NULL OR (d->>'qty')::numeric <= 0
 OR (d->>'amount')::numeric IS NULL OR (d->>'amount')::numeric <= 0
 OR (d->>'fee')::numeric IS NULL OR (d->>'fee')::numeric < 0
 OR (d->>'fx')::numeric <= 0)
 THEN RAISE EXCEPTION 'Unexpected source record'; END IF;
 IF EXISTS(SELECT 1 FROM cp_source GROUP BY d->>'exchange',d->>'id' HAVING count(*)>1)
 THEN RAISE EXCEPTION 'Duplicate source identity'; END IF;
END $$;
SELECT 'SOURCE REVISION: '||revision FROM public.owner_state WHERE id=1;
SELECT 'SOURCE RECORDS: '||count(*) FROM cp_source;
ALTER TABLE public.transactions
  ALTER COLUMN executed_at DROP NOT NULL,
  ADD COLUMN source_kind text,
  ADD COLUMN source_id text,
  ADD COLUMN source_revision bigint,
  ADD COLUMN source_ordinal bigint,
  ADD COLUMN source_record jsonb,
  ADD COLUMN source_date text,
  ADD COLUMN time_status text,
  ADD COLUMN source_fx numeric(38,18),
  ADD COLUMN source_note text,
  ADD COLUMN exchange_account_id text,
  ADD CONSTRAINT cp71_time_guard CHECK (executed_at IS NOT NULL OR
    (source_kind IS NOT DISTINCT FROM 'legacy_owner_state' AND
     time_status IS NOT DISTINCT FROM 'unresolved' AND source_date IS NOT NULL));
CREATE UNIQUE INDEX cp71_transactions_legacy_identity
 ON public.transactions(portfolio_id, exchange, source_id)
 WHERE source_kind='legacy_owner_state';
ALTER TABLE public.p2p_orders
  ALTER COLUMN executed_at DROP NOT NULL,
  ADD COLUMN source_kind text,
  ADD COLUMN source_id text,
  ADD COLUMN source_revision bigint,
  ADD COLUMN source_ordinal bigint,
  ADD COLUMN source_record jsonb,
  ADD COLUMN source_date text,
  ADD COLUMN time_status text,
  ADD COLUMN source_fx numeric(38,18),
  ADD COLUMN source_note text,
  ADD COLUMN exchange_account_id text,
  ADD COLUMN fee numeric(38,18), ADD COLUMN fee_currency text,
  ADD CONSTRAINT cp71_time_guard CHECK (executed_at IS NOT NULL OR
    (source_kind IS NOT DISTINCT FROM 'legacy_owner_state' AND
     time_status IS NOT DISTINCT FROM 'unresolved' AND source_date IS NOT NULL));
CREATE UNIQUE INDEX cp71_p2p_orders_legacy_identity
 ON public.p2p_orders(portfolio_id, exchange, source_id)
 WHERE source_kind='legacy_owner_state';
WITH u AS (INSERT INTO public.users DEFAULT VALUES RETURNING id)
INSERT INTO public.portfolios(user_id,name) SELECT id,'CP71 isolated test owner' FROM u;
CREATE TEMP TABLE cp_portfolio AS SELECT id FROM public.portfolios WHERE name='CP71 isolated test owner';
INSERT INTO public.transactions (portfolio_id,exchange,external_id,executed_at,side,asset,quantity,quote_amount,quote_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)
SELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,d->>'type',d->>'asset',(d->>'qty')::numeric,(d->>'amount')::numeric,'USDT',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p
WHERE d->>'type' IN ('buy','sell')
ON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;
INSERT INTO public.p2p_orders (portfolio_id,exchange,external_id,executed_at,side,usdt_amount,fiat_amount,fiat_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)
SELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,'buy',(d->>'qty')::numeric,(d->>'amount')::numeric,'RUB',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p
WHERE d->>'type' = 'p2p'
ON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;
DO $$ BEGIN
 IF (SELECT count(*) FROM public.transactions) <>
    (SELECT count(*) FROM cp_source WHERE d->>'type' IN ('buy','sell')) THEN
    RAISE EXCEPTION 'Count mismatch: transactions';
  END IF;
  IF EXISTS (SELECT 1 FROM cp_source CROSS JOIN cp_portfolio p
    LEFT JOIN public.transactions r ON r.portfolio_id=p.id
       AND r.exchange=d->>'exchange' AND r.external_id='legacy-owner-state:' || (d->>'id')
    WHERE (d->>'type' IN ('buy','sell')) AND (r.id IS NULL OR
     r.portfolio_id IS DISTINCT FROM (p.id) OR
     r.exchange IS DISTINCT FROM (d->>'exchange') OR
     r.external_id IS DISTINCT FROM ('legacy-owner-state:' || (d->>'id')) OR
     r.executed_at IS DISTINCT FROM (ts) OR
     r.side IS DISTINCT FROM (d->>'type') OR
     r.asset IS DISTINCT FROM (d->>'asset') OR
     r.quantity IS DISTINCT FROM ((d->>'qty')::numeric) OR
     r.quote_amount IS DISTINCT FROM ((d->>'amount')::numeric) OR
     r.quote_currency IS DISTINCT FROM ('USDT') OR
     r.fee IS DISTINCT FROM ((d->>'fee')::numeric) OR
     r.fee_currency IS DISTINCT FROM (d->>'feeCoin') OR
     r.source_kind IS DISTINCT FROM ('legacy_owner_state') OR
     r.source_id IS DISTINCT FROM (d->>'id') OR
     r.source_revision IS DISTINCT FROM (revision) OR
     r.source_ordinal IS DISTINCT FROM (ord) OR
     r.source_record IS DISTINCT FROM (d) OR
     r.source_date IS DISTINCT FROM (d->>'date') OR
     r.time_status IS DISTINCT FROM (CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END) OR
     r.source_fx IS DISTINCT FROM ((d->>'fx')::numeric) OR
     r.source_note IS DISTINCT FROM (d->>'note') OR
     r.exchange_account_id IS DISTINCT FROM (NULL::text)))
  THEN RAISE EXCEPTION 'Field preservation failed: transactions'; END IF;
  IF (SELECT count(*) FROM public.p2p_orders) <>
    (SELECT count(*) FROM cp_source WHERE d->>'type' = 'p2p') THEN
    RAISE EXCEPTION 'Count mismatch: p2p_orders';
  END IF;
  IF EXISTS (SELECT 1 FROM cp_source CROSS JOIN cp_portfolio p
    LEFT JOIN public.p2p_orders r ON r.portfolio_id=p.id
       AND r.exchange=d->>'exchange' AND r.external_id='legacy-owner-state:' || (d->>'id')
    WHERE (d->>'type' = 'p2p') AND (r.id IS NULL OR
     r.portfolio_id IS DISTINCT FROM (p.id) OR
     r.exchange IS DISTINCT FROM (d->>'exchange') OR
     r.external_id IS DISTINCT FROM ('legacy-owner-state:' || (d->>'id')) OR
     r.executed_at IS DISTINCT FROM (ts) OR
     r.side IS DISTINCT FROM ('buy') OR
     r.usdt_amount IS DISTINCT FROM ((d->>'qty')::numeric) OR
     r.fiat_amount IS DISTINCT FROM ((d->>'amount')::numeric) OR
     r.fiat_currency IS DISTINCT FROM ('RUB') OR
     r.fee IS DISTINCT FROM ((d->>'fee')::numeric) OR
     r.fee_currency IS DISTINCT FROM (d->>'feeCoin') OR
     r.source_kind IS DISTINCT FROM ('legacy_owner_state') OR
     r.source_id IS DISTINCT FROM (d->>'id') OR
     r.source_revision IS DISTINCT FROM (revision) OR
     r.source_ordinal IS DISTINCT FROM (ord) OR
     r.source_record IS DISTINCT FROM (d) OR
     r.source_date IS DISTINCT FROM (d->>'date') OR
     r.time_status IS DISTINCT FROM (CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END) OR
     r.source_fx IS DISTINCT FROM ((d->>'fx')::numeric) OR
     r.source_note IS DISTINCT FROM (d->>'note') OR
     r.exchange_account_id IS DISTINCT FROM (NULL::text)))
  THEN RAISE EXCEPTION 'Field preservation failed: p2p_orders'; END IF;
 IF (SELECT coalesce(jsonb_agg(source_record ORDER BY source_ordinal),'[]'::jsonb)
 FROM (SELECT source_record,source_ordinal FROM public.transactions UNION ALL
       SELECT source_record,source_ordinal FROM public.p2p_orders) q)
 IS DISTINCT FROM (SELECT payload->'tx' FROM public.owner_state WHERE id=1)
 THEN RAISE EXCEPTION 'Original array/order not preserved'; END IF;
END $$;
SELECT 'FIRST IMPORT: '||count(*) FROM (SELECT id FROM public.transactions UNION ALL SELECT id FROM public.p2p_orders) q;
INSERT INTO public.transactions (portfolio_id,exchange,external_id,executed_at,side,asset,quantity,quote_amount,quote_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)
SELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,d->>'type',d->>'asset',(d->>'qty')::numeric,(d->>'amount')::numeric,'USDT',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p
WHERE d->>'type' IN ('buy','sell')
ON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;
INSERT INTO public.p2p_orders (portfolio_id,exchange,external_id,executed_at,side,usdt_amount,fiat_amount,fiat_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)
SELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,'buy',(d->>'qty')::numeric,(d->>'amount')::numeric,'RUB',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p
WHERE d->>'type' = 'p2p'
ON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;
DO $$ BEGIN IF (SELECT count(*) FROM public.transactions) <>
    (SELECT count(*) FROM cp_source WHERE d->>'type' IN ('buy','sell')) THEN
    RAISE EXCEPTION 'Count mismatch: transactions';
  END IF;
  IF EXISTS (SELECT 1 FROM cp_source CROSS JOIN cp_portfolio p
    LEFT JOIN public.transactions r ON r.portfolio_id=p.id
       AND r.exchange=d->>'exchange' AND r.external_id='legacy-owner-state:' || (d->>'id')
    WHERE (d->>'type' IN ('buy','sell')) AND (r.id IS NULL OR
     r.portfolio_id IS DISTINCT FROM (p.id) OR
     r.exchange IS DISTINCT FROM (d->>'exchange') OR
     r.external_id IS DISTINCT FROM ('legacy-owner-state:' || (d->>'id')) OR
     r.executed_at IS DISTINCT FROM (ts) OR
     r.side IS DISTINCT FROM (d->>'type') OR
     r.asset IS DISTINCT FROM (d->>'asset') OR
     r.quantity IS DISTINCT FROM ((d->>'qty')::numeric) OR
     r.quote_amount IS DISTINCT FROM ((d->>'amount')::numeric) OR
     r.quote_currency IS DISTINCT FROM ('USDT') OR
     r.fee IS DISTINCT FROM ((d->>'fee')::numeric) OR
     r.fee_currency IS DISTINCT FROM (d->>'feeCoin') OR
     r.source_kind IS DISTINCT FROM ('legacy_owner_state') OR
     r.source_id IS DISTINCT FROM (d->>'id') OR
     r.source_revision IS DISTINCT FROM (revision) OR
     r.source_ordinal IS DISTINCT FROM (ord) OR
     r.source_record IS DISTINCT FROM (d) OR
     r.source_date IS DISTINCT FROM (d->>'date') OR
     r.time_status IS DISTINCT FROM (CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END) OR
     r.source_fx IS DISTINCT FROM ((d->>'fx')::numeric) OR
     r.source_note IS DISTINCT FROM (d->>'note') OR
     r.exchange_account_id IS DISTINCT FROM (NULL::text)))
  THEN RAISE EXCEPTION 'Field preservation failed: transactions'; END IF;
  IF (SELECT count(*) FROM public.p2p_orders) <>
    (SELECT count(*) FROM cp_source WHERE d->>'type' = 'p2p') THEN
    RAISE EXCEPTION 'Count mismatch: p2p_orders';
  END IF;
  IF EXISTS (SELECT 1 FROM cp_source CROSS JOIN cp_portfolio p
    LEFT JOIN public.p2p_orders r ON r.portfolio_id=p.id
       AND r.exchange=d->>'exchange' AND r.external_id='legacy-owner-state:' || (d->>'id')
    WHERE (d->>'type' = 'p2p') AND (r.id IS NULL OR
     r.portfolio_id IS DISTINCT FROM (p.id) OR
     r.exchange IS DISTINCT FROM (d->>'exchange') OR
     r.external_id IS DISTINCT FROM ('legacy-owner-state:' || (d->>'id')) OR
     r.executed_at IS DISTINCT FROM (ts) OR
     r.side IS DISTINCT FROM ('buy') OR
     r.usdt_amount IS DISTINCT FROM ((d->>'qty')::numeric) OR
     r.fiat_amount IS DISTINCT FROM ((d->>'amount')::numeric) OR
     r.fiat_currency IS DISTINCT FROM ('RUB') OR
     r.fee IS DISTINCT FROM ((d->>'fee')::numeric) OR
     r.fee_currency IS DISTINCT FROM (d->>'feeCoin') OR
     r.source_kind IS DISTINCT FROM ('legacy_owner_state') OR
     r.source_id IS DISTINCT FROM (d->>'id') OR
     r.source_revision IS DISTINCT FROM (revision) OR
     r.source_ordinal IS DISTINCT FROM (ord) OR
     r.source_record IS DISTINCT FROM (d) OR
     r.source_date IS DISTINCT FROM (d->>'date') OR
     r.time_status IS DISTINCT FROM (CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END) OR
     r.source_fx IS DISTINCT FROM ((d->>'fx')::numeric) OR
     r.source_note IS DISTINCT FROM (d->>'note') OR
     r.exchange_account_id IS DISTINCT FROM (NULL::text)))
  THEN RAISE EXCEPTION 'Field preservation failed: p2p_orders'; END IF; END $$;
SELECT 'AFTER REIMPORT: '||count(*) FROM (SELECT id FROM public.transactions UNION ALL SELECT id FROM public.p2p_orders) q;
SELECT 'UNRESOLVED TIME: '||count(*) FROM cp_source WHERE ts IS NULL;
SELECT 'SPOT RECORDS: '||count(*) FROM public.transactions;
SELECT 'P2P RECORDS: '||count(*) FROM public.p2p_orders;
SELECT 'ORIGINAL JSON, ORDER, DECIMALS, FX, NOTES: OK';
SELECT 'OWNER FOREIGN KEY CHAIN (TEST OWNER ONLY): OK';
-- Two synthetic cases, only in the isolated copy, exercise both branches.
INSERT INTO cp_source(revision,ord,d,ts)
SELECT revision, COALESCE((SELECT max(ord) FROM cp_source),0)+1,
 '{"id":"__cp71_fixture_p2p","type":"p2p","exchange":"HTX","asset":"USDT","date":"2026-12-22T12:00:00+03:00","qty":"100.123456789012345678","amount":"8300.01","fee":"0.01","feeCoin":"RUB","fx":"82.123456789012345678","note":"fixture P2P"}'::jsonb,
 '2026-12-22T09:00:00Z'::timestamptz
 FROM public.owner_state WHERE id=1;
INSERT INTO cp_source(revision,ord,d,ts)
SELECT revision, COALESCE((SELECT max(ord) FROM cp_source),0)+1,
 '{"id":"__cp71_fixture_sell","type":"sell","exchange":"HTX","asset":"BTC","date":"2026-12-22T12:00","qty":"0.00000001","amount":"0.01","fee":"0.001","feeCoin":"USDT","fx":null,"note":"fixture sell"}'::jsonb,
 NULL::timestamptz FROM public.owner_state WHERE id=1;
INSERT INTO public.transactions (portfolio_id,exchange,external_id,executed_at,side,asset,quantity,quote_amount,quote_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)
SELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,d->>'type',d->>'asset',(d->>'qty')::numeric,(d->>'amount')::numeric,'USDT',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p
WHERE d->>'type' IN ('buy','sell')
ON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;
INSERT INTO public.p2p_orders (portfolio_id,exchange,external_id,executed_at,side,usdt_amount,fiat_amount,fiat_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)
SELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,'buy',(d->>'qty')::numeric,(d->>'amount')::numeric,'RUB',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p
WHERE d->>'type' = 'p2p'
ON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;
INSERT INTO public.transactions (portfolio_id,exchange,external_id,executed_at,side,asset,quantity,quote_amount,quote_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)
SELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,d->>'type',d->>'asset',(d->>'qty')::numeric,(d->>'amount')::numeric,'USDT',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p
WHERE d->>'type' IN ('buy','sell')
ON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;
INSERT INTO public.p2p_orders (portfolio_id,exchange,external_id,executed_at,side,usdt_amount,fiat_amount,fiat_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)
SELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,'buy',(d->>'qty')::numeric,(d->>'amount')::numeric,'RUB',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p
WHERE d->>'type' = 'p2p'
ON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;
DO $$ BEGIN IF (SELECT count(*) FROM public.transactions) <>
    (SELECT count(*) FROM cp_source WHERE d->>'type' IN ('buy','sell')) THEN
    RAISE EXCEPTION 'Count mismatch: transactions';
  END IF;
  IF EXISTS (SELECT 1 FROM cp_source CROSS JOIN cp_portfolio p
    LEFT JOIN public.transactions r ON r.portfolio_id=p.id
       AND r.exchange=d->>'exchange' AND r.external_id='legacy-owner-state:' || (d->>'id')
    WHERE (d->>'type' IN ('buy','sell')) AND (r.id IS NULL OR
     r.portfolio_id IS DISTINCT FROM (p.id) OR
     r.exchange IS DISTINCT FROM (d->>'exchange') OR
     r.external_id IS DISTINCT FROM ('legacy-owner-state:' || (d->>'id')) OR
     r.executed_at IS DISTINCT FROM (ts) OR
     r.side IS DISTINCT FROM (d->>'type') OR
     r.asset IS DISTINCT FROM (d->>'asset') OR
     r.quantity IS DISTINCT FROM ((d->>'qty')::numeric) OR
     r.quote_amount IS DISTINCT FROM ((d->>'amount')::numeric) OR
     r.quote_currency IS DISTINCT FROM ('USDT') OR
     r.fee IS DISTINCT FROM ((d->>'fee')::numeric) OR
     r.fee_currency IS DISTINCT FROM (d->>'feeCoin') OR
     r.source_kind IS DISTINCT FROM ('legacy_owner_state') OR
     r.source_id IS DISTINCT FROM (d->>'id') OR
     r.source_revision IS DISTINCT FROM (revision) OR
     r.source_ordinal IS DISTINCT FROM (ord) OR
     r.source_record IS DISTINCT FROM (d) OR
     r.source_date IS DISTINCT FROM (d->>'date') OR
     r.time_status IS DISTINCT FROM (CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END) OR
     r.source_fx IS DISTINCT FROM ((d->>'fx')::numeric) OR
     r.source_note IS DISTINCT FROM (d->>'note') OR
     r.exchange_account_id IS DISTINCT FROM (NULL::text)))
  THEN RAISE EXCEPTION 'Field preservation failed: transactions'; END IF;
  IF (SELECT count(*) FROM public.p2p_orders) <>
    (SELECT count(*) FROM cp_source WHERE d->>'type' = 'p2p') THEN
    RAISE EXCEPTION 'Count mismatch: p2p_orders';
  END IF;
  IF EXISTS (SELECT 1 FROM cp_source CROSS JOIN cp_portfolio p
    LEFT JOIN public.p2p_orders r ON r.portfolio_id=p.id
       AND r.exchange=d->>'exchange' AND r.external_id='legacy-owner-state:' || (d->>'id')
    WHERE (d->>'type' = 'p2p') AND (r.id IS NULL OR
     r.portfolio_id IS DISTINCT FROM (p.id) OR
     r.exchange IS DISTINCT FROM (d->>'exchange') OR
     r.external_id IS DISTINCT FROM ('legacy-owner-state:' || (d->>'id')) OR
     r.executed_at IS DISTINCT FROM (ts) OR
     r.side IS DISTINCT FROM ('buy') OR
     r.usdt_amount IS DISTINCT FROM ((d->>'qty')::numeric) OR
     r.fiat_amount IS DISTINCT FROM ((d->>'amount')::numeric) OR
     r.fiat_currency IS DISTINCT FROM ('RUB') OR
     r.fee IS DISTINCT FROM ((d->>'fee')::numeric) OR
     r.fee_currency IS DISTINCT FROM (d->>'feeCoin') OR
     r.source_kind IS DISTINCT FROM ('legacy_owner_state') OR
     r.source_id IS DISTINCT FROM (d->>'id') OR
     r.source_revision IS DISTINCT FROM (revision) OR
     r.source_ordinal IS DISTINCT FROM (ord) OR
     r.source_record IS DISTINCT FROM (d) OR
     r.source_date IS DISTINCT FROM (d->>'date') OR
     r.time_status IS DISTINCT FROM (CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END) OR
     r.source_fx IS DISTINCT FROM ((d->>'fx')::numeric) OR
     r.source_note IS DISTINCT FROM (d->>'note') OR
     r.exchange_account_id IS DISTINCT FROM (NULL::text)))
  THEN RAISE EXCEPTION 'Field preservation failed: p2p_orders'; END IF; END $$;
SELECT 'SYNTHETIC P2P AND SELL, REIMPORT: OK';
ROLLBACK;
"""
LIVE = "cryptopilot_db"
TABLES = ("owner_state", "users", "portfolios", "transactions", "p2p_orders")

def main():
    if os.geteuid() != 0:
        raise SystemExit("STOP: root required")
    os.umask(0o077)
    folder = pathlib.Path(tempfile.mkdtemp(prefix="cryptopilot-registry-rehearsal-", dir="/root"))
    name = "cp_reg71_" + secrets.token_hex(6)
    dump = folder / "registry-subset.dump"
    log = folder / "private.log"
    print("PRIVATE REHEARSAL DIRECTORY:", folder, flush=True)
    created = False
    ok = False
    with log.open("ab") as err:
        def run(args, **kw):
            return subprocess.run(["runuser", "-u", "postgres", "--", *args],
                cwd="/", stderr=err, check=True, timeout=180, **kw)
        def admin(command):
            return run(["psql","-X","-w","-v","ON_ERROR_STOP=1","-d","postgres","-c",command],
                       stdout=err)
        try:
            with dump.open("wb") as out:
                run(["pg_dump","-w","-Fc","--no-owner","--no-privileges","-d",LIVE,
                     *["--table=public."+t for t in TABLES]], stdout=out)
            if not dump.stat().st_size:
                raise RuntimeError("Empty snapshot")
            with dump.open("rb") as inp:
                run(["pg_restore","--list"], stdin=inp, stdout=err)
            print("REGISTRY SUBSET SNAPSHOT: OK", flush=True)
            admin("CREATE DATABASE "+name+" WITH TEMPLATE template0 ALLOW_CONNECTIONS false")
            created = True
            admin("REVOKE CONNECT, TEMPORARY ON DATABASE "+name+" FROM PUBLIC")
            admin("ALTER DATABASE "+name+" ALLOW_CONNECTIONS true")
            with dump.open("rb") as inp:
                run(["pg_restore","-w","--exit-on-error","--single-transaction",
                     "--no-owner","--no-privileges","-d",name],stdin=inp,stdout=err)
            print("ISOLATED RESTORE: OK", flush=True)
            result = run(["psql","-X","-w","-qAt","-v","ON_ERROR_STOP=1","-d",name],
                         input=SQL.encode(),stdout=subprocess.PIPE)
            lines = result.stdout.decode().splitlines()
            required = ("ORIGINAL JSON, ORDER, DECIMALS, FX, NOTES: OK",
                        "OWNER FOREIGN KEY CHAIN (TEST OWNER ONLY): OK",
                        "SYNTHETIC P2P AND SELL, REIMPORT: OK")
            if any(line not in lines for line in required):
                raise RuntimeError("Missing success markers")
            prefixes = ("EXISTING USERS (COPY): ","SOURCE REVISION: ","SOURCE RECORDS: ",
                        "FIRST IMPORT: ","AFTER REIMPORT: ","UNRESOLVED TIME: ",
                        "SPOT RECORDS: ","P2P RECORDS: ")
            for line in lines:
                if line in required or any(line.startswith(p) and line[len(p):].isdigit() for p in prefixes):
                    print(line, flush=True)
            ok = True
        except Exception as exc:
            print("STOP: rehearsal failed ("+type(exc).__name__+"); private diagnostics retained")
        finally:
            if created:
                try:
                    admin("DROP DATABASE "+name)
                    print("ISOLATED DATABASE REMOVED: OK")
                except Exception:
                    ok = False
                    print("STOP: isolated database cleanup failed:",name)
    if not ok:
        raise SystemExit(1)
    print("===== CRYPTOPILOT REGISTRY 71.3.2.1 REHEARSAL COMPLETE =====")
    print("LIVE DATABASE READ ONLY; NO API, TIMER OR FRONTEND CHANGES")
    print("SUBSET SNAPSHOT ONLY; NOT A FULL BACKUP OR PRODUCTION MIGRATION")

if __name__ == "__main__":
    main()
