"""HTTP contract: status codes, auth, error shapes.  Uses the real app on a real Postgres."""
import pytest
from fastapi.testclient import TestClient

from promo.app import create_app

ADMIN = {"X-Admin-Token": "dev-admin-token"}
RULE = {"id": "P", "type": "percent_off", "target": {"sku": "tee"}, "percent": 10}
OFFER = {"id": "O", "type": "percent_off", "target": {"sku": "tee"}, "percent": 50, "once_per_customer_days": 30}
CART = {"customer_id": "c1", "lines": [{"sku": "tee", "unit_price": 2000, "qty": 1}]}


@pytest.fixture()
def client(svc):
    with TestClient(create_app(svc)) as c:
        yield c


def test_health_and_ready(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"status": "ready", "ruleset_version": 0}


def test_publish_requires_the_admin_token(client):
    assert client.post("/rulesets", json={"rules": [RULE]}).status_code == 401
    assert client.post("/rulesets", json={"rules": [RULE]}, headers={"X-Admin-Token": "nope"}).status_code == 401
    assert client.post("/simulations", json={"rules": []}).status_code == 401
    r = client.post("/rulesets", json={"rules": [RULE], "note": "first"}, headers=ADMIN)
    assert r.status_code == 201 and r.json()["version"] == 1


def test_invalid_rule_set_is_rejected_and_nothing_is_published(client):
    bad = {"id": "x", "type": "percent_off", "target": {"sku": "a"}, "percent": 500}
    assert client.post("/rulesets", json={"rules": [RULE, bad]}, headers=ADMIN).status_code == 422
    assert client.get("/rulesets/current").json()["version"] == 0  # atomic: all or nothing


def test_quote_flow_and_error_codes(client):
    client.post("/rulesets", json={"rules": [RULE]}, headers=ADMIN)
    q = client.post("/quotes", json=CART)
    assert q.status_code == 201 and q.json()["total"] == 1800 and q.json()["version"] == 1
    qid = q.json()["quote_id"]
    assert client.get(f"/quotes/{qid}").json()["total"] == 1800
    assert client.get(f"/quotes/{qid}/replay").json()["match"] is True
    assert client.get("/quotes/00000000-0000-0000-0000-000000000000").status_code == 404
    assert client.get("/quotes/garbage").status_code == 404
    assert client.post("/quotes", json={"lines": []}).status_code == 422
    assert client.post("/quotes", json={"lines": [{"sku": "a", "unit_price": 1.5, "qty": 1}]}).status_code == 422
    assert client.get("/rulesets/99").status_code == 404


def test_redeem_conflict_has_a_stable_error_shape(client):
    client.post("/rulesets", json={"rules": [OFFER]}, headers=ADMIN)
    q1 = client.post("/quotes", json=CART).json()
    q2 = client.post("/quotes", json=CART).json()
    r1 = client.post(f"/quotes/{q1['quote_id']}/redeem")
    assert r1.status_code == 201 and r1.json()["state"] == "HELD" and r1.json()["claimed_rules"] == ["O"]
    assert client.post(f"/quotes/{q1['quote_id']}/redeem").status_code == 200  # idempotent
    r2 = client.post(f"/quotes/{q2['quote_id']}/redeem")
    body = r2.json()
    assert r2.status_code == 409 and body["error"] == "OFFER_ALREADY_REDEEMED" and body["rules"] == ["O"]
    assert body["repriced_quote"]["total"] == 2000
    oid = r1.json()["order_id"]
    assert client.post(f"/orders/{oid}/confirm").json()["state"] == "CONFIRMED"
    assert client.get(f"/orders/{oid}").json()["state"] == "CONFIRMED"
    assert client.post(f"/orders/{oid}/abandon").status_code == 409


def test_refund_endpoint_validation(client):
    client.post("/rulesets", json={"rules": []}, headers=ADMIN)
    q = client.post("/quotes", json={"lines": [{"line_id": "L1", "sku": "a", "unit_price": 500, "qty": 2}]}).json()
    assert client.get(f"/quotes/{q['quote_id']}/refund", params={"lines": "L1"}).json()["refund"] == 1000
    assert client.get(f"/quotes/{q['quote_id']}/refund", params={"lines": "nope"}).status_code == 404
    assert client.get(f"/quotes/{q['quote_id']}/refund", params={"lines": "L1,L1"}).status_code == 422
    assert client.get(f"/quotes/{q['quote_id']}/refund").status_code == 422


def test_simulation_endpoint(client):
    client.post("/rulesets", json={"rules": [RULE]}, headers=ADMIN)
    q = client.post("/quotes", json=CART).json()
    o = client.post(f"/quotes/{q['quote_id']}/redeem").json()
    client.post(f"/orders/{o['order_id']}/confirm")
    draft = {"rules": [{**RULE, "percent": 50}]}
    s = client.post("/simulations", json=draft, headers=ADMIN).json()
    assert s["carts"] == 1 and s["delta"] == -800
    assert client.post("/simulations?source=bogus", json=draft, headers=ADMIN).status_code == 422
