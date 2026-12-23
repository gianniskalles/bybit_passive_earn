"""The Telegram message of an Easy Earn order (30/10): the trading order's
format ("ORDER FlexibleSaving None 100 None @ None") said nothing. A stake —
a monthly deposit going to Earn among them — reads "→ Easy Earn", a redeem
"← Easy Earn", and an order Bybit refused says so; a refused order is never
recorded as filled (ledger, message)."""

import pytest

import run_carry_cycle as rcc
from carry import execute as ex
from carry import ledger
from carry.plan import Action, Plan
from carry_builders import account, cfg, earn, snapshot
from fake_exchange import FakeClock, FakeExchange
from types import MappingProxyType


class Notes:
    def __init__(self):
        self.events = []

    def observe(self, *a, **k):
        return False

    def event(self, text):
        self.events.append(text)
        return True


def order(kind, amount, symbol=None, outcome="sent", error=None, action="EARN_RETURN"):
    return {"action": action, "symbol": symbol, "leg": "earn", "outcome": outcome,
            "filled": float(amount) if outcome == "sent" else 0.0, "error": error,
            "request": {"category": "FlexibleSaving", "orderType": kind, "amount": amount,
                        "coin": "USDT"}}


def notify(*orders, dry_run=False):
    n = Notes()
    rcc.notify_cycle({"cycle_id": "c1", "alerts": [], "risk_state": "NORMAL",
                      "dry_run": dry_run, "orders": list(orders)}, n)
    return n.events


def test_a_stake_reads_as_usdt_going_to_earn():
    assert notify(order("Stake", "100.00")) == [
        "💰 CARRY EARN: 100.00 USDT → Easy Earn (Stake: idle USDT back to Earn)"]


def test_a_redeem_names_the_entry_it_funds():
    assert notify(order("Redeem", "29.33", "ETHUSDT", action="EARN_REDEEM_FOR_ENTRY")) == [
        "💰 CARRY EARN: 29.33 USDT ← Easy Earn (Redeem for the ETHUSDT entry)"]


def test_a_refused_earn_order_says_so():
    assert notify(order("Stake", "100.00", outcome="failed", error="rejected")) == [
        "⚠️ CARRY EARN: Stake 100.00 USDT FAILED: rejected"]


def test_trading_orders_keep_their_message_and_paper_sends_none():
    trade = {"leg": "perp", "filled": 0.01, "avg_price": 2415.77, "slippage_bps": 0.0,
             "request": {"category": "linear", "side": "Sell", "symbol": "ETHUSDT"}}
    assert notify(trade) == ["✅ CARRY ORDER linear Sell 0.01 ETHUSDT @ 2415.77 (slippage 0.0 bps)"]
    assert notify(order("Stake", "100.00"), trade, dry_run=True) == []


def _stake(x, clock):
    plan = Plan((Action("EARN_RETURN", None, "idle USDT back to Easy Earn", usdt=100.0,
                        coin="USDT"),), (), MappingProxyType({}), MappingProxyType({}))
    snap = snapshot(acct=account(usdt=100.0), earn_=earn())
    return ex.execute_plan(plan, snap, cfg(), "NORMAL", {}, "c1", x, clock=clock,
                           sleep=clock.sleep)


def test_a_refused_stake_is_recorded_failed_not_filled():
    clock = FakeClock()
    x = FakeExchange(clock).script("earn", "reject")
    r = _stake(x, clock)
    [o] = r.orders
    assert (o["outcome"], o["filled"]) == ("failed", 0.0) and "rejected" in o["error"]
    assert any(a.startswith("EARN_ORDER_FAILED") for a in r.alerts)
    rows = ledger.order_events(r.orders)
    assert ledger.summary(rows)["orders"] == 0


def test_a_stake_that_went_through_is_recorded_sent():
    clock = FakeClock()
    r = _stake(FakeExchange(clock), clock)
    [o] = r.orders
    assert (o["outcome"], o["filled"], o["error"]) == ("sent", 100.0, None)
    assert o["request"]["amount"] == "100.00"
