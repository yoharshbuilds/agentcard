import sqlite3
import threading

import pytest

from agentcard import CardService, Limits, Policy, Refused
from agentcard.issuers import FakeIssuer
from agentcard.policy import Purchase
from agentcard.store import Store


class Clock:
    now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def env(tmp_path):
    clock = Clock()
    s = CardService(Store(str(tmp_path / "t.db")), FakeIssuer(), Limits(), clock)
    s.t = clock
    return s


def policy(amount=2_000, **kw):
    return Policy(max_amount=amount, merchant=kw.pop("merchant", "GitHub"), **kw)


def issuer_id(s, card):
    with s.store.tx() as c:
        return c.execute("SELECT issuer_id FROM cards WHERE id = ?", (card["id"],)).fetchone()[0]


def buy(s, card, id="a1", amount=1_000, merchant="GITHUB, INC.", currency="usd", **kw):
    return s.authorize(issuer_id(s, card), Purchase(id, amount, currency, merchant, **kw))


def test_small_purchase_end_to_end(env):
    card = env.request("bot", "one month of GitHub", policy())
    assert card["status"] == "active"
    assert buy(env, card) == (True, "ok")
    env.captured(issuer_id(env, card), "t1", "a1", 1_000)
    assert env.get(card["id"])["spent"] == 1_000
    assert [r["action"] for r in env.trail(card["id"])] == ["card_requested", "card_issued", "purchase_approved", "captured"]


def test_second_purchase_is_declined(env):
    card = env.request("bot", "x", policy())
    assert buy(env, card, "a1", 100)[0]
    assert buy(env, card, "a2", 100) == (False, "card was already used")


def test_repeated_webhook_gets_the_same_answer(env):
    card = env.request("bot", "x", policy())
    assert buy(env, card, "a1") == buy(env, card, "a1") == (True, "ok")
    assert sum(r["action"] == "purchase_approved" for r in env.trail(card["id"])) == 1


def test_two_purchases_at_once_only_one_wins(env):
    card = env.request("bot", "x", policy())
    iid, results = issuer_id(env, card), []
    start = threading.Barrier(8)

    def go(i):
        start.wait()
        results.append(env.authorize(iid, Purchase(f"a{i}", 100, "usd", "GitHub"))[0])

    threads = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(results) == 8 and sum(results) == 1


@pytest.mark.parametrize("kw,words", [
    ({"amount": 2_001}, "over the card limit"),
    ({"merchant": "Best Buy"}, "merchant"),
    ({"currency": "eur"}, "currency"),
    ({"category": "gambling"}, "category"),
    ({"category": "computer_software_stores", "country": "RU"}, "country"),
])
def test_purchase_outside_the_policy_is_declined(env, kw, words):
    card = env.request("bot", "x", policy(categories=("computer_software_stores",), countries=("US",)))
    ok, reason = buy(env, card, **kw)
    assert not ok and words in reason
    assert env.get(card["id"])["status"] == "active"  # a wrong attempt doesn't burn the card


def test_zero_amount_check_does_not_use_the_card(env):
    card = env.request("bot", "x", policy())
    assert buy(env, card, "check", 0)[0]
    env.released("check")
    assert buy(env, card, "real", 1_000)[0]


def test_large_card_waits_for_a_person(env):
    card = env.request("bot", "annual plan", policy(9_000))
    assert card["status"] == "awaiting_approval" and card["last4"] is None
    with pytest.raises(Refused):
        env.reveal(card["id"], "bot")
    assert env.approve(card["id"], "harsh")["status"] == "active"
    assert "harsh" in [r["actor"] for r in env.trail(card["id"])]
    with pytest.raises(Refused):
        env.approve(card["id"], "harsh")


def test_rejected_card_frees_the_budget(env):
    a = env.request("bot", "x", policy(20_000))
    with pytest.raises(Refused, match="daily budget"):
        env.request("bot", "y", policy(20_000))
    env.reject(a["id"], "harsh")
    env.request("bot", "y", policy(20_000))


def test_splitting_into_small_cards_still_hits_the_daily_budget(env):
    for _ in range(6):
        env.request("bot", "x", policy(5_000))
    with pytest.raises(Refused, match="daily budget"):
        env.request("bot", "x", policy(5_000))
    env.request("other-bot", "x", policy(5_000))  # budgets are per agent


def test_budget_counts_what_was_spent_not_what_was_asked(env):
    card = env.request("bot", "x", policy(5_000))
    buy(env, card, amount=1_000)
    env.captured(issuer_id(env, card), "t1", "a1", 1_000)
    with env.store.tx() as c:
        assert env._used_today(c, "bot", env.t.now) == 1_000


def test_details_are_shown_once_and_only_to_the_owner(env):
    card = env.request("bot", "x", policy())
    with pytest.raises(Refused, match="no such card"):
        env.reveal(card["id"], "other-bot")
    number = env.reveal(card["id"], "bot")["number"]
    assert number.endswith(card["last4"])
    with pytest.raises(Refused, match="already shown"):
        env.reveal(card["id"], "bot")
    with sqlite3.connect(env.store.path) as c:
        assert number not in "\n".join(c.iterdump())


def test_expired_card_declines_and_closes(env):
    card = env.request("bot", "x", policy(ttl_seconds=60))
    env.t.now += 61
    assert buy(env, card) == (False, "card has expired")
    assert env.expire() == 1
    assert env.get(card["id"])["status"] == "closed"


def test_released_hold_frees_budget_but_not_the_card(env):
    card = env.request("bot", "x", policy())
    buy(env, card, amount=1_500)
    env.released("a1")
    with env.store.tx() as c:
        assert env._used_today(c, "bot", env.t.now) == 0
    assert buy(env, card, "a2")[0] is False


def test_capture_over_the_limit_is_flagged(env):
    card = env.request("bot", "x", policy(1_000))
    buy(env, card, amount=1_000)
    env.captured(issuer_id(env, card), "t1", "a1", 1_200)
    env.captured(issuer_id(env, card), "t1", "a1", 1_200)  # delivered twice
    assert env.get(card["id"])["spent"] == 1_200
    assert env.trail(card["id"])[-1]["action"] == "captured_over_limit"


def test_bad_requests_are_refused_and_logged(env):
    for p, why in [(policy(0), "x"), (policy(20_001), "x"), (policy(merchant="a!"), "x"), (policy(), " ")]:
        with pytest.raises(Refused):
            env.request("bot", why, p)
    with env.store.tx() as c:
        assert c.execute("SELECT COUNT(*) FROM audit WHERE action = 'request_refused'").fetchone()[0] == 4


def test_failed_issue_frees_the_budget(env):
    env.issuer.create = lambda *a: 1 / 0
    with pytest.raises(ZeroDivisionError):
        env.request("bot", "x", policy())
    with env.store.tx() as c:
        assert env._used_today(c, "bot", env.t.now) == 0


@pytest.mark.parametrize("sql", ["UPDATE audit SET detail = '{}' WHERE seq = 2", "DELETE FROM audit WHERE seq = 2"])
def test_tampering_with_the_log_shows(env, sql):
    card = env.request("bot", "x", policy())
    buy(env, card)
    assert env.audit_break() is None
    with sqlite3.connect(env.store.path) as c:
        c.execute(sql)
    assert env.audit_break() in (2, 3)
