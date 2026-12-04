# Promotion & pricing engine (Problem P3)

A pricing service that returns the **lowest valid total** for a cart under marketing-published JSON promotions, explains every decision, versions rule sets atomically, and enforces once-per-customer-per-30-days offers exactly across replicas.

Read **[docs/DESIGN.md](docs/DESIGN.md)** first (1–2 pages: hard core, consistency model, failure modes, what was left out).

## Run it

```bash
docker compose up --build        # Postgres + 2 app replicas + nginx load balancer
# API on http://localhost:8080   (interactive docs: http://localhost:8080/docs)
```

Run the live harness (golden pack, determinism, mid-load publish, 200 concurrent redemptions, exact-sum checks, 200 req/s load test) against it:

```bash
docker compose --profile harness run --rm harness
```

**Docker status.** CI (`.github/workflows/ci.yml`) runs the test suite on Linux, then builds the stack with `docker compose up --build`, starts both replicas and runs the live invariant checks (the 200 req/s latency check is skipped there because a shared CI runner is too small and noisy to measure it). I also ran the stack in a 2-vCPU GitHub Codespace: all containers healthy and checks 1-5 passed. Codespaces' container network could not reach pypi.org (a bare `python:3.12-slim` container failed the TLS handshake, independent of this project), so there I built the image from pre-downloaded wheels instead of `pip install` from the internet; on a normal network `docker compose up --build` needs nothing else.

### Without Docker (development)

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-dev.txt     # Linux/macOS: .venv/bin/python
.venv/Scripts/python -m pytest                                   # 80 tests (starts a throw-away Postgres from the venv)
.venv/Scripts/python -m harness.run_local                        # throw-away Postgres + 2 real replicas + the live harness
```

## API in 60 seconds

```bash
H='X-Admin-Token: dev-admin-token'
# 1. marketing publishes a rule set (atomic; validated; version N+1)
curl -s -XPOST localhost:8080/rulesets -H "$H" -H 'content-type: application/json' -d '{
  "rules":[
   {"id":"X","type":"buy_x_get_y","buy":{"target":{"sku":"shirt"},"qty":2},"get":{"target":{"sku":"cap"},"qty":1}},
   {"id":"Y","type":"percent_off","target":{"sku":"shirt"},"percent":40},
   {"id":"WELCOME","type":"fixed_off","target":{"sku":"cap"},"amount":100,"once_per_customer_days":30}]}'

# 2. price a cart (read-only); amounts are integer minor units
curl -s -XPOST localhost:8080/quotes -H 'content-type: application/json' -d '{
  "customer_id":"c1","branch_id":"b4",
  "lines":[{"sku":"shirt","unit_price":2000,"qty":2},{"sku":"cap","unit_price":1000,"qty":1}]}'
# -> total 3400 (Y on both shirts; greedy would give 4000) + a trace of applied/rejected rules

curl -s localhost:8080/quotes/<id>/replay            # reprice under the ORIGINAL version; "match": true
curl -s "localhost:8080/quotes/<id>/refund?lines=L1"  # what the customer actually paid for a line
curl -s -XPOST localhost:8080/quotes/<id>/redeem      # claim limited offers: 201 | 200 (replay) | 409 + re-priced quote
curl -s -XPOST localhost:8080/orders/<id>/confirm     # or /abandon (releases the claim)
curl -s -XPOST localhost:8080/simulations -H "$H" -H 'content-type: application/json' -d '{"rules":[...draft...]}'  # "what would recent orders cost under this draft?"
```

Rule types: `percent_off`, `fixed_off`, `buy_x_get_y`, `bundle`, `spend_threshold`, `nth_visit`; common fields `priority`, `exclusivity_group`, `once_per_customer_days`, `branches`. Schemas are in the OpenAPI docs and `promo/models.py`.

## Layout

| Path | What |
|---|---|
| `promo/engine.py` | pure pricing + best-price search |
| `promo/compiler.py`, `models.py`, `money.py` | indexed rule sets, validation, integer money / exact spread |
| `promo/store.py`, `service.py`, `app.py` | SQL, use-cases, HTTP |
| `tests/` | unit, property (vs brute-force oracle), concurrency (real Postgres), API |
| `harness/` | **separate from app code**: data generators, oracle, greedy baseline, 40-cart golden pack, live invariant checker + load script |

## Measured results

**Idle 12-thread laptop, 2 replicas as separate processes, Postgres 16** (`python -m harness.run_local`). Live harness, 200 req/s open-loop for 20 s, 30-line carts, 500 active rules (1,000-SKU catalog, 120 exclusivity groups): **0 errors, 200 of 200 req/s achieved, p50 8.4 ms, p95 14.2 ms, p99 34.2 ms** (server-side, measured inside the app: p50 7.0 ms, p95 12.1 ms); 3,995 of 4,000 searches proven optimal. All 14 live checks pass: 40/40 golden carts, 1,000 identical runs, quotes during 12 concurrent publishes never mix versions and 200 replays match, 200 concurrent redemptions across both replicas give exactly one winner, 300 random carts sum exactly.

**The latency number depends on spare CPU.** Pricing one 30-line cart costs about 5.5 ms of CPU, and each replica is one Python process, so 200 req/s uses most of two cores. Two other runs show the effect:

| Run | p50 | p95 | Why |
|---|---|---|---|
| Same laptop, busy and throttled (CPU benchmark ran at about half speed) | 20 ms | 159 ms | CPU contention; the same code passed on the idle machine |
| GitHub Codespaces, 2 vCPU, shared by Postgres, both replicas, nginx and the load generator | about 1,000 ms | about 2,000 ms | offered 200 req/s, achieved about 90: the box is saturated |

On the 2-vCPU box the correctness checks (1 to 5) all pass through the real two-container deployment; only the 200 req/s latency target needs more cores than it has. I tried 2 worker processes per replica once, while the laptop was busy, and saw no improvement, so I left it out; the next levers to try are more cores or more replicas. The harness prints server-side and client-side latency separately so you can tell app time from load-generator queueing.

## Known limits

- **Search is exact on realistic carts, bounded otherwise.** On very dense stress cases (hundreds of interacting rules touching one cart; e.g. a 60-SKU catalog with 500 rules) the deterministic step budget is hit: the answer is still valid and reproducible, `trace.search.exhaustive` is `false`, and p95 can exceed 50 ms there (measured ≈ 80 ms on the densest stress profile). See DESIGN §6.
- Item-level promotions are all non-stackable; spend thresholds use the list-price subtotal (DESIGN §2, §8).
- Refunds are per whole line. One shared admin token protects publish/simulate. No rule scheduling or multi-currency.
- Visit counting uses calendar-month UTC and confirmed orders only.

## What I would do with another week

1. Replace the node budget with a proper ILP/DP for the interacting-rule core (or a native extension) so dense carts are provably optimal inside 50 ms.
2. Stackable promotions and post-discount thresholds, with an exact solution via the same bound technique.
3. Rule scheduling and per-branch/channel rollouts; a `dry-run publish` that diffs two versions on recent orders (the simulation endpoint is the first step).
4. A read-through cache of customer facts (short TTL) to cut the two per-quote queries; metrics (Prometheus) and a profile-guided pass on the engine hot loop.
5. Real auth (per-role tokens/JWT) and audit log of publishes.
