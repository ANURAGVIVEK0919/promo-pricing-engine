"""Deterministic data generators for the harness (seeded; no network, no DB)."""
from __future__ import annotations

import random

def catalog(size: int) -> tuple[list[str], list[str]]:
    """size SKUs spread over size//16 categories (>= 4)."""
    cats = [f"cat{i}" for i in range(max(4, size // 16))]
    return [f"sku{i:04d}" for i in range(size)], cats


def cat_of(sku: str, size: int) -> str:
    cats = catalog(size)[1]
    return cats[int(sku[3:]) % len(cats)]


def _target(rng: random.Random, skus: list[str], cats: list[str]) -> dict:
    return {"sku": rng.choice(skus)} if rng.random() < 0.7 else {"category": rng.choice(cats)}


def gen_rules(n: int, seed: int = 1, groups: int = 12, size: int = 400) -> list[dict]:
    """n realistic rules: a mix of every type, some in exclusivity groups, some with limits."""
    rng = random.Random(seed)
    SKUS, CATS = catalog(size)
    rules = []
    for i in range(n):
        kind = rng.choices(["percent_off", "fixed_off", "buy_x_get_y", "bundle", "spend_threshold", "nth_visit"],
                           weights=[30, 20, 20, 15, 10, 5])[0]
        r = {"id": f"R{i:04d}", "type": kind, "priority": rng.randint(0, 3)}
        if rng.random() < 0.3:
            r["exclusivity_group"] = f"g{rng.randint(0, groups - 1)}"
        if rng.random() < 0.05:
            r["once_per_customer_days"] = 30
        if kind == "percent_off":
            r.update(target=_target(rng, SKUS, CATS), percent=rng.choice([5, 10, 15, 20, 25, 30, 40, 50]))
        elif kind == "fixed_off":
            r.update(target=_target(rng, SKUS, CATS), amount=rng.choice([50, 100, 200, 500, 1000]))
        elif kind == "buy_x_get_y":
            r.update(buy={"target": _target(rng, SKUS, CATS), "qty": rng.randint(1, 3)},
                     get={"target": _target(rng, SKUS, CATS), "qty": rng.randint(1, 2), "percent_off": rng.choice([50, 100])})
        elif kind == "bundle":
            r.update(items=[{"target": {"sku": rng.choice(SKUS)}, "qty": rng.randint(1, 2)}
                            for _ in range(rng.randint(2, 3))], price=rng.choice([1500, 2500, 4000, 6000]))
        elif kind == "spend_threshold":
            r.update(min_spend=rng.choice([5000, 10000, 20000]), discount=rng.choice([{"percent": 5}, {"amount": 500}]))
        else:
            r.update(n=rng.randint(2, 6), discount={"percent": 10})
        rules.append(r)
    return rules


def gen_cart(rng: random.Random, lines: int = 30, customer: str | None = None, branch: str | None = None,
             size: int = 400) -> dict:
    chosen = rng.sample(catalog(size)[0], lines)
    return {
        "customer_id": customer,
        "branch_id": branch,
        "lines": [{"line_id": f"L{i}", "sku": s, "category": cat_of(s, size),
                   "unit_price": rng.randint(100, 5000), "qty": rng.randint(1, 3)} for i, s in enumerate(chosen)],
    }
