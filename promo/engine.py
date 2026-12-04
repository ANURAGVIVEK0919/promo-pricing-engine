"""The pricing engine: best-price promotion stacking.

This module is PURE: no I/O, no clock, no randomness, no global state.  Given
(cart, compiled rule set, customer facts) it returns the same result every time,
which is what makes `GET /quotes/{id}/replay` and 1,000-run determinism possible.

THE HARD CORE (see docs/DESIGN.md):
  Choose which promotions apply to which units so the customer's total is the
  LOWEST possible, where
    * each unit can be consumed by at most ONE item-level promotion,
    * at most ONE rule per exclusivity group is active,
    * buy-X-get-Y / bundle promotions consume a *group* of units together.
  Greedy ("apply the biggest saving first") is wrong because a promotion that
  looks best locally can steal units a better combination needed.

SEARCH
  outer loop : one choice per exclusivity group (in priority order)
  inner loop : depth-first branch-and-bound over *applications* of the
               multi-unit rules (buy-X-get-Y, bundle).  Single-unit rules
               (percent/fixed) are folded into a per-unit "baseline" saving b[t]
               because they never interact except through unit consumption.
  bound      : every unit can save at most `pot[t]`; if (value so far + the sum
               of potentials of the units left + max order-level discount) cannot
               beat the incumbent, the branch is cut.
  determinism: rules and enumeration are in a fixed total order; ties are won by
               the FIRST solution found, i.e. higher priority, then lower rule id.
  budget     : the number of search nodes is capped (not wall-clock time, so the
               answer is reproducible).  If the cap is hit the best solution found
               so far is returned and trace.search.exhaustive is false.
"""
from __future__ import annotations

import sys
from collections import defaultdict
from dataclasses import dataclass
from typing import Iterator, Optional

from .compiler import ITEM_MULTI, ITEM_UNIT, ORDER, CompiledRuleSet, CRule
from .models import CartIn, Facts
from .money import apply_bps, spread

DEFAULT_NODE_BUDGET = 4_000
RULE_STEP_CAP = 800  # steps one rule may spend at one search node
sys.setrecursionlimit(max(sys.getrecursionlimit(), 6000))


@dataclass
class _Type:
    """A cart line seen by the solver: `count` interchangeable units at one price."""

    line_id: str
    sku: str
    category: str
    price: int
    count: int


class _Budget(Exception):
    """The global search-step budget is spent: stop and return the best found so far."""


class _RuleCap(Exception):
    """One rule used up its per-node step allowance: move on to the next rule."""


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def unit_saving(rule: CRule, price: int) -> int:
    """Saving a single-unit rule gives ONE unit of this price (never more than the price)."""
    if rule.kind == "percent_off":
        return min(price, apply_bps(price, rule.bps))
    return min(price, rule.amount)  # fixed_off


def order_discount_parts(rules: list[CRule], net: int) -> list[tuple[CRule, int]]:
    """Order-level discount on the net subtotal after item-level discounts.

    Percentages of all active order-level rules are SUMMED and rounded once
    (so the whole thing is monotone in `net`, which the pruning relies on),
    fixed amounts are added, and the total is capped at `net`.  The total is
    then attributed back to individual rules with the exact-sum spread.
    """
    if not rules or net <= 0:
        return [(r, 0) for r in rules]
    pct_total = apply_bps(net, sum(r.bps for r in rules))
    pct_parts = spread(pct_total, [r.bps for r in rules]) if pct_total else [0] * len(rules)
    raw = [pct_parts[i] + rules[i].amount for i in range(len(rules))]
    total = min(net, sum(raw))
    parts = raw if total == sum(raw) else spread(total, raw)
    return list(zip(rules, parts))


def order_discount_total(sum_bps: int, sum_amount: int, net: int) -> int:
    """Same total as order_discount_parts, in O(1) (used on the hot path)."""
    if net <= 0:
        return 0
    return min(net, apply_bps(net, sum_bps) + sum_amount)


# --------------------------------------------------------------------------
# the searcher
# --------------------------------------------------------------------------
class _Searcher:
    def __init__(self, types: list[_Type], gross: int, budget: int, match: dict[str, tuple[tuple[int, ...], ...]]):
        self.types = types
        self.T = len(types)
        self.price = [t.price for t in types]
        self.count0 = [t.count for t in types]
        self.gross = gross
        self.budget = budget
        self.match = match  # rule id -> per-slot tuple of matching type indexes
        self.nodes = 0
        self.best_total = -1
        self.best: Optional[tuple] = None  # (active rules, apps, combo b[], brule[])
        self.exhaustive = True
        self.seen: set = set()

    # -- budget -------------------------------------------------------------
    def _tick(self, cost: int = 1) -> None:
        """Charge `cost` steps (heavier operations cost more, so the budget bounds real CPU time)."""
        self.nodes += cost
        if self.nodes > self.budget:
            raise _Budget

    def _step(self, meter: list) -> None:
        """Every unit of enumeration work is metered, so the budget really bounds CPU time."""
        self.nodes += 1
        meter[0] += 1
        if self.nodes > self.budget:
            raise _Budget
        if meter[0] > RULE_STEP_CAP:
            raise _RuleCap

    def _ms(self, cands: list[int], qty: int, avail: list[int], meter: list, i: int = 0) -> Iterator[tuple]:
        """Every way to pick `qty` units from the types in `cands` (type t at most avail[t]
        units), as tuples of (type, count).  Each multiset is produced exactly once."""
        if qty == 0:
            yield ()
            return
        for k in range(i, len(cands)):
            t = cands[k]
            for q in range(min(avail[t], qty), 0, -1):
                self._step(meter)
                for rest in self._ms(cands, qty - q, avail, meter, k + 1):
                    yield ((t, q),) + rest

    # -- top level ----------------------------------------------------------
    def _rule_pot(self, r: CRule) -> list[int]:
        """Most one unit of each type can save through rule r (an optimistic bound)."""
        pot = [0] * self.T
        if r.kind in ITEM_UNIT:
            for t in self.match[r.id][0]:
                pot[t] = unit_saving(r, self.price[t])
        elif r.kind == "buy_x_get_y":
            for t in self.match[r.id][1]:
                pot[t] = apply_bps(self.price[t], r.bps)
        elif r.kind == "bundle":
            pot = self._bundle_pot(r)
        return pot

    def _bundle_pot(self, r: CRule) -> list[int]:
        """A bundle saves (sum_members - P).  Spread over its members that is at most
        price * (S_max - P) / S_max per unit, where S_max is the dearest possible member sum
        (the bound only gets tighter than 'a unit saves at most its price')."""
        pot = [0] * self.T
        s_max = 0
        for k, slot in enumerate(self.match[r.id]):
            dearest = sorted((t for t in slot), key=lambda t: -self.price[t])
            need = r.slots[k].qty
            for t in dearest:
                take = min(need, self.count0[t])
                s_max += take * self.price[t]
                need -= take
                if need == 0:
                    break
            if need:  # the cart cannot fill this slot at all: the bundle can never apply
                return pot
        if s_max <= r.amount:
            return pot
        for slot in self.match[r.id]:
            for t in slot:
                pot[t] = -(-self.price[t] * (s_max - r.amount) // s_max)  # ceil: stay an upper bound
        return pot

    def _dominated(self, a: CRule, b: CRule) -> bool:
        """Unit rule `a` makes unit rule `b` pointless (same group): a ranks first and saves at
        least as much on every unit b touches.  Swapping b for a can never lower any unit's saving."""
        if a.kind not in ITEM_UNIT or b.kind not in ITEM_UNIT or a.key >= b.key:
            return False
        ma, mb = set(self.match[a.id][0]), self.match[b.id][0]
        return all(t in ma and unit_saving(a, self.price[t]) >= unit_saving(b, self.price[t]) for t in mb)

    def _useless(self, o: CRule, fb: list[int], fb_rule: list) -> bool:
        """A single-unit rule that an always-active rule already matches or beats on every unit
        it touches can never change any unit's saving (nor win a tie), so exclusivity
        choices involving it are irrelevant."""
        if o.kind not in ITEM_UNIT:
            return False
        for t in self.match[o.id][0]:
            sv = unit_saving(o, self.price[t])
            if sv > fb[t] or (sv == fb[t] and (fb_rule[t] is None or o.key < fb_rule[t].key)):
                return False
        return True

    def run(self, rules: list[CRule]) -> None:
        T = self.T
        self.rpot = {r.id: self._rule_pot(r) for r in rules}
        self.benefit = benefit = {r.id: sum(c * p for c, p in zip(self.count0, self.rpot[r.id])) for r in rules}
        grouped: dict[str, list[CRule]] = defaultdict(list)
        free: list[CRule] = []
        for r in rules:
            (grouped[r.group] if r.group else free).append(r)
        # drop dominated options, then try the most promising option of each group first
        # (ties by priority, then id) so a strong incumbent exists early and bounds bite.
        # best always-active (ungrouped) single-unit saving per type, and which rule attains it
        fb = [0] * T
        fb_rule: list[Optional[CRule]] = [None] * T
        for r in free:
            if r.kind in ITEM_UNIT:
                for t in self.match[r.id][0]:
                    sv = unit_saving(r, self.price[t])
                    if sv > fb[t]:
                        fb[t], fb_rule[t] = sv, r
        groups: list[list[CRule]] = []
        for name in grouped:
            opts = [
                b for b in grouped[name]
                if not any(self._dominated(a, b) for a in grouped[name] if a is not b)
                and not self._useless(b, fb, fb_rule)
            ]
            if opts:
                groups.append(sorted(opts, key=lambda r: (-benefit[r.id], r.key)))
        groups.sort(key=lambda g: (-benefit[g[0].id], g[0].key))
        self.free, self.groups = free, groups
        G = len(groups)

        def vmax(vs: list[list[int]]) -> list[int]:
            return [max(col) for col in zip(*vs)] if vs else [0] * T

        self.free_pot = vmax([self.rpot[r.id] for r in free])
        self.gmax = [vmax([self.rpot[r.id] for r in g]) for g in groups]
        self.gmax_bps = [max([r.bps if r.kind in ORDER else 0 for r in g]) for g in groups]
        self.gmax_amt = [max([r.amount if r.kind in ORDER else 0 for r in g]) for g in groups]
        self.free_bps = sum(r.bps for r in free if r.kind in ORDER)
        self.free_amt = sum(r.amount for r in free if r.kind in ORDER)
        # suffix_*[g] = optimistic contribution of groups g..G-1
        self.suffix_pot = [[0] * T for _ in range(G + 1)]
        self.suffix_bps = [0] * (G + 1)
        self.suffix_amt = [0] * (G + 1)
        for g in range(G - 1, -1, -1):
            self.suffix_pot[g] = [x if x >= y else y for x, y in zip(self.suffix_pot[g + 1], self.gmax[g])]
            self.suffix_bps[g] = self.suffix_bps[g + 1] + self.gmax_bps[g]
            self.suffix_amt[g] = self.suffix_amt[g + 1] + self.gmax_amt[g]
        try:
            self._choose(0, [], self.free_pot, self.free_bps, self.free_amt)
        except (_Budget, RecursionError):
            self.exhaustive = False

    def _choose(self, gi: int, chosen: list[CRule], pot: list[int], bps: int, amt: int) -> None:
        """Branch and bound over exclusivity-group choices.

        `pot`/`bps`/`amt` describe the rules chosen so far plus the always-active ones; the
        undecided groups are added optimistically (every rule of theirs active) via the
        precomputed suffix maxima, so the bound costs one vector max per node."""
        self._tick(3)
        G = len(self.groups)
        if gi == G:
            self._solve_combo(sorted(self.free + chosen, key=lambda r: r.key))
            return
        sp = self.suffix_pot[gi]
        ub = 0
        for c, x, y in zip(self.count0, pot, sp):
            ub += c * (x if x >= y else y)
        ub += order_discount_total(bps + self.suffix_bps[gi], amt + self.suffix_amt[gi], self.gross)
        if ub <= self.best_total:
            return
        for opt in self.groups[gi]:
            rp = self.rpot[opt.id]
            npot = [x if x >= y else y for x, y in zip(pot, rp)]
            chosen.append(opt)
            self._choose(
                gi + 1, chosen, npot,
                bps + (opt.bps if opt.kind in ORDER else 0),
                amt + (opt.amount if opt.kind in ORDER else 0),
            )
            chosen.pop()

    def _solve_combo(self, active: list[CRule]) -> None:
        self._tick(10)
        T, price = self.T, self.price
        unit_rules = [r for r in active if r.kind in ITEM_UNIT]
        multi = sorted((r for r in active if r.kind in ITEM_MULTI), key=lambda r: (-self.benefit[r.id], r.key))
        order = [r for r in active if r.kind in ORDER]

        # baseline: the best single-unit rule per type (ties: first in key order)
        b = [0] * T
        brule: list[Optional[CRule]] = [None] * T
        for r in unit_rules:
            for t in self.match[r.id][0]:
                s = unit_saving(r, price[t])
                if s > b[t]:
                    b[t], brule[t] = s, r

        # potentials: the most one unit of type t can possibly save, using rules multi[j:]
        pot_from: list[list[int]] = [[] for _ in range(len(multi) + 1)]
        pot_from[len(multi)] = b[:]
        for j in range(len(multi) - 1, -1, -1):
            arr = pot_from[j + 1][:]
            r = multi[j]
            if r.kind == "buy_x_get_y":
                for t in self.match[r.id][1]:
                    arr[t] = max(arr[t], apply_bps(price[t], r.bps))
            else:
                rp = self.rpot[r.id]
                arr = [x if x >= y else y for x, y in zip(arr, rp)]
            pot_from[j] = arr

        self.sum_bps = sum(r.bps for r in order)
        self.sum_amt = sum(r.amount for r in order)
        # two group choices that give the same baseline, the same multi-unit rules and the same
        # order-level discount have identical optima: solve only the first (it also wins ties)
        sig = (tuple(b), tuple(r.id for r in multi), self.sum_bps, self.sum_amt)
        if sig in self.seen:
            return
        self.seen.add(sig)
        self.o_full = order_discount_total(self.sum_bps, self.sum_amt, self.gross)
        self.multi, self.b, self.pot_from = multi, b, pot_from
        self.active, self.brule = active, brule

        root_ub = sum(c * p for c, p in zip(self.count0, pot_from[0])) + self.o_full
        if root_ub <= self.best_total:
            return
        base0 = sum(c * x for c, x in zip(self.count0, b))
        self._dfs(0, None, self.count0, 0, base0, [], {})

    # -- the branch and bound -------------------------------------------------
    def _consider(self, s_items: int, apps: list) -> None:
        total = s_items + order_discount_total(self.sum_bps, self.sum_amt, self.gross - s_items)
        if total > self.best_total:  # strict: first found wins ties
            self.best_total = total
            self.best = (self.active, tuple(apps), self.b, self.brule)

    def _dfs(self, start: int, last_key, counts: list[int], app_value: int, base_sum: int, apps: list, times: dict) -> None:
        self._tick()
        self._consider(app_value + base_sum, apps)
        multi, b = self.multi, self.b
        s_now = app_value + base_sum
        for j in range(start, len(multi)):
            # pot_from[j] only shrinks as j grows, so once rule j (and every later rule)
            # cannot beat the incumbent we can stop looking at this node altogether
            pf = self.pot_from[j]
            ub_j = s_now + self.o_full
            for t in range(self.T):
                ub_j += counts[t] * (pf[t] - b[t])
            if ub_j <= self.best_total:
                break
            r = multi[j]
            if r.max_times is not None and times.get(j, 0) >= r.max_times:
                continue
            try:
                self._explore_rule(j, r, start, last_key, counts, app_value, base_sum, apps, times)
            except _RuleCap:
                self.exhaustive = False  # this rule was only partly explored at this node

    def _explore_rule(self, j: int, r: CRule, start: int, last_key, counts: list[int],
                      app_value: int, base_sum: int, apps: list, times: dict) -> None:
        b, pf = self.b, self.pot_from[j]
        for alloc in self._allocs(r, counts, [0]):
            # applications are generated in non-decreasing order -> each SET once
            if j == start and last_key is not None and alloc < last_key:
                continue
            value, consumed = self._value(r, alloc)
            opp = 0
            for t, q in consumed:
                opp += q * b[t]
            if value - opp <= 0:  # never better than leaving these units alone
                continue
            new_counts = counts[:]
            for t, q in consumed:
                new_counts[t] -= q
            new_value = app_value + value
            ub = new_value + self.o_full
            for t in range(self.T):
                ub += new_counts[t] * pf[t]
            if ub <= self.best_total:
                continue
            t2 = dict(times)
            t2[j] = times.get(j, 0) + 1
            apps.append((r, alloc))
            self._dfs(j, alloc, new_counts, new_value, base_sum - opp, apps, t2)
            apps.pop()

    # -- application enumeration / valuation --------------------------------
    def _allocs(self, r: CRule, counts: list[int], meter: list) -> Iterator[tuple]:
        st = self.match[r.id]
        if r.kind == "buy_x_get_y":
            x, y = r.slots[0].qty, r.slots[1].qty
            for buy in self._ms(list(st[0]), x, counts, meter):
                min_buy = min(self.price[t] for t, _ in buy)
                avail = counts[:]
                for t, q in buy:
                    avail[t] -= q
                # the free units are the CHEAPEST of the group: price <= every buy unit
                gc = [t for t in st[1] if self.price[t] <= min_buy and avail[t] > 0]
                for get in self._ms(gc, y, avail, meter):
                    yield (buy, get)
        else:
            yield from self._bundle(r, st, counts, 0, meter)

    def _bundle(self, r: CRule, st, avail: list[int], i: int, meter: list) -> Iterator[tuple]:
        if i == len(st):
            yield ()
            return
        for ms in self._ms(list(st[i]), r.slots[i].qty, avail, meter):
            av2 = avail[:]
            for t, q in ms:
                av2[t] -= q
            for rest in self._bundle(r, st, av2, i + 1, meter):
                yield (ms,) + rest

    def _value(self, r: CRule, alloc: tuple) -> tuple[int, list[tuple[int, int]]]:
        price = self.price
        consumed = [tq for part in alloc for tq in part]
        if r.kind == "buy_x_get_y":
            value = sum(q * apply_bps(price[t], r.bps) for t, q in alloc[1])
        else:
            value = sum(q * price[t] for t, q in consumed) - r.amount
        return value, consumed


# --------------------------------------------------------------------------
# public API
# --------------------------------------------------------------------------
def _reject_reason_for_eligibility(
    r: CRule, cart: CartIn, facts: Facts, gross: int, matched: bool
) -> Optional[str]:
    if not matched:
        return "not_matching"  # silent: caller drops these
    if r.branches is not None and cart.branch_id not in r.branches:
        return "branch_not_eligible"
    if r.limit_days is not None:
        if cart.customer_id is None:
            return "customer_required"
        if r.id in facts.blocked_rules:
            return f"already_redeemed_within_{r.limit_days}_days"
    if r.kind == "spend_threshold" and gross < r.min_spend:
        return "threshold_not_met"
    if r.kind == "nth_visit":
        if cart.customer_id is None or facts.visit_number is None:
            return "customer_required"
        if facts.visit_number != r.nth:
            return "visit_number_mismatch"
    return None


def _could_save_alone(r: CRule, types: list[_Type], slot_match: tuple) -> bool:
    if r.kind in ITEM_UNIT:
        return any(unit_saving(r, types[t].price) > 0 for t in slot_match[0])
    if r.kind == "buy_x_get_y":
        return any(apply_bps(types[t].price, r.bps) > 0 for t in slot_match[1])
    if r.kind == "bundle":
        return any(types[t].price > 0 for slot in slot_match for t in slot)
    return True  # order-level rules with net > 0


def price_cart(
    cart: CartIn,
    ruleset: CompiledRuleSet,
    facts: Optional[Facts] = None,
    node_budget: int = DEFAULT_NODE_BUDGET,
) -> dict:
    """Price a cart.  Returns a JSON-able dict (lines, totals, trace)."""
    facts = facts or Facts()
    types = [_Type(l.line_id, l.sku, l.category, l.unit_price, l.qty) for l in cart.lines]
    gross = sum(t.price * t.count for t in types)

    # 1. eligibility: drop irrelevant rules, record why others are rejected
    sku_idx: dict[str, list[int]] = defaultdict(list)
    cat_idx: dict[str, list[int]] = defaultdict(list)
    for i, t in enumerate(types):
        sku_idx[t.sku].append(i)
        cat_idx[t.category].append(i)
    rejected: dict[str, str] = {}
    eligible: list[CRule] = []
    match: dict[str, tuple[tuple[int, ...], ...]] = {}
    for r in ruleset.candidates({t.sku for t in types}, {t.category for t in types}):
        if r.kind in ORDER:
            slot_match: tuple = ()
            matched = True
        else:
            slot_match = tuple(
                tuple(sorted({i for k in sl.skus for i in sku_idx.get(k, ())}
                             | {i for k in sl.cats for i in cat_idx.get(k, ())}))
                for sl in r.slots
            )
            matched = all(slot_match)
        reason = _reject_reason_for_eligibility(r, cart, facts, gross, matched)
        if reason == "not_matching":
            continue
        if reason:
            rejected[r.id] = reason
            continue
        match[r.id] = slot_match
        eligible.append(r)

    # 2. search
    s = _Searcher(types, gross, node_budget, match)
    s.run(eligible)
    assert s.best is not None  # the empty solution is always considered
    active, apps, b, brule = s.best

    # 3. materialise: give concrete unit ids, per-unit savings, per-line item discounts
    T = len(types)
    next_unit = [1] * T
    consumed_total = [0] * T
    line_item = [0] * T
    applied: dict[str, dict] = {}

    def take(t: int, q: int) -> list[str]:
        ids = [f"{types[t].line_id}#{n}" for n in range(next_unit[t], next_unit[t] + q)]
        next_unit[t] += q
        consumed_total[t] += q
        return ids

    def record(rule: CRule, units: list[str], saving: int) -> None:
        e = applied.setdefault(rule.id, {"rule": rule.id, "units": [], "saving": 0})
        e["units"].extend(units)
        e["saving"] += saving

    for rule, alloc in apps:
        if rule.kind == "buy_x_get_y":
            ids: list[str] = []
            for t, q in alloc[0]:
                ids += take(t, q)
            saving = 0
            for t, q in alloc[1]:
                ids += take(t, q)
                per = apply_bps(types[t].price, rule.bps)
                line_item[t] += per * q
                saving += per * q
            record(rule, ids, saving)
        else:  # bundle: discount spread over member units in proportion to price
            members: list[tuple[int, int]] = []  # (type, price) per unit
            ids = []
            for part in alloc:
                for t, q in part:
                    ids += take(t, q)
                    members += [(t, types[t].price)] * q
            value = sum(p for _, p in members) - rule.amount
            for (t, _), share in zip(members, spread(value, [p for _, p in members])):
                line_item[t] += share
            record(rule, ids, value)
    for t in range(T):
        rem = types[t].count - consumed_total[t]
        if rem and b[t] > 0 and brule[t] is not None:
            record(brule[t], take(t, rem), b[t] * rem)
            line_item[t] += b[t] * rem

    item_total = sum(line_item)
    net = gross - item_total
    parts = order_discount_parts([r for r in active if r.kind in ORDER], net)
    order_total = 0
    for rule, d in parts:
        if d > 0:
            applied[rule.id] = {"rule": rule.id, "units": [], "saving": d, "scope": "order"}
            order_total += d

    # 4. spread the order-level discount over lines so partial returns refund correctly
    line_net = [types[t].price * types[t].count - line_item[t] for t in range(T)]
    line_order = spread(order_total, line_net)

    lines = []
    for t, ty in enumerate(types):
        lg = ty.price * ty.count
        lines.append(
            {
                "line_id": ty.line_id,
                "sku": ty.sku,
                "unit_price": ty.price,
                "qty": ty.count,
                "gross": lg,
                "item_discount": line_item[t],
                "order_discount": line_order[t],
                "discount": line_item[t] + line_order[t],
                "net": lg - line_item[t] - line_order[t],
            }
        )

    # 5. explain every rule that matched the cart but did not apply
    chosen_in_group = {r.group: r.id for r in active if r.group}
    for r in eligible:
        if r.id in applied:
            continue
        g = r.group
        if g and chosen_in_group.get(g) != r.id and chosen_in_group.get(g) in applied:
            rejected[r.id] = f"exclusive_with:{chosen_in_group[g]}"
        elif _could_save_alone(r, types, match[r.id]):
            rejected[r.id] = "worse_total"  # it matched and could save, but a better combination won
        else:
            rejected[r.id] = "no_saving"  # e.g. zero-priced items, or order discount on a free cart

    key = {r.id: r.key for r in ruleset.rules}
    total = gross - item_total - order_total
    return {
        "version": ruleset.version,
        "currency_unit": "minor",
        "gross": gross,
        "discount": item_total + order_total,
        "total": total,
        "lines": lines,
        "trace": {
            "applied": sorted(applied.values(), key=lambda e: key[e["rule"]]),
            "rejected": [{"rule": k, "reason": v} for k, v in sorted(rejected.items())],
            "version": ruleset.version,
            "search": {"nodes": s.nodes, "exhaustive": s.exhaustive},
        },
    }
