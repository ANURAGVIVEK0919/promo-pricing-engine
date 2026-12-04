"""Tiny builders so tests read like the problem statement."""
from __future__ import annotations

from promo.compiler import compile_rules
from promo.engine import price_cart
from promo.models import CartIn, Facts, RuleSetIn


def ruleset(*rules: dict, version: int = 1):
    return compile_rules(RuleSetIn.model_validate({"rules": list(rules)}), version)


def cart(*lines, customer=None, branch=None) -> CartIn:
    """lines: (sku, category, unit_price, qty) tuples."""
    return CartIn.model_validate(
        {
            "customer_id": customer,
            "branch_id": branch,
            "lines": [{"sku": s, "category": c, "unit_price": p, "qty": q} for s, c, p, q in lines],
        }
    )


def price(c: CartIn, rs, **facts):
    return price_cart(c, rs, Facts(**facts) if facts else None)


def sku(s: str) -> dict:
    return {"sku": s}


def cat(c: str) -> dict:
    return {"category": c}


def applied_ids(result: dict) -> list[str]:
    return [a["rule"] for a in result["trace"]["applied"]]
