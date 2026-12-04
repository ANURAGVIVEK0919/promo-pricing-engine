"""Property tests: the engine must equal an exhaustive oracle on random small carts,
and must keep its invariants (exact sums, determinism, order independence)."""
import random

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from promo.compiler import compile_rules
from promo.engine import price_cart
from promo.models import CartIn, RuleSetIn

from harness.oracle import best_total

SKUS = ["a", "b", "c"]
CATS = {"a": "x", "b": "x", "c": "y"}


def targets():
    return st.one_of(
        st.sampled_from(SKUS).map(lambda s: {"sku": s}),
        st.sampled_from(["x", "y"]).map(lambda c: {"category": c}),
        st.lists(st.sampled_from(SKUS), min_size=2, max_size=2, unique=True).map(lambda s: {"skus": s}),
    )


@st.composite
def rules_strategy(draw):
    n = draw(st.integers(1, 4))
    rules = []
    for i in range(n):
        kind = draw(st.sampled_from(["percent_off", "fixed_off", "buy_x_get_y", "bundle", "spend_threshold"]))
        r = {"id": f"r{i}", "type": kind, "priority": draw(st.integers(-1, 2))}
        if draw(st.booleans()):
            r["exclusivity_group"] = draw(st.sampled_from(["g1", "g2"]))
        if kind == "percent_off":
            r.update(target=draw(targets()), percent=draw(st.sampled_from([5, 10, 12.5, 33.33, 40, 50, 100])))
        elif kind == "fixed_off":
            r.update(target=draw(targets()), amount=draw(st.integers(1, 1500)))
        elif kind == "buy_x_get_y":
            r.update(
                buy={"target": draw(targets()), "qty": draw(st.integers(1, 2))},
                get={"target": draw(targets()), "qty": draw(st.integers(1, 2)),
                     "percent_off": draw(st.sampled_from([50, 100]))},
            )
        elif kind == "bundle":
            r.update(
                items=[{"target": draw(targets()), "qty": draw(st.integers(1, 2))} for _ in range(draw(st.integers(1, 2)))],
                price=draw(st.integers(0, 3000)),
            )
        else:
            r.update(min_spend=draw(st.integers(1, 6000)),
                     discount=draw(st.sampled_from([{"percent": 10}, {"amount": 300}, {"percent": 7.5}])))
        rules.append(r)
    return rules


@st.composite
def carts_strategy(draw):
    lines, total_units = [], 0
    for _ in range(draw(st.integers(1, 3))):
        qty = draw(st.integers(1, 3))
        total_units += qty
        s = draw(st.sampled_from(SKUS))
        lines.append({"sku": s, "category": CATS[s], "unit_price": draw(st.integers(0, 4000)), "qty": qty})
    if total_units > 6:  # keep the oracle fast
        lines = lines[:1]
    # unique line ids
    for i, l in enumerate(lines):
        l["line_id"] = f"L{i}"
    return lines


def _compile(rules):
    return compile_rules(RuleSetIn.model_validate({"rules": rules}), 1)


@settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(rules_strategy(), carts_strategy())
def test_engine_matches_exhaustive_oracle(rules, lines):
    result = price_cart(CartIn.model_validate({"lines": lines}), _compile(rules))
    assert result["trace"]["search"]["exhaustive"] is True
    assert result["total"] == best_total(lines, rules)


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(rules_strategy(), carts_strategy(), st.integers(0, 10_000))
def test_invariants_exact_sums_determinism_and_order_independence(rules, lines, seed):
    cart = CartIn.model_validate({"lines": lines})
    rs = _compile(rules)
    r1 = price_cart(cart, rs)

    # money adds up exactly, in integers, and nothing goes negative
    assert r1["total"] == r1["gross"] - r1["discount"] >= 0
    assert sum(l["discount"] for l in r1["lines"]) == r1["discount"]
    assert sum(a["saving"] for a in r1["trace"]["applied"]) == r1["discount"]
    for l in r1["lines"]:
        assert l["item_discount"] + l["order_discount"] == l["discount"] <= l["gross"]
        assert l["net"] == l["gross"] - l["discount"] >= 0

    # same input -> byte-identical output
    assert price_cart(cart, rs) == r1

    # rule input order and line order do not change the best total
    rr = rules[:]
    random.Random(seed).shuffle(rr)
    ll = lines[:]
    random.Random(seed + 1).shuffle(ll)
    r2 = price_cart(CartIn.model_validate({"lines": ll}), _compile(rr))
    assert r2["total"] == r1["total"]
