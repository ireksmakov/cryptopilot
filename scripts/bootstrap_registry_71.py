#!/usr/bin/env python3
"""CP71.3.2.2: full database backup and isolated frozen-registry migration rehearsal.
Default: no production changes. --apply requires successful rehearsal and role gate.
The bootstrap snapshot is NOT a second accounting source or a sync writer.
"""
import argparse
import hashlib
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import tempfile

LIVE = "cryptopilot_db"
SQL = r"""BEGIN;
SET LOCAL statement_timeout='60s';
SET LOCAL lock_timeout='5s';
SET LOCAL TIME ZONE 'UTC';
LOCK TABLE public.owner_state IN SHARE ROW EXCLUSIVE MODE;
LOCK TABLE public.users, public.portfolios, public.transactions, public.p2p_orders IN ACCESS EXCLUSIVE MODE;
DO $ BEGIN
 IF NOT EXISTS(SELECT 1 FROM public.owner_state WHERE id=1 AND revision=__EXPECTED_REVISION__ AND encode(sha256(convert_to((payload->'tx')::text,'UTF8')),'hex')='__EXPECTED_HASH__') THEN RAISE EXCEPTION 'Source changed after backup'; END IF;
END $;
DO $$ BEGIN
 IF current_database() <> '__EXPECTED_DATABASE__' THEN RAISE EXCEPTION 'Wrong database'; END IF;
 IF EXISTS(SELECT 1 FROM public.users) THEN RAISE EXCEPTION 'Owner identity requires review'; END IF;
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
INSERT INTO public.portfolios(user_id,name) SELECT id,'CRYPTOPILOT owner' FROM u;
CREATE TEMP TABLE cp_portfolio AS SELECT id FROM public.portfolios WHERE name='CRYPTOPILOT owner';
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
SELECT 'OWNER FOREIGN KEY CHAIN: OK';

-- Registry is a frozen bootstrap snapshot, not an active accounting source.
CREATE SCHEMA cryptopilot_registry AUTHORIZATION postgres;
REVOKE ALL ON SCHEMA cryptopilot_registry FROM PUBLIC;
CREATE TABLE cryptopilot_registry.bootstrap (
 id smallint PRIMARY KEY CHECK(id=1),
 portfolio_id bigint NOT NULL REFERENCES public.portfolios(id),
 source_revision bigint NOT NULL,
 source_hash text NOT NULL CHECK(source_hash ~ '^[0-9a-f]{64}$'),
 source_count bigint NOT NULL CHECK(source_count>=0),
 mode text NOT NULL CHECK(mode='bootstrap_frozen'),
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE cryptopilot_registry.events (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
 registry_kind text NOT NULL CHECK(registry_kind IN ('spot','p2p')),
 registry_id bigint NOT NULL,
 event_type text NOT NULL CHECK(event_type='legacy_bootstrap'),
 source_revision bigint NOT NULL,
 source_record jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now(),
 UNIQUE(registry_kind,registry_id,event_type)
);
ALTER TABLE public.transactions
 ADD COLUMN registry_status text NOT NULL DEFAULT 'legacy_unverified'
 CHECK(registry_status='legacy_unverified');
ALTER TABLE public.p2p_orders
 ADD COLUMN registry_status text NOT NULL DEFAULT 'legacy_unverified'
 CHECK(registry_status='legacy_unverified');
INSERT INTO cryptopilot_registry.bootstrap(id,portfolio_id,source_revision,source_hash,source_count,mode)
SELECT 1,p.id,__EXPECTED_REVISION__,'__EXPECTED_HASH__',(SELECT count(*) FROM cp_source),'bootstrap_frozen' FROM cp_portfolio p;
INSERT INTO cryptopilot_registry.events(registry_kind,registry_id,event_type,source_revision,source_record)
SELECT 'spot',id,'legacy_bootstrap',source_revision,source_record FROM public.transactions
UNION ALL
SELECT 'p2p',id,'legacy_bootstrap',source_revision,source_record FROM public.p2p_orders;
DO $$ BEGIN
 IF (SELECT count(*) FROM cryptopilot_registry.events)<>(SELECT count(*) FROM cp_source)
 THEN RAISE EXCEPTION 'Journal count mismatch'; END IF;
END $$;
CREATE FUNCTION cryptopilot_registry.freeze_bootstrap() RETURNS trigger
 LANGUAGE plpgsql SET search_path=pg_catalog AS $$
 BEGIN
  RAISE EXCEPTION 'CP71 bootstrap is frozen; writer not activated' USING ERRCODE='55000';
 END $$;
REVOKE ALL ON FUNCTION cryptopilot_registry.freeze_bootstrap() FROM PUBLIC;
CREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.users
 FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();
ALTER TABLE public.users ENABLE ALWAYS TRIGGER cp71_frozen;
CREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.portfolios
 FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();
ALTER TABLE public.portfolios ENABLE ALWAYS TRIGGER cp71_frozen;
CREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.transactions
 FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();
ALTER TABLE public.transactions ENABLE ALWAYS TRIGGER cp71_frozen;
CREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.p2p_orders
 FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();
ALTER TABLE public.p2p_orders ENABLE ALWAYS TRIGGER cp71_frozen;
CREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON cryptopilot_registry.bootstrap
 FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();
ALTER TABLE cryptopilot_registry.bootstrap ENABLE ALWAYS TRIGGER cp71_frozen;
CREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON cryptopilot_registry.events
 FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();
ALTER TABLE cryptopilot_registry.events ENABLE ALWAYS TRIGGER cp71_frozen;
-- Check frozen write paths in subtransactions; no actual rows are modified.
DO $$ BEGIN
 BEGIN INSERT INTO public.transactions DEFAULT VALUES; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN UPDATE public.transactions SET fee=fee; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN DELETE FROM public.transactions; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN TRUNCATE public.transactions; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN INSERT INTO public.p2p_orders DEFAULT VALUES; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN UPDATE public.p2p_orders SET fee=fee; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN DELETE FROM public.p2p_orders; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN TRUNCATE public.p2p_orders; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN UPDATE public.portfolios SET name=name; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN UPDATE public.users SET telegram_id=telegram_id; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN DELETE FROM cryptopilot_registry.events; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
 BEGIN UPDATE cryptopilot_registry.bootstrap SET source_count=source_count; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;
END $$;
DO $$ BEGIN
 IF NOT EXISTS(SELECT 1 FROM public.owner_state WHERE id=1 AND revision=__EXPECTED_REVISION__ AND encode(sha256(convert_to((payload->'tx')::text,'UTF8')),'hex')='__EXPECTED_HASH__') THEN RAISE EXCEPTION 'Source changed'; END IF;
END $$;
SELECT 'BOOTSTRAP JOURNAL RECORDS: '||count(*) FROM cryptopilot_registry.events;
SELECT 'FROZEN WRITE GUARDS: OK';
SELECT 'SOURCE STATE UNCHANGED: OK';
COMMIT;
"""
SOURCE = """SELECT revision||'|'||encode(sha256(convert_to((payload->'tx')::text,'UTF8')),'hex')
 FROM public.owner_state WHERE id=1 AND jsonb_typeof(payload->'tx')='array'"""
ROLE_GATE = """
WITH app AS (SELECT oid,rolsuper,rolcreaterole,rolcreatedb,rolreplication,rolbypassrls
 FROM pg_roles WHERE rolname='cryptopilot'),
 objects AS (
 SELECT 'database' AS name,datdba AS owner FROM pg_database WHERE datname=current_database()
 UNION ALL SELECT 'schema public',nspowner FROM pg_namespace WHERE nspname='public'
 UNION ALL SELECT 'table '||relname,relowner FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname='public' AND relname IN ('users','portfolios','transactions','p2p_orders')
 )
SELECT CASE WHEN NOT EXISTS(SELECT 1 FROM app) THEN 'APP ROLE MISSING'
 WHEN EXISTS(SELECT 1 FROM app WHERE rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)
 THEN 'APP ROLE ELEVATED' ELSE 'APP ROLE ATTRIBUTES OK' END
UNION ALL SELECT name||' owner='||pg_get_userbyid(owner)||' app_owner_member='||
 CASE WHEN EXISTS(SELECT 1 FROM app WHERE pg_has_role(app.oid,objects.owner,'MEMBER')) THEN 'YES' ELSE 'NO' END
 FROM objects
"""
MARKERS = ("ORIGINAL JSON, ORDER, DECIMALS, FX, NOTES: OK",
           "OWNER FOREIGN KEY CHAIN: OK", "FROZEN WRITE GUARDS: OK",
           "SOURCE STATE UNCHANGED: OK")
COUNTERS = ("EXISTING USERS (COPY): ", "SOURCE REVISION: ", "SOURCE RECORDS: ",
            "FIRST IMPORT: ", "AFTER REIMPORT: ", "UNRESOLVED TIME: ",
            "SPOT RECORDS: ", "P2P RECORDS: ", "BOOTSTRAP JOURNAL RECORDS: ")
def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda: f.read(1024*1024), b""):
            h.update(b)
    return h.hexdigest()
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("STOP: root required")
    os.umask(0o077)
    folder = pathlib.Path(tempfile.mkdtemp(prefix="cryptopilot-registry-full-",dir="/root"))
    name = "cp_reg71_" + secrets.token_hex(6)
    dump = folder / "cryptopilot_db.dump"
    log = folder / "private.log"
    print("PRIVATE BACKUP DIRECTORY:",folder,flush=True)
    created = False
    ok = False
    applying = False
    with log.open("ab") as err:
        def run(cmd, **kw):
            return subprocess.run(["runuser","-u","postgres","--",*cmd],
                    cwd="/",stderr=err,check=True,timeout=900,**kw)
        def query(db, sql):
            return run(["psql","-X","-w","-qAt","-v","ON_ERROR_STOP=1","-d",db],
                    input=sql.encode(),stdout=subprocess.PIPE).stdout.decode().strip()
        def admin(sql):
            return run(["psql","-X","-w","-v","ON_ERROR_STOP=1","-d","postgres","-c",sql],
                    stdout=err)
        def fingerprint(db):
            value = query(db,SOURCE)
            if not re.fullmatch(r"[0-9]+\|[0-9a-f]{64}",value):
                raise RuntimeError("Invalid source fingerprint")
            return value.split("|")
        def migrate(db, rev, h):
            if db != LIVE and not re.fullmatch(r"cp_reg71_[0-9a-f]{12}",db):
                raise RuntimeError("Invalid database")
            script = SQL.replace("__EXPECTED_DATABASE__",db).replace("__EXPECTED_REVISION__",rev).replace("__EXPECTED_HASH__",h)
            output = query(db,script)
            lines = output.splitlines()
            if any(m not in lines for m in MARKERS):
                raise RuntimeError("Missing validation markers")
            for line in lines:
                if line in MARKERS or any(line.startswith(p) and line[len(p):].isdigit() for p in COUNTERS):
                    print(line,flush=True)
            result = query(db,"SELECT mode||'|'||source_revision||'|'||source_hash FROM cryptopilot_registry.bootstrap WHERE id=1")
            if result != "bootstrap_frozen|"+rev+"|"+h:
                raise RuntimeError("Committed bootstrap verification failed")
        try:
            if query(LIVE,"SELECT to_regnamespace('cryptopilot_registry') IS NULL")!="t":
                raise RuntimeError("Existing registry requires review; no changes made")
            # Refuse logical replication subscriptions and foreign tables in rehearsal.
            if query(LIVE,"SELECT count(*) FROM pg_subscription WHERE subdbid=(SELECT oid FROM pg_database WHERE datname=current_database())")!="0" or query(LIVE,"SELECT count(*) FROM pg_foreign_table")!="0":
                raise RuntimeError("External database dependencies require review")
            roles=query(LIVE,ROLE_GATE).splitlines()
            for line in roles:
                print("ROLE PREFLIGHT:",line,flush=True)
            role_ok=("APP ROLE ATTRIBUTES OK" in roles and len(roles)==7
                     and all(x.endswith("app_owner_member=NO") for x in roles if x!="APP ROLE ATTRIBUTES OK"))
            print("PRODUCTION ROLE GATE:", "OK" if role_ok else "REVIEW REQUIRED",flush=True)
            if query(LIVE,"SELECT count(*) FROM public.users")!="0" or query(LIVE,"SELECT count(*) FROM public.portfolios")!="0" or query(LIVE,"SELECT count(*) FROM public.transactions")!="0" or query(LIVE,"SELECT count(*) FROM public.p2p_orders")!="0":
                raise RuntimeError("Nonempty registry requires identity review")
            for file,expected in (("state_api.py","cb986b004d94a3b9df9627d2b1477d8a23af934c"),
                                  ("htx_sync.py","671dd8ce45b8aaef3db26633f085edd27d66d0cb")):
                data=(pathlib.Path("/opt/cryptopilot/source/backend")/file).read_bytes()
                if hashlib.sha1(("blob "+str(len(data))).encode()+bytes([0])+data).hexdigest()!=expected:
                    raise RuntimeError("Deployed source differs: "+file)
            print("DEPLOYED STATE AND SYNC SOURCE: OK",flush=True)
            size=int(query(LIVE,"SELECT pg_database_size(current_database())"))
            data_dir=query(LIVE,"SHOW data_directory")
            needed=3*size+512*1024*1024
            if min(shutil.disk_usage(folder).free,shutil.disk_usage(data_dir).free)<needed:
                raise RuntimeError("Insufficient disk headroom")
            with dump.open("wb") as out:
                run(["pg_dump","-w","-Fc","-d",LIVE],stdout=out)
                out.flush()
                os.fsync(out.fileno())
            if dump.stat().st_size==0:
                raise RuntimeError("Empty backup")
            h=digest(dump)
            checksum=folder/"cryptopilot_db.dump.sha256"
            with checksum.open("w") as f:
                f.write(h+"  cryptopilot_db.dump\n")
                f.flush()
                os.fsync(f.fileno())
            with dump.open("rb") as inp:
                run(["pg_restore","--list"],stdin=inp,stdout=err)
            print("FULL DATABASE BACKUP AND SHA256: OK",flush=True)
            admin("CREATE DATABASE "+name+" WITH TEMPLATE template0 ALLOW_CONNECTIONS false")
            created=True
            admin("REVOKE CONNECT, TEMPORARY ON DATABASE "+name+" FROM PUBLIC")
            admin("ALTER DATABASE "+name+" ALLOW_CONNECTIONS true")
            with dump.open("rb") as inp:
                run(["pg_restore","-w","--exit-on-error","--single-transaction","--no-owner","--no-privileges","-d",name],stdin=inp,stdout=err)
            if digest(dump)!=h:
                raise RuntimeError("Backup digest changed")
            print("FULL ISOLATED RESTORE: OK (ownership and ACL not restored in test)",flush=True)
            rev,source_hash=fingerprint(name)
            print("ISOLATED REGISTRY MIGRATION:",flush=True)
            migrate(name,rev,source_hash)
            if fingerprint(name)!=[rev,source_hash]:
                raise RuntimeError("Isolated source changed")
            admin("DROP DATABASE "+name)
            created=False
            print("ISOLATED DATABASE REMOVED: OK",flush=True)
            if fingerprint(LIVE)!=[rev,source_hash]:
                raise RuntimeError("Live source changed after backup; rerun")
            if args.apply:
                if not role_ok:
                    raise RuntimeError("Production role gate failed")
                if query(LIVE,ROLE_GATE).splitlines()!=roles:
                    raise RuntimeError("Roles changed during rehearsal")
                if input("Type APPLY CP71 to commit frozen registry: ").strip()!="APPLY CP71":
                    raise RuntimeError("Apply not confirmed")
                applying=True
                migrate(LIVE,rev,source_hash)
                print("===== CRYPTOPILOT REGISTRY 71.3.2.2 BOOTSTRAP COMMITTED =====",flush=True)
            else:
                print("===== CRYPTOPILOT REGISTRY 71.3.2.2 FULL REHEARSAL COMPLETE =====",flush=True)
                print("PRODUCTION DATABASE UNCHANGED",flush=True)
            ok=True
        except Exception as exc:
            # Database output, including records in error details, is private.
            print("STOP:",str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__,flush=True)
            if applying:
                print("APPLY STARTED; VERIFY COMMIT STATE BEFORE ANY RETRY",flush=True)
            print("Private diagnostic log retained; do not share unredacted",flush=True)
        finally:
            if created:
                try:
                    admin("DROP DATABASE "+name)
                    print("ISOLATED DATABASE REMOVED: OK",flush=True)
                except Exception:
                    ok=False
                    print("STOP: isolated cleanup required:",name,flush=True)
    if not ok:
        raise SystemExit(1)
    print("OWNER_STATE REMAINS ACCOUNTING SOURCE; NO API OR SYNC CHANGES")
    print("BACKUP IS DATABASE-ONLY, NOT OFFSITE OR GLOBAL ROLE BACKUP")

if __name__=="__main__":
    main()
