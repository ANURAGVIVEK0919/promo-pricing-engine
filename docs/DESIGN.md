# Promotion & pricing engine: design (P3)

## 1. The hard core (named before any code)

1. **Best-price stacking is a combinatorial search, not a greedy pick.** Each unit can be used by one promotion, buy-X-get-Y and bundles consume *groups* of units, and exclusivity groups allow one rule each. "Take the biggest saving first" loses: on the statement's cart it picks X (saves 10.00, total 40.00) and misses Y (saves 16.00, total 34.00).
2. **A once-per-30-days claim must be exact across replicas** while quoting stays read-only. Two branches pricing the same customer in the same second must produce exactly one winner.
3. **Pricing must not wait on the database**, and every quote must be reproducible months later.
4. **Money must add up to the cent** when an order-level discount is spread over lines (so partial returns refund correctly).

## 2. Semantics (assumptions, stated so they can be challenged)

- All money is integer minor units. Percentages are integer basis points. Percent discounts round **half up per unit**.
- *Item-level* rules (`percent_off`, `fixed_off`, `buy_x_get_y`, `bundle`) **consume** the units they touch. *Order-level* rules (`spend_threshold`, `nth_visit`) never consume units. Their percentages add, round once, and are capped at the net subtotal.
- The spend threshold is checked on the **list-price** subtotal. This keeps the problem exactly solvable: the order-level discount becomes a monotone function of the item-level saving, so maximising item savings is optimal.
- In buy-X-get-Y the free units are the **cheapest of their group** (price ≤ every buy unit).
- Ties: same total, so the first solution in order *higher priority, then lower rule id* wins. Quotes are byte-identical across runs.
- `once_per_customer_days` is a limit on any rule. `nth_visit` counts the customer's **confirmed** orders this calendar month (UTC) + 1.

## 3. Components

```
 client ─► nginx (round robin) ─► app1 ┐                     ┌───────────────────────────┐
                                  app2 ┼──► PostgreSQL ◄─────┤ rule_sets (immutable)     │
   harness/ (load, invariants) ──►      │   (only shared      │ rule_set_pointer (1 row)  │
                                        │    state)           │ quotes (req+facts+resp)   │
   inside one app process:              │                     │ orders, rule_claims       │
   api.py → service.py → engine.py ◄────┘                     └───────────────────────────┘
                 │          (pure: no I/O)   compiler.py (indexed, immutable, cached per version)
                 └─► store.py (all SQL)
```
`engine.py` is pure: `(cart, compiled rules, facts) → quote`. No clock, no randomness, no DB. That is what makes replay and 1,000-run determinism provable. Replicas are stateless and share nothing but Postgres.

## 4. Data model

`rule_sets(version PK, rules jsonb, checksum)` immutable · `rule_set_pointer(id=1, version)` · `quotes(id, version, request, facts, response, total)` · `orders(id, quote_id UNIQUE, state HELD|CONFIRMED|ABANDONED, hold_expires_at)` · `rule_claims(PK(customer_id, rule_id), order_id, state HELD|COMMITTED|RELEASED, window_days, claimed_at, hold_expires_at)`.

## 5. Consistency model (chosen on purpose)

| Concern | Mechanism | Guarantee |
|---|---|---|
| Publish | One transaction: `SELECT … FOR UPDATE` on the pointer row → insert version N+1 → move the pointer | Atomic across replicas. A quote reads the pointer **once** and prices wholly under that version, so rules from two versions never mix. A bad rule set fails validation first and publishes nothing. |
| Replay | A quote stores its request, version **and a snapshot of customer facts** (visit number, blocked offers) | `GET /quotes/{id}/replay` reprices under the original version and facts, and must equal the stored result. |
| Once-per-30-days | **One atomic statement**: `INSERT … ON CONFLICT (customer, rule) DO UPDATE … WHERE <claim is free>` | Postgres serialises concurrent claimers on that row: exactly one of N wins, on any number of replicas, with no global lock. Claims are taken in sorted rule order, so there are no deadlocks. |
| Claim lifecycle | quote: read-only, nothing reserved → **redeem**: order HELD + claims HELD (15 min) → **confirm**: COMMITTED → **abandon**: RELEASED. | A claim is reserved at redeem time. An abandoned order releases it immediately. An order nobody finishes **expires lazily** (the `WHERE` treats an expired hold as free), so no reaper process is needed. |
| Loser of a race | Redeem returns **409** with the cart **re-priced without the offer** and the reason in the trace | The customer is never charged for a discount they didn't get. |
| Idempotency | `orders.quote_id UNIQUE` | Redeeming one quote twice (or 20 times at once) yields one order. |

## 6. The search (and why it fits the latency budget)

Rules are compiled once per version and **indexed by sku and category**, so a cart only looks at rules that can match. Pricing then runs in memory and holds no DB connection. Per quote the database is touched only for a pointer read, up to two small indexed customer-facts queries (skipped when no rule needs them) and one insert so the quote can be replayed.

Search = branch-and-bound over exclusivity-group choices (outer) and over applications of buy-X-get-Y/bundle rules (inner). Single-unit rules fold into a per-unit baseline. Pruning uses an optimistic per-unit potential bound, dominated and useless group options are dropped, and identical sub-problems are cached. **Correctness evidence:** a separate brute-force oracle (`harness/oracle.py`, shares no code with the engine) is compared with the engine on hundreds of random carts and rule sets (Hypothesis), and the test suite was shown to fail when the bound was deliberately broken.

The search has a **deterministic step budget** (not wall-clock). If it is exhausted (only on extreme carts with hundreds of interacting rules) the best solution found so far is returned and `trace.search.exhaustive` is `false`. Output stays reproducible, and latency stays bounded.

## 7. Failure modes

| Failure | Handling |
|---|---|
| Replica killed mid-redeem | The order insert and claims are one transaction: all or nothing. Nothing leaks, and a retry is idempotent. |
| Client abandons after redeem | Hold expires (or `abandon` is called); offer returns to the customer. |
| Two replicas start together | Schema init takes `pg_advisory_xact_lock`, released at commit (a bug found by actually starting two replicas). |
| Marketing publishes while quotes are in flight | Quotes use the version read at their start; replay uses the stored version. |
| DB briefly unavailable | `/readyz` fails; quotes return 5xx and nothing is half-written (single-statement inserts). |
| Pathological cart | Step budget bounds CPU; quantity (≤1000/line) and units (≤5000/cart) are validated. |

## 8. Deliberately left out (and the risk that remains)

- **Stackable item-level promotions** (all item-level rules consume units). Risk: marketing cannot express "10% on top of a bundle".
- **Order-level thresholds on the post-discount subtotal.** It would couple the two levels and make exact optimisation harder; documented, not hidden.
- **Auth beyond one admin token**, rule scheduling (valid-from/to), multi-currency, partial-quantity returns (whole-line refunds only).
- **Provably optimal search on every adversarial cart.** Exact on realistic carts; bounded and flagged otherwise.
