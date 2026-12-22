# Agentcard

**Single-use virtual cards for AI agents.** An agent asks for a card for one purchase. The card works once, at one
merchant, up to one amount, and then closes. Your real card number never goes near the agent.

Runs on [Stripe Issuing](https://stripe.com/issuing), or on a built-in fake issuer that needs no account.

```bash
uv sync
uv run python examples/demo.py   # the whole flow: no keys, no network, no money
uv run pytest                    # 32 tests
```

## The problem

Give an agent your card and it can spend anything, anywhere, as often as it likes. If a web page tricks it, or it
misreads a price, nothing stops the charge, and afterwards you can't tell which action caused which payment.

## How it works

```mermaid
sequenceDiagram
    autonumber
    participant A as Agent
    participant C as Agentcard
    participant H as Person
    participant S as Stripe
    A->>C: Card for GitHub, up to $90, "annual plan"
    C->>C: Check per-card limit and daily budget
    C->>H: Over $50, please approve
    H->>C: Approve
    C->>S: Create virtual card with the same limits
    A->>C: Reveal details (works once)
    A->>S: Pays at checkout
    S->>C: Approve this purchase? (2 seconds to answer)
    C->>S: Yes: right merchant, amount and currency, first use
    C->>S: Close the card
```

## Rules

| Rule | Where it's enforced |
|---|---|
| Amount, category and country | This server, and on the card at Stripe |
| One merchant | This server |
| One purchase per card | This server, then the card is closed at Stripe |
| Daily budget per agent, counting unused cards | This server |
| A person approves anything above a set amount | This server, with a separate token |
| Details shown once, only to the agent that asked | This server |

## Design decisions

- **An agent can't approve itself.** Approval needs a different token, and the MCP server has no approve tool.
- **Unused cards count against the budget.** Otherwise an agent could ask for ten small cards to dodge the limit.
- **Two purchases can't both win.** SQLite's write lock is taken before the card is read. A test fires eight at once.
- **No network call while Stripe waits.** Stripe gives two seconds to answer, so the decision is one local transaction.
- **Repeated webhooks are safe.** The same authorization always gets the same answer.
- **A declined attempt doesn't burn the card**, and neither does a zero-amount card check.
- **No gaps in the record.** If Stripe approves without asking (a timeout, say), that is logged as its own event.
- **Every decision is logged in the same transaction that makes it.** Each log row includes the hash of the previous
  one, so an edit shows up in `GET /admin/audit/verify`.

## Run the server

```bash
cp .env.example .env     # change the tokens
uv run --env-file .env uvicorn agentcard.api:app_from_env --factory
```

```bash
curl -X POST localhost:8000/cards -H "Authorization: Bearer change-me-agent" -H "Content-Type: application/json" \
  -d '{"purpose": "one month of GitHub", "max_amount": 2000, "merchant": "GitHub"}'
```

Amounts are in cents.

**With Stripe test mode:** set `STRIPE_API_KEY` to a test key and `STRIPE_CARDHOLDER` to a test cardholder. In the
Issuing settings, send real-time authorizations to `/webhooks/stripe`, and set the timeout to **decline**. Send
`issuing_authorization.created`, `issuing_authorization.updated` and `issuing_transaction.created` to the same
address. Live keys are refused unless you set `ALLOW_LIVE=1`.

**As MCP tools:** `AGENTCARD_TOKEN=... uv run --extra mcp python -m agentcard.mcp_server`

## Code map

| File | What's in it |
|---|---|
| `policy.py` | The rules, as pure functions |
| `service.py` | A card's life, from request to close |
| `store.py` | SQLite tables and the hash-chained log |
| `issuers.py` | Stripe, and the fake |
| `webhooks.py` | Stripe events in, decisions out |
| `api.py`, `mcp_server.py` | The two ways in |

## Status and limits

- A working prototype. The webhook tests use signed, Stripe-shaped events. **It hasn't been run against a real Stripe
  account yet**, in test or live mode.
- Merchant names on card networks are messy. Matching on a word stops obvious misuse, not a determined fraudster.
- The agent does see the virtual card's number. The protection is that the number is nearly worthless: one use, one
  merchant, one amount.
- A merchant can capture more than it authorized. That is logged as `captured_over_limit`, not blocked.
- The hash chain shows tampering but can't prevent someone rebuilding the whole log. Copy the latest hash elsewhere.
- One SQLite file, so one server.

Not affiliated with AgentCard (agentcard.sh) or Stripe.

## License

MIT
