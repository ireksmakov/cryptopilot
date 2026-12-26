#!/usr/bin/env python3
"""CP71.3.2.4.3.4.2.2: reverse frozen bootstrap and verify legacy ASGI API.
Never connects to the production cluster. No service or trading changes.
Only use the trusted CP71 backup produced on this VPS.
"""
import getpass
import io
import sys
import hashlib
import json
import os
import pathlib
import pwd
import re
import shutil
import subprocess
import tarfile
import tempfile
import warnings

SOURCE = pathlib.Path("/root/cryptopilot-offsite-j3nyon")
MIGRATION_BODY = "SET LOCAL statement_timeout='60s';\nSET LOCAL lock_timeout='5s';\nSET LOCAL TIME ZONE 'UTC';\nLOCK TABLE public.owner_state IN SHARE ROW EXCLUSIVE MODE;\nLOCK TABLE public.users, public.portfolios, public.transactions, public.p2p_orders IN ACCESS EXCLUSIVE MODE;\nDO $$ BEGIN\n IF NOT EXISTS(SELECT 1 FROM public.owner_state WHERE id=1 AND revision=__EXPECTED_REVISION__ AND encode(sha256(convert_to((payload->'tx')::text,'UTF8')),'hex')='__EXPECTED_HASH__') THEN RAISE EXCEPTION 'Source changed after backup'; END IF;\nEND $$;\nDO $$ BEGIN\n IF current_database() <> '__EXPECTED_DATABASE__' THEN RAISE EXCEPTION 'Wrong database'; END IF;\n IF EXISTS(SELECT 1 FROM public.users) THEN RAISE EXCEPTION 'Owner identity requires review'; END IF;\n IF (SELECT count(*) FROM public.owner_state WHERE id=1 AND jsonb_typeof(payload->'tx')='array')<>1\n THEN RAISE EXCEPTION 'Missing source state'; END IF;\n IF EXISTS(SELECT 1 FROM public.portfolios) OR EXISTS(SELECT 1 FROM public.transactions)\n OR EXISTS(SELECT 1 FROM public.p2p_orders) THEN RAISE EXCEPTION 'Registry no longer empty; redesign required'; END IF;\nEND $$;\nSELECT 'EXISTING USERS (COPY): '||count(*) FROM public.users;\nCREATE TEMP TABLE cp_source AS\nSELECT s.revision, x.ord, x.d,\n CASE WHEN x.d->>'date' ~ 'T.*(Z|[+-][0-9]{2}:[0-9]{2})$'\n THEN (x.d->>'date')::timestamptz ELSE NULL::timestamptz END AS ts\nFROM public.owner_state s CROSS JOIN LATERAL jsonb_array_elements(s.payload->'tx') WITH ORDINALITY AS x(d,ord)\nWHERE s.id=1;\nDO $$ BEGIN\n IF EXISTS(SELECT 1 FROM cp_source WHERE jsonb_typeof(d) IS DISTINCT FROM 'object'\n OR NOT (d ?& ARRAY['id','type','exchange','asset','date','qty','amount','fee','feeCoin','note'])\n OR NULLIF(d->>'id','') IS NULL OR NULLIF(d->>'exchange','') IS NULL\n OR NULLIF(d->>'date','') IS NULL OR NULLIF(d->>'feeCoin','') IS NULL\n OR d->>'note' IS NULL OR d->>'type' IS NULL OR d->>'type' NOT IN ('buy','sell','p2p')\n OR (d->>'type'='p2p' AND d->>'asset' IS DISTINCT FROM 'USDT')\n OR (d->>'qty')::numeric IS NULL OR (d->>'qty')::numeric <= 0\n OR (d->>'amount')::numeric IS NULL OR (d->>'amount')::numeric <= 0\n OR (d->>'fee')::numeric IS NULL OR (d->>'fee')::numeric < 0\n OR (d->>'fx')::numeric <= 0)\n THEN RAISE EXCEPTION 'Unexpected source record'; END IF;\n IF EXISTS(SELECT 1 FROM cp_source GROUP BY d->>'exchange',d->>'id' HAVING count(*)>1)\n THEN RAISE EXCEPTION 'Duplicate source identity'; END IF;\nEND $$;\nSELECT 'SOURCE REVISION: '||revision FROM public.owner_state WHERE id=1;\nSELECT 'SOURCE RECORDS: '||count(*) FROM cp_source;\nALTER TABLE public.transactions\n  ALTER COLUMN executed_at DROP NOT NULL,\n  ADD COLUMN source_kind text,\n  ADD COLUMN source_id text,\n  ADD COLUMN source_revision bigint,\n  ADD COLUMN source_ordinal bigint,\n  ADD COLUMN source_record jsonb,\n  ADD COLUMN source_date text,\n  ADD COLUMN time_status text,\n  ADD COLUMN source_fx numeric(38,18),\n  ADD COLUMN source_note text,\n  ADD COLUMN exchange_account_id text,\n  ADD CONSTRAINT cp71_time_guard CHECK (executed_at IS NOT NULL OR\n    (source_kind IS NOT DISTINCT FROM 'legacy_owner_state' AND\n     time_status IS NOT DISTINCT FROM 'unresolved' AND source_date IS NOT NULL));\nCREATE UNIQUE INDEX cp71_transactions_legacy_identity\n ON public.transactions(portfolio_id, exchange, source_id)\n WHERE source_kind='legacy_owner_state';\nALTER TABLE public.p2p_orders\n  ALTER COLUMN executed_at DROP NOT NULL,\n  ADD COLUMN source_kind text,\n  ADD COLUMN source_id text,\n  ADD COLUMN source_revision bigint,\n  ADD COLUMN source_ordinal bigint,\n  ADD COLUMN source_record jsonb,\n  ADD COLUMN source_date text,\n  ADD COLUMN time_status text,\n  ADD COLUMN source_fx numeric(38,18),\n  ADD COLUMN source_note text,\n  ADD COLUMN exchange_account_id text,\n  ADD COLUMN fee numeric(38,18), ADD COLUMN fee_currency text,\n  ADD CONSTRAINT cp71_time_guard CHECK (executed_at IS NOT NULL OR\n    (source_kind IS NOT DISTINCT FROM 'legacy_owner_state' AND\n     time_status IS NOT DISTINCT FROM 'unresolved' AND source_date IS NOT NULL));\nCREATE UNIQUE INDEX cp71_p2p_orders_legacy_identity\n ON public.p2p_orders(portfolio_id, exchange, source_id)\n WHERE source_kind='legacy_owner_state';\nWITH u AS (INSERT INTO public.users DEFAULT VALUES RETURNING id)\nINSERT INTO public.portfolios(user_id,name) SELECT id,'CRYPTOPILOT owner' FROM u;\nCREATE TEMP TABLE cp_portfolio AS SELECT id FROM public.portfolios WHERE name='CRYPTOPILOT owner';\nINSERT INTO public.transactions (portfolio_id,exchange,external_id,executed_at,side,asset,quantity,quote_amount,quote_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)\nSELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,d->>'type',d->>'asset',(d->>'qty')::numeric,(d->>'amount')::numeric,'USDT',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p\nWHERE d->>'type' IN ('buy','sell')\nON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;\nINSERT INTO public.p2p_orders (portfolio_id,exchange,external_id,executed_at,side,usdt_amount,fiat_amount,fiat_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)\nSELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,'buy',(d->>'qty')::numeric,(d->>'amount')::numeric,'RUB',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p\nWHERE d->>'type' = 'p2p'\nON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;\nDO $$ BEGIN\n IF (SELECT count(*) FROM public.transactions) <>\n    (SELECT count(*) FROM cp_source WHERE d->>'type' IN ('buy','sell')) THEN\n    RAISE EXCEPTION 'Count mismatch: transactions';\n  END IF;\n  IF EXISTS (SELECT 1 FROM cp_source CROSS JOIN cp_portfolio p\n    LEFT JOIN public.transactions r ON r.portfolio_id=p.id\n       AND r.exchange=d->>'exchange' AND r.external_id='legacy-owner-state:' || (d->>'id')\n    WHERE (d->>'type' IN ('buy','sell')) AND (r.id IS NULL OR\n     r.portfolio_id IS DISTINCT FROM (p.id) OR\n     r.exchange IS DISTINCT FROM (d->>'exchange') OR\n     r.external_id IS DISTINCT FROM ('legacy-owner-state:' || (d->>'id')) OR\n     r.executed_at IS DISTINCT FROM (ts) OR\n     r.side IS DISTINCT FROM (d->>'type') OR\n     r.asset IS DISTINCT FROM (d->>'asset') OR\n     r.quantity IS DISTINCT FROM ((d->>'qty')::numeric) OR\n     r.quote_amount IS DISTINCT FROM ((d->>'amount')::numeric) OR\n     r.quote_currency IS DISTINCT FROM ('USDT') OR\n     r.fee IS DISTINCT FROM ((d->>'fee')::numeric) OR\n     r.fee_currency IS DISTINCT FROM (d->>'feeCoin') OR\n     r.source_kind IS DISTINCT FROM ('legacy_owner_state') OR\n     r.source_id IS DISTINCT FROM (d->>'id') OR\n     r.source_revision IS DISTINCT FROM (revision) OR\n     r.source_ordinal IS DISTINCT FROM (ord) OR\n     r.source_record IS DISTINCT FROM (d) OR\n     r.source_date IS DISTINCT FROM (d->>'date') OR\n     r.time_status IS DISTINCT FROM (CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END) OR\n     r.source_fx IS DISTINCT FROM ((d->>'fx')::numeric) OR\n     r.source_note IS DISTINCT FROM (d->>'note') OR\n     r.exchange_account_id IS DISTINCT FROM (NULL::text)))\n  THEN RAISE EXCEPTION 'Field preservation failed: transactions'; END IF;\n  IF (SELECT count(*) FROM public.p2p_orders) <>\n    (SELECT count(*) FROM cp_source WHERE d->>'type' = 'p2p') THEN\n    RAISE EXCEPTION 'Count mismatch: p2p_orders';\n  END IF;\n  IF EXISTS (SELECT 1 FROM cp_source CROSS JOIN cp_portfolio p\n    LEFT JOIN public.p2p_orders r ON r.portfolio_id=p.id\n       AND r.exchange=d->>'exchange' AND r.external_id='legacy-owner-state:' || (d->>'id')\n    WHERE (d->>'type' = 'p2p') AND (r.id IS NULL OR\n     r.portfolio_id IS DISTINCT FROM (p.id) OR\n     r.exchange IS DISTINCT FROM (d->>'exchange') OR\n     r.external_id IS DISTINCT FROM ('legacy-owner-state:' || (d->>'id')) OR\n     r.executed_at IS DISTINCT FROM (ts) OR\n     r.side IS DISTINCT FROM ('buy') OR\n     r.usdt_amount IS DISTINCT FROM ((d->>'qty')::numeric) OR\n     r.fiat_amount IS DISTINCT FROM ((d->>'amount')::numeric) OR\n     r.fiat_currency IS DISTINCT FROM ('RUB') OR\n     r.fee IS DISTINCT FROM ((d->>'fee')::numeric) OR\n     r.fee_currency IS DISTINCT FROM (d->>'feeCoin') OR\n     r.source_kind IS DISTINCT FROM ('legacy_owner_state') OR\n     r.source_id IS DISTINCT FROM (d->>'id') OR\n     r.source_revision IS DISTINCT FROM (revision) OR\n     r.source_ordinal IS DISTINCT FROM (ord) OR\n     r.source_record IS DISTINCT FROM (d) OR\n     r.source_date IS DISTINCT FROM (d->>'date') OR\n     r.time_status IS DISTINCT FROM (CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END) OR\n     r.source_fx IS DISTINCT FROM ((d->>'fx')::numeric) OR\n     r.source_note IS DISTINCT FROM (d->>'note') OR\n     r.exchange_account_id IS DISTINCT FROM (NULL::text)))\n  THEN RAISE EXCEPTION 'Field preservation failed: p2p_orders'; END IF;\n IF (SELECT coalesce(jsonb_agg(source_record ORDER BY source_ordinal),'[]'::jsonb)\n FROM (SELECT source_record,source_ordinal FROM public.transactions UNION ALL\n       SELECT source_record,source_ordinal FROM public.p2p_orders) q)\n IS DISTINCT FROM (SELECT payload->'tx' FROM public.owner_state WHERE id=1)\n THEN RAISE EXCEPTION 'Original array/order not preserved'; END IF;\nEND $$;\nSELECT 'FIRST IMPORT: '||count(*) FROM (SELECT id FROM public.transactions UNION ALL SELECT id FROM public.p2p_orders) q;\nINSERT INTO public.transactions (portfolio_id,exchange,external_id,executed_at,side,asset,quantity,quote_amount,quote_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)\nSELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,d->>'type',d->>'asset',(d->>'qty')::numeric,(d->>'amount')::numeric,'USDT',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p\nWHERE d->>'type' IN ('buy','sell')\nON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;\nINSERT INTO public.p2p_orders (portfolio_id,exchange,external_id,executed_at,side,usdt_amount,fiat_amount,fiat_currency,fee,fee_currency,source_kind,source_id,source_revision,source_ordinal,source_record,source_date,time_status,source_fx,source_note,exchange_account_id)\nSELECT p.id,d->>'exchange','legacy-owner-state:' || (d->>'id'),ts,'buy',(d->>'qty')::numeric,(d->>'amount')::numeric,'RUB',(d->>'fee')::numeric,d->>'feeCoin','legacy_owner_state',d->>'id',revision,ord,d,d->>'date',CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END,(d->>'fx')::numeric,d->>'note',NULL::text FROM cp_source CROSS JOIN cp_portfolio p\nWHERE d->>'type' = 'p2p'\nON CONFLICT (portfolio_id,exchange,external_id) DO NOTHING;\nDO $$ BEGIN IF (SELECT count(*) FROM public.transactions) <>\n    (SELECT count(*) FROM cp_source WHERE d->>'type' IN ('buy','sell')) THEN\n    RAISE EXCEPTION 'Count mismatch: transactions';\n  END IF;\n  IF EXISTS (SELECT 1 FROM cp_source CROSS JOIN cp_portfolio p\n    LEFT JOIN public.transactions r ON r.portfolio_id=p.id\n       AND r.exchange=d->>'exchange' AND r.external_id='legacy-owner-state:' || (d->>'id')\n    WHERE (d->>'type' IN ('buy','sell')) AND (r.id IS NULL OR\n     r.portfolio_id IS DISTINCT FROM (p.id) OR\n     r.exchange IS DISTINCT FROM (d->>'exchange') OR\n     r.external_id IS DISTINCT FROM ('legacy-owner-state:' || (d->>'id')) OR\n     r.executed_at IS DISTINCT FROM (ts) OR\n     r.side IS DISTINCT FROM (d->>'type') OR\n     r.asset IS DISTINCT FROM (d->>'asset') OR\n     r.quantity IS DISTINCT FROM ((d->>'qty')::numeric) OR\n     r.quote_amount IS DISTINCT FROM ((d->>'amount')::numeric) OR\n     r.quote_currency IS DISTINCT FROM ('USDT') OR\n     r.fee IS DISTINCT FROM ((d->>'fee')::numeric) OR\n     r.fee_currency IS DISTINCT FROM (d->>'feeCoin') OR\n     r.source_kind IS DISTINCT FROM ('legacy_owner_state') OR\n     r.source_id IS DISTINCT FROM (d->>'id') OR\n     r.source_revision IS DISTINCT FROM (revision) OR\n     r.source_ordinal IS DISTINCT FROM (ord) OR\n     r.source_record IS DISTINCT FROM (d) OR\n     r.source_date IS DISTINCT FROM (d->>'date') OR\n     r.time_status IS DISTINCT FROM (CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END) OR\n     r.source_fx IS DISTINCT FROM ((d->>'fx')::numeric) OR\n     r.source_note IS DISTINCT FROM (d->>'note') OR\n     r.exchange_account_id IS DISTINCT FROM (NULL::text)))\n  THEN RAISE EXCEPTION 'Field preservation failed: transactions'; END IF;\n  IF (SELECT count(*) FROM public.p2p_orders) <>\n    (SELECT count(*) FROM cp_source WHERE d->>'type' = 'p2p') THEN\n    RAISE EXCEPTION 'Count mismatch: p2p_orders';\n  END IF;\n  IF EXISTS (SELECT 1 FROM cp_source CROSS JOIN cp_portfolio p\n    LEFT JOIN public.p2p_orders r ON r.portfolio_id=p.id\n       AND r.exchange=d->>'exchange' AND r.external_id='legacy-owner-state:' || (d->>'id')\n    WHERE (d->>'type' = 'p2p') AND (r.id IS NULL OR\n     r.portfolio_id IS DISTINCT FROM (p.id) OR\n     r.exchange IS DISTINCT FROM (d->>'exchange') OR\n     r.external_id IS DISTINCT FROM ('legacy-owner-state:' || (d->>'id')) OR\n     r.executed_at IS DISTINCT FROM (ts) OR\n     r.side IS DISTINCT FROM ('buy') OR\n     r.usdt_amount IS DISTINCT FROM ((d->>'qty')::numeric) OR\n     r.fiat_amount IS DISTINCT FROM ((d->>'amount')::numeric) OR\n     r.fiat_currency IS DISTINCT FROM ('RUB') OR\n     r.fee IS DISTINCT FROM ((d->>'fee')::numeric) OR\n     r.fee_currency IS DISTINCT FROM (d->>'feeCoin') OR\n     r.source_kind IS DISTINCT FROM ('legacy_owner_state') OR\n     r.source_id IS DISTINCT FROM (d->>'id') OR\n     r.source_revision IS DISTINCT FROM (revision) OR\n     r.source_ordinal IS DISTINCT FROM (ord) OR\n     r.source_record IS DISTINCT FROM (d) OR\n     r.source_date IS DISTINCT FROM (d->>'date') OR\n     r.time_status IS DISTINCT FROM (CASE WHEN ts IS NULL THEN 'unresolved' ELSE 'explicit_offset' END) OR\n     r.source_fx IS DISTINCT FROM ((d->>'fx')::numeric) OR\n     r.source_note IS DISTINCT FROM (d->>'note') OR\n     r.exchange_account_id IS DISTINCT FROM (NULL::text)))\n  THEN RAISE EXCEPTION 'Field preservation failed: p2p_orders'; END IF; END $$;\nSELECT 'AFTER REIMPORT: '||count(*) FROM (SELECT id FROM public.transactions UNION ALL SELECT id FROM public.p2p_orders) q;\nSELECT 'UNRESOLVED TIME: '||count(*) FROM cp_source WHERE ts IS NULL;\nSELECT 'SPOT RECORDS: '||count(*) FROM public.transactions;\nSELECT 'P2P RECORDS: '||count(*) FROM public.p2p_orders;\nSELECT 'ORIGINAL JSON, ORDER, DECIMALS, FX, NOTES: OK';\nSELECT 'OWNER FOREIGN KEY CHAIN: OK';\n\n-- Registry is a frozen bootstrap snapshot, not an active accounting source.\nCREATE SCHEMA cryptopilot_registry AUTHORIZATION postgres;\nREVOKE ALL ON SCHEMA cryptopilot_registry FROM PUBLIC;\nCREATE TABLE cryptopilot_registry.bootstrap (\n id smallint PRIMARY KEY CHECK(id=1),\n portfolio_id bigint NOT NULL REFERENCES public.portfolios(id),\n source_revision bigint NOT NULL,\n source_hash text NOT NULL CHECK(source_hash ~ '^[0-9a-f]{64}$'),\n source_count bigint NOT NULL CHECK(source_count>=0),\n mode text NOT NULL CHECK(mode='bootstrap_frozen'),\n created_at timestamptz NOT NULL DEFAULT now()\n);\nCREATE TABLE cryptopilot_registry.events (\n id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,\n registry_kind text NOT NULL CHECK(registry_kind IN ('spot','p2p')),\n registry_id bigint NOT NULL,\n event_type text NOT NULL CHECK(event_type='legacy_bootstrap'),\n source_revision bigint NOT NULL,\n source_record jsonb NOT NULL,\n created_at timestamptz NOT NULL DEFAULT now(),\n UNIQUE(registry_kind,registry_id,event_type)\n);\nALTER TABLE public.transactions\n ADD COLUMN registry_status text NOT NULL DEFAULT 'legacy_unverified'\n CHECK(registry_status='legacy_unverified');\nALTER TABLE public.p2p_orders\n ADD COLUMN registry_status text NOT NULL DEFAULT 'legacy_unverified'\n CHECK(registry_status='legacy_unverified');\nINSERT INTO cryptopilot_registry.bootstrap(id,portfolio_id,source_revision,source_hash,source_count,mode)\nSELECT 1,p.id,__EXPECTED_REVISION__,'__EXPECTED_HASH__',(SELECT count(*) FROM cp_source),'bootstrap_frozen' FROM cp_portfolio p;\nINSERT INTO cryptopilot_registry.events(registry_kind,registry_id,event_type,source_revision,source_record)\nSELECT 'spot',id,'legacy_bootstrap',source_revision,source_record FROM public.transactions\nUNION ALL\nSELECT 'p2p',id,'legacy_bootstrap',source_revision,source_record FROM public.p2p_orders;\nDO $$ BEGIN\n IF (SELECT count(*) FROM cryptopilot_registry.events)<>(SELECT count(*) FROM cp_source)\n THEN RAISE EXCEPTION 'Journal count mismatch'; END IF;\nEND $$;\nCREATE FUNCTION cryptopilot_registry.freeze_bootstrap() RETURNS trigger\n LANGUAGE plpgsql SET search_path=pg_catalog AS $$\n BEGIN\n  RAISE EXCEPTION 'CP71 bootstrap is frozen; writer not activated' USING ERRCODE='55000';\n END $$;\nREVOKE ALL ON FUNCTION cryptopilot_registry.freeze_bootstrap() FROM PUBLIC;\nCREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.users\n FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();\nALTER TABLE public.users ENABLE ALWAYS TRIGGER cp71_frozen;\nCREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.portfolios\n FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();\nALTER TABLE public.portfolios ENABLE ALWAYS TRIGGER cp71_frozen;\nCREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.transactions\n FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();\nALTER TABLE public.transactions ENABLE ALWAYS TRIGGER cp71_frozen;\nCREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON public.p2p_orders\n FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();\nALTER TABLE public.p2p_orders ENABLE ALWAYS TRIGGER cp71_frozen;\nCREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON cryptopilot_registry.bootstrap\n FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();\nALTER TABLE cryptopilot_registry.bootstrap ENABLE ALWAYS TRIGGER cp71_frozen;\nCREATE TRIGGER cp71_frozen BEFORE INSERT OR UPDATE OR DELETE OR TRUNCATE ON cryptopilot_registry.events\n FOR EACH STATEMENT EXECUTE FUNCTION cryptopilot_registry.freeze_bootstrap();\nALTER TABLE cryptopilot_registry.events ENABLE ALWAYS TRIGGER cp71_frozen;\n-- Check frozen write paths in subtransactions; no actual rows are modified.\nDO $$ BEGIN\n BEGIN INSERT INTO public.transactions DEFAULT VALUES; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;\n BEGIN UPDATE public.transactions SET fee=fee; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;\n BEGIN DELETE FROM public.transactions; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;\n BEGIN TRUNCATE public.transactions; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;\n BEGIN INSERT INTO public.p2p_orders DEFAULT VALUES; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;\n BEGIN UPDATE public.p2p_orders SET fee=fee; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;\n BEGIN DELETE FROM public.p2p_orders; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;\n BEGIN TRUNCATE public.p2p_orders; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;\n BEGIN UPDATE public.portfolios SET name=name; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;\n BEGIN UPDATE public.users SET telegram_id=telegram_id; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;\n BEGIN DELETE FROM cryptopilot_registry.events; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;\n BEGIN UPDATE cryptopilot_registry.bootstrap SET source_count=source_count; RAISE EXCEPTION 'Freeze guard failed'; EXCEPTION WHEN SQLSTATE '55000' THEN NULL; END;\nEND $$;\nDO $$ BEGIN\n IF NOT EXISTS(SELECT 1 FROM public.owner_state WHERE id=1 AND revision=__EXPECTED_REVISION__ AND encode(sha256(convert_to((payload->'tx')::text,'UTF8')),'hex')='__EXPECTED_HASH__') THEN RAISE EXCEPTION 'Source changed'; END IF;\nEND $$;\nSELECT 'BOOTSTRAP JOURNAL RECORDS: '||count(*) FROM cryptopilot_registry.events;\nSELECT 'FROZEN WRITE GUARDS: OK';\nSELECT 'SOURCE STATE UNCHANGED: OK';\n"
ROLE_BODY = "SET LOCAL statement_timeout='30s';\nSET LOCAL lock_timeout='5s';\nDO $$ BEGIN\n IF current_database() <> '__EXPECTED_DATABASE__' THEN RAISE EXCEPTION 'Isolated DB required'; END IF;\n IF (SELECT datdba FROM pg_database WHERE datname=current_database()) <> 'postgres'::regrole THEN RAISE EXCEPTION 'Unexpected database owner'; END IF;\n IF EXISTS(SELECT 1 FROM pg_roles WHERE pg_has_role('cryptopilot',oid,'MEMBER') AND (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)) THEN RAISE EXCEPTION 'Elevated role membership'; END IF;\nEND $$;\nALTER TABLE public.users OWNER TO postgres;\nREVOKE ALL PRIVILEGES ON TABLE public.users FROM PUBLIC, cryptopilot;\nALTER TABLE public.portfolios OWNER TO postgres;\nREVOKE ALL PRIVILEGES ON TABLE public.portfolios FROM PUBLIC, cryptopilot;\nALTER TABLE public.transactions OWNER TO postgres;\nREVOKE ALL PRIVILEGES ON TABLE public.transactions FROM PUBLIC, cryptopilot;\nALTER TABLE public.p2p_orders OWNER TO postgres;\nREVOKE ALL PRIVILEGES ON TABLE public.p2p_orders FROM PUBLIC, cryptopilot;\nALTER TABLE cryptopilot_registry.bootstrap OWNER TO postgres;\nREVOKE ALL PRIVILEGES ON TABLE cryptopilot_registry.bootstrap FROM PUBLIC, cryptopilot;\nALTER TABLE cryptopilot_registry.events OWNER TO postgres;\nREVOKE ALL PRIVILEGES ON TABLE cryptopilot_registry.events FROM PUBLIC, cryptopilot;\nALTER SCHEMA cryptopilot_registry OWNER TO postgres;\nREVOKE ALL ON SCHEMA cryptopilot_registry FROM PUBLIC, cryptopilot;\nREVOKE ALL ON FUNCTION cryptopilot_registry.freeze_bootstrap() FROM PUBLIC, cryptopilot;\nREVOKE CREATE ON SCHEMA public FROM PUBLIC, cryptopilot;\nDO $$ BEGIN\n IF has_database_privilege('cryptopilot',current_database(),'CREATE') THEN RAISE EXCEPTION 'Application can create schemas'; END IF;\n IF has_schema_privilege('cryptopilot','public','CREATE') OR has_schema_privilege('cryptopilot','cryptopilot_registry','USAGE,CREATE') THEN RAISE EXCEPTION 'Excessive schema privileges'; END IF;\n IF has_table_privilege('cryptopilot','public.users','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','public.users','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: public.users'; END IF;\n IF has_table_privilege('cryptopilot','public.portfolios','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','public.portfolios','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: public.portfolios'; END IF;\n IF has_table_privilege('cryptopilot','public.transactions','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','public.transactions','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: public.transactions'; END IF;\n IF has_table_privilege('cryptopilot','public.p2p_orders','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','public.p2p_orders','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: public.p2p_orders'; END IF;\n IF has_table_privilege('cryptopilot','cryptopilot_registry.bootstrap','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','cryptopilot_registry.bootstrap','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: cryptopilot_registry.bootstrap'; END IF;\n IF has_table_privilege('cryptopilot','cryptopilot_registry.events','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') OR has_any_column_privilege('cryptopilot','cryptopilot_registry.events','SELECT,INSERT,UPDATE,REFERENCES') THEN RAISE EXCEPTION 'Effective ACL remains: cryptopilot_registry.events'; END IF;\n IF EXISTS(SELECT 1 FROM pg_class c WHERE c.oid IN ('public.users'::regclass,'public.portfolios'::regclass,'public.transactions'::regclass,'public.p2p_orders'::regclass,'cryptopilot_registry.bootstrap'::regclass,'cryptopilot_registry.events'::regclass) AND (c.relowner <> 'postgres'::regrole OR pg_has_role('cryptopilot',c.relowner,'MEMBER'))) THEN RAISE EXCEPTION 'Protected table owner mismatch'; END IF;\n IF EXISTS(SELECT 1 FROM pg_class c JOIN pg_depend d ON d.objid=c.oid AND d.classid='pg_class'::regclass AND d.refclassid='pg_class'::regclass WHERE c.relkind='S' AND d.deptype IN ('a','i') AND d.refobjid IN ('public.users'::regclass,'public.portfolios'::regclass,'public.transactions'::regclass,'public.p2p_orders'::regclass,'cryptopilot_registry.bootstrap'::regclass,'cryptopilot_registry.events'::regclass) AND (c.relowner <> 'postgres'::regrole OR has_sequence_privilege('cryptopilot',c.oid,'USAGE,SELECT,UPDATE'))) THEN RAISE EXCEPTION 'Protected sequence privileges remain'; END IF;\nEND $$;\nSELECT 'PROTECTED TABLE AND SEQUENCE ACL: OK';\nSELECT 'DATABASE AND SCHEMA OWNER GATE: OK';\n"
WORKER_SQL = "BEGIN;\nSET LOCAL statement_timeout='45s';\nSET LOCAL lock_timeout='5s';\nDO $$ BEGIN\n IF current_database() <> '__EXPECTED_DATABASE__' THEN RAISE EXCEPTION 'Isolated database required'; END IF;\n IF EXISTS(SELECT 1 FROM public.market_prices WHERE symbol='cp71testusdt') OR EXISTS(SELECT 1 FROM public.market_candles WHERE symbol='cp71testusdt') OR EXISTS(SELECT 1 FROM public.market_history WHERE symbol='cp71testusdt') THEN RAISE EXCEPTION 'Fixture collision'; END IF;\nEND $$;\nSET SESSION AUTHORIZATION cryptopilot;\nSET LOCAL search_path=public,pg_catalog;\nDO $$ BEGIN\n IF current_user<>'cryptopilot' OR session_user<>'cryptopilot' OR NOT has_database_privilege(current_user,current_database(),'CREATE') OR NOT has_database_privilege(current_user,current_database(),'TEMP') OR NOT has_schema_privilege(current_user,'public','CREATE') THEN RAISE EXCEPTION 'Role gate failed'; END IF;\nEND $$;\nINSERT INTO market_prices(exchange, symbol, price, observed_at)\nVALUES ('HTX', 'cp71testusdt', 123.45, now())\nON CONFLICT (exchange, symbol) DO UPDATE\nSET price=EXCLUDED.price, observed_at=EXCLUDED.observed_at\nWHERE market_prices.observed_at <= EXCLUDED.observed_at;\nINSERT INTO market_prices(exchange, symbol, price, observed_at)\nVALUES ('HTX', 'cp71testusdt', 125.50, now())\nON CONFLICT (exchange, symbol) DO UPDATE\nSET price=EXCLUDED.price, observed_at=EXCLUDED.observed_at\nWHERE market_prices.observed_at <= EXCLUDED.observed_at;\nDO $$ BEGIN IF NOT EXISTS(SELECT 1 FROM market_prices WHERE exchange='HTX' AND symbol='cp71testusdt' AND price=125.50) THEN RAISE EXCEPTION 'Market upsert failed'; END IF; END $$;\nSELECT 'MARKET WORKER SQL: OK';\nINSERT INTO fx_rates(source,pair,rate_date,effective_date,rate)\n                VALUES ('CBR','USD/RUB',current_date,current_date,90.12)\n                ON CONFLICT (source,pair,rate_date) DO UPDATE\n                SET effective_date=EXCLUDED.effective_date,\n                    rate=EXCLUDED.rate,checked_at=now();\nINSERT INTO fx_rates(source,pair,rate_date,effective_date,rate)\n                VALUES ('CBR','USD/RUB',current_date,current_date,90.34)\n                ON CONFLICT (source,pair,rate_date) DO UPDATE\n                SET effective_date=EXCLUDED.effective_date,\n                    rate=EXCLUDED.rate,checked_at=now();\nDO $$ BEGIN IF NOT EXISTS(SELECT 1 FROM fx_rates WHERE source='CBR' AND pair='USD/RUB' AND rate_date=current_date AND rate=90.34) THEN RAISE EXCEPTION 'FX upsert failed'; END IF; END $$;\nSELECT 'FX WORKER SQL: OK';\nINSERT INTO market_candles(exchange,symbol,interval_minutes,opened_at,closed_at,close_price)\nVALUES ('HTX','cp71testusdt',15,date_bin(interval '15 minutes',now(),timestamptz '2000-01-01')-interval '15 minutes',(date_bin(interval '15 minutes',now(),timestamptz '2000-01-01')-interval '15 minutes')+interval '15 minutes',124.5)\nON CONFLICT (exchange,symbol,interval_minutes,opened_at) DO NOTHING;\nINSERT INTO market_candles(exchange,symbol,interval_minutes,opened_at,closed_at,close_price)\nVALUES ('HTX','cp71testusdt',15,date_bin(interval '15 minutes',now(),timestamptz '2000-01-01')-interval '15 minutes',(date_bin(interval '15 minutes',now(),timestamptz '2000-01-01')-interval '15 minutes')+interval '15 minutes',999)\nON CONFLICT (exchange,symbol,interval_minutes,opened_at) DO NOTHING;\nINSERT INTO market_candles(exchange,symbol,interval_minutes,opened_at,closed_at,close_price)\nVALUES ('HTX','cp71testusdt',15,(date_bin(interval '15 minutes',now(),timestamptz '2000-01-01')-interval '15 minutes')-interval '31 days',((date_bin(interval '15 minutes',now(),timestamptz '2000-01-01')-interval '15 minutes')-interval '31 days')+interval '15 minutes',100)\nON CONFLICT (exchange,symbol,interval_minutes,opened_at) DO NOTHING;\nSELECT m.symbol,\n                       max(c.closed_at) FILTER (WHERE c.interval_minutes=15),\n                       max(c.closed_at) FILTER (WHERE c.interval_minutes=30)\n                FROM market_prices m\n                LEFT JOIN market_candles c ON c.exchange=m.exchange AND c.symbol=m.symbol\n                WHERE m.exchange='HTX' AND m.symbol=ANY(ARRAY['cp71testusdt']::text[])\n                  AND m.observed_at BETWEEN now()-interval '60 seconds'\n                                        AND now()+interval '5 seconds'\n                GROUP BY m.symbol;\nDELETE FROM market_candles WHERE closed_at < now() - interval '30 days';\nDO $$ BEGIN\n IF (SELECT count(*) FROM market_candles WHERE symbol='cp71testusdt')<>1 OR NOT EXISTS(SELECT 1 FROM market_candles WHERE symbol='cp71testusdt' AND close_price=124.5) THEN RAISE EXCEPTION 'Candle import or retention failed'; END IF;\nEND $$;\nSELECT 'BACKFILL SQL: OK';\nSET LOCAL statement_timeout = '30s';\n\nWITH inserted AS (\n    INSERT INTO market_history(exchange,symbol,bucket_at,observed_at,price)\n    SELECT exchange,symbol,\n           date_bin(interval '15 minutes',observed_at,timestamptz '2000-01-01 00:00:00+00'),\n           observed_at,price\n    FROM market_prices\n    WHERE exchange='HTX'\n      AND symbol ~ '^[a-z0-9]{1,40}usdt$'\n      AND price > 0\n      AND observed_at >= now() - interval '60 seconds'\n      AND observed_at <= now() + interval '5 seconds'\n    ON CONFLICT (exchange,symbol,bucket_at) DO NOTHING\n    RETURNING 1\n)\nSELECT count(*) AS inserted_points FROM inserted;\n\nDELETE FROM market_history WHERE bucket_at < now() - interval '30 days';\nDO $$ BEGIN IF NOT EXISTS(SELECT 1 FROM market_history WHERE symbol='cp71testusdt' AND price=125.50) THEN RAISE EXCEPTION 'History snapshot failed'; END IF; END $$;\nSELECT 'HISTORY SNAPSHOT SQL: OK';\nSELECT revision,payload IS NOT NULL FROM owner_state WHERE id=1;\nSELECT asset FROM opening_balances WHERE exchange='HTX';\nUPDATE owner_state SET payload=(SELECT payload FROM owner_state WHERE id=1), revision=revision+1,\n                           updated_at=now() WHERE id=1 AND revision=(SELECT revision FROM owner_state WHERE id=1) RETURNING revision;\nSELECT 'HTX SYNC STATE SQL: OK';\nROLLBACK;\nDO $$ BEGIN\n IF current_user<>'postgres' OR EXISTS(SELECT 1 FROM public.market_prices WHERE symbol='cp71testusdt') OR EXISTS(SELECT 1 FROM public.market_candles WHERE symbol='cp71testusdt') OR EXISTS(SELECT 1 FROM public.market_history WHERE symbol='cp71testusdt') THEN RAISE EXCEPTION 'Rollback verification failed'; END IF;\nEND $$;\nSELECT 'WORKER FIXTURE ROLLBACK: OK';\n"
API_CHILD = "\nimport asyncio\nimport copy\nimport hashlib\nimport json\nimport os\nimport re\nimport sys\nimport uuid\nfrom datetime import datetime, timezone\nfrom decimal import Decimal\nfrom pathlib import Path\nimport psycopg\n\nname, parent_net, parent_mnt, cluster_dir, port = sys.argv[1:]\nif name!=\"cryptopilot_db\" or port!=\"55471\" or not re.fullmatch(r\"/var/tmp/cp71-disaster-[A-Za-z0-9_]+\",cluster_dir):\n    raise RuntimeError(\"Bad isolated cluster parameters\")\nif os.readlink(\"/proc/self/ns/net\")==parent_net or os.readlink(\"/proc/self/ns/mnt\")==parent_mnt:\n    raise RuntimeError(\"Network or mount isolation missing\")\nbase=Path(cluster_dir)\nmask=base/\"api-mask\"\nif not all(os.path.samestat(mask.stat(),Path(p).stat()) for p in (\"/var/run/postgresql\",\"/etc/cryptopilot\")):\n    raise RuntimeError(\"Production socket or configuration mask missing\")\nif os.geteuid()==0 or Path(\"/etc/cryptopilot/proxy-token\").exists():\n    raise RuntimeError(\"Unsafe API execution identity\")\nprint(\"API NETWORK / MOUNT / PRODUCTION PATH ISOLATION: OK\",flush=True)\nroot=base/\"api-source\"\nexpected = {\n    \"main.py\":\"ec93478e9853ac5c593cb99eb95bbf7040102664\",\n    \"state_api.py\":\"cb986b004d94a3b9df9627d2b1477d8a23af934c\",\n    \"planning_api.py\":\"b4bb9c29df6e068e1de2db0060e77263944d42db\",\n    \"htx_private.py\":\"d83b242ad1d40834a28959d1f38e1433a496e2cc\",\n    \"htx_valuation.py\":\"b6fb66cb6d68da45eba6f0de80710342ed8aed58\",\n    \"htx_candles.py\":\"1bd20b37e13b15d9e8cb3f61dfb1a65f95294cf0\",\n}\nfor fn, sha in expected.items():\n    b=(root/fn).read_bytes()\n    if hashlib.sha1((\"blob \"+str(len(b))).encode()+bytes([0])+b).hexdigest()!=sha:\n        raise RuntimeError(\"API source mismatch: \"+fn)\nprint(\"API SOURCE HASHES: 6 / 6\",flush=True)\noriginal_dsn=\"dbname=cryptopilot_db user=cryptopilot host=/var/run/postgresql connect_timeout=3\"\ntest_dsn=\"dbname=\"+name+\" user=cryptopilot host=\"+str(base/\"socket\")+\" port=\"+port+\" connect_timeout=3\"\nconnect=psycopg.connect\ndef guarded_connect(dsn=\"\", *args, **kwargs):\n    if dsn!=original_dsn or args or set(kwargs)-{\"row_factory\"}:\n        raise RuntimeError(\"Unexpected database connection blocked\")\n    c=connect(test_dsn, **kwargs)\n    try:\n        # Use a tuple cursor regardless of the caller's row_factory.\n        from psycopg.rows import tuple_row\n        with c.cursor(row_factory=tuple_row) as cur:\n            cur.execute(\"SELECT current_database(),session_user,current_user,current_setting('port'),inet_server_addr() IS NULL,has_database_privilege(current_user,current_database(),'CREATE'),has_database_privilege(current_user,current_database(),'TEMP'),has_schema_privilege(current_user,'public','CREATE')\")\n            if cur.fetchone()!=(name,\"cryptopilot\",\"cryptopilot\",port,True,True,True,True):\n                raise RuntimeError(\"Database identity or ACL mismatch\")\n        c.rollback()\n        return c\n    except BaseException:\n        c.close()\n        raise\npsycopg.connect=guarded_connect\nsys.path.insert(0,str(root))\nimport state_api\nimport main\nimport planning_api\nimport htx_private\nimport htx_valuation\nimport htx_candles\nfor mod in (state_api,main,planning_api,htx_private,htx_valuation,htx_candles):\n    if Path(mod.__file__).resolve()!=root/mod.__name__.replace(\".\",\"/\").__add__(\".py\"):\n        raise RuntimeError(\"Unexpected module origin\")\ntoken=\"cp71-isolated-test-token-not-production-\"+uuid.uuid4().hex\nclass SyntheticToken:\n    def read_text(self):\n        return token\nstate_api.TOKEN=SyntheticToken()\ndef no_external(*a,**kw):\n    raise RuntimeError(\"External HTX path forbidden in this test\")\nmain.spot_balances=no_external\nmain.official_htx_valuation=no_external\nmain.htx_candle_snapshot=no_external\nhtx_private.private_get=no_external\nhtx_valuation.read_currency=no_external\nhtx_candles.urlopen=no_external\nhtx_private.KEY_FILE=root/\"no-credentials.json\"\nhtx_valuation.KEY_FILE=root/\"no-credentials.json\"\nmain._REVIEW_PATH=root/\"no-live-review.json\"\norigin=state_api.ORIGIN\nasync def request(method,path,body=None,query=\"\",auth=True,site=origin):\n    data=b\"\" if body is None else json.dumps(body).encode()\n    headers=[(b\"host\",b\"isolated.test\"),(b\"content-type\",b\"application/json\"),(b\"origin\",site.encode())]\n    if auth: headers.append((b\"x-cryptopilot-proxy\",token.encode()))\n    scope={\"type\":\"http\",\"asgi\":{\"version\":\"3.0\",\"spec_version\":\"2.3\"},\"http_version\":\"1.1\",\n           \"method\":method,\"scheme\":\"https\",\"path\":path,\"raw_path\":path.encode(),\"query_string\":query.encode(),\n           \"root_path\":\"\",\"headers\":headers,\"client\":(\"127.0.0.1\",12345),\"server\":(\"isolated.test\",443)}\n    sent=False\n    output=[]\n    async def receive():\n        nonlocal sent\n        if not sent:\n            sent=True\n            return {\"type\":\"http.request\",\"body\":data,\"more_body\":False}\n        return {\"type\":\"http.disconnect\"}\n    async def send(message):\n        output.append(message)\n    await main.app(scope,receive,send)\n    start=[x for x in output if x[\"type\"]==\"http.response.start\"]\n    if len(start)!=1: raise RuntimeError(\"Invalid ASGI response\")\n    raw=b\"\".join(x.get(\"body\",b\"\") for x in output if x[\"type\"]==\"http.response.body\")\n    return start[0][\"status\"],json.loads(raw)\ndef check(label,method,path,code=200,**kw):\n    status,result=asyncio.run(request(method,path,**kw))\n    if status!=code:\n        raise RuntimeError(label+\" unexpected HTTP status \"+str(status))\n    print(label+\": OK\",flush=True)\n    return result\ndef require(condition,label):\n    if not condition: raise RuntimeError(label)\nh=check(\"API HEALTH\",\"GET\",\"/health\")\nrequire(h=={\"status\":\"ok\",\"database\":name,\"user\":\"cryptopilot\"},\"Wrong API database\")\ncheck(\"AUTH REJECTION\",\"GET\",\"/state\",403,auth=False)\nold=check(\"STATE GET\",\"GET\",\"/state\")\nrev=old[\"revision\"]\nrequire(rev==165 and len(old[\"state\"][\"tx\"])==5,\"Wrong recovered portfolio revision or count\")\ncanonical=state_api.State.model_validate(old[\"state\"]).model_dump(mode=\"json\")\nrequire(canonical==old[\"state\"],\"Existing state requires normalization review\")\nprint(\"RECOVERED FIVE TRANSACTIONS: OK\",flush=True)\ntargets=canonical[\"targets\"]\nplan_assets=sorted(a for a,w in targets.items() if a not in (\"USDT\",\"RUB\") and Decimal(w)>0)\nrequire(bool(plan_assets),\"No positive noncash target for synthetic plan\")\nplan_asset=plan_assets[0]\ntx={\"id\":\"cp71-\"+uuid.uuid4().hex,\"type\":\"buy\",\"exchange\":\"HTX\",\"asset\":\"BTC\",\n    \"date\":datetime.now(timezone.utc).isoformat(),\"qty\":\"0.0002\",\"amount\":\"10\",\"fee\":\"0\",\"feeCoin\":\"BTC\",\"fx\":None,\"note\":\"isolated synthetic fixture\"}\nstate=copy.deepcopy(canonical)\nstate[\"tx\"].append(tx)\nbody={\"revision\":rev,\"state\":state}\ncheck(\"WRITE ORIGIN REJECTION\",\"PUT\",\"/state\",403,body=body,site=\"https://invalid.test\")\ndup=copy.deepcopy(body)\ndup[\"state\"][\"tx\"].append(copy.deepcopy(tx))\ncheck(\"DUPLICATE TRANSACTION REJECTION\",\"PUT\",\"/state\",422,body=dup)\nrequire(check(\"REJECTED WRITES PRESERVE STATE\",\"GET\",\"/state\")==old,\"Rejected write changed state\")\nsaved=check(\"STATE PUT\",\"PUT\",\"/state\",body=body)\nrequire(saved[\"revision\"]==rev+1,\"Revision did not advance\")\ncheck(\"STALE REVISION REJECTION\",\"PUT\",\"/state\",409,body=body)\npersisted=check(\"STATE PERSISTENCE\",\"GET\",\"/state\")\nrequire(persisted==saved and persisted[\"state\"]==state and persisted[\"revision\"]==166,\n        \"Stored state differs\")\nrequire(persisted[\"state\"][\"tx\"][:5]==old[\"state\"][\"tx\"] and len(persisted[\"state\"][\"tx\"])==6,\n        \"Prior financial records changed\")\nprint(\"ALL SIX TRANSACTIONS / ORIGINAL FIVE PRESERVED: OK\",flush=True)\nfor label,q,key in ((\"MARKET API\",\"\",\"quotes\"),(\"HISTORY API\",\"history_asset=BTC&days=1\",\"points\"),\n                    (\"OPENING BALANCES API\",\"openings=true\",\"opening_balances\")):\n    result=check(label,\"GET\",\"/market\",query=q)\n    require(key in result,label+\" response shape\")\ncheck(\"PLANS LIST\",\"GET\",\"/plans\")\nstamp=datetime.now(timezone.utc).isoformat()\npid=str(uuid.uuid4())\nplan={\"plan_id\":pid,\"source_revision\":rev+1,\"balance_observed_at\":stamp,\"rules_observed_at\":stamp,\n      \"funding_currency\":\"USDT\",\"funding_amount\":\"10\",\"funding_rate\":None,\"funding_rate_source\":\"not_applicable\",\n      \"fee_percent\":\"0.2\",\"additional_minimum_usdt\":\"0\",\"targets\":targets,\n      \"purchases\":[{\"asset\":plan_asset,\"amount_usdt\":\"9\",\"price_usdt\":\"50000\",\"min_usdt\":\"1\",\"max_usdt\":\"100\",\n                    \"value_precision\":2,\"amount_precision\":8}]}\np=check(\"PLAN CREATE\",\"POST\",\"/plans\",body=plan)\nrequire(p[\"plan_id\"]==pid,\"Wrong plan\")\np2=check(\"PLAN IDEMPOTENCY\",\"POST\",\"/plans\",body=plan)\nrequire(p==p2,\"Plan retry differed\")\nchanged=copy.deepcopy(plan);changed[\"funding_amount\"]=\"11\"\ncheck(\"PLAN ID CONFLICT\",\"POST\",\"/plans\",409,body=changed)\nstale=copy.deepcopy(plan);stale[\"plan_id\"]=str(uuid.uuid4());stale[\"source_revision\"]=rev\ncheck(\"PLAN STALE REVISION\",\"POST\",\"/plans\",409,body=stale)\nurl=\"/plans/\"+pid\ndetails=check(\"PLAN DETAILS\",\"GET\",url,query=\"execution=true&candidates=true&lifecycle=true&completion=true&archive=true\")\nrequire(details[\"plan_id\"]==pid,\"Wrong plan details\")\ncheck(\"PREMATURE COMPLETION REJECTED\",\"POST\",url,409,body={\"action\":\"complete\",\"confirm\":True})\ncheck(\"PREMATURE ARCHIVE REJECTED\",\"POST\",url,409,body={\"action\":\"archive\",\"confirm\":True})\ncancel={\"action\":\"cancel\",\"reason\":\"isolated test\",\"confirm\":True}\nr=check(\"PLAN CANCEL\",\"POST\",url,body=cancel)\nrequire(r[\"result\"]==\"CANCELLED\",\"Cancel result\")\nr=check(\"PLAN CANCEL RETRY\",\"POST\",url,body=cancel)\nrequire(r[\"result\"]==\"ALREADY_CANCELLED\",\"Cancel retry result\")\narchive={\"action\":\"archive\",\"confirm\":True}\nr=check(\"PLAN ARCHIVE\",\"POST\",url,body=archive)\nrequire(r[\"result\"]==\"ARCHIVED\",\"Archive result\")\nr=check(\"PLAN ARCHIVE RETRY\",\"POST\",url,body=archive)\nrequire(r[\"result\"]==\"ALREADY_ARCHIVED\",\"Archive retry result\")\ndetails=check(\"ARCHIVED PLAN READ\",\"GET\",url,query=\"lifecycle=true&archive=true\")\nrequire(details[\"lifecycle\"][\"status\"]==\"ARCHIVED\",\"Archive lifecycle\")\nrequire(check(\"PLANNING DOES NOT MODIFY STATE\",\"GET\",\"/state\")==saved,\"Plan modified state\")\nprint(\"ISOLATED ASGI API CHECKS: COMPLETE\",flush=True)\n"
DB = "cryptopilot_db"
PORT = "55471"
FILES = {"cryptopilot_db.dump", "globals-no-passwords.sql", "database-create-schema.sql"}
MEMBERS = FILES | {"SHA256SUMS", "recovery-report.json"}
ENV = {"PATH":"/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL":"C", "PGCONNECT_TIMEOUT":"5"}

def require(ok, label):
    if not ok:
        raise RuntimeError(label)

def say(label):
    print(label, flush=True)

def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024), b""):
            h.update(chunk)
    return h.hexdigest()

def verify_manifest(folder, names):
    actual = {}
    for line in (folder/"SHA256SUMS").read_text(encoding="ascii").splitlines():
        m = re.fullmatch(r"([0-9a-f]{64}) [ *]([A-Za-z0-9_.-]+)",line)
        require(m is not None, "Invalid manifest line")
        h, name = m.groups()
        require(name in names and name not in actual, "Unexpected manifest entry")
        p = folder/name
        require(p.is_file() and not p.is_symlink() and digest(p)==h, "Backup checksum mismatch")
        actual[name] = h
    require(set(actual)==names, "Incomplete manifest")
    return actual

def normalize_globals(data):
    lines=[]
    for line in data.decode("utf-8").splitlines():
        x=line.strip()
        if not x or x.startswith("--") or re.fullmatch(r"\\(?:un)?restrict [A-Za-z0-9]+",x):
            continue
        lines.append(x)
    return sorted(lines)

def database_metadata(data):
    lines=[]
    for line in data.decode("utf-8").splitlines():
        x=line.strip()
        if re.match(r"^(?:CREATE DATABASE |ALTER DATABASE |COMMENT ON DATABASE |SECURITY LABEL .* ON DATABASE )",x) or re.match(r"^(?:GRANT|REVOKE) .* ON DATABASE ",x) or re.match(r"^ALTER ROLE .* IN DATABASE ",x):
            lines.append(x)
    require(any(re.match(r'^CREATE DATABASE "?cryptopilot_db"? ',x) for x in lines),
            "Database creation metadata missing")
    return sorted(lines)

def logical_hash(stream):
    h=hashlib.sha256()
    in_copy=False
    for line in stream:
        if not in_copy and re.fullmatch(rb"\\(?:un)?restrict [A-Za-z0-9]+\r?\n",line):
            continue
        h.update(line)
        if not in_copy and line.startswith(b"COPY ") and line.rstrip().endswith(b" FROM stdin;"):
            in_copy=True
        elif in_copy and line.rstrip(b"\r\n")==b"\\.":
            in_copy=False
    require(not in_copy,"Incomplete COPY data")
    return h.hexdigest()

def sort_space_guard(folder, row_count):
    # Input spool, external-sort runs and output may coexist.
    # Preserve 1 GiB of free space for the host, with a conservative
    # allowance for the sort's additional scratch files.
    size = 65 * row_count
    require(shutil.disk_usage(folder).free >= 1024**3 + 3*size,
            "Insufficient free disk space for safe data comparison")

def sorted_row_digest(rows, row_count, folder, sort_memory):
    sort_space_guard(folder, row_count)
    rows.flush()
    require(os.fstat(rows.fileno()).st_size == 65*row_count,
            "Incomplete row hash spool")
    rows.seek(0)
    with tempfile.TemporaryFile(dir=folder) as sorted_rows:
        subprocess.run(["sort","--buffer-size="+sort_memory,"--parallel=1",
                        "--temporary-directory="+str(folder)],
                       stdin=rows,stdout=sorted_rows,stderr=subprocess.PIPE,
                       cwd="/",env=ENV,check=True,timeout=900)
        require(os.fstat(sorted_rows.fileno()).st_size == 65*row_count,
                "Incomplete sorted row hashes")
        sorted_rows.seek(0)
        h=hashlib.sha256()
        for block in iter(lambda:sorted_rows.read(1024*1024),b""):
            h.update(block)
        return h.hexdigest()

def data_manifest(stream, workdir=None, sort_memory="16M"):
    """Exact COPY row multiset comparison via external sorting of SHA256.
    Each duplicate contributes a separate digest. Only one table's fixed-size
    row hashes are spooled at a time; no row-count limit or in-memory row list.
    Unknown data-bearing statements are a hard stop.
    """
    tables, sequences, orders = {}, {}, {}
    header = None
    row_count = 0
    order = None
    setup = re.compile(rb"SET (?:statement_timeout|lock_timeout|idle_in_transaction_session_timeout|transaction_timeout|client_encoding|standard_conforming_strings|check_function_bodies|xmloption|client_min_messages|row_security|default_table_access_method|default_tablespace|escape_string_warning|DateStyle|IntervalStyle|extra_float_digits|TimeZone) = [^;\r\n]+;")
    seq = re.compile(rb"SELECT pg_catalog\.setval\(('(?:[^']|'')+'), (-?[0-9]+), (true|false)\);")
    with tempfile.TemporaryDirectory(prefix="cp71-sort-",dir=workdir) as folder:
        with tempfile.TemporaryFile(dir=folder) as rows:
            for raw in stream:
                if header is not None:
                    if raw == b"\\.\n":
                        require(header not in tables, "Repeated COPY target")
                        digest_value=sorted_row_digest(rows,row_count,folder,sort_memory)
                        tables[header]=(row_count,digest_value)
                        orders[header]=order.hexdigest()
                        header=None
                        rows.seek(0)
                        rows.truncate(0)
                        row_count=0
                        continue
                    require(raw.endswith(b"\n"), "Incomplete COPY row")
                    if row_count % 4096 == 0:
                        sort_space_guard(folder,row_count+4096)
                    h=hashlib.sha256(raw).digest()
                    rows.write(h.hex().encode("ascii")+b"\n")
                    order.update(h)
                    row_count+=1
                    continue
                x=raw.rstrip(b"\r\n")
                if not x or x.startswith(b"--") or re.fullmatch(rb"\\(?:un)?restrict [A-Za-z0-9]+",x):
                    continue
                if setup.fullmatch(x) or x==b"SELECT pg_catalog.set_config('search_path', '', false);":
                    continue
                if x.startswith(b"COPY ") and x.endswith(b" FROM stdin;"):
                    require(x not in tables, "Repeated COPY target")
                    header=x
                    order=hashlib.sha256()
                    sort_space_guard(folder,0)
                    continue
                m=seq.fullmatch(x)
                if m:
                    require(m[1] not in sequences, "Repeated sequence state")
                    sequences[m[1]]=(int(m[2]),m[3])
                    continue
                raise RuntimeError("Unsupported data dump statement; manual review required")
            require(header is None,"Unterminated COPY block")
    require(bool(tables),"No COPY tables in data dump")
    return tables,sequences,orders

def data_compare(a,b):
    at,asq,ao=a
    bt,bsq,bo=b
    bad_tables=sum(at.get(k)!=bt.get(k) for k in at.keys()|bt.keys())
    bad_seq=sum(asq.get(k)!=bsq.get(k) for k in asq.keys()|bsq.keys())
    reordered=sum(ao[k]!=bo[k] for k in at.keys()&bt.keys() if at[k]==bt[k])
    return bad_tables,bad_seq,reordered

def comparison_selftest():
    h=b"COPY public.test (a, b) FROM stdin;\n"
    q=b"SELECT pg_catalog.setval('public.test_id_seq', 7, true);\n"
    def sample(rows,tail=q):
        return data_manifest(io.BytesIO(b"-- header\nSET row_security = off;\n"+h+rows+b"\\.\n"+tail))
    a=sample(b"1\tA\n2\tB\n2\tB\n")
    require(data_compare(a,sample(b"2\tB\n1\tA\n2\tB\n"))==(0,0,1),"Row order self-test failed")
    require(data_compare(a,sample(b"1\tA\n2\tB\n"))[0]==1,"Missing duplicate self-test failed")
    require(data_compare(a,sample(b"1\tX\n2\tB\n2\tB\n"))[0]==1,"Changed row self-test failed")
    require(data_compare(a,sample(b"1\tA\n2\tB\n2\tB\n",q.replace(b", 7,",b", 8,")))[1]==1,"Sequence value self-test failed")
    require(data_compare(a,sample(b"1\tA\n2\tB\n2\tB\n",q.replace(b"true",b"false")))[1]==1,"Sequence is_called self-test failed")
    for bad in (b"INSERT INTO public.test VALUES (1);\n",b"SELECT pg_catalog.lo_create(1);\n",h+b"1\n"):
        try:
            data_manifest(io.BytesIO(bad))
        except RuntimeError:
            pass
        else:
            raise RuntimeError("Unsupported statement self-test failed")
    # Force many sort runs with a tiny buffer, and verify order independence
    # and multiplicity through the same external-sort implementation.
    large=[str(i%4096).encode()+b"\tvalue\n" for i in range(32768)]
    def spill(values):
        return data_manifest(io.BytesIO(h+b"".join(values)+b"\\.\n"+q),sort_memory="64K")
    aa=spill(large)
    require(data_compare(aa,spill(reversed(large)))==(0,0,1),
            "External sort order self-test failed")
    require(data_compare(aa,spill(large[:-1]))[0]==1,
            "External sort multiplicity self-test failed")
    say("DATA COMPARISON SELF-TEST: 10 / 10 OK")

def main():
    os.umask(0o077)
    comparison_selftest()
    compile(API_CHILD,"<isolated-api-child>","exec")
    say("API CHILD PYTHON SYNTAX: OK")
    if sys.argv[1:]==["--self-test"]:
        return
    require(not sys.argv[1:],"Unexpected argument")
    require(os.geteuid()==0,"Run as root")
    os.umask(0o077)
    require(shutil.which("sort",path=ENV["PATH"]) is not None,"GNU sort unavailable")
    require(SOURCE.is_dir() and not SOURCE.is_symlink(),"Backup directory missing")
    verify_manifest(SOURCE,{"cryptopilot-backup.tar.gpg","PLAINTEXT.sha256"})
    say("ENCRYPTED PACKAGE SHA256: OK")
    encrypted=SOURCE/"cryptopilot-backup.tar.gpg"
    need=2*1024**3+20*encrypted.stat().st_size
    require(min(shutil.disk_usage("/root").free,shutil.disk_usage("/var/tmp").free)>=need,
            "Insufficient disk space for separate cluster")
    report_dir=pathlib.Path(tempfile.mkdtemp(prefix="cryptopilot-down-api-report-",dir="/root"))
    say("PRIVATE REPORT DIRECTORY: "+str(report_dir))
    cluster=None
    data=None
    binpath=None
    completed=False
    historical_hash_match=False
    historical_clone_checked=False
    historical_clone_match=False
    data_checks=[]
    archive_data_match=False
    cleanup_ok=True
    rollback_checks={}
    with (report_dir/"private.log").open("ab") as log:
        def run(args, *, check=True, **kwargs):
            return subprocess.run([str(x) for x in args],cwd="/",env=ENV,
                stderr=log,check=check,timeout=900,**kwargs)
        def as_pg(args,**kwargs):
            return run(["runuser","-u","postgres","--",*args],**kwargs)
        try:
            with tempfile.TemporaryDirectory(prefix="cryptopilot-disaster-plain-",dir="/root") as plain_name, \
                 tempfile.TemporaryDirectory(prefix="cp71-gpg-",dir="/tmp") as gh:
                plain=pathlib.Path(plain_name)
                tar=plain/"backup.tar"
                with warnings.catch_warnings():
                    warnings.simplefilter("error",getpass.GetPassWarning)
                    password=getpass.getpass("Backup decryption password (hidden): ")
                require(bool(password),"Empty password")
                try:
                    with tar.open("xb") as out:
                        run(["gpg","--no-options","--homedir",gh,"--batch",
                             "--pinentry-mode","loopback","--no-symkey-cache",
                             "--passphrase-fd","0","--decrypt",encrypted],
                             input=(password+"\n").encode("utf-8"),stdout=out)
                finally:
                    del password
                    run(["gpgconf","--homedir",gh,"--kill","gpg-agent"],
                        stdout=log,check=False)
                expected=(SOURCE/"PLAINTEXT.sha256").read_text(encoding="ascii").strip()
                require(re.fullmatch(r"[0-9a-f]{64}",expected) and digest(tar)==expected,
                        "Decrypted tar checksum mismatch")
                say("DECRYPTION AND PLAINTEXT SHA256: OK")
                with tarfile.open(tar,mode="r:") as tf:
                    seen=set()
                    for item in tf:
                        require(item.name in MEMBERS and item.name not in seen and item.isfile(),
                                "Unexpected tar member")
                        require(0<item.size<=tar.stat().st_size,"Invalid tar member size")
                        with tf.extractfile(item) as inp, (plain/item.name).open("xb") as out:
                            shutil.copyfileobj(inp,out)
                        seen.add(item.name)
                    require(seen==MEMBERS,"Incomplete tar members")
                tar.unlink()
                manifest=verify_manifest(plain,FILES)
                record=json.loads((plain/"recovery-report.json").read_text())
                require(record["database"]==DB and record["files"]==manifest and
                        record["global_passwords_included"] is False,
                        "Recovery report mismatch")
                for k in ("clone_schema_sha256","clone_data_sha256"):
                    require(re.fullmatch(r"[0-9a-f]{64}",record[k]),"Invalid recovery digest")
                require(record["revision"]==164 and record["transaction_count"]==4,
                        "Unexpected recovery point")
                say("INTERNAL BACKUP MANIFEST: 3 / 3 OK")
                archive=plain/"cryptopilot_db.dump"
                listing=run(["pg_restore","--list",archive],stdout=subprocess.PIPE).stdout.decode()
                server=re.search(r"Dumped from database version:\s*(\d+)",listing)
                client=re.search(r"Dumped by pg_dump version:\s*(\d+)",listing)
                require(server and client and server[1]==client[1],"PostgreSQL major version review required")
                binpath=pathlib.Path("/usr/lib/postgresql")/server[1]/"bin"
                for tool in ("initdb","pg_ctl","psql","pg_restore","pg_dump","pg_dumpall"):
                    require((binpath/tool).is_file(),"Matching PostgreSQL binaries unavailable")
                require(not re.search(r"\b(?:SUBSCRIPTION|FOREIGN TABLE|FOREIGN SERVER)\b",listing),
                        "External database dependencies require review")
                globals_bytes=(plain/"globals-no-passwords.sql").read_bytes()
                require(not re.search(rb"(?im)^\s*CREATE\s+TABLESPACE\b",globals_bytes),
                        "Global custom tablespaces require review")
                # initdb already creates postgres. Replay only the authenticated
                # password-free global metadata; skip its duplicate CREATE ROLE.
                role_line=rb"(?m)^CREATE ROLE postgres;\r?$"
                require(len(re.findall(role_line,globals_bytes))<=1,"Unexpected bootstrap role")
                roles_sql=re.sub(role_line,b"",globals_bytes)
                expected_db=database_metadata((plain/"database-create-schema.sql").read_bytes())
                # New data directory and socket, neither is a live cluster path.
                cluster=pathlib.Path(tempfile.mkdtemp(prefix="cp71-disaster-",dir="/var/tmp"))
                require(cluster.parent==pathlib.Path("/var/tmp") and cluster.name.startswith("cp71-disaster-"),
                        "Invalid isolated cluster directory")
                account=pwd.getpwnam("postgres")
                os.chown(cluster,account.pw_uid,account.pw_gid)
                cluster.chmod(0o700)
                data=cluster/"data"
                sock=cluster/"socket"
                sock.mkdir(mode=0o700)
                os.chown(sock,account.pw_uid,account.pw_gid)
                as_pg([binpath/"initdb","-D",data,"--username=postgres",
                       "--auth-local=peer","--auth-host=scram-sha-256",
                       "--encoding=UTF8","--locale=C.UTF-8"],stdout=log)
                options="-c listen_addresses='' -c unix_socket_directories="+str(sock)+ \
                        " -c unix_socket_permissions=0700 -p "+PORT+ \
                        " -c max_connections=12 -c shared_buffers=32MB -c max_worker_processes=4"
                run(["unshare","--net","--","runuser","-u","postgres","--",
                     binpath/"pg_ctl","-D",data,"-l",cluster/"postgres.log","-o",options,
                     "-w","-t","60","start"],stdout=log)
                pid=int((data/"postmaster.pid").read_text().splitlines()[0])
                require(os.readlink("/proc/"+str(pid)+"/ns/net")!=os.readlink("/proc/self/ns/net"),
                        "Network namespace isolation missing")
                # Every database client uses this explicit private socket and port.
                conn=["-h",str(sock),"-p",PORT,"-U","postgres","-w"]
                def pg(tool,args,**kwargs):
                    return as_pg([binpath/tool,*conn,*args],**kwargs)
                def query(db,sql):
                    return pg("psql",["-X","-qAt","-v","ON_ERROR_STOP=1","-d",db],
                              input=sql.encode(),stdout=subprocess.PIPE).stdout.decode().strip()
                identity=query("postgres","SELECT current_setting('data_directory')||'|'||current_setting('unix_socket_directories')||'|'||current_setting('port')||'|'||current_setting('listen_addresses')||'|'||session_user")
                require(identity==str(data)+"|"+str(sock)+"|"+PORT+"||postgres","Wrong PostgreSQL instance")
                require(query("postgres","SELECT count(*) FROM pg_database WHERE datname='cryptopilot_db'")=="0",
                        "Recovery database already exists in target")
                say("SEPARATE CLUSTER IDENTITY AND NETWORK ISOLATION: OK")
                pg("psql",["-X","-v","ON_ERROR_STOP=1","-d","postgres"],
                   input=roles_sql,stdout=log)
                restored_globals=pg("pg_dumpall",["--globals-only","--no-role-passwords","-l","postgres"],
                                     stdout=subprocess.PIPE).stdout
                require(normalize_globals(globals_bytes)==normalize_globals(restored_globals),
                        "Restored global metadata differs")
                say("GLOBAL ROLES / MEMBERSHIPS / SETTINGS: MATCH")
                with archive.open("rb") as inp:
                    pg("pg_restore",["--create","--exit-on-error","-d","postgres"],stdin=inp,stdout=log)
                require(query(DB,"SELECT current_setting('data_directory')||'|'||current_database()")
                        ==str(data)+"|"+DB,"Wrong restored database")
                require(query(DB,"SELECT to_regnamespace('cryptopilot_registry') IS NULL")=="t",
                        "Unexpected registry in pre-migration archive")
                state=query(DB,"SELECT revision||'|'||jsonb_array_length(payload->'tx') FROM public.owner_state WHERE id=1 AND jsonb_typeof(payload->'tx')='array'")
                require(state==str(record["revision"])+"|"+str(record["transaction_count"]),
                        "Recovered owner_state mismatch")
                say("RECOVERED STATE REVISION: "+str(record["revision"]))
                say("RECOVERED TRANSACTIONS: "+str(record["transaction_count"]))
                with tempfile.TemporaryFile(dir=plain) as tmp:
                    pg("pg_dump",["-Fp","--schema-only","-d",DB],stdout=tmp)
                    tmp.seek(0)
                    require(logical_hash(tmp)==record["clone_schema_sha256"],
                            "LOGICAL SCHEMA / OBJECT OWNER / ACL mismatch")
                say("LOGICAL SCHEMA / OBJECT OWNER / ACL: EXACT MATCH")
                # Use the authenticated original archive as an independent
                # reference for COPY payloads and sequence values.
                with tempfile.TemporaryFile(dir=plain) as tmp:
                    with archive.open("rb") as inp:
                        run([binpath/"pg_restore","--data-only","--file=-"],stdin=inp,stdout=tmp)
                    tmp.seek(0)
                    original=data_manifest(tmp,workdir=plain)
                say("ARCHIVE COPY TABLES: "+str(len(original[0])))
                say("ARCHIVE SEQUENCES: "+str(len(original[1])))
                say("ARCHIVE COPY ROWS: "+str(sum(x[0] for x in original[0].values())))
                say("LARGEST COPY TABLE ROWS: "+str(max(x[0] for x in original[0].values())))
                say("EXTERNAL SORT MEMORY BUFFER: 16 MiB")
                # pg_dump textual timestamps may depend on the session zone.
                # Try only explicit settings of this isolated cluster and UTC,
                # never connect to the production database.
                zones=list(dict.fromkeys(["Etc/UTC","UTC",query(DB,"SHOW TimeZone"),query("postgres","SHOW TimeZone"),"Europe/Moscow"]))
                attempts=zones
                for zone in attempts:
                    if zone is not None:
                        require(re.fullmatch(r"[A-Za-z0-9_+./:-]{1,80}",zone),"Unexpected TimeZone setting")
                    with tempfile.TemporaryFile(dir=plain) as tmp:
                        if zone is None:
                            pg("pg_dump",["-Fp","--data-only","-d",DB],stdout=tmp)
                        else:
                            as_pg(["env","PGOPTIONS=-c TimeZone="+zone,binpath/"pg_dump",*conn,
                                   "-Fp","--data-only","-d",DB],stdout=tmp)
                        tmp.seek(0)
                        exact=logical_hash(tmp)==record["clone_data_sha256"]
                        tmp.seek(0)
                        restored=data_manifest(tmp,workdir=plain)
                    bad_tables,bad_seq,reordered=data_compare(original,restored)
                    data_checks.append({"zone":zone,"table_mismatch":bad_tables,
                        "sequence_mismatch":bad_seq,"row_order_differences":reordered,
                        "historical_hash_match":exact})
                    say("DATA CHECK ["+(zone or "default")+"]: TABLE MISMATCH="+str(bad_tables)+
                        " SEQUENCE MISMATCH="+str(bad_seq)+" ROW ORDER DIFFERENCES="+str(reordered)+
                        " HISTORICAL SHA256="+("MATCH" if exact else "DIFFERS"))
                    if bad_tables:
                        for k in sorted(original[0].keys()|restored[0].keys()):
                            if original[0].get(k)!=restored[0].get(k):
                                before=original[0].get(k,(None,None))[0]
                                after=restored[0].get(k,(None,None))[0]
                                say("COPY DIFFERENCE: "+k.decode("utf-8",errors="replace")[:200]+" ROWS="+str(before)+"/"+str(after))
                    if not bad_tables and not bad_seq:
                        archive_data_match=True
                        historical_hash_match=exact
                        break
                require(archive_data_match,"Archive data or sequence comparison failed")
                say("ARCHIVE COPY CONTENT / DUPLICATES / SEQUENCE STATES: EXACT MATCH")
                say("HISTORICAL TEXT SHA256: "+("EXACT MATCH" if historical_hash_match else "DIFFERS; REVIEW REQUIRED"))
                # Compare database CREATE/OWNER/ACL/settings SQL from the new dump
                # to the matching metadata saved from the original archive.
                with tempfile.TemporaryFile(dir=plain) as tmp:
                    pg("pg_dump",["-Fc","--schema-only","-d",DB],stdout=tmp)
                    tmp.seek(0)
                    dbmeta=run([binpath/"pg_restore","--schema-only","--create","--file=-"],
                               stdin=tmp,stdout=subprocess.PIPE).stdout
                require(database_metadata(dbmeta)==expected_db,"Database owner / ACL / settings differ")
                say("DATABASE CREATION / OWNER / ACL / SETTINGS: MATCH")
                require(query(DB,"SELECT count(*) FROM pg_roles WHERE rolname='cryptopilot' AND rolcanlogin AND NOT rolsuper")=="1",
                        "Application role attributes mismatch")
                say("APPLICATION ROLE ATTRIBUTES: OK")
                say("ISOLATED DATABASE RECOVERY: OK")
                # Reproduce the historical backup's template0 clone procedure
                # only in this already verified, private, disposable cluster.
                # Preserve the independent --create restore and its ACL checks.
                if not historical_hash_match:
                    clone_name="cp_reg71_hash_review"
                    require(query("postgres","SELECT count(*) FROM pg_database WHERE datname='"+clone_name+"'")=="0",
                            "Historical comparison clone already exists")
                    query("postgres","CREATE DATABASE "+clone_name+" WITH TEMPLATE template0 ALLOW_CONNECTIONS false")
                    query("postgres","REVOKE CONNECT, TEMPORARY ON DATABASE "+clone_name+" FROM PUBLIC")
                    query("postgres","ALTER DATABASE "+clone_name+" ALLOW_CONNECTIONS true")
                    require(query(clone_name,"SELECT current_setting('data_directory')||'|'||current_database()")
                            ==str(data)+"|"+clone_name,"Wrong historical comparison clone")
                    with archive.open("rb") as inp:
                        pg("pg_restore",["--exit-on-error","--single-transaction","-d",clone_name],stdin=inp,stdout=log)
                    with tempfile.TemporaryFile(dir=plain) as tmp:
                        as_pg(["env","PGOPTIONS=-c TimeZone=Etc/UTC",binpath/"pg_dump",*conn,
                               "-Fp","--data-only","-d",clone_name],stdout=tmp)
                        tmp.seek(0)
                        historical_clone_match=logical_hash(tmp)==record["clone_data_sha256"]
                        tmp.seek(0)
                        clone_manifest=data_manifest(tmp,workdir=plain)
                    bad_tables,bad_seq,reordered=data_compare(original,clone_manifest)
                    say("HISTORICAL CLONE DATA CHECK: TABLE MISMATCH="+str(bad_tables)+
                        " SEQUENCE MISMATCH="+str(bad_seq)+" ROW ORDER DIFFERENCES="+str(reordered))
                    data_checks.append({"zone":"Etc/UTC","mode":"template0_without_create",
                        "table_mismatch":bad_tables,"sequence_mismatch":bad_seq,
                        "row_order_differences":reordered,"historical_hash_match":historical_clone_match})
                    require(not bad_tables and not bad_seq,"Historical clone archive comparison failed")
                    historical_clone_checked=True
                    say("HISTORICAL CLONE TEXT SHA256: "+("MATCH" if historical_clone_match else "DIFFERS"))
                    query("postgres","DROP DATABASE "+clone_name)
                    say("HISTORICAL COMPARISON CLONE REMOVED: OK")
                require(historical_hash_match or historical_clone_match,
                        "Historical recovery gate not satisfied")
                require(query(DB,"SELECT current_setting('data_directory')||'|'||current_database()")
                        ==str(data)+"|"+DB,"Wrong rollback rehearsal database")
                def source_fingerprint():
                    return query(DB,"SET TIME ZONE 'UTC'; SELECT revision||'|'||jsonb_array_length(payload->'tx')||'|'||encode(sha256(convert_to((payload->'tx')::text,'UTF8')),'hex')||'|'||encode(sha256(convert_to(to_jsonb(s)::text,'UTF8')),'hex') FROM public.owner_state s WHERE id=1")
                def current_schema():
                    with tempfile.TemporaryFile(dir=plain) as tmp:
                        pg("pg_dump",["-Fp","--schema-only","-d",DB],stdout=tmp)
                        tmp.seek(0)
                        return logical_hash(tmp)
                def current_metadata():
                    with tempfile.TemporaryFile(dir=plain) as tmp:
                        pg("pg_dump",["-Fc","--schema-only","-d",DB],stdout=tmp)
                        tmp.seek(0)
                        return database_metadata(run([binpath/"pg_restore","--schema-only","--create","--file=-"],
                            stdin=tmp,stdout=subprocess.PIPE).stdout)
                def current_data():
                    with tempfile.TemporaryFile(dir=plain) as tmp:
                        as_pg(["env","PGOPTIONS=-c TimeZone=Etc/UTC",binpath/"pg_dump",*conn,
                               "-Fp","--data-only","-d",DB],stdout=tmp)
                        tmp.seek(0)
                        return data_manifest(tmp,workdir=plain)
                # Capture exact pre-migration owners and effective ACLs of
                # only the objects the reviewed forward migration changes.
                acl_sql="""
                WITH objects(kind,name,owner,acl,acl_kind) AS (
                  SELECT 'DATABASE',datname,datdba,datacl,'d'::"char"
                    FROM pg_database WHERE datname=current_database()
                  UNION ALL
                  SELECT 'SCHEMA',nspname,nspowner,nspacl,'n'::"char"
                    FROM pg_namespace WHERE nspname='public'
                  UNION ALL
                  SELECT CASE WHEN c.relkind='S' THEN 'SEQUENCE' ELSE 'TABLE' END,
                    n.nspname||'.'||c.relname,c.relowner,c.relacl,
                    (CASE WHEN c.relkind='S' THEN 's' ELSE 'r' END)::"char"
                    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname='public' AND (
                      (c.relkind='r' AND c.relname IN ('users','portfolios','transactions','p2p_orders'))
                      OR (c.relkind='S' AND EXISTS (
                        SELECT 1 FROM pg_depend d JOIN pg_class t ON t.oid=d.refobjid
                        WHERE d.classid='pg_class'::regclass AND d.objid=c.oid
                          AND d.refclassid='pg_class'::regclass AND d.deptype IN ('a','i')
                          AND t.relnamespace=n.oid AND t.relname IN ('users','portfolios','transactions','p2p_orders')
                      )))
                )
                SELECT jsonb_agg(jsonb_build_object('kind',kind,'name',name,
                  'owner',pg_get_userbyid(owner),'acl',coalesce((
                    SELECT jsonb_agg(jsonb_build_array(pg_get_userbyid(a.grantor),
                      CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END,
                      a.privilege_type,a.is_grantable)
                      ORDER BY a.grantor,a.grantee,a.privilege_type,a.is_grantable)
                    FROM aclexplode(coalesce(acl,acldefault(acl_kind,owner))) a
                  ),'[]'::jsonb)) ORDER BY kind,name)::text FROM objects;
                """
                def object_acl():
                    return json.loads(query(DB,acl_sql))
                old_acl=object_acl()
                require(len(old_acl)==10,"Unexpected baseline ACL object inventory")
                owners={"postgres","cryptopilot"}
                valid_priv={"DATABASE":{"CREATE","CONNECT","TEMPORARY"},"SCHEMA":{"CREATE","USAGE"},
                    "TABLE":{"INSERT","SELECT","UPDATE","DELETE","TRUNCATE","REFERENCES","TRIGGER"},
                    "SEQUENCE":{"USAGE","SELECT","UPDATE"}}
                def restore_acl_sql(snapshot):
                    commands=[]
                    # Table ownership changes also transfer owned sequences.
                    for x in sorted(snapshot,key=lambda a:{"DATABASE":0,"SCHEMA":1,"TABLE":2,"SEQUENCE":3}[a["kind"]]):
                        k,n,o=x["kind"],x["name"],x["owner"]
                        require(k in valid_priv and o in owners and re.fullmatch(r"[a-z_][a-z_0-9]*(?:\.[a-z_][a-z_0-9]*)?",n),"Unexpected baseline ACL identity")
                        require(all(g[0]==o and g[1] in owners|{"PUBLIC"} and g[2] in valid_priv[k]
                                    and isinstance(g[3],bool) for g in x["acl"]),
                                "Non-owner grantor or unexpected ACL principal")
                        commands.append("ALTER "+k+" "+n+" OWNER TO "+o+";")
                        commands.append("REVOKE ALL PRIVILEGES ON "+k+" "+n+" FROM PUBLIC, postgres, cryptopilot;")
                        for grantor,grantee,priv,grantable in x["acl"]:
                            require(not (grantee=="PUBLIC" and grantable),"Invalid public grant option")
                            commands.append("GRANT "+priv+" ON "+k+" "+n+" TO "+grantee+
                                            (" WITH GRANT OPTION" if grantable else "")+";")
                    return "\n".join(commands)
                acl_restore=restore_acl_sql(old_acl)
                require(query(DB,"SELECT has_database_privilege('cryptopilot',current_database(),'CREATE') AND has_database_privilege('cryptopilot',current_database(),'TEMP') AND has_schema_privilege('cryptopilot','public','CREATE')")=="t",
                        "Legacy worker ACL baseline changed")
                say("BASELINE OWNER / ACL INVENTORY: 10 OBJECTS")
                baseline=source_fingerprint()
                require(re.fullmatch(r"\d+\|\d+\|[0-9a-f]{64}\|[0-9a-f]{64}",baseline),
                        "Invalid rollback source fingerprint")
                revision,count,tx_hash,_=baseline.split("|")
                require(int(revision)==record["revision"] and int(count)==record["transaction_count"],
                        "Rollback recovery point changed")
                expected_seq=query(DB,"SELECT pg_get_serial_sequence('public.'||t,'id') FROM unnest(ARRAY['users','portfolios','transactions','p2p_orders']) t").splitlines()
                require(len(expected_seq)==4 and all(re.fullmatch(r"public\.[a-z_0-9]+",v) for v in expected_seq),
                        "Unexpected bootstrap identity sequences")
                allowed_seq={("'"+v+"'").encode() for v in expected_seq}
                # Combine reviewed bootstrap and ownership steps in one transaction.
                core=MIGRATION_BODY.replace("__EXPECTED_DATABASE__",DB).replace("__EXPECTED_REVISION__",revision).replace("__EXPECTED_HASH__",tx_hash)
                role=ROLE_BODY.replace("__EXPECTED_DATABASE__",DB)
                require(not re.search(r"(?m)^(?:BEGIN|COMMIT|ROLLBACK);$",core+"\n"+role),
                        "Unexpected internal transaction boundary")
                migration="BEGIN;\n"+core+"\nALTER DATABASE "+DB+" OWNER TO postgres;\nREVOKE CREATE ON DATABASE "+DB+" FROM PUBLIC, cryptopilot;\n"+role
                log.flush()
                log_offset=(report_dir/"private.log").stat().st_size
                fault=migration+"\nDO $$ BEGIN RAISE EXCEPTION USING ERRCODE='P7101', MESSAGE='CP71 intentional rollback test'; END $$;\nCOMMIT;\n"
                failure=pg("psql",["-X","-qAt","-v","ON_ERROR_STOP=1","-v","VERBOSITY=verbose","-d",DB],
                           input=fault.encode(),stdout=log,check=False)
                log.flush()
                with (report_dir/"private.log").open("rb") as diagnostic:
                    diagnostic.seek(log_offset)
                    message=diagnostic.read()
                require(failure.returncode==3 and b"P7101" in message and b"CP71 intentional rollback test" in message,
                        "Migration did not reach intentional failure")
                say("INJECTED FAILURE AFTER DDL / IMPORT / ACL: OK")
                require(query(DB,"SELECT to_regnamespace('cryptopilot_registry') IS NULL")=="t",
                        "Registry survived transaction abort")
                require(source_fingerprint()==baseline,"Source state changed after transaction abort")
                require(current_schema()==record["clone_schema_sha256"],"Schema or object ACL not rolled back")
                require(current_metadata()==expected_db,"Database owner or ACL not rolled back")
                require(normalize_globals(pg("pg_dumpall",["--globals-only","--no-role-passwords","-l","postgres"],
                        stdout=subprocess.PIPE).stdout)==normalize_globals(globals_bytes),"Global metadata changed")
                after_abort=current_data()
                bad_tables,bad_seq,reordered=data_compare(original,after_abort)
                changed_sequences={k for k in original[1].keys()|after_abort[1].keys()
                                   if original[1].get(k)!=after_abort[1].get(k)}
                require(bad_tables==0 and set(original[1])==set(after_abort[1]),
                        "Unexpected data or sequence inventory change after abort")
                require(changed_sequences<=allowed_seq,"Unrelated sequence changed after abort")
                # PostgreSQL nextval is not transactional. Do not rewind IDs.
                say("ABORT TABLE CONTENT / SOURCE STATE: EXACT MATCH")
                say("ABORT SCHEMA / OBJECT OWNER / DATABASE ACL: EXACT MATCH")
                say("ABORT EXPECTED ID SEQUENCE CHANGES: "+str(bad_seq)+"; NO RESET")
                rollback_checks["atomic_abort"]=True
                rollback_checks["aborted_sequence_changes"]=bad_seq
                output=query(DB,migration+"\nCOMMIT;\n").splitlines()
                for marker in ("ORIGINAL JSON, ORDER, DECIMALS, FX, NOTES: OK",
                    "SOURCE STATE UNCHANGED: OK","FROZEN WRITE GUARDS: OK",
                    "DATABASE AND SCHEMA OWNER GATE: OK"):
                    require(marker in output,"Successful migration marker missing")
                require(source_fingerprint()==baseline,"Committed migration changed source state")
                require(query(DB,"SELECT count(*) FROM cryptopilot_registry.events")==count,
                        "Committed registry journal count mismatch")
                say("ATOMIC MIGRATION RETRY AND COMMIT: OK")
                rollback_checks["atomic_commit"]=True
                registry_expr=("encode(sha256(convert_to(jsonb_build_array("+",".join(
                        "(SELECT jsonb_agg(to_jsonb(t) ORDER BY id) FROM "+table+" t)"
                        for table in ("public.users","public.portfolios","public.transactions","public.p2p_orders",
                                      "cryptopilot_registry.bootstrap","cryptopilot_registry.events"))+
                        ")::text,'UTF8')),'hex')")
                def registry_fingerprint():
                    return query(DB,"SET TIME ZONE 'UTC'; SELECT "+registry_expr)
                frozen=registry_fingerprint()
                require(re.fullmatch(r"[0-9a-f]{64}",frozen),"Invalid frozen registry fingerprint")
                # Refusal gate only. Equality does not authorize full restore.
                def stale_guard(saved,current):
                    return "REVIEW_OTHER_WRITES" if saved==current else "BLOCK_STALE_BACKUP"
                require(stale_guard(baseline,source_fingerprint())=="REVIEW_OTHER_WRITES",
                        "Unexpected initial rollback gate")
                marker="cp71-rollback-rehearsal-only"
                require(query(DB,"SELECT count(*) FROM public.owner_state s CROSS JOIN LATERAL jsonb_array_elements(s.payload->'tx') x WHERE x->>'id'='"+marker+"'")=="0",
                        "Synthetic identity already exists")
                result=query(DB,"BEGIN; SET LOCAL ROLE cryptopilot; "
                    "WITH changed AS (UPDATE public.owner_state SET "
                    "payload=jsonb_set(payload,'{tx}',(payload->'tx')||jsonb_build_array((payload->'tx'->0)||jsonb_build_object('id','"+marker+"'))), "
                    "revision=revision+1, updated_at=clock_timestamp() WHERE id=1 AND revision="+revision+
                    " RETURNING revision) SELECT count(*) FROM changed; COMMIT;")
                require(result=="1","Synthetic post-migration source write failed")
                latest=source_fingerprint()
                parts=latest.split("|")
                require(parts[0]==str(int(revision)+1) and parts[1]==str(int(count)+1) and latest!=baseline,
                        "Post-migration source write not persisted")
                require(query(DB,"SELECT ((payload->'tx'->-1)=((payload->'tx'->0)||jsonb_build_object('id','"+marker+"')))::text FROM public.owner_state WHERE id=1")=="true",
                        "Synthetic record payload mismatch")
                require(registry_fingerprint()==frozen,"Frozen registry changed during legacy write")
                say("POST-COMMIT LEGACY SOURCE WRITE: OK (SYNTHETIC)")
                require(stale_guard(baseline,latest)=="BLOCK_STALE_BACKUP","Stale rollback was not blocked")
                say("STALE BACKUP ROLLBACK: BLOCKED")
                stale=query(DB,"BEGIN; SET LOCAL ROLE cryptopilot; WITH changed AS "
                    "(UPDATE public.owner_state SET revision=revision+1 WHERE id=1 AND revision="+revision+
                    " RETURNING id) SELECT count(*) FROM changed; COMMIT;")
                require(stale=="0" and source_fingerprint()==latest and registry_fingerprint()==frozen,
                        "Stale update altered latest data")
                say("STALE REVISION WRITE: REJECTED")
                say("LATEST SYNTHETIC TRANSACTION / FROZEN REGISTRY: PRESERVED")
                rollback_checks.update({"post_commit_legacy_write":True,"stale_backup_blocked":True,
                    "stale_revision_rejected":True,"latest_source_preserved":True,
                    "committed_structural_down_migration_tested":False})
                # Only reverse the exact frozen bootstrap just produced.
                # Never restore an old whole-database image over newer writes.
                before_down=current_data()
                before_down_schema=current_schema()
                before_down_metadata=current_metadata()
                old_targets={"public.users","public.portfolios","public.transactions","public.p2p_orders"}
                def copy_target(header):
                    return header.decode("ascii").split(" ",2)[1]
                require(all(sum(1 for h,v in original[0].items() if copy_target(h)==name and v[0]==0)==1
                            for name in old_targets),"Original registry not empty")
                latest_row_hash=latest.split("|")[3]
                def down_sql(expected_registry,finish="COMMIT;"):
                    require(re.fullmatch(r"[0-9a-f]{64}",expected_registry),"Bad registry guard")
                    guard="""
                    BEGIN;
                    SET LOCAL lock_timeout='5s';
                    SET LOCAL statement_timeout='60s';
                    SET LOCAL TIME ZONE 'UTC';
                    LOCK TABLE public.owner_state IN SHARE ROW EXCLUSIVE MODE;
                    LOCK TABLE public.users,public.portfolios,public.transactions,public.p2p_orders,
                      cryptopilot_registry.bootstrap,cryptopilot_registry.events IN ACCESS EXCLUSIVE MODE;
                    DO $$ BEGIN
                      IF current_database() <> 'cryptopilot_db' OR
                        NOT EXISTS(SELECT 1 FROM cryptopilot_registry.bootstrap WHERE id=1
                          AND mode='bootstrap_frozen' AND source_revision="""+revision+""" AND source_hash='"""+tx_hash+"""'
                          AND source_count="""+count+""") OR
                        (SELECT """+registry_expr+""") IS DISTINCT FROM '"""+expected_registry+"""' OR
                        (SELECT encode(sha256(convert_to(to_jsonb(s)::text,'UTF8')),'hex') FROM public.owner_state s WHERE id=1)
                          IS DISTINCT FROM '"""+latest_row_hash+"""'
                      THEN RAISE EXCEPTION USING ERRCODE='P7102', MESSAGE='CP71 reverse guard refused'; END IF;
                    END $$;
                    """
                    # No CASCADE: unknown dependent objects must stop rollback.
                    reverse="""
                    DROP TRIGGER cp71_frozen ON public.users;
                    DROP TRIGGER cp71_frozen ON public.portfolios;
                    DROP TRIGGER cp71_frozen ON public.transactions;
                    DROP TRIGGER cp71_frozen ON public.p2p_orders;
                    DROP TABLE cryptopilot_registry.events;
                    DROP TABLE cryptopilot_registry.bootstrap;
                    DROP FUNCTION cryptopilot_registry.freeze_bootstrap();
                    DROP SCHEMA cryptopilot_registry;
                    DELETE FROM public.transactions;
                    DELETE FROM public.p2p_orders;
                    DELETE FROM public.portfolios;
                    DELETE FROM public.users;
                    DROP INDEX public.cp71_transactions_legacy_identity;
                    DROP INDEX public.cp71_p2p_orders_legacy_identity;
                    """
                    columns=("source_kind","source_id","source_revision","source_ordinal","source_record",
                             "source_date","time_status","source_fx","source_note","exchange_account_id","registry_status")
                    for table,extra in (("transactions",()),("p2p_orders",("fee","fee_currency"))):
                        reverse+="ALTER TABLE public."+table+" DROP CONSTRAINT cp71_time_guard, "+", ".join(
                            "DROP COLUMN "+col for col in columns+extra)+", ALTER COLUMN executed_at SET NOT NULL;\n"
                    reverse+=acl_restore+"\n"
                    reverse+="""
                    DO $$ BEGIN
                      IF to_regnamespace('cryptopilot_registry') IS NOT NULL OR
                        EXISTS(SELECT 1 FROM public.users) OR EXISTS(SELECT 1 FROM public.portfolios) OR
                        EXISTS(SELECT 1 FROM public.transactions) OR EXISTS(SELECT 1 FROM public.p2p_orders) OR
                        (SELECT encode(sha256(convert_to(to_jsonb(s)::text,'UTF8')),'hex') FROM public.owner_state s WHERE id=1)
                          IS DISTINCT FROM '"""+latest_row_hash+"""'
                      THEN RAISE EXCEPTION 'Reverse postcondition failed'; END IF;
                    END $$;
                    """
                    return guard+reverse+"\n"+finish+"\n"
                def expect_failure(script,code,label):
                    log.flush()
                    offset=(report_dir/"private.log").stat().st_size
                    result=pg("psql",["-X","-qAt","-v","ON_ERROR_STOP=1","-v","VERBOSITY=verbose","-d",DB],
                        input=script.encode(),stdout=log,check=False)
                    log.flush()
                    with (report_dir/"private.log").open("rb") as diagnostic:
                        diagnostic.seek(offset)
                        error=diagnostic.read()
                    require(result.returncode==3 and code.encode() in error,label)
                    require(source_fingerprint()==latest and registry_fingerprint()==frozen,label+" state changed")
                    require(current_schema()==before_down_schema and current_metadata()==before_down_metadata,
                            label+" schema or ACL changed")
                wrong_hash=("0" if frozen[0]!="0" else "1")+frozen[1:]
                expect_failure(down_sql(wrong_hash),"P7102","Reverse guard test failed")
                say("REVERSE GUARD / WRONG REGISTRY FINGERPRINT: BLOCKED")
                expect_failure(down_sql(frozen,"DO $$ BEGIN RAISE EXCEPTION USING ERRCODE='P7103', MESSAGE='CP71 intentional reverse abort'; END $$;\nCOMMIT;"),
                    "P7103","Reverse injected failure test failed")
                say("REVERSE DDL / ACL INJECTED FAILURE: ATOMIC ABORT OK")
                query(DB,down_sql(frozen))
                require(source_fingerprint()==latest,"Latest source lost during committed reverse")
                require(current_schema()==record["clone_schema_sha256"],"Reversed schema or object ACL differs")
                require(current_metadata()==expected_db and object_acl()==old_acl,
                        "Reversed database metadata or effective ACL differs")
                require(normalize_globals(pg("pg_dumpall",["--globals-only","--no-role-passwords","-l","postgres"],
                        stdout=subprocess.PIPE).stdout)==normalize_globals(globals_bytes),"Global metadata changed")
                after_down=current_data()
                expected_tables={h:v for h,v in before_down[0].items() if copy_target(h) not in old_targets
                                 and not copy_target(h).startswith("cryptopilot_registry.")}
                expected_tables.update({h:v for h,v in original[0].items() if copy_target(h) in old_targets})
                expected_sequences={h:before_down[1][h] for h in original[1]}
                require(after_down[0]==expected_tables and after_down[1]==expected_sequences,
                        "Reversed data or sequence states differ")
                say("COMMITTED STRUCTURAL REVERSE MIGRATION: OK")
                say("ORIGINAL SCHEMA / OBJECT OWNER / ACL / DATABASE METADATA: EXACT MATCH")
                say("ALL NONREGISTRY TABLE CONTENT / LATEST OWNER_STATE: EXACT MATCH")
                say("ORIGINAL SEQUENCE INVENTORY / LATEST SEQUENCE VALUES: PRESERVED")
                say("LATEST STATE REVISION: "+parts[0]+" | TRANSACTIONS: "+parts[1])
                # Replay reviewed worker SQL under the original app role.
                # No service launch, API client, exchange credentials or network calls.
                worker_output=query(DB,WORKER_SQL.replace("__EXPECTED_DATABASE__",DB)).splitlines()
                for marker in ("MARKET WORKER SQL: OK","FX WORKER SQL: OK","BACKFILL SQL: OK",
                    "HISTORY SNAPSHOT SQL: OK","HTX SYNC STATE SQL: OK","WORKER FIXTURE ROLLBACK: OK"):
                    require(marker in worker_output,"Legacy worker SQL marker missing")
                    say(marker)
                require(source_fingerprint()==latest and data_compare(after_down,current_data())[:2]==(0,0),
                        "Legacy worker fixture changed restored data")
                say("WORKER FIXTURE / LATEST SOURCE / ALL TABLES: PRESERVED")
                rollback_checks.update({"reverse_guard_blocked":True,"reverse_atomic_abort":True,
                    "committed_structural_down_migration_tested":True,"original_schema_acl_restored":True,
                    "latest_source_preserved":True,"all_nonregistry_tables_preserved":True,
                    "legacy_worker_sql_tested":True,"legacy_asgi_api_tested":False})
                # Test the original deployed ASGI code, copied and pinned by
                # blob hash. No live service requests, credentials or HTX access.
                expected_sources={
                    "main.py":"ec93478e9853ac5c593cb99eb95bbf7040102664",
                    "state_api.py":"cb986b004d94a3b9df9627d2b1477d8a23af934c",
                    "planning_api.py":"b4bb9c29df6e068e1de2db0060e77263944d42db",
                    "htx_private.py":"d83b242ad1d40834a28959d1f38e1433a496e2cc",
                    "htx_valuation.py":"b6fb66cb6d68da45eba6f0de80710342ed8aed58",
                    "htx_candles.py":"1bd20b37e13b15d9e8cb3f61dfb1a65f95294cf0",
                }
                root=pathlib.Path("/opt/cryptopilot/source/backend")
                api_src=cluster/"api-source"
                api_src.mkdir(mode=0o700)
                for fn,sha in expected_sources.items():
                    src=root/fn
                    require(src.is_file() and not src.is_symlink(),"API source requires review: "+fn)
                    code=src.read_bytes()
                    require(hashlib.sha1(("blob "+str(len(code))).encode()+bytes([0])+code).hexdigest()==sha,
                            "API source mismatch: "+fn)
                    dst=api_src/fn
                    compile(code,fn,"exec")
                    dst.write_bytes(code)
                    dst.chmod(0o400)
                api_src.chmod(0o700)
                # Read only the live process executable path to use its existing
                # dependency environment. Never inherit its environment or token.
                pid_text=run(["systemctl","show","cryptopilot-api.service","-p","MainPID","--value"],
                             stdout=subprocess.PIPE).stdout.decode().strip()
                require(pid_text.isdigit() and int(pid_text)>1,"API interpreter not available")
                argv=(pathlib.Path("/proc")/pid_text/"cmdline").read_bytes().split(bytes([0]))
                first=pathlib.Path(os.fsdecode(argv[0]))
                require(first.is_absolute(),"API interpreter path unresolved")
                interpreter=first if first.name.startswith("python") else first.parent/"python"
                require(interpreter.is_file() and (interpreter.is_relative_to("/opt/cryptopilot") or
                        interpreter.is_relative_to("/usr/bin")),"API interpreter requires review")
                # Permit only the application user's primary group to reach
                # the disposable socket, keeping the data directory private.
                app_account=pwd.getpwnam("cryptopilot")
                require(app_account.pw_uid not in (0,account.pw_uid),"Unsafe API operating system identity")
                mask=cluster/"api-mask"
                mask.mkdir(mode=0o700)
                mask.chmod(0o555)
                require(pathlib.Path("/run/postgresql").is_dir() and
                        pathlib.Path("/var/run/postgresql").resolve()==pathlib.Path("/run/postgresql").resolve() and
                        pathlib.Path("/etc/cryptopilot").is_dir(),"Production mask paths require review")
                require(data.stat().st_mode & 0o077==0,"Isolated data directory permissions unexpected")
                socket_file=sock/(".s.PGSQL."+PORT)
                require(socket_file.is_socket(),"Private PostgreSQL socket missing")
                os.chown(sock,account.pw_uid,app_account.pw_gid)
                sock.chmod(0o710)
                os.chown(socket_file,account.pw_uid,app_account.pw_gid)
                socket_file.chmod(0o770)
                os.chown(cluster,account.pw_uid,app_account.pw_gid)
                cluster.chmod(0o710)
                os.chown(api_src,0,app_account.pw_gid)
                api_src.chmod(0o550)
                for fn in expected_sources:
                    target=api_src/fn
                    os.chown(target,0,app_account.pw_gid)
                    target.chmod(0o440)
                require(query(DB,"SELECT current_setting('data_directory')||'|'||current_setting('unix_socket_directories')||'|'||current_setting('port')||'|'||current_setting('listen_addresses')")
                        ==str(data)+"|"+str(sock)+"|"+PORT+"|","Private API socket identity mismatch")
                say("PRIVATE API SOCKET IDENTITY: OK")
                parent_net=os.readlink("/proc/self/ns/net")
                parent_mnt=os.readlink("/proc/self/ns/mnt")
                # Bind-mount an empty directory only after verifying that the
                # shell has a private mount namespace. No host mounts changed.
                wrapper="""test "$(readlink /proc/self/ns/mnt)" != "$2"
test "$(readlink /proc/self/ns/net)" != "$3"
mount --bind "$1" /run/postgresql
mount --bind "$1" /etc/cryptopilot
shift 3
exec "$@"
"""
                payload_before=query(DB,"SELECT encode(sha256(convert_to(payload::text,'UTF8')),'hex') FROM public.owner_state WHERE id=1")
                require(re.fullmatch(r"[0-9a-f]{64}",payload_before),"Missing pre-API source digest")
                # Fresh manifest: prior worker fixture has already rolled back.
                api_before=current_data()
                child_result=run(["unshare","--mount","--propagation","private","--net","--",
                    "/bin/sh","-eu","-c",wrapper,"cp71-api-mask",mask,parent_mnt,parent_net,
                    "runuser","-u","cryptopilot","--","env","-i","PATH=/usr/bin:/bin","LC_ALL=C",
                    interpreter,"-I","-B","-c",API_CHILD,DB,parent_net,parent_mnt,cluster,PORT],
                    stdout=subprocess.PIPE,check=False)
                log.write(child_result.stdout)
                log.flush()
                allowed={"API SOURCE HASHES: 6 / 6","ISOLATED ASGI API CHECKS: COMPLETE"}
                allowed.update(x+": OK" for x in (
                    "API NETWORK / MOUNT / PRODUCTION PATH ISOLATION",
                    "API HEALTH","AUTH REJECTION","STATE GET","RECOVERED FIVE TRANSACTIONS",
                    "WRITE ORIGIN REJECTION","DUPLICATE TRANSACTION REJECTION","REJECTED WRITES PRESERVE STATE",
                    "STATE PUT","STALE REVISION REJECTION","STATE PERSISTENCE",
                    "ALL SIX TRANSACTIONS / ORIGINAL FIVE PRESERVED","MARKET API","HISTORY API",
                    "OPENING BALANCES API","PLANS LIST","PLAN CREATE","PLAN IDEMPOTENCY",
                    "PLAN ID CONFLICT","PLAN STALE REVISION","PLAN DETAILS",
                    "PREMATURE COMPLETION REJECTED","PREMATURE ARCHIVE REJECTED","PLAN CANCEL",
                    "PLAN CANCEL RETRY","PLAN ARCHIVE","PLAN ARCHIVE RETRY","ARCHIVED PLAN READ",
                    "PLANNING DOES NOT MODIFY STATE"))
                lines=child_result.stdout.decode(errors="replace").splitlines()
                for line in lines:
                    if line in allowed:
                        say(line)
                require(child_result.returncode==0 and allowed.issubset(set(lines)),
                        "Isolated post-reverse API checks incomplete")
                state_after=query(DB,"SELECT revision||'|'||jsonb_array_length(payload->'tx')||'|'||encode(sha256(convert_to(jsonb_set(payload,'{tx}',(payload->'tx')-5)::text,'UTF8')),'hex') FROM public.owner_state WHERE id=1")
                require(state_after=="166|6|"+payload_before,
                        "Independent SQL verification of original state failed")
                require(current_schema()==record["clone_schema_sha256"] and current_metadata()==expected_db and object_acl()==old_acl,
                        "API tests altered schema or privileges")
                require(query(DB,"SELECT to_regnamespace('cryptopilot_registry') IS NULL")=="t",
                        "Registry unexpectedly recreated")
                api_after=current_data()
                require(set(api_before[0])==set(api_after[0]) and set(api_before[1])==set(api_after[1]),
                        "API changed table or sequence inventory")
                plan_prefixes=("cryptopilot_planning.","cryptopilot_execution.","cryptopilot_archive.")
                unchanged_headers=[h for h in api_before[0] if copy_target(h)!="public.owner_state"
                                   and not copy_target(h).startswith(plan_prefixes)]
                require(all(api_before[0][h]==api_after[0][h] for h in unchanged_headers),
                        "API changed unrelated nonplanning table content")
                require(all(api_before[1][h]==api_after[1][h] for h in api_before[1]
                            if not h.decode("ascii").strip("'").startswith(plan_prefixes)),
                        "API changed unrelated sequence state")
                say("INDEPENDENT SQL / ALL ORIGINAL FIVE / SIX TOTAL: EXACT MATCH")
                say("POST-API SCHEMA / OWNERS / ACL: EXACT MATCH")
                say("NONPLANNING TABLES EXCEPT OWNER_STATE / SEQUENCES: PRESERVED")
                say("POST-API STATE REVISION: 166 | TRANSACTIONS: 6 (ISOLATED)")
                rollback_checks.update({"legacy_asgi_api_tested":True,
                    "api_network_and_mount_isolation":True,"api_prior_five_preserved":True,
                    "post_api_revision":166,"post_api_transactions":6})
                completed=True
        except Exception as exc:
            say("STOP: "+(str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__))
            say("Private diagnostic log retained; do not share unredacted")
        finally:
            if cluster is not None:
                try:
                    if data is not None and (data/"postmaster.pid").exists():
                        stopped=as_pg([binpath/"pg_ctl","-D",data,"status"],stdout=log,check=False)
                        if stopped.returncode==0:
                            as_pg([binpath/"pg_ctl","-D",data,"-m","fast","-w","-t","60","stop"],stdout=log)
                            stopped=as_pg([binpath/"pg_ctl","-D",data,"status"],stdout=log,check=False)
                        require(stopped.returncode==3,"Unable to confirm isolated cluster stopped")
                    if not completed and (cluster/"postgres.log").is_file():
                        with (cluster/"postgres.log").open("rb") as inp:
                            shutil.copyfileobj(inp,log)
                    shutil.rmtree(cluster)
                    say("ISOLATED CLUSTER STOPPED AND REMOVED: OK")
                except Exception:
                    cleanup_ok=False
                    say("STOP: isolated cluster cleanup requires review: "+str(cluster))
    if not completed or not cleanup_ok:
        raise SystemExit(1)
    say("TEMPORARY PLAINTEXT DIRECTORY REMOVED: OK")
    (report_dir/"result.json").write_text(json.dumps({
        "backup_revision":164,"transactions":4,"separate_cluster":True,
        "global_metadata_match":True,"database_metadata_match":True,
        "schema_dump_match":True,"archive_data_match":archive_data_match,
        "historical_data_dump_match":historical_hash_match,
        "historical_clone_checked":historical_clone_checked,
        "historical_clone_hash_match":historical_clone_match,
        "data_checks":data_checks,"rollback_checks":rollback_checks,"offsite_verified":False,
        "role_passwords_restored":False,"production_cutover":False
    },indent=2)+"\n")
    say("===== CP71.3.2.4.3.4.2.2 POST-REVERSE API REHEARSAL COMPLETE =====")
    say("NO PRODUCTION DATABASE CONNECTION OR SERVICE CHANGES")
    say("LIVE HTTP / NGINX / HTX / PRODUCTION REVERSE NOT TESTED")
    say("OFFSITE COPY, ROLE PASSWORDS AND FULL SERVER REBUILD NOT TESTED")

if __name__=="__main__":
    try:
        main()
    except RuntimeError as exc:
        say("STOP: "+str(exc))
        raise SystemExit(1)
