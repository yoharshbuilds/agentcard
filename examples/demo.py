"""The whole flow on the fake issuer: no keys, no network, no money.

    uv run python examples/demo.py"""

import tempfile
from pathlib import Path

from agentcard import CardService, Policy, Refused
from agentcard.issuers import FakeIssuer
from agentcard.policy import Purchase
from agentcard.store import Store


def main() -> None:
    issuer = FakeIssuer()
    s = CardService(Store(str(Path(tempfile.mkdtemp()) / "demo.db")), issuer)
    newest = lambda: list(issuer.cards)[-1]  # noqa: E731

    print("1. The agent asks for $20 to pay GitHub")
    card = s.request("research-bot", "one month of GitHub Team", Policy(2_000, "GitHub"))
    print(f"   {card['status']}, card ending {card['last4']}")

    def swipe(id, amount, merchant):
        ok, why = s.authorize(newest(), Purchase(id, amount, "usd", merchant))
        print(f"   ${amount / 100:.2f} at {merchant}: {'APPROVED' if ok else 'DECLINED'} ({why})")

    print("2. Someone tries the card")
    swipe("auth_1", 1_900, "ELECTRONICS WORLD")
    swipe("auth_2", 9_900, "GITHUB, INC.")
    swipe("auth_3", 1_900, "GITHUB, INC.")
    swipe("auth_4", 100, "GITHUB, INC.")
    s.captured(newest(), "txn_1", "auth_3", 1_900)

    print("3. The agent asks for $90. That needs a person")
    big = s.request("research-bot", "annual plan", Policy(9_000, "GitHub"))
    print(f"   {big['status']}")
    print(f"   after Harsh approves: {s.approve(big['id'], 'harsh')['status']}")

    print("4. It asks for more than its daily budget")
    try:
        s.request("research-bot", "more", Policy(20_000, "GitHub"))
        s.request("research-bot", "more", Policy(20_000, "GitHub"))
    except Refused as e:
        print(f"   refused: {e}")

    print("5. The trail for the first card")
    for r in s.trail(card["id"]):
        print(f"   #{r['seq']} {r['actor']}: {r['action']}" + (f" ({r['reason']})" if r.get("reason") else ""))
    print(f"   log intact: {s.audit_break() is None}")


if __name__ == "__main__":
    main()
