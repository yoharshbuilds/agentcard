"""The rules, as plain data and pure functions. Nothing here talks to a database or to Stripe."""

import re
from dataclasses import asdict, dataclass, field


@dataclass(frozen=True)
class Policy:
    """What one card may do. Fixed when the card is requested; an agent can't widen it later."""

    max_amount: int  # cents
    merchant: str  # a word the merchant's name must contain
    currency: str = "usd"
    categories: tuple[str, ...] = ()  # Stripe category names; empty = any
    countries: tuple[str, ...] = ()  # two-letter codes; empty = any
    ttl_seconds: int = 1800

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Policy":
        return cls(**{**d, "categories": tuple(d["categories"]), "countries": tuple(d["countries"])})


@dataclass(frozen=True)
class Limits:
    """What the operator allows across all cards."""

    approval_above: int = 5_000  # a person must approve cards above this
    max_per_card: int = 20_000
    daily_per_agent: int = 30_000
    max_ttl_seconds: int = 86_400


@dataclass(frozen=True)
class Purchase:
    """One authorization attempt, whichever issuer it came from."""

    id: str
    amount: int
    currency: str
    merchant: str
    category: str = ""
    country: str = ""
    raw: dict = field(default_factory=dict, compare=False)


def squash(s: str) -> str:
    """Card networks send names like "AMZN*MKTP US" or "GITHUB, INC.": compare letters and digits only."""
    return re.sub(r"[^a-z0-9]", "", s.lower())


def request_problem(p: Policy, limits: Limits) -> str | None:
    if p.max_amount <= 0:
        return "amount must be positive"
    if p.max_amount > limits.max_per_card:
        return f"amount is over the per-card maximum of {limits.max_per_card}"
    if len(squash(p.merchant)) < 3:
        return "name the merchant (at least 3 letters or digits)"
    if not 0 < p.ttl_seconds <= limits.max_ttl_seconds:
        return f"ttl_seconds must be between 1 and {limits.max_ttl_seconds}"
    return None


def purchase_problem(p: Policy, buy: Purchase) -> str | None:
    """Why this purchase breaks the card's policy, or None."""
    if buy.amount < 0:
        return "negative amount"
    if buy.currency.lower() != p.currency.lower():
        return f"currency {buy.currency} is not {p.currency}"
    if buy.amount > p.max_amount:
        return f"amount {buy.amount} is over the card limit {p.max_amount}"
    if squash(p.merchant) not in squash(buy.merchant):
        return f"merchant {buy.merchant!r} is not {p.merchant!r}"
    if p.categories and buy.category not in p.categories:
        return f"category {buy.category!r} is not allowed"
    if p.countries and buy.country.upper() not in {c.upper() for c in p.countries}:
        return f"country {buy.country!r} is not allowed"
    return None
