#!/bin/bash
# Read-only metadata and completeness audit; no credentials, order IDs or raw rows.
set -Eeuo pipefail
cd /
runuser -u postgres -- psql -X -w -d cryptopilot_db -v ON_ERROR_STOP=1 -P pager=off -At <<'SQL'
BEGIN READ ONLY;
SET LOCAL statement_timeout = '15s';
SELECT '===== HTX ARCHIVE P2P CATEGORIES =====';
WITH categories AS (
 SELECT upper(coalesce(record->>'side','?')) || '|' ||
        upper(coalesce(record->>'asset','?')) || '|' ||
        upper(coalesce(record->>'payment_currency','?')) || '|' ||
        coalesce(record->>'status','?') AS label
 FROM cryptopilot_archive.htx_records
 WHERE category='completed_p2p'
)
SELECT label || '|COUNT=' || count(*)
FROM categories
GROUP BY label
ORDER BY label;
SELECT '===== COMPLETED USDT/RUB BUY SOURCE =====';
WITH p AS (
 SELECT record FROM cryptopilot_archive.htx_records
 WHERE category='completed_p2p'
   AND upper(record->>'side')='BUY'
   AND upper(record->>'asset')='USDT'
   AND upper(record->>'payment_currency')='RUB'
   AND upper(record->>'status')='COMPLETE'
)
SELECT 'ORDERS=' || count(*) ||
       '|UNIQUE_IDS=' || count(DISTINCT nullif(record->>'order_id','')) ||
       '|SOURCE_TIME_PRESENT=' || count(nullif(record->>'source_time','')) ||
       '|QUANTITY_PRESENT=' || count(nullif(record->>'quantity','')) ||
       '|TOTAL_PRESENT=' || count(nullif(record->>'total',''))
FROM p;
WITH p AS (
 SELECT record FROM cryptopilot_archive.htx_records
 WHERE category='completed_p2p'
   AND upper(record->>'side')='BUY'
   AND upper(record->>'asset')='USDT'
   AND upper(record->>'payment_currency')='RUB'
   AND upper(record->>'status')='COMPLETE'
)
SELECT 'FIELD|' || k || '|PRESENT=' || count(*) ||
       '|NONNULL=' || count(nullif(nullif(p.record->>k,''),'null'))
FROM p CROSS JOIN LATERAL jsonb_object_keys(p.record) AS keys(k)
GROUP BY k ORDER BY k;
SELECT '===== WORKING TABLE / ARCHIVE ACCESS =====';
SELECT 'WORKING_P2P_ROWS=' || count(*) FROM public.p2p_orders;
SELECT 'APP_ARCHIVE_SCHEMA_USAGE=' ||
       has_schema_privilege('cryptopilot','cryptopilot_archive','USAGE');
SELECT 'APP_ARCHIVE_VIEW_SELECT=' ||
       has_table_privilege('cryptopilot','cryptopilot_archive.htx_records','SELECT');
COMMIT;
SQL
echo '===== CP P2P SOURCE AUDIT COMPLETE ====='
echo 'READ ONLY; NO EXCHANGE REQUESTS OR ACCOUNTING CHANGES'
