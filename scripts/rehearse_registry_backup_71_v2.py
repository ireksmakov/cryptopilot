#!/usr/bin/env python3
"""CP71.3.2.4.3.1: local backup and isolated restore/rollback rehearsal.
Never restores or alters the production database. No network or service changes.
Global metadata excludes role passwords. Do not replay global SQL on this VPS.
"""
import hashlib
import json
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone

LIVE = "cryptopilot_db"
SQL = r"""BEGIN;
SET LOCAL statement_timeout='60s';
SET LOCAL lock_timeout='5s';
SET LOCAL TIME ZONE 'UTC';
LOCK TABLE public.owner_state IN SHARE ROW EXCLUSIVE MODE;
LOCK TABLE public.users, public.portfolios, public.transactions, public.p2p_orders IN ACCESS EXCLUSIVE MODE;
DO $$ BEGIN
 IF NOT EXISTS(SELECT 1 FROM public.owner_state WHERE id=1 AND revision=__EXPECTED_REVISION__ AND encode(sha256(convert_to((payload->'tx')::text,'UTF8')),'hex')='__EXPECTED_HASH__') THEN RAISE EXCEPTION 'Source changed after backup'; END IF;
END $$;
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
ROLE_SQL = r"""BEGIN;
SET LOCAL statement_timeout='30s';
SET LOCAL lock_timeout='5s';
DO $$ BEGIN
 IF current_database() !~ '^cp_reg71_[0-9a-f]{12}$' THEN RAISE EXCEPTION 'Isolated DB required'; END IF;
 IF (SELECT datdba FROM pg_database WHERE datname=current_database()) <> 'postgres'::regrole THEN RAISE EXCEPTION 'Unexpected database owner'; END IF;
 IF EXISTS(SELECT 1 FROM pg_roles WHERE pg_has_role('cryptopilot',oid,'MEMBER') AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)) THEN RAISE EXCEPTION 'Elevated role membership'; END IF;
END $$;
ALTER TABLE public.users OWNER TO postgres;
REVOKE ALL PRIVILEGES ON TABLE public.users FROM PUBLIC, cryptopilot;
ALTER TABLE public.portfolios OWNER TO postgres;
REVOKE ALL PRIVILEGES ON TABLE public.portfolios FROM PUBLIC, cryptopilot;
ALTER TABLE public.transactions OWNER TO postgres;
REVOKE ALL PRIVILEGES ON TABLE public.transactions FROM PUBLIC, cryptopilot;
ALTER TABLE public.p2p_orders OWNER TO postgres;
REVOKE ALL PRIVILEGES ON TABLE public.p2p_orders FROM PUBLIC, cryptopilot;
ALTER TABLE cryptopilot_registry.bootstrap OWNER TO postgres;
REVOKE ALL PRIVILEGES ON TABLE cryptopilot_registry.bootstrap FROM PUBLIC, cryptopilot;
ALTER TABLE cryptopilot_registry.events OWNER TO postgres;
REVOKE ALL PRIVILEGES ON TABLE cryptopilot_registry.events FROM PUBLIC, cryptopilot;
ALTER SCHEMA cryptopilot_registry OWNER TO postgres;
REVOKE ALL ON SCHEMA cryptopilot_registry FROM PUBLIC, cryptopilot;
REVOKE ALL ON FUNCTION cryptopilot_registry.freeze_bootstrap() FROM PUBLIC, cryptopilot;
REVOKE CREATE ON SCHEMA public FROM PUBLIC, cryptopilot;
DO $$ BEGIN
 IF has_database_privilege('cryptopilot',current_database(),'CREATE') THEN RAISE EXCEPTION 'Application can create schemas'; END IF;
 IF has_schema_privilege('cryptopilot','public','CREATE') OR has_schema_privilege('cryptopilot','cryptopilot_registry','USAGE,CREATE') THEN RAISE EXCEPTION 'Excessive schema privileges'; END IF;
 IF has_table_privilege('cryptopilot','public.users','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','public.users','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: public.users'; END IF;
 IF has_table_privilege('cryptopilot','public.portfolios','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','public.portfolios','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: public.portfolios'; END IF;
 IF has_table_privilege('cryptopilot','public.transactions','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','public.transactions','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: public.transactions'; END IF;
 IF has_table_privilege('cryptopilot','public.p2p_orders','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','public.p2p_orders','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: public.p2p_orders'; END IF;
 IF has_table_privilege('cryptopilot','cryptopilot_registry.bootstrap','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','cryptopilot_registry.bootstrap','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: cryptopilot_registry.bootstrap'; END IF;
 IF has_table_privilege('cryptopilot','cryptopilot_registry.events','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','cryptopilot_registry.events','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: cryptopilot_registry.events'; END IF;
 IF EXISTS(SELECT 1 FROM pg_class c WHERE c.oid IN ('public.users'::regclass,'public.portfolios'::regclass,'public.transactions'::regclass,'public.p2p_orders'::regclass,'cryptopilot_registry.bootstrap'::regclass,'cryptopilot_registry.events'::regclass) AND (c.relowner <> 'postgres'::regrole OR pg_has_role('cryptopilot',c.relowner,'MEMBER'))) THEN RAISE EXCEPTION 'Protected table owner mismatch'; END IF;
 IF EXISTS(SELECT 1 FROM pg_class c JOIN pg_depend d ON d.objid=c.oid AND d.classid='pg_class'::regclass AND d.refclassid='pg_class'::regclass WHERE c.relkind='S' AND d.deptype IN ('a','i') AND d.refobjid IN ('public.users'::regclass,'public.portfolios'::regclass,'public.transactions'::regclass,'public.p2p_orders'::regclass,'cryptopilot_registry.bootstrap'::regclass,'cryptopilot_registry.events'::regclass) AND (c.relowner <> 'postgres'::regrole OR has_sequence_privilege('cryptopilot',c.oid,'USAGE,SELECT,UPDATE'))) THEN RAISE EXCEPTION 'Protected sequence privileges remain'; END IF;
END $$;
COMMIT;
SELECT 'PROTECTED TABLE AND SEQUENCE ACL: OK';
SELECT 'DATABASE AND SCHEMA OWNER GATE: OK';
"""

ENV={"PATH":"/usr/sbin:/usr/bin:/sbin:/bin","LC_ALL":"C","PGHOST":"/var/run/postgresql"}
def sha(path):
    h=hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda:f.read(1024*1024),b""):
            h.update(b)
    return h.hexdigest()
def main():
    if os.geteuid()!=0: raise SystemExit("STOP: root required")
    os.umask(0o077)
    folder=pathlib.Path(tempfile.mkdtemp(prefix="cryptopilot-registry-recovery-v2-",dir="/root"))
    name="cp_reg71_"+secrets.token_hex(6)
    if not re.fullmatch(r"cp_reg71_[0-9a-f]{12}",name) or name==LIVE:
        raise SystemExit("STOP: invalid rehearsal database")
    print("PRIVATE RECOVERY DIRECTORY:",folder,flush=True)
    created=False
    ok=False
    with (folder/"private.log").open("ab") as err:
        def run(args,**kw):
            return subprocess.run(["runuser","-u","postgres","--",*args],cwd="/",
                env=ENV,stderr=err,check=True,timeout=900,**kw)
        def query(db,sql):
            return run(["psql","-X","-w","-qAt","-v","ON_ERROR_STOP=1",
                "-v","VERBOSITY=verbose","-d",db],input=sql.encode(),stdout=subprocess.PIPE).stdout.decode().strip()
        def ro(sql):
            return query(LIVE,"BEGIN READ ONLY; SET LOCAL statement_timeout='30s'; "+sql+"; COMMIT;")
        def admin(sql):
            if name==LIVE or not re.fullmatch(r"cp_reg71_[0-9a-f]{12}",name):
                raise RuntimeError("Unsafe database target")
            # All admin statements are generated below with the random clone name.
            return run(["psql","-X","-w","-v","ON_ERROR_STOP=1","-d","postgres","-c",sql],stdout=err)
        def capture(path,args,archive=None):
            with path.open("xb") as out:
                if archive is None:
                    run(args,stdout=out)
                else:
                    with archive.open("rb") as inp:
                        run(args,stdin=inp,stdout=out)
                out.flush()
                os.fsync(out.fileno())
            if not path.stat().st_size: raise RuntimeError("Empty backup component")
        def dump_hash(db,mode):
            if db!=name or not created:
                raise RuntimeError("Unsafe snapshot target")
            # Compare logical dumps from two independent restores of the same archive.
            # pg_dump versions can emit random psql restriction keys; ignore only
            # those control lines outside COPY data, not any financial record.
            with tempfile.TemporaryFile(dir=folder) as tmp:
                run(["pg_dump","-w","-Fp",mode,"-d",db],stdout=tmp)
                tmp.seek(0)
                h=hashlib.sha256()
                in_copy=False
                for line in tmp:
                    if not in_copy and re.fullmatch(rb"\\(?:un)?restrict [A-Za-z0-9]+\r?\n",line):
                        continue
                    h.update(line)
                    if not in_copy and line.startswith(b"COPY ") and line.rstrip().endswith(b" FROM stdin;"):
                        in_copy=True
                    elif in_copy and line.rstrip(b"\r\n")==b"\\.":
                        in_copy=False
                if in_copy: raise RuntimeError("Incomplete logical dump")
                return h.hexdigest()
        def fingerprint(db):
            return query(db,"SET TIME ZONE 'UTC'; SELECT revision||'|'||encode(sha256(convert_to((payload->'tx')::text,'UTF8')),'hex')||'|'||encode(sha256(convert_to(to_jsonb(s)::text,'UTF8')),'hex')||'|'||jsonb_array_length(payload->'tx') FROM public.owner_state s WHERE id=1 AND jsonb_typeof(payload->'tx')='array'")
        def clone():
            nonlocal created
            if created: raise RuntimeError("Clone already exists")
            admin("CREATE DATABASE "+name+" WITH TEMPLATE template0 ALLOW_CONNECTIONS false")
            created=True
            admin("REVOKE CONNECT, TEMPORARY ON DATABASE "+name+" FROM PUBLIC")
            admin("ALTER DATABASE "+name+" ALLOW_CONNECTIONS true")
            with archive.open("rb") as inp:
                run(["pg_restore","-w","--exit-on-error","--single-transaction","-d",name],stdin=inp,stdout=err)
            if sha(archive)!=manifest["cryptopilot_db.dump"]:
                raise RuntimeError("Backup digest changed")
        def drop():
            nonlocal created
            if not created: raise RuntimeError("No clone to remove")
            admin("DROP DATABASE "+name)
            created=False
        try:
            if ro("SELECT to_regnamespace('cryptopilot_registry') IS NULL")!="t":
                raise RuntimeError("Production registry already exists")
            if ro("SELECT count(*) FROM pg_subscription WHERE subdbid=(SELECT oid FROM pg_database WHERE datname=current_database())")!="0" or ro("SELECT count(*) FROM pg_foreign_table")!="0":
                raise RuntimeError("External database dependencies require review")
            # Shared system catalogs live in pg_global, not in this database's dump.
            # Do not mistake them for user relations in a custom tablespace.
            shared=ro("SELECT count(*) FROM pg_class WHERE relisshared AND reltablespace=(SELECT oid FROM pg_tablespace WHERE spcname='pg_global')")
            custom=ro("SELECT count(*) FROM pg_class WHERE NOT relisshared AND relpersistence<>'t' AND reltablespace NOT IN (0,(SELECT oid FROM pg_tablespace WHERE spcname='pg_default'))")
            defaults=ro("SELECT count(*) FROM pg_database WHERE datname IN (current_database(),'template0') AND dattablespace=(SELECT oid FROM pg_tablespace WHERE spcname='pg_default')")
            if not all(re.fullmatch(r"[0-9]+",v) for v in (shared,custom,defaults)):
                raise RuntimeError("Invalid tablespace inventory")
            print("SHARED PG_GLOBAL RELATIONS:",shared,flush=True)
            print("NONDEFAULT NONSHARED RELATIONS:",custom,flush=True)
            print("DEFAULT DATABASE TABLESPACES:",defaults,"/ 2",flush=True)
            if custom!="0" or defaults!="2":
                raise RuntimeError("Nondefault database or relation tablespace requires review")
            print("TABLESPACE PREFLIGHT: OK",flush=True)
            size=int(ro("SELECT pg_database_size(current_database())"))
            data_dir=ro("SHOW data_directory")
            need=4*size+1024**3
            if min(shutil.disk_usage(folder).free,shutil.disk_usage(data_dir).free)<need:
                raise RuntimeError("Insufficient disk space for recovery rehearsal")
            archive=folder/"cryptopilot_db.dump"
            globals_path=folder/"globals-no-passwords.sql"
            metadata=folder/"database-create-schema.sql"
            capture(archive,["pg_dump","-w","-Fc","-d",LIVE])
            capture(globals_path,["pg_dumpall","-w","--globals-only","--no-role-passwords"])
            # This SQL includes the original database creation/owner/ACL metadata.
            # It is for recovery review only; never execute against production.
            capture(metadata,["pg_restore","--schema-only","--create","--file=-"],archive)
            with archive.open("rb") as inp:
                run(["pg_restore","--list"],stdin=inp,stdout=err)
            with archive.open("rb") as inp:
                run(["pg_restore","--file=/dev/null"],stdin=inp,stdout=err)
            manifest={p.name:sha(p) for p in (archive,globals_path,metadata)}
            with (folder/"SHA256SUMS").open("x") as out:
                for fn,h in sorted(manifest.items()): out.write(h+"  "+fn+"\n")
                out.flush(); os.fsync(out.fileno())
            print("DATABASE ARCHIVE AND FULL READ: OK",flush=True)
            print("GLOBAL ROLE METADATA (NO PASSWORDS): OK",flush=True)
            print("DATABASE CREATE / OWNER / ACL SCRIPT: EXPORTED",flush=True)
            print("BACKUP SHA256: 3 / 3",flush=True)
            clone()
            baseline=fingerprint(name)
            if not re.fullmatch(r"\d+\|[0-9a-f]{64}\|[0-9a-f]{64}\|\d+",baseline):
                raise RuntimeError("Invalid source fingerprint")
            rev,tx_hash,_,count=baseline.split("|")
            baseline_schema=dump_hash(name,"--schema-only")
            baseline_data=dump_hash(name,"--data-only")
            print("FIRST ISOLATED RESTORE: OK",flush=True)
            print("BACKUP STATE REVISION:",rev,flush=True)
            print("BACKUP TRANSACTION COUNT:",count,flush=True)
            script=SQL.replace("__EXPECTED_DATABASE__",name).replace("__EXPECTED_REVISION__",rev).replace("__EXPECTED_HASH__",tx_hash)
            output=query(name,script).splitlines()
            for marker in ("ORIGINAL JSON, ORDER, DECIMALS, FX, NOTES: OK","OWNER FOREIGN KEY CHAIN: OK","FROZEN WRITE GUARDS: OK","SOURCE STATE UNCHANGED: OK"):
                if marker not in output: raise RuntimeError("Migration marker missing")
            if "DATABASE AND SCHEMA OWNER GATE: OK" not in query(name,ROLE_SQL).splitlines():
                raise RuntimeError("Role migration test failed")
            if fingerprint(name)!=baseline or query(name,"SELECT count(*) FROM cryptopilot_registry.events")!=count:
                raise RuntimeError("Migration source mismatch")
            if query(name,"SELECT to_regnamespace('cryptopilot_registry') IS NOT NULL")!="t":
                raise RuntimeError("Migration not committed")
            print("COMMITTED MIGRATION IN CLONE: OK",flush=True)
            # Simulated emergency recovery. Discard ONLY the test database.
            # A real production rollback cannot discard writes after the backup.
            drop()
            clone()
            if query(name,"SELECT to_regnamespace('cryptopilot_registry') IS NULL")!="t":
                raise RuntimeError("Pre-migration registry absence not restored")
            if fingerprint(name)!=baseline:
                raise RuntimeError("Original state recovery mismatch")
            if dump_hash(name,"--schema-only")!=baseline_schema:
                raise RuntimeError("Schema / object ownership / ACL recovery mismatch")
            if dump_hash(name,"--data-only")!=baseline_data:
                raise RuntimeError("Data / sequence recovery mismatch")
            print("SECOND ISOLATED RESTORE: OK",flush=True)
            print("PRE-MIGRATION OWNER_STATE: EXACT MATCH",flush=True)
            print("LOGICAL SCHEMA / OBJECT OWNER / ACL: MATCH",flush=True)
            print("LOGICAL DATA AND SEQUENCE DUMP: MATCH",flush=True)
            drop()
            print("ISOLATED DATABASE REMOVED: OK",flush=True)
            if ro("SELECT to_regnamespace('cryptopilot_registry') IS NULL")!="t":
                raise RuntimeError("Live registry appeared independently")
            if any(sha(folder/fn)!=h for fn,h in manifest.items()):
                raise RuntimeError("Backup component digest changed")
            live_now=fingerprint(LIVE)
            record={"created_utc":datetime.now(timezone.utc).isoformat(),
                "database":LIVE,"revision":int(rev),"transaction_count":int(count),
                "clone_schema_sha256":baseline_schema,"clone_data_sha256":baseline_data,
                "live_state_matches_backup_at_end":live_now==baseline,
                "global_passwords_included":False,"offsite_verified":False,
                "database_acl_replayed_in_clone":False,"files":manifest}
            with (folder/"recovery-report.json").open("x") as out:
                json.dump(record,out,indent=2);out.write("\n");out.flush();os.fsync(out.fileno())
            fd=os.open(folder,os.O_RDONLY|os.O_DIRECTORY)
            try: os.fsync(fd)
            finally: os.close(fd)
            print("LIVE STATE AT END:", "MATCH" if live_now==baseline else "CHANGED DURING BACKUP; REFRESH BEFORE MIGRATION",flush=True)
            print("===== CP71.3.2.4.3.1 LOCAL RECOVERY REHEARSAL COMPLETE =====",flush=True)
            print("PRODUCTION DATABASE NOT MODIFIED BY THIS SCRIPT",flush=True)
            print("GLOBAL ROLE PASSWORDS, DATABASE ACL REPLAY AND OFFSITE RECOVERY NOT TESTED",flush=True)
            ok=True
        except Exception as exc:
            print("STOP:",str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__,flush=True)
            print("Private diagnostic log retained; do not share unredacted",flush=True)
        finally:
            if created:
                try:
                    drop()
                    print("ISOLATED DATABASE REMOVED: OK",flush=True)
                except Exception:
                    ok=False
                    print("STOP: isolated cleanup required:",name,flush=True)
    if not ok: raise SystemExit(1)
if __name__=="__main__":
    main()
