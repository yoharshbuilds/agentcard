import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

from agentcard import CardService, Policy
from agentcard.api import create_app
from agentcard.issuers import FakeIssuer, StripeIssuer
from agentcard.store import Store

SECRET = "whsec_test"
AGENT, PERSON = {"Authorization": "Bearer a-token"}, {"Authorization": "Bearer h-token"}


@pytest.fixture
def web(tmp_path):
    s = CardService(Store(str(tmp_path / "t.db")), FakeIssuer())
    client = TestClient(create_app(s, {"bot": "a-token", "spy": "s-token"}, "h-token", SECRET))
    client.service = s
    return client


def ask(web, amount=2_000):
    return web.post("/cards", headers=AGENT, json={"purpose": "plan", "max_amount": amount, "merchant": "GitHub"}).json()


def send(web, kind, obj, secret=SECRET):
    body = json.dumps({"id": "evt_1", "type": kind, "api_version": "2026-11-18.endive", "data": {"object": obj}})
    t = int(time.time())
    sig = hmac.new(secret.encode(), f"{t}.{body}".encode(), hashlib.sha256).hexdigest()
    return web.post("/webhooks/stripe", content=body, headers={"Stripe-Signature": f"t={t},v1={sig}"})


def auth(web, amount=1_500, id="iauth_1", merchant="GITHUB, INC.", **kw):
    return {"id": id, "amount": 0, "currency": "usd", "approved": False, "card": {"id": next(iter(web.service.issuer.cards))},
            "merchant_data": {"name": merchant, "category": "computer_software_stores", "country": "US"},
            "pending_request": {"amount": amount, "currency": "usd"}, **kw}


def test_stripe_purchase_from_request_to_capture(web):
    card = ask(web)
    r = send(web, "issuing_authorization.request", auth(web))
    assert r.json()["approved"] is True
    assert r.headers["stripe-version"] == "2026-11-18.endive"

    send(web, "issuing_authorization.created", auth(web, amount=1_500) | {"approved": True, "amount": 1_500, "pending_request": None})
    assert next(iter(web.service.issuer.cards.values()))["open"] is False  # closed at the issuer too

    send(web, "issuing_transaction.created", {"id": "ipi_1", "type": "capture", "amount": -1_500, "currency": "usd",
         "card": auth(web)["card"], "authorization": "iauth_1"})
    trail = web.get(f"/admin/cards/{card['id']}/trail", headers=PERSON).json()
    assert [t["action"] for t in trail] == ["card_requested", "card_issued", "purchase_approved", "card_closed", "captured"]
    assert trail[-1]["authorization"] == trail[2]["authorization"] == "iauth_1"
    assert web.get("/admin/audit/verify", headers=PERSON).json()["intact"]


def test_wrong_merchant_is_declined(web):
    ask(web)
    r = send(web, "issuing_authorization.request", auth(web, merchant="SOME CASINO")).json()
    assert r["approved"] is False and "merchant" in r["metadata"]["agentcard_reason"]


def test_approval_made_without_us_is_recorded(web):
    card = ask(web)
    send(web, "issuing_authorization.created", auth(web) | {"approved": True, "amount": 1_500, "pending_request": None})
    actions = [t["action"] for t in web.service.trail(card["id"])]
    assert "purchase_approved_elsewhere" in actions and web.service.get(card["id"])["status"] == "closed"


def test_forged_webhook_is_refused(web):
    ask(web)
    assert send(web, "issuing_authorization.request", auth(web), secret="wrong").status_code == 400


def test_agent_cannot_approve_its_own_card(web):
    card = ask(web, 9_000)
    assert card["status"] == "awaiting_approval"
    assert web.post(f"/admin/cards/{card['id']}/approve", headers=AGENT).status_code == 401
    assert web.post(f"/admin/cards/{card['id']}/approve", headers=PERSON).json()["status"] == "active"


def test_agents_cannot_see_each_others_cards(web):
    card = ask(web)
    spy = {"Authorization": "Bearer s-token"}
    assert web.get(f"/cards/{card['id']}", headers=spy).status_code == 409
    assert web.post(f"/cards/{card['id']}/reveal", headers=spy).status_code == 409
    assert web.post(f"/cards/{card['id']}/close", headers=spy).status_code == 409


def test_missing_token_is_refused(web):
    assert web.post("/cards", json={"purpose": "x", "max_amount": 1, "merchant": "GitHub"}).status_code == 401


def test_stripe_card_carries_the_limits():
    p = StripeIssuer.card_params("card_1", "bot", "ich_1", Policy(2_000, "GitHub", categories=("computer_software_stores",), countries=("us",)))
    assert p["spending_controls"] == {"spending_limits": [{"amount": 2_000, "interval": "all_time"}],
                                      "allowed_categories": ["computer_software_stores"], "allowed_merchant_countries": ["US"]}
    assert p["metadata"]["agentcard_id"] == "card_1"


def test_live_key_is_refused_by_default():
    with pytest.raises(ValueError, match="live"):
        StripeIssuer("sk_live_abc", "ich_1")


def test_mcp_has_no_approve_tool():
    import asyncio
    from agentcard.mcp_server import mcp
    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert names == {"request_card", "card_status", "reveal_card", "close_card"}
