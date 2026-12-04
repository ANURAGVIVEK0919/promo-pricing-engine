"""Edge cases: money limits, caps, odd rule shapes, big quantities."""
import pytest
from pydantic import ValidationError

from promo.models import CartIn

from .helpers import applied_ids, cart, cat, price, ruleset, sku

BXGY_SAME = {"id": "B", "type": "buy_x_get_y", "buy": {"target": sku("a"), "qty": 2},
             "get": {"target": sku("a"), "qty": 1}}


def test_no_rules_no_discount():
    r = price(cart(("a", "x", 1000, 2)), ruleset())
    assert (r["total"], r["discount"], r["trace"]["applied"]) == (2000, 0, [])


def test_zero_priced_items_never_produce_negative_or_phantom_savings():
    r = price(cart(("a", "x", 0, 3)), ruleset({"id": "P", "type": "percent_off", "target": sku("a"), "percent": 50}))
    assert r["total"] == 0 and r["trace"]["applied"] == []
    assert r["trace"]["rejected"] == [{"rule": "P", "reason": "no_saving"}]


def test_fixed_discount_larger_than_price_is_capped_at_the_price():
    r = price(cart(("a", "x", 300, 2)), ruleset({"id": "F", "type": "fixed_off", "target": sku("a"), "amount": 5000}))
    assert r["total"] == 0 and r["discount"] == 600


def test_total_discount_never_exceeds_the_cart():
    r = price(cart(("a", "x", 1000, 1)), ruleset(
        {"id": "P", "type": "percent_off", "target": sku("a"), "percent": 100},
        {"id": "T", "type": "spend_threshold", "min_spend": 1, "discount": {"amount": 500}}))
    assert r["total"] == 0 and r["discount"] == 1000
    assert all(l["net"] >= 0 for l in r["lines"])


def test_order_level_percentages_add_and_are_capped():
    r = price(cart(("a", "x", 1000, 1)), ruleset(
        {"id": "T1", "type": "spend_threshold", "min_spend": 1, "discount": {"percent": 70}},
        {"id": "T2", "type": "spend_threshold", "min_spend": 1, "discount": {"percent": 60}}))
    assert r["total"] == 0 and sum(a["saving"] for a in r["trace"]["applied"]) == 1000


def test_bundle_priced_at_zero_and_bundle_not_cheaper_than_parts():
    items = [{"target": sku("a"), "qty": 1}, {"target": sku("b"), "qty": 1}]
    c = cart(("a", "x", 1000, 1), ("b", "x", 500, 1))
    assert price(c, ruleset({"id": "B", "type": "bundle", "price": 0, "items": items}))["total"] == 0
    r = price(c, ruleset({"id": "B", "type": "bundle", "price": 5000, "items": items}))
    assert r["total"] == 1500 and applied_ids(r) == []


def test_bundle_needing_two_of_the_same_sku_only_applies_when_the_cart_has_two():
    b = {"id": "B", "type": "bundle", "price": 1500, "items": [{"target": sku("a"), "qty": 2}]}
    assert price(cart(("a", "x", 1000, 1)), ruleset(b))["total"] == 1000
    assert price(cart(("a", "x", 1000, 2)), ruleset(b))["total"] == 1500
    assert price(cart(("a", "x", 1000, 5)), ruleset(b))["total"] == 4000  # two bundles (3000) + one loose unit (1000)


def test_buy_x_get_y_repeats_and_respects_max_times():
    assert price(cart(("a", "x", 1000, 6)), ruleset(BXGY_SAME))["total"] == 4000  # 2 groups of 3
    assert price(cart(("a", "x", 1000, 12)), ruleset({**BXGY_SAME, "max_times": 2}))["total"] == 10000
    assert price(cart(("a", "x", 1000, 2)), ruleset(BXGY_SAME))["total"] == 2000  # not enough units


def test_free_unit_is_the_cheapest_of_its_group():
    b = {"id": "B", "type": "buy_x_get_y", "buy": {"target": cat("x"), "qty": 2}, "get": {"target": cat("x"), "qty": 1}}
    r = price(cart(("a", "x", 2000, 1), ("b", "x", 1000, 1), ("c", "x", 500, 1)), ruleset(b))
    assert r["discount"] == 500  # the 5.00 item is free, not the 20.00 one


def test_partial_percent_on_the_free_unit():
    b = {**BXGY_SAME, "get": {"target": sku("a"), "qty": 1, "percent_off": 50}}
    assert price(cart(("a", "x", 1000, 3)), ruleset(b))["discount"] == 500


def test_percent_rounding_is_half_up_per_unit():
    r = price(cart(("a", "x", 1005, 1)), ruleset({"id": "P", "type": "percent_off", "target": sku("a"), "percent": 12.5}))
    assert r["discount"] == 126  # 125.625 -> 126
    r = price(cart(("a", "x", 1001, 1)), ruleset({"id": "P", "type": "percent_off", "target": sku("a"), "percent": 50}))
    assert r["discount"] == 501  # 500.5 -> 501


def test_a_rule_can_target_sku_and_category_and_lists():
    c = cart(("a", "x", 1000, 1), ("b", "y", 1000, 1), ("c", "z", 1000, 1))
    r = price(c, ruleset({"id": "P", "type": "percent_off", "percent": 10,
                          "target": {"skus": ["a"], "categories": ["y"]}}))
    assert r["discount"] == 200


def test_large_quantities_are_fast_and_exact():
    r = price(cart(("a", "x", 1000, 1000)), ruleset(BXGY_SAME))
    assert r["total"] == 667_000 and r["trace"]["search"]["exhaustive"]


def test_branch_restricted_rule_is_rejected_elsewhere():
    rule = {"id": "P", "type": "percent_off", "target": sku("a"), "percent": 10, "branches": ["b1"]}
    assert price(cart(("a", "x", 1000, 1), branch="b1"), ruleset(rule))["total"] == 900
    r = price(cart(("a", "x", 1000, 1), branch="b2"), ruleset(rule))
    assert r["total"] == 1000 and r["trace"]["rejected"] == [{"rule": "P", "reason": "branch_not_eligible"}]


def test_exclusivity_with_a_dominated_rule_still_reports_it():
    big = {"id": "A", "type": "percent_off", "target": sku("a"), "percent": 30, "exclusivity_group": "g"}
    small = {"id": "B", "type": "percent_off", "target": sku("a"), "percent": 10, "exclusivity_group": "g"}
    r = price(cart(("a", "x", 1000, 1)), ruleset(big, small))
    assert applied_ids(r) == ["A"] and {"rule": "B", "reason": "exclusive_with:A"} in r["trace"]["rejected"]


def test_search_budget_exhaustion_is_reported_never_silent():
    from promo.engine import price_cart
    rules = ruleset(*[{"id": f"B{i}", "type": "buy_x_get_y", "buy": {"target": cat("x"), "qty": 3},
                       "get": {"target": cat("x"), "qty": 1}} for i in range(3)])
    c = cart(*[(f"s{i}", "x", 1000 + 10 * i, 2) for i in range(30)])
    r = price_cart(c, rules, node_budget=300)
    assert r["trace"]["search"]["exhaustive"] is False
    assert r["total"] <= r["gross"]  # still a valid, deterministic answer
    assert price_cart(c, rules, node_budget=300) == r


# ---- input validation --------------------------------------------------------------
@pytest.mark.parametrize("lines", [
    [],                                                             # empty cart
    [{"sku": "a", "unit_price": -1, "qty": 1}],                      # negative price
    [{"sku": "a", "unit_price": 100, "qty": 0}],                     # zero qty
    [{"sku": "a", "unit_price": 10.5, "qty": 1}],                    # floats are not money
    [{"sku": "", "unit_price": 100, "qty": 1}],                      # empty sku
    [{"sku": "a", "unit_price": 100, "qty": 1, "bogus": 1}],         # unknown field
    [{"line_id": "L", "sku": "a", "unit_price": 1, "qty": 1}] * 2,   # duplicate line ids
    [{"sku": "a", "unit_price": 1, "qty": 1000}] * 6,                # > 5000 units
])
def test_bad_carts_are_rejected(lines):
    with pytest.raises(ValidationError):
        CartIn.model_validate({"lines": lines})


def test_same_sku_on_two_lines_gets_distinct_line_ids():
    c = CartIn.model_validate({"lines": [{"sku": "a", "unit_price": 1, "qty": 1}] * 3})
    assert [l.line_id for l in c.lines] == ["a", "a-2", "a-3"]


@pytest.mark.parametrize("rule", [
    {"id": "x", "type": "percent_off", "target": {"sku": "a"}, "percent": 0},        # 0%
    {"id": "x", "type": "percent_off", "target": {"sku": "a"}, "percent": 101},      # >100%
    {"id": "x", "type": "percent_off", "target": {"sku": "a"}, "percent": 10.123},   # >2 decimals
    {"id": "x", "type": "percent_off", "target": {}, "percent": 10},                  # empty target
    {"id": "x", "type": "fixed_off", "target": {"sku": "a"}, "amount": 0},
    {"id": "x", "type": "bundle", "items": [], "price": 100},
    {"id": "x", "type": "spend_threshold", "min_spend": 100, "discount": {}},         # no discount
    {"id": "x", "type": "spend_threshold", "min_spend": 100, "discount": {"percent": 5, "amount": 5}},
    {"id": "x", "type": "nope"},                                                      # unknown type
    {"id": "", "type": "fixed_off", "target": {"sku": "a"}, "amount": 5},             # empty id
    {"id": "x", "type": "fixed_off", "target": {"sku": "a"}, "amount": 5, "typo": 1},  # unknown field
])
def test_bad_rules_are_rejected_at_publish_time(rule):
    from promo.models import RuleSetIn
    with pytest.raises(ValidationError):
        RuleSetIn.model_validate({"rules": [rule]})


def test_duplicate_rule_ids_are_rejected():
    from promo.models import RuleSetIn
    r = {"id": "x", "type": "fixed_off", "target": {"sku": "a"}, "amount": 5}
    with pytest.raises(ValidationError):
        RuleSetIn.model_validate({"rules": [r, r]})
