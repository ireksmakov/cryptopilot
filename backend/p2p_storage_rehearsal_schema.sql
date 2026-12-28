-- Draft schema fragment; caller owns transaction. Do not deploy directly.
ALTER TABLE public.p2p_orders
    ALTER COLUMN executed_at DROP NOT NULL,
    ADD COLUMN source_time timestamp without time zone,
    ADD COLUMN purchase_date date,
    ADD COLUMN order_price_rub numeric(38,18) CHECK (order_price_rub > 0),
    ADD COLUMN fee_amount numeric(38,18) CHECK (fee_amount >= 0),
    ADD COLUMN fee_currency text,
    ADD COLUMN exchange_status integer,
    ADD COLUMN data_source text,
    ADD COLUMN synced_at timestamptz;
