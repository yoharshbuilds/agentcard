"""MCP server, so Claude or another agent can use cards as tools. It talks to the HTTP API with the
agent's token. There is deliberately no approve tool: an agent can't sign off its own spending.

    AGENTCARD_URL=http://localhost:8000 AGENTCARD_TOKEN=... python -m agentcard.mcp_server"""

import json
import os
import urllib.error
import urllib.request

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("agentcard")


def call(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(
        os.environ.get("AGENTCARD_URL", "http://localhost:8000") + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {os.environ['AGENTCARD_TOKEN']}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return {"error": e.read().decode()[:500]}


@mcp.tool()
def request_card(purpose: str, max_amount_cents: int, merchant: str, categories: list[str] | None = None) -> dict:
    """Ask for a single-use card for one purchase. If status is "awaiting_approval", tell the user a
    person has to approve it, and stop. Don't split a purchase into smaller cards to avoid approval."""
    return call("POST", "/cards", {"purpose": purpose, "max_amount": max_amount_cents, "merchant": merchant,
                                   "categories": categories or []})


@mcp.tool()
def card_status(card_id: str) -> dict:
    """Check a card: awaiting_approval, active, used or closed."""
    return call("GET", f"/cards/{card_id}")


@mcp.tool()
def reveal_card(card_id: str) -> dict:
    """Get the number, CVC and expiry. Works once, so call it only at the checkout page."""
    return call("POST", f"/cards/{card_id}/reveal")


@mcp.tool()
def close_card(card_id: str) -> dict:
    """Close a card you no longer need."""
    return call("POST", f"/cards/{card_id}/close")


if __name__ == "__main__":
    mcp.run()
