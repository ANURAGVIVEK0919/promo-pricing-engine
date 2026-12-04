"""Independent brute-force pricer: the harness's source of truth for expected totals.

It shares no code with promo/engine.py or promo/compiler.py (it reads the raw
rule JSON and works unit-by-unit, not line-by-line) and it does NOT use pruning,
dominance arguments or canonical orderings.  It tries every legal combination:

  * for every exclusivity group: each member rule OR none of them,
  * every way to form buy-X-get-Y / bundle applications from concrete units,
  * every unit left alone takes the best single-unit rule (or nothing).

If the engine's pruning were ever unsound, oracle and engine would disagree
on some small cart, and the property test in test_engine_property.py fails.
"""
from __future__ import annotations

import itertools


def _bps(percent) -> int:
    return int(round(float(percent) * 100))


def _half_up(amount: int, bps: int) -> int:
    return (amount * bps + 5000) // 10000


def _matches(target: dict, unit: tuple) -> bool:
    _, sku, cat, _ = unit
    skus = set(target.get("skus", [])) | ({target["sku"]} if target.get("sku") else set())
    cats = set(target.get("categories", [])) | ({target["category"]} if target.get("category") else set())
    return sku in skus or cat in cats


def best_total(cart_lines: list[dict], rules: list[dict]) -> int:
    """cart_lines: dicts with sku/category/unit_price/qty.  Returns the lowest possible total."""
    units = []
    for li, l in enumerate(cart_lines):
        for k in range(l["qty"]):
            units.append((len(units), l["sku"], l.get("category", ""), l["unit_price"]))
    gross = sum(u[3] for u in units)

    groups: dict[str, list[dict]] = {}
    free: list[dict] = []
    for r in rules:
        g = r.get("exclusivity_group")
        (groups.setdefault(g, []) if g else free).append(r)
    choices = [[None] + members for members in groups.values()]  # None = no rule from this group

    best = gross
    for pick in itertools.product(*choices):
        active = free + [p for p in pick if p is not None]
        best = min(best, _best_for_active(tuple(units), gross, active))
    return best


def _best_for_active(units: tuple, gross: int, active: list[dict]) -> int:
    unit_rules = [r for r in active if r["type"] in ("percent_off", "fixed_off")]
    multi = [r for r in active if r["type"] in ("buy_x_get_y", "bundle")]
    order = [r for r in active if r["type"] == "spend_threshold" and gross >= r["min_spend"]]
    sum_bps = sum(_bps(r["discount"]["percent"]) for r in order if r["discount"].get("percent"))
    sum_amt = sum(r["discount"].get("amount") or 0 for r in order)

    def alone(u: tuple) -> int:
        best = 0
        for r in unit_rules:
            if _matches(r["target"], u):
                p = u[3]
                s = _half_up(p, _bps(r["percent"])) if r["type"] == "percent_off" else min(p, r["amount"])
                best = max(best, min(p, s))
        return best

    def order_part(net: int) -> int:
        return min(net, _half_up(net, sum_bps) + sum_amt) if net > 0 else 0

    # Enumerate collections of disjoint applications explicitly (no memo tricks).
    all_units = frozenset(range(len(units)))
    by_id = {u[0]: u for u in units}

    def applications(avail: frozenset):
        """Yield (value, consumed frozenset) for every single legal application."""
        for r in multi:
            if r["type"] == "buy_x_get_y":
                bx, gy = r["buy"], r["get"]
                gbps = _bps(gy.get("percent_off", 100))
                buys = [i for i in avail if _matches(bx["target"], by_id[i])]
                for B in itertools.combinations(buys, bx["qty"]):
                    rest = [i for i in avail if i not in B and _matches(gy["target"], by_id[i])]
                    min_buy = min(by_id[i][3] for i in B)
                    rest = [i for i in rest if by_id[i][3] <= min_buy]
                    for G in itertools.combinations(rest, gy["qty"]):
                        yield sum(_half_up(by_id[i][3], gbps) for i in G), frozenset(B) | frozenset(G)
            else:
                slots = r["items"]

                def rec(k, used):
                    if k == len(slots):
                        yield frozenset(used)
                        return
                    cands = [i for i in avail if i not in used and _matches(slots[k]["target"], by_id[i])]
                    for C in itertools.combinations(cands, slots[k]["qty"]):
                        yield from rec(k + 1, used | set(C))

                for consumed in rec(0, set()):
                    value = sum(by_id[i][3] for i in consumed) - r["price"]
                    if value > 0:
                        yield value, consumed

    best = [0]

    def go(avail: frozenset, app_value: int):
        # leaving `avail` alone is always legal
        s = app_value + sum(alone(by_id[i]) for i in avail)
        best[0] = max(best[0], s + order_part(gross - s))
        for value, consumed in applications(avail):
            go(avail - consumed, app_value + value)

    go(all_units, 0)
    return gross - best[0]
