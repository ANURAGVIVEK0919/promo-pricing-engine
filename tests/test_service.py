"""Stateful behaviour against a real Postgres: versions, replay, claims, concurrency."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from promo.models import RuleSetIn
from promo.service import ServiceError

from .helpers import cart, sku

OFFER = {"id": "WELCOME", "type": "percent_off", "target": sku("shirt"), "percent": 50,
         "once_per_customer_days": 30}


def rs(*rules, note=""):
    return RuleSetIn.model_validate({"rules": list(rules), "note": note})


def shirt_cart(customer="c1", branch=None):
    return cart(("shirt", "tops", 2000, 1), customer=customer, branch=branch)


# --------------------------------------------------------------------------- versions
def test_publish_increments_version_and_quote_records_it(svc):
    assert svc.publish(rs(OFFER))["version"] == 1
    q = svc.quote(shirt_cart())
    assert q["version"] == 1 and q["total"] == 1000
    assert svc.publish(rs())["version"] == 2
    assert svc.quote(shirt_cart())["version"] == 2


def test_replay_uses_the_original_version_and_matches(svc):
    svc.publish(rs({"id": "V1", "type": "percent_off", "target": sku("shirt"), "percent": 10}))
    old = svc.quote(shirt_cart())
    svc.publish(rs({"id": "V2", "type": "percent_off", "target": sku("shirt"), "percent": 50}))
    assert svc.quote(shirt_cart())["total"] == 1000  # new quotes use v2
    rp = svc.replay(old["quote_id"])
    assert rp["match"] is True and rp["version"] == 1
    assert rp["total"] == old["total"] == 1800


def test_replay_is_stable_even_after_customer_state_changed(svc):
    svc.publish(rs(OFFER))
    q = svc.quote(shirt_cart())
    _, o = svc.redeem(q["quote_id"])
    svc.confirm(o["order_id"])  # now the customer HAS used the offer
    assert svc.replay(q["quote_id"])["match"] is True  # facts were snapshotted at quote time


def test_quotes_during_concurrent_publishes_never_mix_versions(svc):
    # every version has rule ids unique to it; a quote may only ever contain ONE version's ids
    def ruleset_v(n):
        return rs({"id": f"v{n}-a", "type": "percent_off", "target": sku("shirt"), "percent": n},
                  {"id": f"v{n}-b", "type": "fixed_off", "target": sku("cap"), "amount": 10 * n})
    svc.publish(ruleset_v(1))
    c = cart(("shirt", "tops", 2000, 2), ("cap", "hats", 1000, 2))

    def publisher():
        for n in range(2, 12):
            svc.publish(ruleset_v(n))

    def quoter(_):
        return svc.quote(c)

    with ThreadPoolExecutor(12) as ex:
        pub = ex.submit(publisher)
        quotes = list(ex.map(quoter, range(150)))
        pub.result()
    for q in quotes:
        versions = {a["rule"].split("-")[0] for a in q["trace"]["applied"]}
        assert versions == {f"v{q['version']}"}
        assert svc.replay(q["quote_id"])["match"] is True


def test_a_new_version_is_compiled_once_even_when_many_requests_arrive_together(svc, store, monkeypatch):
    import promo.service as service_mod
    v = svc.publish(rs(OFFER))["version"]
    other_replica = service_mod.PromoService(store)  # cold cache, like a replica that did not publish
    calls = []
    real = service_mod.compile_rules
    monkeypatch.setattr(service_mod, "compile_rules", lambda *a, **k: calls.append(1) or real(*a, **k))
    with ThreadPoolExecutor(30) as ex:
        sets = list(ex.map(lambda _: other_replica.compiled(v), range(30)))
    assert len(calls) == 1
    assert all(s is sets[0] for s in sets)


# --------------------------------------------------------------------------- redemption
def test_two_branches_same_second_exactly_one_redeems_other_repriced(svc):
    svc.publish(rs(OFFER))
    q1, q2 = svc.quote(shirt_cart(branch="b4")), svc.quote(shirt_cart(branch="b9"))
    assert q1["total"] == q2["total"] == 1000
    with ThreadPoolExecutor(2) as ex:
        out = list(ex.map(lambda q: _try(svc.redeem, q["quote_id"]), [q1, q2]))
    wins = [o for o in out if o[0] == 201]
    losses = [o for o in out if isinstance(o[1], ServiceError)]
    assert len(wins) == 1 and len(losses) == 1
    err = losses[0][1]
    assert err.status == 409 and err.code == "OFFER_ALREADY_REDEEMED"
    repriced = err.extra["repriced_quote"]
    assert repriced["total"] == 2000
    assert repriced["trace"]["rejected"] == [{"rule": "WELCOME", "reason": "already_redeemed_within_30_days"}]
    # ...and the repriced order can be redeemed normally
    assert svc.redeem(repriced["quote_id"])[0] == 201


def test_200_concurrent_redemptions_exactly_one_succeeds(svc):
    svc.publish(rs(OFFER))
    quotes = [svc.quote(shirt_cart()) for _ in range(200)]
    with ThreadPoolExecutor(40) as ex:
        out = list(ex.map(lambda q: _try(svc.redeem, q["quote_id"]), quotes))
    assert sum(1 for o in out if o[0] == 201) == 1
    assert sum(1 for o in out if isinstance(o[1], ServiceError) and o[1].status == 409) == 199
    with svc.store.pool.connection() as c:
        assert c.execute("SELECT count(*) AS n FROM rule_claims WHERE state='HELD'").fetchone()["n"] == 1
        assert c.execute("SELECT count(*) AS n FROM orders").fetchone()["n"] == 1  # losers rolled back


def test_same_quote_redeemed_concurrently_makes_one_order(svc):
    svc.publish(rs(OFFER))
    q = svc.quote(shirt_cart())
    with ThreadPoolExecutor(20) as ex:
        out = list(ex.map(lambda _: svc.redeem(q["quote_id"]), range(20)))
    assert sorted(s for s, _ in out).count(201) == 1
    assert len({o["order_id"] for _, o in out}) == 1


def test_different_customers_do_not_block_each_other(svc):
    svc.publish(rs(OFFER))
    qs = [svc.quote(shirt_cart(customer=f"c{i}")) for i in range(30)]
    with ThreadPoolExecutor(30) as ex:
        out = list(ex.map(lambda q: svc.redeem(q["quote_id"])[0], qs))
    assert out == [201] * 30


def test_abandon_releases_claim_immediately(svc):
    svc.publish(rs(OFFER))
    _, o = svc.redeem(svc.quote(shirt_cart())["quote_id"])
    assert svc.quote(shirt_cart())["total"] == 2000  # held: offer is hidden from this customer
    assert svc.abandon(o["order_id"])["state"] == "ABANDONED"
    assert svc.quote(shirt_cart())["total"] == 1000  # released: offer is back
    assert svc.abandon(o["order_id"])["state"] == "ABANDONED"  # idempotent
    with pytest.raises(ServiceError) as e:
        svc.confirm(o["order_id"])
    assert e.value.code == "ORDER_ABANDONED"


def test_expired_hold_frees_the_claim_without_any_api_call(store):
    from promo.service import PromoService
    s = PromoService(store, hold_seconds=1)
    s.publish(rs(OFFER))
    _, o = s.redeem(s.quote(shirt_cart())["quote_id"])
    assert s.quote(shirt_cart())["total"] == 2000
    import time
    time.sleep(1.3)
    assert s.quote(shirt_cart())["total"] == 1000  # lazily expired
    status, _ = s.redeem(s.quote(shirt_cart())["quote_id"])
    assert status == 201  # someone else can claim it
    with pytest.raises(ServiceError) as e:
        s.confirm(o["order_id"])  # the first order's hold is gone
    assert e.value.code == "HOLD_EXPIRED"


def test_confirm_commits_for_the_window_then_offer_returns_after_30_days(svc):
    svc.publish(rs(OFFER))
    _, o = svc.redeem(svc.quote(shirt_cart())["quote_id"])
    assert svc.confirm(o["order_id"])["state"] == "CONFIRMED"
    assert svc.confirm(o["order_id"])["state"] == "CONFIRMED"  # idempotent
    assert svc.quote(shirt_cart())["total"] == 2000
    with svc.store.pool.connection() as c:  # time travel: the claim is 31 days old
        c.execute("UPDATE rule_claims SET claimed_at = now() - interval '31 days'")
    assert svc.quote(shirt_cart())["total"] == 1000
    assert svc.redeem(svc.quote(shirt_cart())["quote_id"])[0] == 201


def test_nth_visit_counts_confirmed_orders_this_month(svc):
    svc.publish(rs({"id": "V3", "type": "nth_visit", "n": 3, "discount": {"percent": 10}}))
    c = cart(("a", "x", 1000, 1), customer="vip")
    totals = []
    for _ in range(4):
        q = svc.quote(c)
        totals.append(q["total"])
        _, o = svc.redeem(q["quote_id"])
        svc.confirm(o["order_id"])
    assert totals == [1000, 1000, 900, 1000]  # only the 3rd visit


def test_unlimited_rules_never_conflict(svc):
    svc.publish(rs({"id": "P", "type": "percent_off", "target": sku("shirt"), "percent": 10}))
    qs = [svc.quote(shirt_cart()) for _ in range(50)]
    with ThreadPoolExecutor(20) as ex:
        out = list(ex.map(lambda q: svc.redeem(q["quote_id"])[0], qs))
    assert out == [201] * 50


# --------------------------------------------------------------------------- misc
def test_refund_of_a_line_is_what_was_paid_for_it(svc):
    svc.publish(rs({"id": "T", "type": "spend_threshold", "min_spend": 1000, "discount": {"amount": 1000}}))
    q = svc.quote(cart(("a", "x", 1000, 1), ("b", "x", 1000, 1), ("c", "x", 1000, 1)))
    assert svc.refund(q["quote_id"], ["c"])["refund"] == 666  # carried 334 of the discount
    assert svc.refund(q["quote_id"], ["a", "b", "c"])["refund"] == q["total"] == 2000
    with pytest.raises(ServiceError):
        svc.refund(q["quote_id"], ["zzz"])


def test_simulation_reprices_old_orders_under_a_draft(svc):
    svc.publish(rs({"id": "P", "type": "percent_off", "target": sku("shirt"), "percent": 10}))
    for i in range(5):
        _, o = svc.redeem(svc.quote(shirt_cart(customer=f"c{i}"))["quote_id"])
        svc.confirm(o["order_id"])
    sim = svc.simulate(rs({"id": "D", "type": "percent_off", "target": sku("shirt"), "percent": 50}))
    assert sim["carts"] == 5 and sim["revenue_before"] == 5 * 1800 and sim["revenue_after"] == 5 * 1000
    assert sim["delta"] == -4000 and sim["rules_applied"] == {"D": 5}
    assert svc.store.current_version() == 1  # nothing was published


def test_unknown_ids_are_404_not_500(svc):
    for fn in (svc.get_quote, svc.replay, svc.get_order, svc.confirm, svc.abandon, svc.redeem):
        with pytest.raises(ServiceError) as e:
            fn("not-a-uuid")
        assert e.value.status == 404


def _try(fn, *a):
    try:
        status, body = fn(*a)
        return status, body
    except ServiceError as e:
        return e.status, e
