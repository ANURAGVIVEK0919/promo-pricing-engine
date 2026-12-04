"""The 40-cart golden pack at engine level (the harness runs the same pack over HTTP)."""
from harness.golden import build
from promo.compiler import compile_rules
from promo.engine import price_cart
from promo.models import CartIn, RuleSetIn

PACK = build()


def test_pack_has_40_carts_and_at_least_8_where_greedy_is_wrong():
    assert len(PACK) == 40
    assert sum(c["greedy_total"] > c["expected_total"] for c in PACK) >= 8


def test_every_golden_cart_matches_the_oracle_and_is_exhaustive():
    for c in PACK:  # each case alone: its own rule set
        rs = compile_rules(RuleSetIn.model_validate({"rules": c["rules"]}), 1)
        r = price_cart(CartIn.model_validate(c["cart"]), rs)
        assert r["total"] == c["expected_total"], c["name"]
        assert r["trace"]["search"]["exhaustive"], c["name"]


def test_all_cases_published_together_do_not_interfere():
    every = [r for c in PACK for r in c["rules"]]
    rs = compile_rules(RuleSetIn.model_validate({"rules": every}), 1)
    for c in PACK:
        assert price_cart(CartIn.model_validate(c["cart"]), rs)["total"] == c["expected_total"], c["name"]


def test_the_same_cart_priced_1000_times_gives_identical_total_and_trace():
    c = PACK[0]
    rs = compile_rules(RuleSetIn.model_validate({"rules": c["rules"]}), 1)
    cart = CartIn.model_validate(c["cart"])
    first = price_cart(cart, rs)
    assert all(price_cart(cart, rs) == first for _ in range(1000))
