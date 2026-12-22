"""The card's life: request -> (approve) -> issue -> reveal once -> one purchase -> close.

Two rules shape this file. Every decision and its audit row are written in the same transaction, so
there is no decision without a record. And the issuer is never called inside a transaction, because a
slow network call would hold the lock while Stripe is waiting for an answer to a purchase."""

import json
import secrets
import time
from typing import Callable

from .issuers import Issuer
from .policy import Limits, Policy, Purchase, purchase_problem, request_problem
from .store import Store, audit, first_broken_row

DAY = 86_400


class Refused(Exception):
    """The request breaks a rule. The message is safe to show to an agent."""


class CardService:
    def __init__(self, store: Store, issuer: Issuer, limits: Limits = Limits(), clock: Callable[[], float] = time.time):
        self.store, self.issuer, self.limits, self.clock = store, issuer, limits, clock

    # ---------- asking for a card ----------

    def request(self, agent: str, purpose: str, policy: Policy) -> dict:
        self.expire()
        now, card_id = self.clock(), "card_" + secrets.token_hex(8)
        with self.store.tx() as c:
            problem = request_problem(policy, self.limits)
            if not problem and not purpose.strip():
                problem = "say what the purchase is for"
            if not problem:
                used = self._used_today(c, agent, now)
                if used + policy.max_amount > self.limits.daily_per_agent:
                    problem = f"over the daily budget: {used} of {self.limits.daily_per_agent} is already used or held"
            if problem:
                audit(c, now, agent, "request_refused", None, purpose=purpose, policy=policy.to_dict(), reason=problem)
            else:
                needs_person = policy.max_amount > self.limits.approval_above
                status = "awaiting_approval" if needs_person else "issuing"
                c.execute("INSERT INTO cards (id, agent, purpose, policy, status, created_at, held) VALUES (?,?,?,?,?,?,?)",
                          (card_id, agent, purpose, json.dumps(policy.to_dict()), status, now, policy.max_amount))
                audit(c, now, agent, "card_requested", card_id, purpose=purpose, policy=policy.to_dict(),
                      needs_approval=needs_person)
        if problem:
            raise Refused(problem)
        return self.get(card_id) if needs_person else self._issue(card_id)

    def approve(self, card_id: str, person: str) -> dict:
        self._decide(card_id, person, "issuing", "card_approved")
        return self._issue(card_id)

    def reject(self, card_id: str, person: str) -> dict:
        self._decide(card_id, person, "rejected", "card_rejected")
        return self.get(card_id)

    def _decide(self, card_id: str, person: str, status: str, action: str) -> None:
        with self.store.tx() as c:
            card = self._row(c, card_id)
            if card["status"] != "awaiting_approval":
                raise Refused(f"card is {card['status']}, not awaiting approval")
            c.execute("UPDATE cards SET status = ?, held = ? WHERE id = ?",
                      (status, 0 if status == "rejected" else card["held"], card_id))
            audit(c, self.clock(), person, action, card_id)

    def _issue(self, card_id: str) -> dict:
        with self.store.tx() as c:
            card = self._row(c, card_id)
        policy = Policy.from_dict(json.loads(card["policy"]))
        try:
            issuer_id, last4 = self.issuer.create(card_id, card["agent"], policy)
        except Exception as e:
            with self.store.tx() as c:
                c.execute("UPDATE cards SET status = 'closed', held = 0 WHERE id = ?", (card_id,))
                audit(c, self.clock(), "system", "issue_failed", card_id, error=type(e).__name__)
            raise
        now = self.clock()
        with self.store.tx() as c:
            c.execute("UPDATE cards SET status = 'active', issuer_id = ?, last4 = ?, expires_at = ? WHERE id = ?",
                      (issuer_id, last4, now + policy.ttl_seconds, card_id))
            audit(c, now, "system", "card_issued", card_id, issuer_id=issuer_id, last4=last4)
        return self.get(card_id)

    def reveal(self, card_id: str, agent: str) -> dict:
        """The number, once, to the agent that asked for the card."""
        with self.store.tx() as c:
            card = self._row(c, card_id, agent)
            if card["status"] != "active" or card["expires_at"] <= self.clock():
                raise Refused("card is not active")
            if card["revealed"]:
                raise Refused("card details were already shown once")
            c.execute("UPDATE cards SET revealed = 1 WHERE id = ?", (card_id,))
            audit(c, self.clock(), agent, "details_revealed", card_id)
        return self.issuer.reveal(card["issuer_id"])

    # ---------- the purchase ----------

    def authorize(self, issuer_id: str, buy: Purchase) -> tuple[bool, str]:
        """Approve or decline. Stripe waits 2 seconds for this, so it's one local transaction and no network."""
        now = self.clock()
        with self.store.tx() as c:
            seen = c.execute("SELECT approved, reason FROM authorizations WHERE id = ?", (buy.id,)).fetchone()
            if seen:  # the same webhook delivered twice gets the same answer
                return bool(seen["approved"]), seen["reason"]

            card = c.execute("SELECT * FROM cards WHERE issuer_id = ?", (issuer_id,)).fetchone()
            if not card:
                problem = "unknown card"
            elif card["status"] == "used":
                problem = "card was already used"
            elif card["status"] != "active":
                problem = f"card is {card['status']}"
            elif card["expires_at"] <= now:
                problem = "card has expired"
            else:
                problem = purchase_problem(Policy.from_dict(json.loads(card["policy"])), buy)

            card_id = card["id"] if card else None
            c.execute("INSERT INTO authorizations VALUES (?,?,?,?,?,?,?)",
                      (buy.id, card_id, buy.amount, buy.merchant, not problem, problem or "ok", now))
            if not problem and buy.amount > 0:  # a zero-amount check ("is this card real?") doesn't use the card up
                c.execute("UPDATE cards SET status = 'used', held = ? WHERE id = ?", (buy.amount, card_id))
            audit(c, now, "issuer", "purchase_declined" if problem else "purchase_approved", card_id,
                  authorization=buy.id, amount=buy.amount, merchant=buy.merchant, reason=problem or "ok")
        return not problem, problem or "ok"

    def approved_elsewhere(self, issuer_id: str, buy: Purchase) -> None:
        """Stripe can approve without us (webhook timeout, Autopilot). Record it, so the trail has no gap."""
        now = self.clock()
        with self.store.tx() as c:
            card = c.execute("SELECT * FROM cards WHERE issuer_id = ?", (issuer_id,)).fetchone()
            if not card or c.execute("SELECT 1 FROM authorizations WHERE id = ?", (buy.id,)).fetchone():
                return
            reason = "approved by the issuer without asking"
            c.execute("INSERT INTO authorizations VALUES (?,?,?,?,1,?,?)", (buy.id, card["id"], buy.amount, buy.merchant, reason, now))
            c.execute("UPDATE cards SET status = 'used', held = ? WHERE id = ?", (buy.amount, card["id"]))
            audit(c, now, "issuer", "purchase_approved_elsewhere", card["id"], authorization=buy.id, amount=buy.amount,
                  merchant=buy.merchant, reason=reason)

    def captured(self, issuer_id: str, transaction_id: str, authorization_id: str | None, amount: int) -> None:
        """Money moved. Merchants can capture more than was authorized (tips, fees), so record it and flag it."""
        now = self.clock()
        with self.store.tx() as c:
            card = c.execute("SELECT * FROM cards WHERE issuer_id = ?", (issuer_id,)).fetchone()
            if not card or c.execute("SELECT 1 FROM transactions WHERE id = ?", (transaction_id,)).fetchone():
                return
            spent = card["spent"] + amount
            over = spent > Policy.from_dict(json.loads(card["policy"])).max_amount
            c.execute("INSERT INTO transactions VALUES (?,?,?,?,?)", (transaction_id, card["id"], authorization_id, amount, now))
            c.execute("UPDATE cards SET spent = ?, held = 0 WHERE id = ?", (spent, card["id"]))
            audit(c, now, "issuer", "captured_over_limit" if over else "captured", card["id"],
                  transaction=transaction_id, authorization=authorization_id, amount=amount)

    def released(self, authorization_id: str) -> None:
        """The merchant dropped the hold. Free the budget, but the card stays used."""
        with self.store.tx() as c:
            a = c.execute("SELECT * FROM authorizations WHERE id = ? AND approved = 1 AND amount > 0", (authorization_id,)).fetchone()
            card = a and self._row(c, a["card_id"])
            if card and card["held"]:
                c.execute("UPDATE cards SET held = 0 WHERE id = ?", (card["id"],))
                audit(c, self.clock(), "issuer", "hold_released", card["id"], authorization=authorization_id)

    # ---------- closing ----------

    def close(self, card_id: str, actor: str, agent: str | None = None) -> dict:
        with self.store.tx() as c:
            card = self._row(c, card_id, agent)
            if card["status"] in ("closed", "rejected"):
                return self._public(card)
            if card["status"] == "issuing":
                raise Refused("card is still being issued, try again")
            # an unused card frees its budget; a used one keeps its hold until the merchant captures
            held = card["held"] if card["status"] == "used" else 0
            c.execute("UPDATE cards SET status = 'closed', held = ? WHERE id = ?", (held, card_id))
            audit(c, self.clock(), actor, "card_closed", card_id)
        if card["issuer_id"]:
            self.issuer.close(card["issuer_id"])
        return self.get(card_id)

    def expire(self) -> int:
        with self.store.tx() as c:
            due = [r["id"] for r in c.execute("SELECT id FROM cards WHERE status = 'active' AND expires_at <= ?", (self.clock(),))]
        for card_id in due:
            self.close(card_id, "system")
        return len(due)

    # ---------- reading ----------

    def get(self, card_id: str, agent: str | None = None) -> dict:
        with self.store.tx() as c:
            return self._public(self._row(c, card_id, agent))

    def trail(self, card_id: str) -> list[dict]:
        with self.store.tx() as c:
            self._row(c, card_id)
            return [{"seq": r["seq"], "at": r["at"], "actor": r["actor"], "action": r["action"], **json.loads(r["detail"])}
                    for r in c.execute("SELECT * FROM audit WHERE card_id = ? ORDER BY seq", (card_id,))]

    def audit_break(self) -> int | None:
        with self.store.tx() as c:
            return first_broken_row(c)

    def card_for_issuer_id(self, issuer_id: str) -> str | None:
        with self.store.tx() as c:
            r = c.execute("SELECT id FROM cards WHERE issuer_id = ?", (issuer_id,)).fetchone()
            return r["id"] if r else None

    def _row(self, c, card_id: str, agent: str | None = None):
        r = c.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if not r or (agent is not None and r["agent"] != agent):
            raise Refused("no such card")  # same words either way, so agents can't probe for others' cards
        return r

    @staticmethod
    def _public(r) -> dict:
        return {k: r[k] for k in ("id", "agent", "purpose", "status", "last4", "expires_at", "spent")} | {
            "policy": json.loads(r["policy"])}

    @staticmethod
    def _used_today(c, agent: str, now: float) -> int:
        return c.execute("SELECT COALESCE(SUM(held + spent), 0) FROM cards WHERE agent = ? AND created_at > ?",
                         (agent, now - DAY)).fetchone()[0]
