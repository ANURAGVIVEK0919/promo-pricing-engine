"""Public data model: rules (what marketing publishes) and carts (what is priced).

Everything is validated strictly (`extra="forbid"`) so a typo in a rule is
rejected at publish time instead of silently never matching.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .money import percent_to_bps

MAX_LINES = 200
MAX_QTY = 1_000
MAX_UNITS = 5_000  # whole cart; bounds the worst-case work per request
MAX_PRICE = 10**9  # 10 million in major units; keeps integer math far from overflow


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------
class Target(Strict):
    """Which cart units a rule talks about.  Matches if ANY listed sku/category matches."""

    sku: Optional[str] = None
    skus: list[str] = Field(default_factory=list)
    category: Optional[str] = None
    categories: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _non_empty(self) -> "Target":
        if not (self.sku or self.skus or self.category or self.categories):
            raise ValueError("target needs at least one of sku/skus/category/categories")
        return self

    def sku_set(self) -> frozenset[str]:
        return frozenset(([self.sku] if self.sku else []) + self.skus)

    def category_set(self) -> frozenset[str]:
        return frozenset(([self.category] if self.category else []) + self.categories)

    def matches(self, sku: str, category: str) -> bool:
        return sku in self.sku_set() or category in self.category_set()


class Discount(Strict):
    """An order-level discount: exactly one of percent / amount."""

    percent: Optional[Decimal] = Field(default=None, gt=0, le=100)
    amount: Optional[int] = Field(default=None, gt=0, le=MAX_PRICE)

    @model_validator(mode="after")
    def _exactly_one(self) -> "Discount":
        if (self.percent is None) == (self.amount is None):
            raise ValueError("discount needs exactly one of percent / amount")
        if self.percent is not None:
            percent_to_bps(self.percent)  # validates <= 2 decimals
        return self

    def bps(self) -> Optional[int]:
        return None if self.percent is None else percent_to_bps(self.percent)


class RuleBase(Strict):
    id: str = Field(min_length=1, max_length=100)
    name: str = ""
    priority: int = Field(default=0, ge=-1000, le=1000)  # higher wins ties
    exclusivity_group: Optional[str] = None  # at most ONE rule per group applies
    once_per_customer_days: Optional[int] = Field(default=None, ge=1, le=3650)
    branches: Optional[list[str]] = None  # None = every branch


class PercentOff(RuleBase):
    type: Literal["percent_off"]
    target: Target
    percent: Decimal = Field(gt=0, le=100)

    @field_validator("percent")
    @classmethod
    def _bps_ok(cls, v: Decimal) -> Decimal:
        percent_to_bps(v)
        return v


class FixedOff(RuleBase):
    type: Literal["fixed_off"]
    target: Target
    amount: int = Field(gt=0, le=MAX_PRICE)  # off EACH matching unit, capped at its price


class BuyPool(Strict):
    target: Target
    qty: int = Field(ge=1, le=100)


class GetPool(Strict):
    target: Target
    qty: int = Field(ge=1, le=100)
    percent_off: Decimal = Field(default=Decimal(100), gt=0, le=100)

    @field_validator("percent_off")
    @classmethod
    def _bps_ok(cls, v: Decimal) -> Decimal:
        percent_to_bps(v)
        return v


class BuyXGetY(RuleBase):
    type: Literal["buy_x_get_y"]
    buy: BuyPool
    get: GetPool
    max_times: Optional[int] = Field(default=None, ge=1, le=10_000)


class BundleItem(Strict):
    target: Target
    qty: int = Field(ge=1, le=100)


class Bundle(RuleBase):
    type: Literal["bundle"]
    items: list[BundleItem] = Field(min_length=1, max_length=10)
    price: int = Field(ge=0, le=MAX_PRICE)  # total price of ONE bundle
    max_times: Optional[int] = Field(default=None, ge=1, le=10_000)


class SpendThreshold(RuleBase):
    type: Literal["spend_threshold"]
    min_spend: int = Field(ge=1, le=MAX_PRICE * 100)  # on the list-price cart subtotal
    discount: Discount


class NthVisit(RuleBase):
    type: Literal["nth_visit"]
    n: int = Field(ge=1, le=1000)
    discount: Discount


Rule = Annotated[
    Union[PercentOff, FixedOff, BuyXGetY, Bundle, SpendThreshold, NthVisit],
    Field(discriminator="type"),
]


class RuleSetIn(Strict):
    rules: list[Rule] = Field(max_length=5000)
    note: str = ""

    @model_validator(mode="after")
    def _unique_ids(self) -> "RuleSetIn":
        seen: set[str] = set()
        for r in self.rules:
            if r.id in seen:
                raise ValueError(f"duplicate rule id: {r.id}")
            seen.add(r.id)
        return self


# --------------------------------------------------------------------------
# Carts
# --------------------------------------------------------------------------
class CartLine(Strict):
    line_id: Optional[str] = Field(default=None, min_length=1, max_length=100)
    sku: str = Field(min_length=1, max_length=100)
    category: str = Field(default="", max_length=100)
    unit_price: int = Field(ge=0, le=MAX_PRICE)  # minor units
    qty: int = Field(ge=1, le=MAX_QTY)


class CartIn(Strict):
    customer_id: Optional[str] = Field(default=None, min_length=1, max_length=100)
    branch_id: Optional[str] = Field(default=None, min_length=1, max_length=100)
    lines: list[CartLine] = Field(min_length=1, max_length=MAX_LINES)

    @model_validator(mode="after")
    def _assign_line_ids(self) -> "CartIn":
        """line_id defaults to the sku; collisions get a -2, -3 ... suffix."""
        if sum(l.qty for l in self.lines) > MAX_UNITS:
            raise ValueError(f"a cart can hold at most {MAX_UNITS} units")
        used: set[str] = {l.line_id for l in self.lines if l.line_id}
        explicit = [l.line_id for l in self.lines if l.line_id]
        if len(explicit) != len(set(explicit)):
            raise ValueError("duplicate line_id")
        for l in self.lines:
            if l.line_id:
                continue
            cand, n = l.sku, 1
            while cand in used:
                n += 1
                cand = f"{l.sku}-{n}"
            l.line_id = cand
            used.add(cand)
        return self


class Facts(Strict):
    """Everything about the customer the pricer needs that is NOT in the cart.

    Snapshotted into every quote so GET /quotes/{id}/replay is exactly
    reproducible no matter what happened to the customer since.
    """

    visit_number: Optional[int] = None  # this order would be the Nth confirmed one this month
    blocked_rules: list[str] = Field(default_factory=list)  # rules used within their window
