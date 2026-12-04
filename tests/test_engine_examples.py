"""The worked examples from the problem statement, as executable tests."""
from promo.money import spread

from .helpers import applied_ids, cart, cat, price, ruleset, sku

SHIRT_CAP = cart(("shirt", "tops", 2000, 2), ("cap", "hats", 1000, 1))

RULE_X = {  # buy 2 shirts, get a cap free  (saves 1000)
    "id": "X", "type": "buy_x_get_y",
    "buy": {"target": sku("shirt"), "qty": 2},
    "get": {"target": sku("cap"), "qty": 1},
}
RULE_Y = {"id": "Y", "type": "percent_off", "target": sku("shirt"), "percent": 40}  # saves 800/shirt


def test_greedy_is_wrong():
    r = price(SHIRT_CAP, ruleset(RULE_X, RULE_Y))
    # Greedy picks X first (save 10.00) -> total 40.00.  Best is Y on both shirts: 34.00
    assert r["total"] == 3400
    assert r["trace"]["applied"] == [{"rule": "Y", "units": ["shirt#1", "shirt#2"], "saving": 1600}]
    assert {"rule": "X", "reason": "worse_total"} in r["trace"]["rejected"]
    assert r["trace"]["search"]["exhaustive"] is True


def test_x_alone_is_applied_when_it_is_the_only_rule():
    r = price(SHIRT_CAP, ruleset(RULE_X))
    assert r["total"] == 4000 and applied_ids(r) == ["X"]


def test_exclusivity_group_picks_lower_total_and_traces_the_other():
    p = {"id": "P", "type": "percent_off", "target": cat("tops"), "percent": 10, "exclusivity_group": "g"}
    q = {"id": "Q", "type": "percent_off", "target": cat("tops"), "percent": 15, "exclusivity_group": "g"}
    r = price(SHIRT_CAP, ruleset(p, q))
    assert applied_ids(r) == ["Q"]
    assert {"rule": "P", "reason": "exclusive_with:Q"} in r["trace"]["rejected"]


def test_tie_break_is_priority_then_lowest_id():
    mk = lambda i, prio: {  # noqa: E731  identical value, different id/priority
        "id": i, "type": "fixed_off", "target": sku("shirt"), "amount": 500,
        "exclusivity_group": "g", "priority": prio,
    }
    assert applied_ids(price(SHIRT_CAP, ruleset(mk("b", 0), mk("a", 0)))) == ["a"]  # lower id
    assert applied_ids(price(SHIRT_CAP, ruleset(mk("a", 0), mk("b", 5)))) == ["b"]  # higher priority
    runs = {str(price(SHIRT_CAP, ruleset(mk("b", 0), mk("a", 0)))["trace"]) for _ in range(200)}
    assert len(runs) == 1


def test_exact_spread_333_333_334():
    assert spread(1000, [1000, 1000, 1000]) == [333, 333, 334]
    c = cart(("a", "x", 1000, 1), ("b", "x", 1000, 1), ("c", "x", 1000, 1))
    rs = ruleset({"id": "T", "type": "spend_threshold", "min_spend": 1000, "discount": {"amount": 1000}})
    r = price(c, rs)
    assert [l["order_discount"] for l in r["lines"]] == [333, 333, 334]
    assert sum(l["discount"] for l in r["lines"]) == r["discount"] == 1000
    # partial return of the line that carried 334 refunds 1000 - 334 = 666 (not 1000)
    assert r["lines"][2]["net"] == 666


def test_threshold_is_on_list_price_and_nth_visit_uses_facts():
    c = cart(("a", "x", 5000, 1))
    t = {"id": "T", "type": "spend_threshold", "min_spend": 6000, "discount": {"percent": 10}}
    assert price(c, ruleset(t))["total"] == 5000
    assert {"rule": "T", "reason": "threshold_not_met"} in price(c, ruleset(t))["trace"]["rejected"]
    n = {"id": "N", "type": "nth_visit", "n": 3, "discount": {"percent": 10}}
    cc = cart(("a", "x", 5000, 1), customer="c1")
    assert price(cc, ruleset(n), visit_number=3)["total"] == 4500
    assert price(cc, ruleset(n), visit_number=2)["total"] == 5000
    assert price(c, ruleset(n))["trace"]["rejected"] == [{"rule": "N", "reason": "customer_required"}]


def test_bundle_discount_is_spread_over_member_lines_exactly():
    c = cart(("a", "x", 1000, 1), ("b", "x", 1000, 1), ("c", "x", 1000, 1))
    b = {"id": "B", "type": "bundle", "price": 2000,
         "items": [{"target": sku(s), "qty": 1} for s in "abc"]}
    r = price(c, ruleset(b))
    assert r["total"] == 2000
    assert sum(l["item_discount"] for l in r["lines"]) == 1000


def test_limit_rule_blocked_by_facts_is_rejected_with_reason():
    o = {"id": "O", "type": "percent_off", "target": sku("shirt"), "percent": 50, "once_per_customer_days": 30}
    c = cart(("shirt", "tops", 2000, 1), customer="c1")
    assert price(c, ruleset(o))["total"] == 1000
    r = price(c, ruleset(o), blocked_rules=["O"])
    assert r["total"] == 2000
    assert r["trace"]["rejected"] == [{"rule": "O", "reason": "already_redeemed_within_30_days"}]
    assert price(cart(("shirt", "tops", 2000, 1)), ruleset(o))["trace"]["rejected"][0]["reason"] == "customer_required"
