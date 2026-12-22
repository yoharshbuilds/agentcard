"""Turns Stripe Issuing events into service calls."""

from .policy import Purchase
from .service import CardService


def _card_id(obj: dict) -> str:
    card = obj["card"]
    return card if isinstance(card, str) else card["id"]


def purchase_from(auth: dict) -> Purchase:
    # while a request is pending, the top-level amount is 0 and the real one is in pending_request
    pending = auth.get("pending_request") or auth
    m = auth.get("merchant_data") or {}
    return Purchase(id=auth["id"], amount=pending["amount"], currency=pending["currency"],
                    merchant=m.get("name") or "", category=m.get("category") or "", country=m.get("country") or "")


def handle(service: CardService, event: dict) -> dict | None:
    """Returns {"approved": bool} for an authorization request, None for everything else."""
    kind, obj = event["type"], event["data"]["object"]
    if kind == "issuing_authorization.request":
        approved, reason = service.authorize(_card_id(obj), purchase_from(obj))
        return {"approved": approved, "metadata": {"agentcard_reason": reason[:500]}}
    if kind == "issuing_authorization.created" and obj.get("approved") and obj["amount"] > 0:
        service.approved_elsewhere(_card_id(obj), purchase_from(obj))  # no-op if we made the decision
        if card_id := service.card_for_issuer_id(_card_id(obj)):
            service.close(card_id, "system")  # single use: shut it at Stripe too, outside the 2-second window
    elif kind == "issuing_authorization.updated" and obj.get("status") in ("reversed", "expired"):
        service.released(obj["id"])
    elif kind == "issuing_transaction.created" and obj.get("type") == "capture":
        auth = obj.get("authorization")
        service.captured(_card_id(obj), obj["id"], auth["id"] if isinstance(auth, dict) else auth, -obj["amount"])
    return None
