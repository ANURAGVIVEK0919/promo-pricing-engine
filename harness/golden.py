"""The golden pack: 40 carts with exactly-known best totals, 8+ of them where greedy is wrong.

Expected totals come from the independent brute-force oracle (harness/oracle.py), never from
the engine.  Each case is written with bare names (sku "shirt", rule "X") and then namespaced
(`g07_shirt`, `g07_X`) and scoped to its own branch (`g07`), so all 40 cases can be published as
ONE rule set and quoted against the same running service without interfering with each other.

    python -m harness.golden     # regenerates harness/golden.json
"""
from __future__ import annotations

import json
import random

from .greedy import greedy_total
from .oracle import best_total


# ---------------------------------------------------------------- namespacing
def _target(case: int, t: dict) -> dict:
    p = f"g{case:02d}_"
    out = {}
    for k, v in t.items():
        out[k] = [p + x for x in v] if k in ("skus", "categories") else p + v
    return out


def namespace(case: int, rules: list[dict], lines: list[dict]) -> tuple[list[dict], list[dict]]:
    p = f"g{case:02d}_"
    nr = []
    for r in rules:
        r = dict(r, id=p + r["id"], branches=[p.rstrip("_")])  # branch scope isolates order-level rules too
        if r.get("exclusivity_group"):
            r["exclusivity_group"] = p + r["exclusivity_group"]
        if "target" in r:
            r["target"] = _target(case, r["target"])
        if "buy" in r:
            r["buy"] = dict(r["buy"], target=_target(case, r["buy"]["target"]))
            r["get"] = dict(r["get"], target=_target(case, r["get"]["target"]))
        if "items" in r:
            r["items"] = [dict(i, target=_target(case, i["target"])) for i in r["items"]]
        nr.append(r)
    nl = [dict(l, line_id=p + l["sku"], sku=p + l["sku"], category=p + l["category"]) for l in lines]
    return nr, nl


# ---------------------------------------------------------------- rule shorthands
def bxgy(i, buy, bq, get, gq, pct=100, **kw):
    return {"id": i, "type": "buy_x_get_y", "buy": {"target": {"sku": buy}, "qty": bq},
            "get": {"target": {"sku": get}, "qty": gq, "percent_off": pct}, **kw}


def pct_off(i, sku, p, **kw):
    return {"id": i, "type": "percent_off", "target": {"sku": sku}, "percent": p, **kw}


def line(sku, cat, price, qty):
    return {"sku": sku, "category": cat, "unit_price": price, "qty": qty}


# ---------------------------------------------------------------- the two families
def adversarial(k: int) -> tuple[list[dict], list[dict]]:
    """'Buy 2 shirts, get a cap free' (X) vs 'N% off shirts' (Y).  X is the single biggest
    first move (the cap is dear), but taking it uses up the shirts Y needed -> greedy loses."""
    shirt = 1500 + 500 * (k % 4)
    cap = int(2 * shirt * 0.3)
    rules = [bxgy("X", "shirt", 2, "cap", 1), pct_off("Y", "shirt", 35 + 5 * (k % 4))]
    return rules, [line("shirt", "tops", shirt, 2), line("cap", "hats", cap, 1 + k % 2)]


def mixed(rng: random.Random) -> tuple[list[dict], list[dict]]:
    """A small random cart with 2-4 random rules of every type (groups, priorities, thresholds)."""
    skus = ["a", "b", "c"]
    lines = [line(s, "x" if s != "c" else "y", rng.choice([500, 800, 1000, 1500, 2000, 2500]), rng.randint(1, 3))
             for s in skus[: rng.randint(2, 3)]]
    if sum(l["qty"] for l in lines) > 6:
        lines[-1]["qty"] = 1
    rules = []
    for i in range(rng.randint(2, 4)):
        kind = rng.choice(["percent_off", "fixed_off", "buy_x_get_y", "bundle", "spend_threshold"])
        r: dict = {"id": f"r{i}", "priority": rng.randint(0, 2)}
        if rng.random() < 0.4:
            r["exclusivity_group"] = "grp"
        s = rng.choice(skus)
        if kind == "percent_off":
            r.update(type=kind, target={"sku": s}, percent=rng.choice([10, 20, 25, 40, 50]))
        elif kind == "fixed_off":
            r.update(type=kind, target={"sku": s}, amount=rng.choice([100, 250, 500]))
        elif kind == "buy_x_get_y":
            r.update(type=kind, buy={"target": {"sku": s}, "qty": rng.randint(1, 2)},
                     get={"target": {"sku": rng.choice(skus)}, "qty": 1, "percent_off": rng.choice([50, 100])})
        elif kind == "bundle":
            r.update(type=kind, price=rng.choice([1500, 2500, 3500]),
                     items=[{"target": {"sku": x}, "qty": 1} for x in rng.sample(skus, 2)])
        else:
            r.update(type=kind, min_spend=rng.choice([1000, 3000, 5000]),
                     discount=rng.choice([{"percent": 10}, {"amount": 300}]))
        rules.append(r)
    return rules, lines


# ---------------------------------------------------------------- the pack
def build() -> list[dict]:
    cases: list[dict] = []

    def add(name: str, rules: list[dict], lines: list[dict]) -> None:
        n = len(cases)
        rules, lines = namespace(n, rules, lines)
        total = best_total(lines, rules)
        cases.append({"name": f"{name}_{n:02d}", "rules": rules,
                      "cart": {"branch_id": f"g{n:02d}", "lines": lines},
                      "expected_total": total, "greedy_total": greedy_total(lines, rules)})

    for k in range(8):
        add("greedy_wrong", *adversarial(k))
    rng = random.Random(2027)
    while len(cases) < 40:
        add("mixed", *mixed(rng))
    for c in cases[:8]:
        assert c["greedy_total"] > c["expected_total"], f"{c['name']} does not defeat greedy"
    return cases


if __name__ == "__main__":
    pack = build()
    wrong = sum(c["greedy_total"] > c["expected_total"] for c in pack)
    print(f"{len(pack)} cases; greedy is wrong on {wrong} of them")
    with open("harness/golden.json", "w") as f:
        json.dump(pack, f, indent=1)
