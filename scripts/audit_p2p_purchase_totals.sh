#!/bin/bash
# Read-only aggregate validation. Never prints individual orders or credentials.
set -Eeuo pipefail
cd /
runuser -u postgres -- psql -X -w -d cryptopilot_db -v ON_ERROR_STOP=1 -P pager=off -At <<'SQL'
BEGIN READ ONLY;
SET LOCAL statement_timeout = '15s';
WITH orders AS (
  SELECT record
  FROM cryptopilot_archive.htx_records
  WHERE category='completed_p2p'
    AND upper(record->>'side')='BUY'
    AND upper(record->>'asset')='USDT'
    AND upper(record->>'payment_currency')='RUB'
    AND upper(record->>'status')='COMPLETE'
), parsed AS (
  SELECT nullif(btrim(record->>'order_id'),'') AS oid,
    nullif(btrim(record->>'source_time'),'') AS source_time,
    CASE WHEN btrim(record->>'total') ~ '^[0-9]{1,30}([.][0-9]{1,30})?$'
      THEN (btrim(record->>'total'))::numeric END AS paid,
    CASE WHEN btrim(record->>'quantity') ~ '^[0-9]{1,30}([.][0-9]{1,30})?$'
      THEN (btrim(record->>'quantity'))::numeric END AS qty,
    CASE WHEN btrim(record->>'price') ~ '^[0-9]{1,30}([.][0-9]{1,30})?$'
      THEN (btrim(record->>'price'))::numeric END AS price,
    CASE WHEN btrim(record->>'fee') ~ '^[0-9]{1,30}([.][0-9]{1,30})?$'
      THEN (btrim(record->>'fee'))::numeric END AS fee,
    CASE WHEN btrim(record->>'point_card') ~ '^[0-9]{1,30}([.][0-9]{1,30})?$'
      THEN (btrim(record->>'point_card'))::numeric END AS points
  FROM orders
), stats AS (
  SELECT count(*) AS n, count(DISTINCT oid) AS ids,
    count(source_time) AS times,
    count(*) FILTER (WHERE paid>0 AND qty>0 AND price>0) AS valid,
    count(fee) AS numeric_fee,
    count(*) FILTER (WHERE fee=0) AS zero_fee,
    count(*) FILTER (WHERE fee>0) AS positive_fee,
    count(points) AS numeric_points,
    count(*) FILTER (WHERE points=0) AS zero_points,
    count(*) FILTER (WHERE points>0) AS positive_points,
    sum(paid) AS paid_sum, sum(qty) AS qty_sum,
    max(abs(paid-qty*price)) AS max_price_gap
  FROM parsed
)
SELECT line FROM stats CROSS JOIN LATERAL (
 VALUES
 ('ORDERS='||n),
 ('UNIQUE_IDS='||ids),
 ('SOURCE_TIMES_PRESENT='||times),
 ('VALID_POSITIVE_AMOUNTS_AND_PRICE='||valid||'/'||n),
 ('NUMERIC_FEE='||numeric_fee||'/'||n),
 ('ZERO_FEE='||zero_fee),
 ('POSITIVE_FEE='||positive_fee),
 ('NUMERIC_POINT_CARD='||numeric_points||'/'||n),
 ('ZERO_POINT_CARD='||zero_points),
 ('POSITIVE_POINT_CARD='||positive_points),
 ('TOTAL_PAID_RUB='||CASE WHEN n>0 AND n=ids AND n=valid THEN paid_sum::text ELSE 'REVIEW REQUIRED' END),
 ('ORDER_QUANTITY_USDT='||CASE WHEN n>0 AND n=ids AND n=valid THEN qty_sum::text ELSE 'REVIEW REQUIRED' END),
 ('WEIGHTED_RUB_PER_ORDER_USDT='||CASE WHEN n>0 AND n=ids AND n=valid THEN round(paid_sum/nullif(qty_sum,0),6)::text ELSE 'REVIEW REQUIRED' END),
 ('MAX_ABS_RUB_PRICE_TIMES_QUANTITY_GAP='||coalesce(max_price_gap::text,'UNKNOWN')),
 ('NET_RECEIPT_AND_FEE_CURRENCY=NOT INFERRED')
) AS lines(line);
COMMIT;
SQL
echo '===== CP P2P PURCHASE TOTALS AUDIT COMPLETE ====='
echo 'READ ONLY; NO EXCHANGE REQUESTS OR ACCOUNTING CHANGES'
