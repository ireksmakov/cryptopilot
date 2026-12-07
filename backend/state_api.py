"""Private single-owner state API. Nginx must authenticate the owner and
overwrite the proxy-token header. Never expose the Uvicorn port publicly."""
import os
import secrets
from pathlib import Path
from decimal import Decimal
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
import psycopg
from psycopg.types.json import Jsonb

router = APIRouter()
DSN = "dbname=cryptopilot_db user=cryptopilot host=/var/run/postgresql connect_timeout=3"
TOKEN = Path("/etc/cryptopilot/proxy-token")
ORIGIN = "https://cryptopilot.fizmat-course.com"
Asset = Annotated[str, Field(pattern=r"^[A-Z0-9]{1,40}$")]
DEFAULT_ASSETS = {"BTC", "ETH", "SOL", "GRAM", "ZRO", "S", "ARB", "USDT"}
Money = Annotated[Decimal, Field(ge=0, max_digits=38, decimal_places=18, allow_inf_nan=False)]
Positive = Annotated[Decimal, Field(gt=0, max_digits=38, decimal_places=18, allow_inf_nan=False)]

class Trade(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=128)
    type: Literal["buy", "sell", "p2p"]
    exchange: Literal["HTX", "Bybit", "Другая"]
    asset: Asset
    date: str = Field(min_length=10, max_length=40)
    qty: Positive
    amount: Positive
    fee: Money = Decimal(0)
    feeCoin: Asset
    fx: Positive | None = None
    note: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def check_trade(self):
        datetime.fromisoformat(self.date)
        if self.asset == "RUB":
            raise ValueError("RUB is not a spot asset")
        if self.type == "p2p":
            if self.asset != "USDT" or self.feeCoin not in ("USDT", "RUB"):
                raise ValueError("Invalid P2P asset or fee")
            if self.feeCoin == "USDT" and self.fee >= self.qty:
                raise ValueError("P2P fee exceeds quantity")
        else:
            if self.asset == "USDT" or self.feeCoin not in (self.asset, "USDT"):
                if not (self.asset != "USDT" and self.feeCoin == "RUB" and self.fee == 0):
                    raise ValueError("Invalid spot asset or fee")
            if self.type == "buy" and self.feeCoin == self.asset and self.fee >= self.qty:
                raise ValueError("Fee exceeds quantity")
            if self.type == "sell" and self.feeCoin == "USDT" and self.fee > self.amount:
                raise ValueError("Fee exceeds proceeds")
        return self

class Quote(BaseModel):
    model_config = ConfigDict(extra="forbid")
    now: Positive | None = None
    prev: Positive | None = None

class Point(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset: Asset
    date: str = Field(min_length=10, max_length=40)
    price: Positive
    fx: Positive | None = None

class State(BaseModel):
    model_config = ConfigDict(extra="forbid")
    currency: Literal["RUB", "USDT"]
    targets: dict[Asset, Annotated[Decimal, Field(ge=0, le=100, allow_inf_nan=False)]] = Field(max_length=1000)
    fx: Positive | None = None
    fx24: Positive | None = None
    quotes: dict[Asset, Quote] = Field(max_length=1000)
    history: list[Point] = Field(max_length=20000)
    tx: list[Trade] = Field(max_length=20000)

    @model_validator(mode="after")
    def check_state(self):
        if not DEFAULT_ASSETS.issubset(self.targets):
            raise ValueError("Missing target weights")
        if "RUB" in self.targets or "RUB" in self.quotes or any(p.asset == "RUB" for p in self.history):
            raise ValueError("RUB is not a crypto asset")
        if abs(sum(self.targets.values()) - Decimal(100)) > Decimal("0.000001"):
            raise ValueError("Target weights must total 100")
        ids = [(t.exchange,t.id) for t in self.tx]
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate trade identifier")
        for p in self.history:
            datetime.fromisoformat(p.date)
        return self

class Update(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0)
    state: State

def authorize(request: Request, write=False):
    try:
        expected = TOKEN.read_text().strip()
    except OSError:
        raise HTTPException(503, "Private API not configured")
    supplied = request.headers.get("x-cryptopilot-proxy", "")
    if len(expected) < 32 or not secrets.compare_digest(expected.encode(), supplied.encode()):
        raise HTTPException(403, "Forbidden")
    if write and request.headers.get("origin") != ORIGIN:
        raise HTTPException(403, "Origin rejected")
    if write and request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "JSON required")

@router.get("/state")
def read_state(request: Request, response: Response):
    authorize(request)
    response.headers["Cache-Control"] = "no-store"
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT revision, payload FROM owner_state WHERE id=1")
            row = cur.fetchone()
            if row is None:
                raise HTTPException(503, "State not initialized")
            return {"revision": row[0], "state": row[1]}

@router.put("/state")
def write_state(data: Update, request: Request, response: Response):
    authorize(request, write=True)
    response.headers["Cache-Control"] = "no-store"
    # Decimal values are serialized as strings to preserve exact precision.
    payload = data.state.model_dump(mode="json")
    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE owner_state SET payload=%s, revision=revision+1,
                   updated_at=now() WHERE id=1 AND revision=%s RETURNING revision""",
                (Jsonb(payload), data.revision),
            )
            row = cur.fetchone()
            if row is None:
                raise HTTPException(409, "Portfolio changed on another device")
            return {"revision": row[0], "state": payload}
