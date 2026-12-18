"""Private immutable planning snapshots. No trading or owner_state writes."""
from datetime import datetime, timezone
from decimal import Decimal, localcontext, ROUND_DOWN
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response, Query
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from starlette.concurrency import run_in_threadpool
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from state_api import authorize, DSN, Asset

router = APIRouter()
D = Decimal
Num = Annotated[Decimal, Field(ge=0, le=1000000000, max_digits=38, decimal_places=18, allow_inf_nan=False)]
Pos = Annotated[Decimal, Field(gt=0, le=1000000000, max_digits=38, decimal_places=18, allow_inf_nan=False)]
Price = Annotated[Decimal, Field(gt=0, max_digits=38, decimal_places=18, allow_inf_nan=False)]
Weight = Annotated[Decimal, Field(ge=0, le=100, max_digits=38, decimal_places=18, allow_inf_nan=False)]
Q12 = D("0.000000000001")

class Purchase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset: Asset
    amount_usdt: Pos
    price_usdt: Price
    min_usdt: Pos
    max_usdt: Pos
    value_precision: int = Field(ge=0, le=12, strict=True)
    amount_precision: int = Field(ge=0, le=12, strict=True)

class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_id: UUID
    source_revision: int = Field(ge=0, le=9007199254740991, strict=True)
    balance_observed_at: datetime
    rules_observed_at: datetime
    funding_currency: Literal["RUB", "USDT"]
    funding_amount: Pos
    funding_rate: Pos | None = None
    funding_rate_source: Literal["manual_p2p", "cbr_reference", "not_applicable"]
    fee_percent: Annotated[Decimal, Field(ge=0, lt=100, max_digits=38, decimal_places=18, allow_inf_nan=False)]
    additional_minimum_usdt: Num
    targets: dict[Asset, Weight] = Field(min_length=1, max_length=1000)
    purchases: list[Purchase] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def check(self):
        for name in ("balance_observed_at", "rules_observed_at"):
            value = getattr(self, name)
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("Timezone required")
            setattr(self, name, value.astimezone(timezone.utc))
        if self.funding_currency == "USDT":
            if self.funding_rate is not None or self.funding_rate_source != "not_applicable":
                raise ValueError("Unexpected funding rate")
        elif (self.funding_rate is None or self.funding_rate >= 1000000000
              or self.funding_rate_source == "not_applicable"):
            raise ValueError("Missing or invalid RUB funding rate")
        with localcontext() as ctx:
            ctx.prec = 100
            if "RUB" in self.targets or abs(sum(self.targets.values()) - 100) > D("0.000001"):
                raise ValueError("Invalid targets")
            seen = set()
            for item in self.purchases:
                if item.asset in ("USDT", "RUB") or item.asset in seen or self.targets.get(item.asset, 0) <= 0:
                    raise ValueError("Invalid purchase asset")
                seen.add(item.asset)
                if not max(item.min_usdt, self.additional_minimum_usdt) <= item.amount_usdt <= item.max_usdt:
                    raise ValueError("Purchase outside supplied limits")
                if item.amount_usdt != item.amount_usdt.quantize(D(1).scaleb(-item.value_precision)):
                    raise ValueError("Invalid purchase precision")
            budget, spent, fees, remaining, snapshot = amounts(self)
            if budget <= 0 or budget > 1000000000 or spent > budget:
                raise ValueError("Invalid budget")
        return self

def amounts(plan):
    # Client inputs describe a scenario, not independently verified market evidence.
    with localcontext() as ctx:
        ctx.prec = 100
        budget = (plan.funding_amount if plan.funding_currency == "USDT" else
                  (plan.funding_amount / plan.funding_rate).quantize(Q12, rounding=ROUND_DOWN))
        spent = sum((x.amount_usdt for x in plan.purchases), D(0))
        fees = spent * plan.fee_percent / 100
        snap = plan.model_dump(mode="json")
        snap["format"] = "cryptopilot.htx.topup-plan.v1"
        snap["validation"] = "client_calculation_not_exchange_verified"
        snap["purchases"] = [
            {**item.model_dump(mode="json"),
             "estimated_fee_usdt": str(item.amount_usdt * plan.fee_percent / 100),
             "estimated_quantity": str((item.amount_usdt * (1-plan.fee_percent/100) / item.price_usdt)
                                        .quantize(D("0.000000000000000001"), rounding=ROUND_DOWN))}
            for item in plan.purchases
        ]
        return budget, spent, fees, budget-spent, snap

TABLE = "cryptopilot_planning.topup_plans"
FIELDS = """plan_id, created_at, exchange, account_kind, source_revision,
balance_observed_at, rules_observed_at, funding_currency, funding_amount,
funding_rate, funding_rate_source, fee_percent, additional_minimum_usdt,
budget_usdt, planned_spend_usdt, estimated_fee_usdt, remaining_usdt"""

def serialized(row):
    return {k: (str(v) if isinstance(v, (Decimal, UUID)) else
                v.isoformat() if isinstance(v, datetime) else v) for k,v in row.items()}

def select_one(cur, plan_id):
    cur.execute("SELECT " + FIELDS + ", snapshot FROM " + TABLE + " WHERE plan_id=%s", (plan_id,))
    return cur.fetchone()

def same_plan(row, snapshot):
    if row["snapshot"] != snapshot:
        raise HTTPException(409, "Plan identifier already used for a different snapshot")
    return serialized(row)

@router.get("/plans")
def list_plans(request: Request, response: Response,
               limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0, le=100000)):
    authorize(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        with psycopg.connect(DSN, row_factory=dict_row) as conn, conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = '5s'")
            cur.execute("SELECT " + FIELDS + " FROM " + TABLE +
                        " ORDER BY created_at DESC, plan_id LIMIT %s OFFSET %s", (limit+1, offset))
            rows = cur.fetchall()
        return {"plans": [serialized(row) for row in rows[:limit]], "has_more": len(rows)>limit}
    except psycopg.Error:
        raise HTTPException(503, "Plan storage unavailable") from None

@router.get("/plans/{plan_id}")
def get_plan(plan_id: UUID, request: Request, response: Response, execution: bool = False,
             candidates: bool = False, limit: int = Query(50, ge=1, le=100),
             offset: int = Query(0, ge=0, le=100000), lifecycle: bool = False,
             completion: bool = False,
             archive: bool = False,
             history: bool = False,
             history_limit: Annotated[int, Query(ge=1, le=100)] = 50,
             after_event_id: Annotated[int, Query(ge=0, le=9223372036854775807)] = 0):
    authorize(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        with psycopg.connect(DSN, row_factory=dict_row) as conn, conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cur.execute("SET LOCAL statement_timeout = '5s'")
            row = select_one(cur, plan_id)
            if row is None:
                raise HTTPException(404, "Plan not found")
            if history:
                cur.execute("SELECT cryptopilot_planning.plan_history(%s,%s,%s) AS history",
                            (plan_id, history_limit, after_event_id))
                page = cur.fetchone()["history"]
                if (not isinstance(page, dict)
                        or page.get("scope") != "stored_plan_status_events_only"
                        or page.get("plan_id") != str(plan_id)
                        or not isinstance(page.get("events"), list)
                        or len(page["events"]) > history_limit
                        or type(page.get("has_more")) is not bool
                        or "next_after_event_id" not in page):
                    raise HTTPException(503, "Plan history unavailable")
                cursor = page["next_after_event_id"]
                if ((page["has_more"] and
                     (type(cursor) is not int or cursor <= after_event_id))
                        or (not page["has_more"] and cursor is not None)):
                    raise HTTPException(503, "Plan history unavailable")
                row["history"] = page
            if lifecycle:
                cur.execute("SELECT cryptopilot_planning.lifecycle_status(%s) AS lifecycle, "
                            "cryptopilot_planning.cancellation_summary(%s) AS cancellation", (plan_id, plan_id))
                state = cur.fetchone()
                if not isinstance(state["lifecycle"], dict) or state["lifecycle"].get("scope") != "owner_confirmed_links_only":
                    raise HTTPException(503, "Plan lifecycle unavailable")
                row["lifecycle"] = state["lifecycle"]
                row["cancellation"] = state["cancellation"]
            if completion:
                cur.execute(
                    "SELECT cryptopilot_planning."
                    "completion_summary(%s) AS completion",
                    (plan_id,)
                )
                completed = cur.fetchone()["completion"]

                if completed is not None and (
                    not isinstance(completed, dict)
                    or not isinstance(
                        completed.get("financial_snapshot"),
                        dict
                    )
                ):
                    raise HTTPException(
                        503, "Plan completion unavailable"
                    )

                row["completion"] = completed

            if archive:
                cur.execute(
                    "SELECT cryptopilot_planning."
                    "archive_summary(%s) AS archive",
                    (plan_id,)
                )
                archived = cur.fetchone()["archive"]

                if archived is not None and (
                    not isinstance(archived, dict)
                    or not isinstance(
                        archived.get("archive_snapshot"),
                        dict
                    )
                    or archived.get("terminal_status")
                    not in ("COMPLETED", "CANCELLED")
                ):
                    raise HTTPException(
                        503, "Plan archive unavailable"
                    )

                row["archive"] = archived

            if execution:
                cur.execute("SELECT cryptopilot_planning.execution_summary(%s) AS summary", (plan_id,))
                summary = cur.fetchone()["summary"]
                if not isinstance(summary, dict) or summary.get("scope") != "owner_confirmed_links_only":
                    raise HTTPException(503, "Execution summary unavailable")
                row["execution"] = summary
            if candidates:
                cur.execute("SELECT cryptopilot_planning.execution_candidates(%s,%s,%s) AS candidates",
                            (plan_id, limit, offset))
                candidate_page = cur.fetchone()["candidates"]
                if not isinstance(candidate_page, dict) or candidate_page.get("scope") != "stored_verified_unlinked_fills_only":
                    raise HTTPException(503, "Execution candidates unavailable")
                row["execution_candidates"] = candidate_page
        return serialized(row)
    except psycopg.Error:
        raise HTTPException(503, "Plan storage unavailable") from None

def save_plan(plan):
    budget, spent, fees, remaining, snapshot = amounts(plan)
    try:
        with psycopg.connect(DSN, row_factory=dict_row) as conn, conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '5s'")
            cur.execute("SET LOCAL lock_timeout = '3s'")
            row = select_one(cur, plan.plan_id)
            if row:
                return same_plan(row, snapshot)
            # Lock only for checking the saved settings; never update owner_state.
            cur.execute("SELECT revision, payload->'targets' AS targets FROM owner_state WHERE id=1 FOR SHARE")
            state = cur.fetchone()
            if state is None or state["revision"] != plan.source_revision:
                raise HTTPException(409, "Saved settings revision changed; recalculate")
            if not isinstance(state["targets"], dict) or {
                k: D(str(v)) for k,v in state["targets"].items()
            } != plan.targets:
                raise HTTPException(409, "Saved target weights changed; recalculate")
            now = datetime.now(timezone.utc)
            for stamp, max_age in ((plan.balance_observed_at, 60), (plan.rules_observed_at, 1800)):
                age = (now-stamp).total_seconds()
                if not 0 <= age < max_age:
                    raise HTTPException(409, "Snapshot timestamp stale or in future; recalculate")
            cur.execute("""INSERT INTO cryptopilot_planning.topup_plans
                (plan_id, source_revision, balance_observed_at, rules_observed_at,
                 funding_currency, funding_amount, funding_rate, funding_rate_source,
                 fee_percent, additional_minimum_usdt, budget_usdt, planned_spend_usdt,
                 estimated_fee_usdt, remaining_usdt, snapshot)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (plan_id) DO NOTHING RETURNING """ + FIELDS + ", snapshot",
                (plan.plan_id, plan.source_revision, plan.balance_observed_at, plan.rules_observed_at,
                 plan.funding_currency, plan.funding_amount, plan.funding_rate, plan.funding_rate_source,
                 plan.fee_percent, plan.additional_minimum_usdt, budget, spent, fees, remaining, Jsonb(snapshot)))
            row = cur.fetchone()
            if row is None:
                row = select_one(cur, plan.plan_id)
                if row is None:
                    raise HTTPException(409, "Concurrent plan save; retry")
                return same_plan(row, snapshot)
            return serialized(row)
    except psycopg.Error:
        raise HTTPException(503, "Plan storage unavailable") from None

@router.post("/plans")
async def post_plan(request: Request, response: Response):
    authorize(request, write=True)
    response.headers["Cache-Control"] = "no-store"
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 131072:
            raise HTTPException(413, "Plan too large")
        body.extend(chunk)
    try:
        plan = Plan.model_validate_json(bytes(body))
    except (ValidationError, ValueError, ArithmeticError):
        raise HTTPException(422, "Invalid planning snapshot") from None
    return await run_in_threadpool(save_plan, plan)


class ExecutionConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    execution_id: str = Field(strict=True, pattern=r"^[0-9]{1,40}$", max_length=40)
    reason: str = Field(strict=True, min_length=1, max_length=1000)
    confirm: bool = Field(strict=True)

    @model_validator(mode="after")
    def explicit_confirmation(self):
        self.reason = self.reason.strip()
        if not self.confirm or not self.reason or "\x00" in self.reason:
            raise ValueError("Explicit confirmation and reason required")
        return self


def save_execution_confirmation(plan_id, data):
    try:
        with psycopg.connect(DSN, row_factory=dict_row) as conn, conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '5s'")
            cur.execute("SET LOCAL lock_timeout = '3s'")
            cur.execute("SELECT cryptopilot_planning.owner_confirm_execution(%s,%s,%s) AS result",
                        (plan_id, data.execution_id, data.reason))
            result = cur.fetchone()["result"]
            if result not in ("OWNER_CONFIRMED", "ALREADY_CONFIRMED"):
                raise HTTPException(503, "Execution confirmation unavailable")
        return {"plan_id": str(plan_id), "execution_id": data.execution_id, "result": result}
    except psycopg.Error as exc:
        if exc.sqlstate == "P0002":
            raise HTTPException(404, "Plan not found") from None
        if exc.sqlstate in ("23505", "23514"):
            raise HTTPException(409, "Execution attribution conflicts with stored evidence or plan") from None
        if exc.sqlstate == "22023":
            raise HTTPException(422, "Verified fill or confirmation invalid") from None
        raise HTTPException(503, "Execution confirmation unavailable") from None


class PlanCancellation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["cancel"]
    reason: str = Field(strict=True, min_length=1, max_length=1000)
    confirm: bool = Field(strict=True)

    @model_validator(mode="after")
    def explicit_cancellation(self):
        self.reason = self.reason.strip()
        if not self.confirm or not self.reason or "\x00" in self.reason:
            raise ValueError("Explicit cancellation and reason required")
        return self


def save_plan_cancellation(plan_id, data):
    try:
        with psycopg.connect(DSN, row_factory=dict_row) as conn, conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            cur.execute("SET LOCAL statement_timeout = '5s'")
            cur.execute("SET LOCAL lock_timeout = '3s'")
            cur.execute("SELECT cryptopilot_planning.owner_cancel_plan(%s,%s) AS result",
                        (plan_id, data.reason))
            result = cur.fetchone()["result"]
            if not isinstance(result, dict) or result.get("result") not in ("CANCELLED", "ALREADY_CANCELLED"):
                raise HTTPException(503, "Cancellation unavailable")
        return result
    except psycopg.Error as exc:
        if exc.sqlstate == "P0002":
            raise HTTPException(404, "Plan not found") from None
        if exc.sqlstate in ("23505", "23514"):
            raise HTTPException(409, "Cancellation conflicts with stored plan") from None
        if exc.sqlstate == "22023":
            raise HTTPException(422, "Invalid cancellation") from None
        raise HTTPException(503, "Cancellation unavailable") from None



class PlanCompletion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["complete"]
    confirm: bool = Field(strict=True)

    @model_validator(mode="after")
    def explicit_completion(self):
        if self.confirm is not True:
            raise ValueError("Explicit completion required")
        return self


class PlanArchiving(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["archive"]
    confirm: bool = Field(strict=True)

    @model_validator(mode="after")
    def explicit_archiving(self):
        if self.confirm is not True:
            raise ValueError("Explicit archiving required")
        return self


def save_terminal_operation(plan_id, data):
    if data.action == "complete":
        query = (
            "SELECT cryptopilot_planning."
            "owner_complete_plan(%s,%s) AS result"
        )
        expected = ("COMPLETED", "ALREADY_COMPLETED")

    elif data.action == "archive":
        query = (
            "SELECT cryptopilot_planning."
            "owner_archive_plan(%s,%s) AS result"
        )
        expected = ("ARCHIVED", "ALREADY_ARCHIVED")

    else:
        raise HTTPException(422, "Invalid lifecycle action")

    try:
        with psycopg.connect(
            DSN, row_factory=dict_row
        ) as conn, conn.cursor() as cur:

            cur.execute(
                "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"
            )
            cur.execute(
                "SET LOCAL statement_timeout = '5s'"
            )
            cur.execute(
                "SET LOCAL lock_timeout = '3s'"
            )
            cur.execute(query, (plan_id, data.confirm))

            result = cur.fetchone()["result"]

            if (
                not isinstance(result, dict)
                or result.get("result") not in expected
            ):
                raise HTTPException(
                    503, "Lifecycle operation unavailable"
                )

            return result

    except psycopg.Error as exc:
        if exc.sqlstate == "P0002":
            raise HTTPException(
                404, "Plan not found"
            ) from None

        if exc.sqlstate in ("23505", "23514"):
            raise HTTPException(
                409, "Lifecycle operation conflicts with stored plan"
            ) from None

        if exc.sqlstate == "22023":
            raise HTTPException(
                422, "Invalid lifecycle operation"
            ) from None

        raise HTTPException(
            503, "Lifecycle operation unavailable"
        ) from None


def save_plan_completion(plan_id, data):
    return save_terminal_operation(plan_id, data)


def save_plan_archiving(plan_id, data):
    return save_terminal_operation(plan_id, data)


@router.post("/plans/{plan_id}")
async def post_execution_confirmation(plan_id: UUID, request: Request, response: Response):
    # Existing owner-only nginx route, proxy token, same-origin and JSON checks.
    # Explicit confirmation or cancellation; never contacts HTX or accepts execution economics.
    authorize(request, write=True)
    response.headers["Cache-Control"] = "no-store"
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 16384:
            raise HTTPException(413, "Confirmation too large")
        body.extend(chunk)
    # CRYPTOPILOT 67.3: explicit terminal operations.
    try:
        completion = PlanCompletion.model_validate_json(bytes(body))
    except (ValidationError, ValueError):
        completion = None

    if completion is not None:
        return await run_in_threadpool(
            save_plan_completion, plan_id, completion
        )

    try:
        archiving = PlanArchiving.model_validate_json(bytes(body))
    except (ValidationError, ValueError):
        archiving = None

    if archiving is not None:
        return await run_in_threadpool(
            save_plan_archiving, plan_id, archiving
        )

    try:
        data = ExecutionConfirmation.model_validate_json(bytes(body))
    except (ValidationError, ValueError):
        try:
            cancellation = PlanCancellation.model_validate_json(bytes(body))
        except (ValidationError, ValueError):
            raise HTTPException(422, "Invalid explicit lifecycle operation") from None
        return await run_in_threadpool(save_plan_cancellation, plan_id, cancellation)
    return await run_in_threadpool(save_execution_confirmation, plan_id, data)
