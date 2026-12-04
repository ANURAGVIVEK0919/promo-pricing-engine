"""Live harness: drives a RUNNING deployment over HTTP and checks every invariant.

    python -m harness.run_harness --bases http://localhost:8080            # docker compose (load balancer)
    python -m harness.run_harness --bases http://localhost:8001,http://localhost:8002   # two replicas directly

Requests are spread round-robin over all --bases, so with two replica URLs every concurrency
check (versions, once-per-30-days) genuinely crosses replicas.  Exit code is 0 only if every
check passes.  Everything here is separate from the application code on purpose.
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
import random
import statistics
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx

from .gen import gen_cart, gen_rules
from .golden import build as build_golden

RESULTS: list[tuple[str, bool, str]] = []


class Cluster:
    def __init__(self, bases: list[str], token: str):
        self.bases = bases
        self.token = token
        self.client = httpx.Client(timeout=30, limits=httpx.Limits(max_connections=200, max_keepalive_connections=100))
        self._rr = itertools.count()
        self._lock = threading.Lock()

    def base(self) -> str:
        with self._lock:
            return self.bases[next(self._rr) % len(self.bases)]

    def post(self, path: str, body=None, admin=False, base=None):
        h = {"X-Admin-Token": self.token} if admin else {}
        return self.client.post((base or self.base()) + path, json=body, headers=h)

    def get(self, path: str, base=None, **params):
        return self.client.get((base or self.base()) + path, params=params)


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  - {detail}" if detail else ""), flush=True)
    return ok


def publish(cl: Cluster, rules: list[dict], note: str = "") -> int:
    r = cl.post("/rulesets", {"rules": rules, "note": note}, admin=True)
    r.raise_for_status()
    return r.json()["version"]


def money_adds_up(q: dict) -> bool:
    return (
        q["total"] == q["gross"] - q["discount"]
        and sum(l["discount"] for l in q["lines"]) == q["discount"]
        and sum(a["saving"] for a in q["trace"]["applied"]) == q["discount"]
        and all(l["net"] == l["gross"] - l["discount"] >= 0 for l in q["lines"])
    )


# ---------------------------------------------------------------------------- checks
def check_golden(cl: Cluster) -> list[dict]:
    print("\n1. Golden pack (40 carts, expected totals from the independent oracle)")
    pack = build_golden()
    publish(cl, [r for c in pack for r in c["rules"]], "golden pack")
    bad = []
    with ThreadPoolExecutor(8) as ex:
        results = list(ex.map(lambda c: cl.post("/quotes", c["cart"]).json(), pack))
    for c, q in zip(pack, results):
        if q.get("total") != c["expected_total"] or not money_adds_up(q):
            bad.append((c["name"], q.get("total"), c["expected_total"]))
    check("all 40 golden carts give the expected total", not bad, str(bad[:3]))
    wrong = [c for c in pack if c["greedy_total"] > c["expected_total"]]
    ok_wrong = all(q["total"] == c["expected_total"] < c["greedy_total"]
                   for c, q in zip(pack, results) if c in wrong)
    check(f"the {len(wrong)} carts where greedy is wrong are priced below the greedy baseline", ok_wrong)
    return pack


def check_determinism(cl: Cluster, pack: list[dict]) -> None:
    print("\n2. Determinism: the same cart priced 1,000 times")
    cart = pack[0]["cart"]
    with ThreadPoolExecutor(16) as ex:
        outs = list(ex.map(lambda _: cl.post("/quotes", cart).json(), range(1000)))
    sigs = {json.dumps({"total": o["total"], "trace": o["trace"], "lines": o["lines"]}, sort_keys=True) for o in outs}
    check("1,000 runs -> one identical total and trace", len(sigs) == 1, f"{len(sigs)} distinct")


def check_versions(cl: Cluster) -> None:
    print("\n3. Atomic publish and replay under load")

    def ruleset(n: int) -> list[dict]:
        return [{"id": f"v{n}-a", "type": "percent_off", "target": {"sku": "tee"}, "percent": min(n, 90)},
                {"id": f"v{n}-b", "type": "fixed_off", "target": {"sku": "mug"}, "amount": 10 * n}]
    publish(cl, ruleset(1), "versions test")
    cart = {"lines": [{"sku": "tee", "unit_price": 2000, "qty": 2}, {"sku": "mug", "unit_price": 1000, "qty": 2}]}
    stop = threading.Event()

    def publisher() -> None:
        for _ in range(12):
            if stop.is_set():
                return
            publish(cl, ruleset(random.randint(2, 80)), "mid-load")
            time.sleep(0.05)

    quotes: list[dict] = []
    with ThreadPoolExecutor(24) as ex:
        pub = ex.submit(publisher)
        quotes = list(ex.map(lambda _: cl.post("/quotes", cart).json(), range(600)))
        pub.result()
    # Rules of different versions have different ids ONLY by their number n, which is random,
    # so identify a version by the recorded quote.version and verify replay equality instead.
    seen_versions = {q["version"] for q in quotes}
    check("quotes were priced under several versions while publishing", len(seen_versions) > 1, f"{len(seen_versions)} versions")
    sample = random.Random(1).sample(quotes, 200)
    replays = list(ThreadPoolExecutor(16).map(lambda q: cl.get(f"/quotes/{q['quote_id']}/replay").json(), sample))
    check("replaying 200 old quotes (after newer publishes) gives matching totals and traces",
          all(r["match"] and r["version"] == q["version"] for r, q in zip(replays, sample)))
    mixed = [q for q in quotes if len({a["rule"].split("-")[0] for a in q["trace"]["applied"]}) > 1]
    check("no quote mixes rules from two versions", not mixed, f"{len(mixed)} mixed")


def check_once_per_30_days(cl: Cluster) -> None:
    print("\n4. Once per customer per 30 days across replicas")
    publish(cl, [{"id": "WELCOME", "type": "percent_off", "target": {"sku": "tee"}, "percent": 50,
                  "once_per_customer_days": 30}], "limit test")
    cust = "cust-" + uuid.uuid4().hex[:8]
    cart = {"customer_id": cust, "lines": [{"sku": "tee", "unit_price": 2000, "qty": 1}]}
    qs = [cl.post("/quotes", cart).json() for _ in range(200)]
    check("all 200 quotes show the offer (nothing is reserved at quote time)", all(q["total"] == 1000 for q in qs))
    with ThreadPoolExecutor(64) as ex:
        res = list(ex.map(lambda q: cl.post(f"/quotes/{q['quote_id']}/redeem"), qs))
    codes = [r.status_code for r in res]
    check("200 concurrent redemptions: exactly one succeeds", codes.count(201) == 1 and codes.count(409) == 199,
          f"201x{codes.count(201)} 409x{codes.count(409)} other={[c for c in codes if c not in (201, 409)]}")
    losers = [r.json() for r in res if r.status_code == 409]
    ok = all(l["repriced_quote"]["total"] == 2000 and l["repriced_quote"]["trace"]["rejected"][0]["reason"]
             == "already_redeemed_within_30_days" for l in losers)
    check("every loser is re-priced without the offer, with the reason in the trace", ok)
    winner = next(r.json() for r in res if r.status_code == 201)
    check("abandoning the winner frees the offer again",
          cl.post(f"/orders/{winner['order_id']}/abandon").json()["state"] == "ABANDONED"
          and cl.post("/quotes", cart).json()["total"] == 1000)


def check_exact_spread(cl: Cluster) -> None:
    print("\n5. Money adds up to the cent")
    publish(cl, [{"id": "T", "type": "spend_threshold", "min_spend": 1, "discount": {"amount": 1000}},
                 {"id": "P", "type": "percent_off", "target": {"category": "x"}, "percent": 12.5}], "spread test")
    rng = random.Random(5)
    bad = 0
    for _ in range(300):
        lines = [{"sku": f"s{i}", "category": "x", "unit_price": rng.randint(1, 4000), "qty": rng.randint(1, 4)}
                 for i in range(rng.randint(1, 8))]
        q = cl.post("/quotes", {"lines": lines}).json()
        bad += not money_adds_up(q)
    check("300 random carts: line discounts sum exactly to the total discount", bad == 0, f"{bad} bad")
    q = cl.post("/quotes", {"lines": [{"line_id": f"L{i}", "sku": "z", "unit_price": 1000, "qty": 1} for i in range(3)]}).json()
    r = cl.get(f"/quotes/{q['quote_id']}/refund", lines="L2").json()
    check("spread of 10.00 over three 10.00 lines is 333/333/334; refunding the 334 line pays 666",
          [l["order_discount"] for l in q["lines"]] == [333, 333, 334] and r["refund"] == 666)


def check_load(cl: Cluster, rps: int, seconds: int, size: int) -> None:
    print(f"\n6. Load: {rps} req/s for {seconds}s, 30-line carts, 500 active rules, {len(cl.bases)} replica(s)")
    rules = gen_rules(500, size=size, groups=120)
    v = publish(cl, rules, "load test")
    rng = random.Random(11)
    carts = [gen_cart(rng, 30, customer=f"c{rng.randint(1, 2000)}", size=size) for _ in range(rps * seconds)]
    lat: list[float] = []
    srv_lat: list[float] = []
    exhaustive = [0, 0]
    errors = [0]
    lock = threading.Lock()

    def one(cart: dict) -> None:
        t = time.perf_counter()
        try:
            r = cl.post("/quotes", cart)
            ms = (time.perf_counter() - t) * 1000
            ok = r.status_code == 201
            body = r.json() if ok else {}
            srv = float(r.headers.get("x-server-time-ms", "nan"))
        except Exception:
            ms, ok, body, srv = 0, False, {}, float("nan")
        with lock:
            if ok:
                lat.append(ms)
                srv_lat.append(srv)
                exhaustive[0] += body["trace"]["search"]["exhaustive"]
                exhaustive[1] += 1
            else:
                errors[0] += 1

    start = time.perf_counter()
    with ThreadPoolExecutor(96) as ex:
        for i, c in enumerate(carts):  # open loop: fire on schedule regardless of responses
            delay = start + i / rps - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            ex.submit(one, c)
    lat.sort()
    p = lambda q: lat[min(len(lat) - 1, int(len(lat) * q))]  # noqa: E731
    took = time.perf_counter() - start
    print(f"     ruleset v{v}: {len(lat)} ok, {errors[0]} errors, {len(lat)/took:.0f} req/s achieved")
    print(f"     latency ms  p50={p(.5):.1f}  p95={p(.95):.1f}  p99={p(.99):.1f}  max={lat[-1]:.1f}  mean={statistics.mean(lat):.1f}")
    srv = sorted(x for x in srv_lat if x == x)
    if srv:
        sp = lambda q: srv[min(len(srv) - 1, int(len(srv) * q))]  # noqa: E731
        print(f"     server-side ms (inside the app)  p50={sp(.5):.1f}  p95={sp(.95):.1f}  p99={sp(.99):.1f}  max={srv[-1]:.1f}")
    print(f"     offered {rps} req/s, achieved {len(lat) / took:.0f} req/s"
          + ("  <- the load generator itself could not keep up; client-side latency includes its own queueing"
             if len(lat) / took < 0.9 * rps else ""))
    print(f"     searches proven optimal: {exhaustive[0]}/{exhaustive[1]}")
    check("load run had no errors", errors[0] == 0, f"{errors[0]} errors")
    check(f"p95 under 50 ms (p95={p(.95):.1f} ms)", p(.95) < 50)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bases", default=os.environ.get("BASES", "http://localhost:8080"))
    ap.add_argument("--admin-token", default=os.environ.get("ADMIN_TOKEN", "dev-admin-token"))
    ap.add_argument("--rps", type=int, default=200)
    ap.add_argument("--seconds", type=int, default=20)
    ap.add_argument("--catalog", type=int, default=1000, help="SKUs in the load-test catalog")
    ap.add_argument("--skip-load", action="store_true")
    a = ap.parse_args()
    cl = Cluster([b.strip().rstrip("/") for b in a.bases.split(",")], a.admin_token)
    for b in cl.bases:
        for _ in range(60):
            try:
                if httpx.get(b + "/readyz", timeout=3).status_code == 200:
                    break
            except Exception:
                time.sleep(1)
        else:
            print("not ready:", b)
            return 2
    pack = check_golden(cl)
    check_determinism(cl, pack)
    check_versions(cl)
    check_once_per_30_days(cl)
    check_exact_spread(cl)
    if not a.skip_load:
        check_load(cl, a.rps, a.seconds, a.catalog)
    failed = [r for r in RESULTS if not r[1]]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
