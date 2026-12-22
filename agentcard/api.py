"""HTTP API. Agents and people use different tokens, and only the human token can approve."""

import hmac
import os

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .issuers import FakeIssuer, StripeIssuer
from .policy import Limits, Policy
from .service import CardService, Refused
from .store import Store
from .webhooks import handle


class CardRequest(BaseModel):
    purpose: str
    max_amount: int
    merchant: str
    currency: str = "usd"
    categories: list[str] = []
    countries: list[str] = []
    ttl_seconds: int = 1800

    def policy(self) -> Policy:
        d = self.model_dump(exclude={"purpose"})
        return Policy.from_dict(d)


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def create_app(service: CardService, agent_tokens: dict[str, str], human_token: str, webhook_secret: str = "") -> FastAPI:
    app = FastAPI(title="Agentcard")

    def agent(authorization: str = Header("")) -> str:
        token = authorization.removeprefix("Bearer ")
        for name, t in agent_tokens.items():
            if t and same(token, t):
                return name
        raise HTTPException(401, "bad agent token")

    def person(authorization: str = Header("")) -> str:
        if not human_token or not same(authorization.removeprefix("Bearer "), human_token):
            raise HTTPException(401, "bad human token")
        return "human"

    @app.exception_handler(Refused)
    async def refused(_: Request, e: Refused):
        return JSONResponse({"error": str(e)}, status_code=409)

    @app.post("/cards")
    def request_card(body: CardRequest, who: str = Depends(agent)):
        return service.request(who, body.purpose, body.policy())

    @app.get("/cards/{card_id}")
    def card(card_id: str, who: str = Depends(agent)):
        return service.get(card_id, who)

    @app.post("/cards/{card_id}/reveal")
    def reveal(card_id: str, who: str = Depends(agent)):
        return JSONResponse(service.reveal(card_id, who), headers={"Cache-Control": "no-store"})

    @app.post("/cards/{card_id}/close")
    def close(card_id: str, who: str = Depends(agent)):
        return service.close(card_id, who, agent=who)

    @app.post("/admin/cards/{card_id}/approve")
    def approve(card_id: str, who: str = Depends(person)):
        return service.approve(card_id, who)

    @app.post("/admin/cards/{card_id}/reject")
    def reject(card_id: str, who: str = Depends(person)):
        return service.reject(card_id, who)

    @app.get("/admin/cards/{card_id}/trail")
    def trail(card_id: str, _: str = Depends(person)):
        return service.trail(card_id)

    @app.get("/admin/audit/verify")
    def verify(_: str = Depends(person)):
        broken = service.audit_break()
        return {"intact": broken is None, "first_broken_row": broken}

    @app.post("/webhooks/stripe")
    async def stripe_webhook(request: Request, stripe_signature: str = Header("")):
        import json

        import stripe
        if not webhook_secret:
            raise HTTPException(503, "STRIPE_WEBHOOK_SECRET is not set")
        payload = (await request.body()).decode()
        try:
            stripe.WebhookSignature.verify_header(payload, stripe_signature, webhook_secret, tolerance=300)
        except stripe.SignatureVerificationError:
            raise HTTPException(400, "bad signature")
        event = json.loads(payload)
        if event["type"] == "issuing_authorization.request":
            answer = handle(service, event)  # local and fast
        else:
            from starlette.concurrency import run_in_threadpool
            answer = await run_in_threadpool(handle, service, event)  # may call Stripe
        if answer is None:
            return {"received": True}
        return JSONResponse(answer, headers={"Stripe-Version": event.get("api_version") or stripe.api_version})

    return app


def service_from_env() -> CardService:
    e = os.environ
    key = e.get("STRIPE_API_KEY", "")
    issuer = StripeIssuer(key, e["STRIPE_CARDHOLDER"], e.get("ALLOW_LIVE") == "1") if key else FakeIssuer()
    limits = Limits(approval_above=int(e.get("APPROVAL_ABOVE", 5_000)), max_per_card=int(e.get("MAX_PER_CARD", 20_000)),
                    daily_per_agent=int(e.get("DAILY_PER_AGENT", 30_000)))
    return CardService(Store(e.get("AGENTCARD_DB", "agentcard.db")), issuer, limits)


def app_from_env() -> FastAPI:
    e = os.environ
    tokens = dict(pair.split(":", 1) for pair in e.get("AGENT_TOKENS", "").split(",") if ":" in pair)
    return create_app(service_from_env(), tokens, e.get("HUMAN_TOKEN", ""), e.get("STRIPE_WEBHOOK_SECRET", ""))
