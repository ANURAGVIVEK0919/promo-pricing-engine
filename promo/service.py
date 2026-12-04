"""Use-cases.  Orchestrates the pure engine and the Postgres store.

THE REDEMPTION LIFECYCLE (answers "where is the once-per-30-days claim reserved,
and what happens if the order is abandoned?"):

    quote  --(read only, nothing reserved)-->  price shown to the customer
    redeem --(ONE transaction)-->  order HELD  +  one claim row per limited rule
                                   claim is HELD for HOLD_SECONDS
    confirm  -> claims become COMMITTED (counted for the whole window)
    abandon  -> claims become RELEASED (free again immediately)
    nobody calls anything -> the HELD claim simply expires (lazy; no reaper needed)

Quoting stays read-only: it only *looks at* claims to hide offers the customer
has already used.  The authoritative check is the atomic claim at redeem time.
"""
from __future__ import annotations

import threading
import uuid
from typing import Any, Optional

import psycopg

from .compiler import CompiledRuleSet, checksum_of, compile_rules
from .engine import price_cart
from .models import CartIn, Facts, RuleSetIn
from .store import Store


class ServiceError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra


def _iso(v: Any) -> Any:
    return v.isoformat() if hasattr(v, "isoformat") else v


def order_view(o: dict, rules: Optional[list[str]] = None) -> dict:
    view = {
        "order_id": str(o["id"]),
        "quote_id": str(o["quote_id"]),
        "state": o["state"],
        "total": o["total"],
        "hold_expires_at": _iso(o["hold_expires_at"]),
        "confirmed_at": _iso(o["confirmed_at"]),
    }
    if rules is not None:
        view["claimed_rules"] = rules
    return view


class PromoService:
    def __init__(self, store: Store, hold_seconds: int = 900):
        self.store = store
        self.hold_seconds = hold_seconds
        self._cache: dict[int, CompiledRuleSet] = {}  # versions are immutable -> safe forever
        self._lock = threading.Lock()

    # -- rule sets ----------------------------------------------------------
    def compiled(self, version: int) -> CompiledRuleSet:
        rs = self._cache.get(version)
        if rs is not None:
            return rs
        with self._lock:  # single-flight: a new version is compiled once, not once per waiting request
            rs = self._cache.get(version)
            if rs is not None:
                return rs
            row = self.store.get_rule_set(version)
            if row is None:
                raise ServiceError(404, "RULESET_NOT_FOUND", f"rule set v{version} does not exist")
            rs = compile_rules(RuleSetIn.model_validate({"rules": row["rules"]}), version)
            self._cache[version] = rs
            return rs

    def publish(self, rule_set: RuleSetIn) -> dict:
        rules_json = [r.model_dump(mode="json") for r in rule_set.rules]
        checksum = checksum_of(rules_json)
        version = self.store.publish(rules_json, checksum, rule_set.note)
        self._cache[version] = compile_rules(rule_set, version)
        return {"version": version, "rules": len(rules_json), "checksum": checksum}

    def get_ruleset(self, version: Optional[int]) -> dict:
        v = self.store.current_version() if version is None else version
        row = self.store.get_rule_set(v)
        if row is None:
            raise ServiceError(404, "RULESET_NOT_FOUND", f"rule set v{v} does not exist")
        return {"version": v, "checksum": row["checksum"], "note": row["note"],
                "created_at": _iso(row["created_at"]), "rules": row["rules"]}

    # -- quotes -------------------------------------------------------------
    def _facts(self, cart: CartIn, rs: CompiledRuleSet, extra_blocked: tuple[str, ...] = ()) -> Facts:
        visit: Optional[int] = None
        blocked: set[str] = set(extra_blocked)
        if cart.customer_id and rs.needs_customer_facts:
            limited = [r.id for r in rs.rules if r.limit_days]
            visit, from_db = self.store.customer_facts(cart.customer_id, limited)
            blocked |= set(from_db)
        return Facts(visit_number=visit, blocked_rules=sorted(blocked))

    def quote(self, cart: CartIn, extra_blocked: tuple[str, ...] = ()) -> dict:
        version = self.store.current_version()  # read ONCE: the whole quote uses this version
        rs = self.compiled(version)
        facts = self._facts(cart, rs, extra_blocked)
        result = price_cart(cart, rs, facts)  # pure CPU; holds no DB connection
        qid = str(uuid.uuid4())
        self.store.insert_quote(qid, version, cart.customer_id, cart.model_dump(mode="json"),
                                facts.model_dump(mode="json"), result)
        return {"quote_id": qid, **result}

    def _quote_row(self, qid: str) -> dict:
        try:
            uuid.UUID(qid)
        except ValueError:
            raise ServiceError(404, "QUOTE_NOT_FOUND", "no such quote")
        row = self.store.get_quote(qid)
        if row is None:
            raise ServiceError(404, "QUOTE_NOT_FOUND", "no such quote")
        return row

    def get_quote(self, qid: str) -> dict:
        row = self._quote_row(qid)
        return {"quote_id": qid, **row["response"]}

    def replay(self, qid: str) -> dict:
        """Reprice the stored cart under the quote's ORIGINAL rule-set version and
        the customer facts snapshotted at quote time.  Must match what was quoted."""
        row = self._quote_row(qid)
        rs = self.compiled(row["version"])
        again = price_cart(CartIn.model_validate(row["request"]), rs, Facts.model_validate(row["facts"]))
        stored = row["response"]
        return {
            "quote_id": qid,
            "version": row["version"],
            "match": again == stored,
            "total": again["total"],
            "stored_total": stored["total"],
            "trace": again["trace"],
        }

    def refund(self, qid: str, line_ids: list[str]) -> dict:
        """Refund for returning whole lines = what the customer actually paid for them
        (line gross minus BOTH item-level and its share of order-level discounts)."""
        row = self._quote_row(qid)
        lines = {l["line_id"]: l for l in row["response"]["lines"]}
        if not line_ids or len(set(line_ids)) != len(line_ids):
            raise ServiceError(422, "BAD_LINES", "give each line_id once")
        missing = [i for i in line_ids if i not in lines]
        if missing:
            raise ServiceError(404, "LINE_NOT_FOUND", f"unknown line ids: {missing}")
        return {"quote_id": qid, "refund": sum(lines[i]["net"] for i in line_ids),
                "lines": [{"line_id": i, "refund": lines[i]["net"]} for i in line_ids]}

    # -- redeem / confirm / abandon -------------------------------------------
    def redeem(self, qid: str) -> tuple[int, dict]:
        """Turn a quote into a HELD order, atomically claiming its limited offers."""
        q = self._quote_row(qid)
        rs = self.compiled(q["version"])
        limited = sorted(
            (a["rule"], rs.by_id[a["rule"]].limit_days)
            for a in q["response"]["trace"]["applied"]
            if rs.by_id[a["rule"]].limit_days
        )  # sorted: every transaction claims in the same order -> no deadlocks
        failed: list[str] = []
        order_id = str(uuid.uuid4())
        with self.store.tx() as c:
            created = self.store.create_order(c, order_id, q, self.hold_seconds)
            if created is None:  # idempotent: this quote already became an order
                existing = self.store.order_by_quote(c, qid)
                return 200, order_view(existing, [r for r, _ in limited])
            for rule_id, days in limited:
                if not self.store.claim(c, q["customer_id"], rule_id, order_id, days, self.hold_seconds):
                    failed.append(rule_id)
            if failed:
                raise psycopg.Rollback()  # undo the order row AND any claims taken in this attempt
        if failed:
            cart = CartIn.model_validate(q["request"])
            repriced = self.quote(cart, extra_blocked=tuple(failed))
            raise ServiceError(
                409, "OFFER_ALREADY_REDEEMED",
                f"offer(s) {failed} already redeemed by this customer inside their window; "
                "the cart was re-priced without them",
                rules=failed, repriced_quote=repriced,
            )
        return 201, order_view(created, [r for r, _ in limited])

    def confirm(self, oid: str) -> dict:
        with self.store.tx() as c:
            o = self._locked_order(c, oid)
            if o["state"] == "CONFIRMED":
                return order_view(o)
            if o["state"] == "ABANDONED":
                raise ServiceError(409, "ORDER_ABANDONED", "order was abandoned; request a new quote")
            expected = self.store.count_held_claims(c, oid)
            expired = c.execute("SELECT %s <= now() AS e", (o["hold_expires_at"],)).fetchone()["e"]
            if expired:
                self.store.release_claims(c, oid)
                self.store.set_order_state(c, oid, "ABANDONED")
                raise ServiceError(409, "HOLD_EXPIRED", "the hold expired; request a new quote")
            if self.store.commit_claims(c, oid) != expected:  # pragma: no cover - defensive
                raise ServiceError(409, "CLAIM_LOST", "an offer claim was lost; request a new quote")
            self.store.set_order_state(c, oid, "CONFIRMED")
            return order_view(self.store.lock_order(c, oid))

    def abandon(self, oid: str) -> dict:
        with self.store.tx() as c:
            o = self._locked_order(c, oid)
            if o["state"] == "CONFIRMED":
                raise ServiceError(409, "ORDER_CONFIRMED", "a confirmed order cannot be abandoned")
            if o["state"] == "HELD":
                self.store.release_claims(c, oid)
                self.store.set_order_state(c, oid, "ABANDONED")
            return order_view(self.store.lock_order(c, oid))

    def get_order(self, oid: str) -> dict:
        try:
            uuid.UUID(oid)
        except ValueError:
            raise ServiceError(404, "ORDER_NOT_FOUND", "no such order")
        o = self.store.get_order(oid)
        if o is None:
            raise ServiceError(404, "ORDER_NOT_FOUND", "no such order")
        return order_view(o)

    def _locked_order(self, c, oid: str) -> dict:
        try:
            uuid.UUID(oid)
        except ValueError:
            raise ServiceError(404, "ORDER_NOT_FOUND", "no such order")
        o = self.store.lock_order(c, oid)
        if o is None:
            raise ServiceError(404, "ORDER_NOT_FOUND", "no such order")
        return o

    # -- what-if simulation (Level 3) ----------------------------------------
    def simulate(self, draft: RuleSetIn, limit: int = 1000, source: str = "orders") -> dict:
        """'What would the recent orders have cost under this DRAFT rule set?'  Nothing is
        stored or published.  Each old cart is repriced with the customer facts it had."""
        rs = compile_rules(draft, version=-1)
        rows = self.store.recent_quotes(limit, orders_only=(source == "orders"))
        before = after = 0
        applied: dict[str, int] = {}
        movers = []
        for row in rows:
            cart = CartIn.model_validate(row["request"])
            new = price_cart(cart, rs, Facts.model_validate(row["facts"]))
            before += row["total"]
            after += new["total"]
            for a in new["trace"]["applied"]:
                applied[a["rule"]] = applied.get(a["rule"], 0) + 1
            if new["total"] != row["total"]:
                movers.append({"quote_id": str(row["id"]), "was": row["total"], "would_be": new["total"],
                               "delta": new["total"] - row["total"]})
        movers.sort(key=lambda m: (m["delta"], m["quote_id"]))
        return {
            "source": source,
            "carts": len(rows),
            "revenue_before": before,
            "revenue_after": after,
            "delta": after - before,
            "carts_changed": len(movers),
            "rules_applied": dict(sorted(applied.items())),
            "biggest_changes": movers[:20],
        }
