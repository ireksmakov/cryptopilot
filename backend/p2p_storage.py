"""Read-only PostgreSQL P2P purchase storage."""

from decimal import Decimal, localcontext

import psycopg
from psycopg.rows import dict_row


def read_purchases(dsn, portfolio_id, user_id):
    for value in (portfolio_id, user_id):
        if type(value) is not int or value <= 0:
            raise ValueError("Invalid identity")

    with psycopg.connect(
        dsn,
        row_factory=dict_row
    ) as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(
                "SET LOCAL statement_timeout = '5s'"
            )

            cur.execute(
                """
                SELECT id
                FROM public.portfolios
                WHERE id = %s AND user_id = %s
                FOR SHARE
                """.replace("FOR SHARE", ""),
                (portfolio_id, user_id)
            )

            if cur.fetchone() is None:
                raise PermissionError(
                    "Portfolio access denied"
                )

            cur.execute(
                """
                SELECT
                    o.external_id,
                    o.exchange,
                    o.purchase_date,
                    o.executed_at,
                    o.usdt_amount,
                    o.fiat_amount,
                    o.fiat_currency,
                    o.order_price_rub,
                    o.fee_amount,
                    o.fee_currency,
                    o.exchange_status,
                    o.data_source,
                    o.synced_at
                FROM public.p2p_orders o
                JOIN public.portfolios p
                    ON p.id = o.portfolio_id
                WHERE o.portfolio_id = %s
                  AND p.user_id = %s
                  AND o.exchange = 'htx'
                  AND o.side = 'buy'
                  AND o.fiat_currency = 'RUB'
                ORDER BY o.purchase_date DESC,
                         o.id DESC
                """,
                (portfolio_id, user_id)
            )

            return cur.fetchall()


def summarize(rows):
    with localcontext() as ctx:
        ctx.prec = 60

        total_rub = sum(
            (r["fiat_amount"] for r in rows),
            Decimal("0")
        )

        total_usdt = sum(
            (r["usdt_amount"] for r in rows),
            Decimal("0")
        )

        fees = {}
        unknown_fees = 0

        for row in rows:
            amount = row["fee_amount"]
            currency = row["fee_currency"]

            if amount is None or not currency:
                unknown_fees += 1
                continue

            fees[currency] = (
                fees.get(currency, Decimal("0"))
                + amount
            )

        average = (
            total_rub / total_usdt
            if total_usdt > 0 else None
        )

        return {
            "orders": len(rows),
            "total_rub": str(total_rub),
            "total_usdt": str(total_usdt),
            "average_price_rub": (
                str(average.quantize(
                    Decimal("0.000001")
                ))
                if average is not None else None
            ),
            "known_fees": {
                k: str(v)
                for k, v in fees.items()
            },
            "unknown_fee_orders": unknown_fees,
            "fees_complete": unknown_fees == 0,
        }
