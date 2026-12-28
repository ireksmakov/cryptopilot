"""PostgreSQL adapter for the P2P purchase journal."""

from p2p_storage import read_purchases, summarize


def decimal_text(value):
    return None if value is None else format(value, "f")


def date_text(value):
    return None if value is None else value.isoformat()


def serialize_order(row):
    return {
        "asset": "USDT",
        "exchange": "HTX",
        "payment_currency": "RUB",
        "purchase_date": date_text(
            row["purchase_date"]
        ),
        "executed_at": date_text(
            row["executed_at"]
        ),
        "paid_rub": decimal_text(
            row["fiat_amount"]
        ),
        "quantity_usdt": decimal_text(
            row["usdt_amount"]
        ),
        "order_price_rub": decimal_text(
            row["order_price_rub"]
        ),
        "fee_reported": decimal_text(
            row["fee_amount"]
        ),
        "fee_currency": row["fee_currency"],
        "fee_known": (
            row["fee_amount"] is not None
            and bool(row["fee_currency"])
        ),
    }


def build_payload(rows):
    totals = summarize(rows)

    return {
        "exchange": "HTX",
        "asset": "USDT",
        "payment_currency": "RUB",
        "source": "postgresql",
        "orders": [
            serialize_order(row)
            for row in rows
        ],
        "summary": {
            "purchase_count": totals["orders"],
            "paid_rub": totals["total_rub"],
            "order_quantity_usdt": totals["total_usdt"],
            "weighted_order_price_rub": (
                totals["average_price_rub"]
            ),
            "known_fees": totals["known_fees"],
            "unknown_fee_orders": (
                totals["unknown_fee_orders"]
            ),
            "fees_complete": totals["fees_complete"],
        },
    }


def read_purchase_payload(
    dsn,
    portfolio_id,
    user_id,
):
    rows = read_purchases(
        dsn,
        portfolio_id,
        user_id,
    )

    return build_payload(rows)
