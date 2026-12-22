"""SQLite storage and the audit log.

Each audit row includes the hash of the row before it, so editing or deleting an old row breaks
every hash after it. That makes tampering visible. It doesn't make it impossible: someone who can
rewrite the whole table can rebuild the chain, so copy the latest hash somewhere else if that matters."""

import hashlib
import json
import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
  id TEXT PRIMARY KEY, agent TEXT NOT NULL, purpose TEXT NOT NULL, policy TEXT NOT NULL,
  status TEXT NOT NULL,            -- awaiting_approval | issuing | active | used | closed | rejected
  issuer_id TEXT UNIQUE, last4 TEXT, revealed INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL, expires_at REAL,
  held INTEGER NOT NULL DEFAULT 0, -- cents counted against the agent's daily budget
  spent INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS authorizations (
  id TEXT PRIMARY KEY, card_id TEXT, amount INTEGER NOT NULL, merchant TEXT NOT NULL,
  approved INTEGER NOT NULL, reason TEXT NOT NULL, at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS transactions (
  id TEXT PRIMARY KEY, card_id TEXT NOT NULL, authorization_id TEXT, amount INTEGER NOT NULL, at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
  seq INTEGER PRIMARY KEY, at REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
  card_id TEXT, detail TEXT NOT NULL, prev TEXT NOT NULL, hash TEXT NOT NULL
);
"""
GENESIS = "0" * 64


class Store:
    def __init__(self, path: str):
        self.path = path
        with self.tx() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def tx(self):
        """One write transaction. BEGIN IMMEDIATE takes the write lock first, so two purchases on the
        same card can't both read "active" and both be approved."""
        c = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute("BEGIN IMMEDIATE")
            yield c
            if c.in_transaction:
                c.execute("COMMIT")
        except BaseException:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        finally:
            c.close()


def _digest(prev: str, at: float, actor: str, action: str, card_id: str | None, detail: str) -> str:
    return hashlib.sha256(json.dumps([prev, at, actor, action, card_id, detail]).encode()).hexdigest()


def audit(c: sqlite3.Connection, at: float, actor: str, action: str, card_id: str | None = None, **detail) -> None:
    last = c.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
    prev = last["hash"] if last else GENESIS
    body = json.dumps(detail, sort_keys=True)
    c.execute("INSERT INTO audit (at, actor, action, card_id, detail, prev, hash) VALUES (?,?,?,?,?,?,?)",
              (at, actor, action, card_id, body, prev, _digest(prev, at, actor, action, card_id, body)))


def first_broken_row(c: sqlite3.Connection) -> int | None:
    """Sequence number of the first audit row that doesn't match the chain, or None if it's intact."""
    prev = GENESIS
    for r in c.execute("SELECT * FROM audit ORDER BY seq"):
        if r["prev"] != prev or r["hash"] != _digest(prev, r["at"], r["actor"], r["action"], r["card_id"], r["detail"]):
            return r["seq"]
        prev = r["hash"]
    return None
