"""PostgreSQL access.  All SQL lives here; business rules live in service.py.

CONSISTENCY MODEL (the short version, full version in docs/DESIGN.md)
  * Rule sets are immutable rows.  A single-row pointer table says which version
    is current.  Publishing = lock the pointer row, insert version N+1, move the
    pointer, commit - ONE transaction, so every replica sees either v(N) or v(N+1),
    never a mix, and a quote reads the pointer exactly once.
  * Once-per-customer-per-window limits are enforced by ONE atomic statement
    (INSERT .. ON CONFLICT DO UPDATE .. WHERE <claim is free>) on the row
    (customer_id, rule_id).  Postgres serialises concurrent claimers on that row,
    so exactly one of N concurrent claimers wins, on any number of replicas, with
    no application-level lock and no global lock.
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Iterator, Optional

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

SCHEMA = """
CREATE TABLE IF NOT EXISTS rule_sets (
    version     integer PRIMARY KEY,
    rules       jsonb       NOT NULL,
    checksum    text        NOT NULL,
    note        text        NOT NULL DEFAULT '',
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS rule_set_pointer (
    id      smallint PRIMARY KEY CHECK (id = 1),
    version integer NOT NULL REFERENCES rule_sets(version)
);
CREATE TABLE IF NOT EXISTS quotes (
    id          uuid PRIMARY KEY,
    version     integer     NOT NULL REFERENCES rule_sets(version),
    customer_id text,
    request     jsonb       NOT NULL,
    facts       jsonb       NOT NULL,
    response    jsonb       NOT NULL,
    total       bigint      NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS quotes_created_idx ON quotes (created_at DESC);
CREATE TABLE IF NOT EXISTS orders (
    id              uuid PRIMARY KEY,
    quote_id        uuid        NOT NULL UNIQUE REFERENCES quotes(id),
    customer_id     text,
    state           text        NOT NULL CHECK (state IN ('HELD','CONFIRMED','ABANDONED')),
    total           bigint      NOT NULL,
    hold_expires_at timestamptz NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    confirmed_at    timestamptz
);
CREATE INDEX IF NOT EXISTS orders_visit_idx ON orders (customer_id, confirmed_at) WHERE state = 'CONFIRMED';
CREATE TABLE IF NOT EXISTS rule_claims (
    customer_id     text        NOT NULL,
    rule_id         text        NOT NULL,
    order_id        uuid        NOT NULL,
    state           text        NOT NULL CHECK (state IN ('HELD','COMMITTED','RELEASED')),
    window_days     integer     NOT NULL,
    claimed_at      timestamptz NOT NULL,
    hold_expires_at timestamptz NOT NULL,
    PRIMARY KEY (customer_id, rule_id)
);
"""

CLAIM_SQL = """
INSERT INTO rule_claims (customer_id, rule_id, order_id, state, window_days, claimed_at, hold_expires_at)
VALUES (%(c)s, %(r)s, %(o)s, 'HELD', %(w)s, now(), now() + make_interval(secs => %(secs)s))
ON CONFLICT (customer_id, rule_id) DO UPDATE
   SET order_id = EXCLUDED.order_id, state = 'HELD', window_days = EXCLUDED.window_days,
       claimed_at = EXCLUDED.claimed_at, hold_expires_at = EXCLUDED.hold_expires_at
 WHERE rule_claims.state = 'RELEASED'                                              -- abandoned
    OR (rule_claims.state = 'HELD' AND rule_claims.hold_expires_at <= now())       -- hold expired
    OR rule_claims.claimed_at + make_interval(days => rule_claims.window_days) <= now()  -- window over
RETURNING 1
"""


class Store:
    def __init__(self, dsn: str, pool_max: int = 20):
        self.pool = ConnectionPool(
            dsn,
            min_size=1,
            max_size=pool_max,
            kwargs={"row_factory": dict_row, "options": "-c timezone=GMT"},
            open=False,
        )

    # -- lifecycle ----------------------------------------------------------
    def open(self, wait_seconds: float = 60) -> None:
        self.pool.open()
        self.pool.wait(timeout=wait_seconds)

    def close(self) -> None:
        self.pool.close()

    def init_schema(self) -> None:
        """Idempotent and safe when several replicas start together.

        pg_advisory_xact_lock is released at COMMIT (not before), so a second replica only
        proceeds once the first one's tables are visible.  (A session-level lock released
        before the commit would let both run CREATE TABLE concurrently.)"""
        with self.tx() as c:
            c.execute("SELECT pg_advisory_xact_lock(727001)")
            c.execute(SCHEMA)
            c.execute(
                "INSERT INTO rule_sets (version, rules, checksum, note) "
                "VALUES (0, '[]'::jsonb, 'empty', 'initial empty rule set') ON CONFLICT DO NOTHING"
            )
            c.execute("INSERT INTO rule_set_pointer (id, version) VALUES (1, 0) ON CONFLICT DO NOTHING")

    def ping(self) -> bool:
        with self.pool.connection() as c:
            return c.execute("SELECT 1 AS ok").fetchone()["ok"] == 1

    @contextmanager
    def tx(self) -> Iterator[psycopg.Connection]:
        with self.pool.connection() as c:
            with c.transaction():
                yield c

    # -- rule sets ----------------------------------------------------------
    def current_version(self) -> int:
        with self.pool.connection() as c:
            return c.execute("SELECT version FROM rule_set_pointer WHERE id = 1").fetchone()["version"]

    def get_rule_set(self, version: int) -> Optional[dict]:
        with self.pool.connection() as c:
            return c.execute(
                "SELECT version, rules, checksum, note, created_at FROM rule_sets WHERE version = %s", (version,)
            ).fetchone()

    def publish(self, rules_json: list, checksum: str, note: str) -> int:
        """Atomic publish: lock pointer -> insert N+1 -> move pointer, one transaction."""
        with self.tx() as c:
            cur = c.execute("SELECT version FROM rule_set_pointer WHERE id = 1 FOR UPDATE").fetchone()["version"]
            new = cur + 1
            c.execute(
                "INSERT INTO rule_sets (version, rules, checksum, note) VALUES (%s, %s, %s, %s)",
                (new, Jsonb(rules_json), checksum, note),
            )
            c.execute("UPDATE rule_set_pointer SET version = %s WHERE id = 1", (new,))
            return new

    # -- customer facts -----------------------------------------------------
    def customer_facts(self, customer_id: str, rule_ids: list[str]) -> tuple[int, list[str]]:
        """(visit_number, rules still inside their once-per-window limit)."""
        with self.pool.connection() as c:
            visits = c.execute(
                "SELECT count(*) AS n FROM orders WHERE customer_id = %s AND state = 'CONFIRMED' "
                "AND confirmed_at >= date_trunc('month', now())",
                (customer_id,),
            ).fetchone()["n"]
            blocked: list[str] = []
            if rule_ids:
                rows = c.execute(
                    "SELECT rule_id FROM rule_claims WHERE customer_id = %s AND rule_id = ANY(%s) AND ("
                    "  (state = 'COMMITTED' AND claimed_at + make_interval(days => window_days) > now()) OR "
                    "  (state = 'HELD' AND hold_expires_at > now()))",
                    (customer_id, rule_ids),
                ).fetchall()
                blocked = sorted(r["rule_id"] for r in rows)
        return visits + 1, blocked

    # -- quotes -------------------------------------------------------------
    def insert_quote(self, qid: str, version: int, customer_id: Optional[str], request: dict, facts: dict, response: dict) -> None:
        with self.pool.connection() as c:
            c.execute(
                "INSERT INTO quotes (id, version, customer_id, request, facts, response, total) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (qid, version, customer_id, Jsonb(request), Jsonb(facts), Jsonb(response), response["total"]),
            )

    def get_quote(self, qid: str) -> Optional[dict]:
        with self.pool.connection() as c:
            return c.execute("SELECT * FROM quotes WHERE id = %s", (qid,)).fetchone()

    def recent_quotes(self, limit: int, orders_only: bool) -> list[dict]:
        sql = (
            "SELECT q.id, q.request, q.facts, q.total FROM quotes q "
            + ("JOIN orders o ON o.quote_id = q.id AND o.state = 'CONFIRMED' " if orders_only else "")
            + "ORDER BY q.created_at DESC LIMIT %s"
        )
        with self.pool.connection() as c:
            return c.execute(sql, (limit,)).fetchall()

    # -- orders & claims ----------------------------------------------------
    def get_order(self, oid: str) -> Optional[dict]:
        with self.pool.connection() as c:
            return c.execute("SELECT * FROM orders WHERE id = %s", (oid,)).fetchone()

    def order_by_quote(self, c: psycopg.Connection, qid: str) -> Optional[dict]:
        return c.execute("SELECT * FROM orders WHERE quote_id = %s", (qid,)).fetchone()

    def create_order(self, c: psycopg.Connection, oid: str, quote: dict, hold_seconds: int) -> Optional[dict]:
        """None if an order for this quote already exists (idempotent redeem)."""
        return c.execute(
            "INSERT INTO orders (id, quote_id, customer_id, state, total, hold_expires_at) "
            "VALUES (%s, %s, %s, 'HELD', %s, now() + make_interval(secs => %s)) "
            "ON CONFLICT (quote_id) DO NOTHING RETURNING *",
            (oid, quote["id"], quote["customer_id"], quote["total"], hold_seconds),
        ).fetchone()

    def claim(self, c: psycopg.Connection, customer_id: str, rule_id: str, order_id: str, window_days: int, hold_seconds: int) -> bool:
        row = c.execute(
            CLAIM_SQL,
            {"c": customer_id, "r": rule_id, "o": order_id, "w": window_days, "secs": hold_seconds},
        ).fetchone()
        return row is not None

    def lock_order(self, c: psycopg.Connection, oid: str) -> Optional[dict]:
        return c.execute("SELECT * FROM orders WHERE id = %s FOR UPDATE", (oid,)).fetchone()

    def set_order_state(self, c: psycopg.Connection, oid: str, state: str) -> None:
        c.execute(
            "UPDATE orders SET state = %s, confirmed_at = CASE WHEN %s = 'CONFIRMED' THEN now() ELSE confirmed_at END "
            "WHERE id = %s",
            (state, state, oid),
        )

    def commit_claims(self, c: psycopg.Connection, oid: str) -> int:
        return c.execute(
            "UPDATE rule_claims SET state = 'COMMITTED' WHERE order_id = %s AND state = 'HELD'", (oid,)
        ).rowcount

    def release_claims(self, c: psycopg.Connection, oid: str) -> int:
        return c.execute(
            "UPDATE rule_claims SET state = 'RELEASED' WHERE order_id = %s AND state = 'HELD'", (oid,)
        ).rowcount

    def count_held_claims(self, c: psycopg.Connection, oid: str) -> int:
        return c.execute(
            "SELECT count(*) AS n FROM rule_claims WHERE order_id = %s AND state = 'HELD'", (oid,)
        ).fetchone()["n"]


def wait_for_db(dsn: str, seconds: float = 60) -> None:
    """Block until Postgres accepts connections (used at container start-up)."""
    deadline = time.time() + seconds
    while True:
        try:
            with psycopg.connect(dsn, connect_timeout=3):
                return
        except psycopg.OperationalError:
            if time.time() > deadline:
                raise
            time.sleep(1)
