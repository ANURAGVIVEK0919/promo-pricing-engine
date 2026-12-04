"""The naive baseline the problem statement warns about: 'apply the biggest saving first'.

Used to PROVE the 8 adversarial golden carts really defeat greedy.  It works on raw rule JSON
and concrete units, sharing no code with the engine.
"""
from __future__ import annotations

import itertools


def _bps(p) -> int:
    return int(round(float(p) * 100))


def _half_up(a: int, bps: int) -> int:
    return (a * bps + 5000) // 10000


def _m(target: dict, unit: tuple) -> bool:
    _, sku, cat, _ = unit
    skus = set(target.get("skus", [])) | ({target["sku"]} if target.get("sku") else set())
    cats = set(target.get("categories", [])) | ({target["category"]} if target.get("category") else set())
    return sku in skus or cat in cats


def greedy_total(lines: list[dict], rules: list[dict]) -> int:
    units = []
    for l in lines:
        for _ in range(l["qty"]):
            units.append((len(units), l["sku"], l.get("category", ""), l["unit_price"]))
    gross = sum(u[3] for u in units)
    avail = {u[0]: u for u in units}
    locked: dict[str, str] = {}  # exclusivity group -> the rule that took it
    saved = 0
    while True:
        best = None  # (value, rule_id, consumed)
        for r in rules:
            g = r.get("exclusivity_group")
            if g and locked.get(g, r["id"]) != r["id"]:
                continue
            for value, consumed in _apps(r, avail):
                if value > 0 and (best is None or value > best[0]):
                    best = (value, r, consumed)
        if best is None:
            break
        value, r, consumed = best
        saved += value
        for i in consumed:
            del avail[i]
        if r.get("exclusivity_group"):
            locked[r["exclusivity_group"]] = r["id"]
    for r in rules:  # order-level rules last (same semantics as the engine: list-price threshold)
        if r["type"] == "spend_threshold" and gross >= r["min_spend"]:
            net = gross - saved
            d = r["discount"]
            saved += min(net, _half_up(net, _bps(d["percent"])) if d.get("percent") else d["amount"])
    return gross - saved


def _apps(r: dict, avail: dict):
    ids = list(avail)
    t = r["type"]
    if t in ("percent_off", "fixed_off"):
        for i in ids:
            if _m(r["target"], avail[i]):
                p = avail[i][3]
                yield (min(p, _half_up(p, _bps(r["percent"]))) if t == "percent_off" else min(p, r["amount"])), (i,)
    elif t == "buy_x_get_y":
        bx, gy = r["buy"], r["get"]
        gbps = _bps(gy.get("percent_off", 100))
        buys = [i for i in ids if _m(bx["target"], avail[i])]
        for B in itertools.combinations(buys, bx["qty"]):
            floor_ = min(avail[i][3] for i in B)
            rest = [i for i in ids if i not in B and _m(gy["target"], avail[i]) and avail[i][3] <= floor_]
            for G in itertools.combinations(rest, gy["qty"]):
                yield sum(_half_up(avail[i][3], gbps) for i in G), B + G
    elif t == "bundle":
        def rec(k, used):
            if k == len(r["items"]):
                yield used
                return
            cands = [i for i in ids if i not in used and _m(r["items"][k]["target"], avail[i])]
            for C in itertools.combinations(cands, r["items"][k]["qty"]):
                yield from rec(k + 1, used + C)
        for used in rec(0, ()):
            yield sum(avail[i][3] for i in used) - r["price"], used
