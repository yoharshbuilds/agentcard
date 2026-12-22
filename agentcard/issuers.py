"""Where cards come from. The service only needs create, reveal and close, so tests and the demo run
on a fake, and Stripe is one class."""

import secrets
from typing import Protocol

from .policy import Policy


class Issuer(Protocol):
    def create(self, card_id: str, agent: str, policy: Policy) -> tuple[str, str]:
        """Returns (issuer's card id, last four digits)."""

    def reveal(self, issuer_id: str) -> dict:
        """Returns the number, CVC and expiry. Never stored or logged by this project."""

    def close(self, issuer_id: str) -> None: ...


class FakeIssuer:
    """In-memory cards with made-up numbers. No network, no money."""

    def __init__(self):
        self.cards: dict[str, dict] = {}

    def create(self, card_id, agent, policy):
        issuer_id = "ic_fake_" + secrets.token_hex(6)
        last4 = f"{secrets.randbelow(10_000):04d}"
        self.cards[issuer_id] = {"number": "000000000000" + last4, "cvc": "000", "exp_month": 12,
                                 "exp_year": 2030, "open": True}
        return issuer_id, last4

    def reveal(self, issuer_id):
        return {k: v for k, v in self.cards[issuer_id].items() if k != "open"}

    def close(self, issuer_id):
        self.cards[issuer_id]["open"] = False


class StripeIssuer:
    """Stripe Issuing. The amount and category rules are also set on the card itself, so Stripe still
    enforces them if our webhook is down. Merchant name and single use are enforced only by our webhook,
    which is why the Issuing timeout setting must be "decline"."""

    def __init__(self, api_key: str, cardholder: str, allow_live: bool = False):
        if not api_key.startswith(("sk_test_", "rk_test_")) and not allow_live:
            raise ValueError("refusing a live Stripe key: set ALLOW_LIVE=1 if you mean it")
        import stripe
        self.client = stripe.StripeClient(api_key)
        self.cardholder = cardholder

    @staticmethod
    def card_params(card_id: str, agent: str, cardholder: str, policy: Policy) -> dict:
        controls: dict = {"spending_limits": [{"amount": policy.max_amount, "interval": "all_time"}]}
        if policy.categories:
            controls["allowed_categories"] = list(policy.categories)
        if policy.countries:
            controls["allowed_merchant_countries"] = [c.upper() for c in policy.countries]
        return {"cardholder": cardholder, "currency": policy.currency, "type": "virtual", "status": "active",
                "spending_controls": controls, "metadata": {"agentcard_id": card_id, "agent": agent}}

    def create(self, card_id, agent, policy):
        card = self.client.v1.issuing.cards.create(
            params=self.card_params(card_id, agent, self.cardholder, policy),
            options={"idempotency_key": f"agentcard-{card_id}"})
        return card.id, card.last4

    def reveal(self, issuer_id):
        card = self.client.v1.issuing.cards.retrieve(issuer_id, params={"expand": ["number", "cvc"]})
        return {"number": card.number, "cvc": card.cvc, "exp_month": card.exp_month, "exp_year": card.exp_year}

    def close(self, issuer_id):
        self.client.v1.issuing.cards.update(issuer_id, params={"status": "canceled"})
