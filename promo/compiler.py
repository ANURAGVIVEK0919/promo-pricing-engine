"""Compile a validated rule list into an immutable, indexed in-memory rule set.

Why: with 500+ active rules we must not scan them all for every cart.  The index
maps sku -> rules and category -> rules, so pricing a cart only looks at rules
that can possibly match.  A compiled rule set is immutable and cached per
version, so replicas never share mutable state.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .models import (
    Bundle,
    BuyXGetY,
    FixedOff,
    NthVisit,
    PercentOff,
    RuleSetIn,
    SpendThreshold,
    Target,
)
from .money import percent_to_bps

ITEM_UNIT = ("percent_off", "fixed_off")  # discount single units independently
ITEM_MULTI = ("buy_x_get_y", "bundle")  # consume a *group* of units together
ORDER = ("spend_threshold", "nth_visit")  # order level, never consume units


@dataclass(frozen=True)
class Slot:
    """One 'pool' of units a rule needs: matching target and how many."""

    target: Target
    qty: int
    skus: frozenset = field(init=False, default=frozenset())
    cats: frozenset = field(init=False, default=frozenset())

    def __post_init__(self) -> None:  # cache once, at compile time, not per cart
        object.__setattr__(self, "skus", self.target.sku_set())
        object.__setattr__(self, "cats", self.target.category_set())


@dataclass(frozen=True)
class CRule:
    id: str
    kind: str
    priority: int
    group: Optional[str]
    limit_days: Optional[int]
    branches: Optional[frozenset[str]]
    # item-level
    slots: tuple[Slot, ...] = ()
    bps: int = 0  # percent_off: discount; buy_x_get_y: percent off on the free units
    amount: int = 0  # fixed_off: per unit; bundle: bundle price; order rules: fixed discount
    max_times: Optional[int] = None
    # order-level
    min_spend: int = 0
    nth: int = 0

    @property
    def key(self) -> tuple[int, str]:
        """Total order used EVERYWHERE for tie-breaks: higher priority, then lower id."""
        return (-self.priority, self.id)


@dataclass(frozen=True)
class CompiledRuleSet:
    version: int
    rules: tuple[CRule, ...]  # sorted by key
    by_id: dict[str, CRule]
    by_sku: dict[str, tuple[CRule, ...]]
    by_category: dict[str, tuple[CRule, ...]]
    order_rules: tuple[CRule, ...]
    needs_customer_facts: bool  # any limit or nth_visit rule? skip the facts query otherwise
    max_limit_days: int
    checksum: str

    def candidates(self, skus: Iterable[str], categories: Iterable[str]) -> list[CRule]:
        """Rules that *might* match this cart (index lookup), plus all order-level rules."""
        seen: dict[str, CRule] = {}
        for s in skus:
            for r in self.by_sku.get(s, ()):
                seen[r.id] = r
        for c in categories:
            for r in self.by_category.get(c, ()):
                seen[r.id] = r
        for r in self.order_rules:
            seen[r.id] = r
        return sorted(seen.values(), key=lambda r: r.key)


def canonical_json(rules_json: list[dict]) -> str:
    return json.dumps(rules_json, sort_keys=True, separators=(",", ":"))


def checksum_of(rules_json: list[dict]) -> str:
    return hashlib.sha256(canonical_json(rules_json).encode()).hexdigest()


def _compile_one(r) -> CRule:
    common = dict(
        id=r.id,
        priority=r.priority,
        group=r.exclusivity_group,
        limit_days=r.once_per_customer_days,
        branches=frozenset(r.branches) if r.branches is not None else None,
    )
    if isinstance(r, PercentOff):
        return CRule(kind="percent_off", slots=(Slot(r.target, 1),), bps=percent_to_bps(r.percent), **common)
    if isinstance(r, FixedOff):
        return CRule(kind="fixed_off", slots=(Slot(r.target, 1),), amount=r.amount, **common)
    if isinstance(r, BuyXGetY):
        return CRule(
            kind="buy_x_get_y",
            slots=(Slot(r.buy.target, r.buy.qty), Slot(r.get.target, r.get.qty)),
            bps=percent_to_bps(r.get.percent_off),
            max_times=r.max_times,
            **common,
        )
    if isinstance(r, Bundle):
        return CRule(
            kind="bundle",
            slots=tuple(Slot(i.target, i.qty) for i in r.items),
            amount=r.price,
            max_times=r.max_times,
            **common,
        )
    if isinstance(r, SpendThreshold):
        return CRule(
            kind="spend_threshold",
            min_spend=r.min_spend,
            bps=r.discount.bps() or 0,
            amount=r.discount.amount or 0,
            **common,
        )
    if isinstance(r, NthVisit):
        return CRule(
            kind="nth_visit",
            nth=r.n,
            bps=r.discount.bps() or 0,
            amount=r.discount.amount or 0,
            **common,
        )
    raise ValueError(f"unknown rule type: {type(r)}")  # pragma: no cover


def compile_rules(rule_set: RuleSetIn, version: int) -> CompiledRuleSet:
    crules = sorted((_compile_one(r) for r in rule_set.rules), key=lambda r: r.key)
    by_sku: dict[str, list[CRule]] = {}
    by_cat: dict[str, list[CRule]] = {}
    order: list[CRule] = []
    for r in crules:
        if r.kind in ORDER:
            order.append(r)
            continue
        for slot in r.slots:
            for s in slot.target.sku_set():
                by_sku.setdefault(s, []).append(r)
            for c in slot.target.category_set():
                by_cat.setdefault(c, []).append(r)
    rules_json = [r.model_dump(mode="json") for r in rule_set.rules]
    return CompiledRuleSet(
        version=version,
        rules=tuple(crules),
        by_id={r.id: r for r in crules},
        by_sku={k: tuple(v) for k, v in by_sku.items()},
        by_category={k: tuple(v) for k, v in by_cat.items()},
        order_rules=tuple(order),
        needs_customer_facts=any(r.limit_days or r.kind == "nth_visit" for r in crules),
        max_limit_days=max([r.limit_days or 0 for r in crules] + [0]),
        checksum=checksum_of(rules_json),
    )
