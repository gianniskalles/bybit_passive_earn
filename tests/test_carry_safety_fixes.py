"""The safety fixes of the review of 23/12, each as it was reproduced:

1. an answer that does not say whether an order was placed is looked up;
2. an exit keeps the hedge of the spot it could not sell;
3. an account that cannot be read is announced, and stops the dead-man ping;
4. the book is on disk before anything else can fail;
5. the USDT buffer is refilled from Easy Earn and never spent on an entry;
6. a position too small to trim is closed;
7. a settlement Bybit writes down late is still booked, once;
8. the API key itself is checked (IP, expiry, permissions).
"""

import sys
from dataclasses import replace
from pathlib import Path

import pytest

import run_carry_cycle as rcc
import settings
from bybit_earn_tool import BybitAPIError
from carry import book as book_store
from carry import config as cc
from carry import execute as ex
from carry import keycheck, ledger, live, live_ops, risk
from carry.plan import SymbolBook, plan_cycle
from carry.snapshot import CoinBalance
from carry_builders import NOW, account, cfg, earn, market, short, snapshot
from fake_exchange import FakeClock, FakeExchange
from helpers import KEY
from test_carry_phase4 import OPEN, enter, exit_, plan_of

ETH = "ETHUSDT"
H = 3_600_000


@pytest.fixture
def clock():
    return FakeClock()


def run(x, clock, actions, book=None, snap=None, state="NORMAL"):
    return ex.execute_plan(plan_of(*actions), snap or snapshot(acct=account(usdt=200.0)), cfg(),
                           state, book or {}, "c1", x, clock=clock, sleep=clock.sleep)


def open_snap(size=0.03, usdt=20.0, **kw):
    return snapshot(positions={ETH: short(size=size, adl=kw.pop("adl", 1))},
                    acct=account(usdt=usdt, coins={"ETH": size}, **kw))


def with_equity(snap, equity):
    coins = dict(snap.account.coins)
    coins["USDT"] = CoinBalance(coins["USDT"].wallet, equity, max(0.0, -equity))
    return replace(snap, account=replace(snap.account, coins=coins))


# --- 1. orders of unknown fate ------------------------------------------------------------ #

class Answers(FakeExchange):
    """The first order of `kind` is placed (or not) and answered with a retCode."""
    kind, code, placed, seen = "spot:Buy", 10000, True, False

    def create_order(self, request):
        b = request["body"]
        if not self.seen and f"{b['category']}:{b['side']}" == self.kind:
            self.seen = True
            if self.placed:
                super().create_order(request)
            raise BybitAPIError("?", ret_code=self.code)
        return super().create_order(request)


@pytest.mark.parametrize("code", [10000, 10016, 170007, 170146, 170141, 110072])
@pytest.mark.parametrize("kind", ["spot:Buy", "linear:Sell"])
def test_an_order_placed_behind_an_unclear_answer_is_found(clock, code, kind):
    x = Answers(clock)
    x.code, x.kind = code, kind
    b = run(x, clock, [enter()]).book_updates[ETH]
    assert (b.status, b.perp_qty, x.short) == ("OPEN", 0.03, 0.03)
    assert b.spot_qty == pytest.approx(x.spot) and b.spot_qty >= 0.03


def test_an_order_not_placed_behind_an_unclear_answer_is_resent_once(clock):
    x = Answers(clock)
    x.placed = False
    b = run(x, clock, [enter()]).book_updates[ETH]
    assert b.status == "OPEN" and x.short == 0.03 and len(x.created("spot:Buy")) == 1


def test_a_plain_refusal_is_still_final(clock):
    x = FakeExchange(clock).script("spot:Buy", "reject")
    r = run(x, clock, [enter()])
    assert x.short == 0 and x.spot == 0 and r.escalate == "NO_NEW_POSITIONS"


def test_a_spot_order_lost_then_duplicate_is_found(clock):
    """Spot answers a duplicate link with 170141, not 110072."""
    class Lost(FakeExchange):
        n = 0

        def create_order(self, request):
            if request["body"]["category"] != "spot":
                return super().create_order(request)
            self.n += 1
            if self.n == 1:
                super().create_order(request)
                raise BybitAPIError("HTTP error: timeout")
            raise BybitAPIError("Duplicate clientOrderId", ret_code=170141)

    x = Lost(clock).script("find:spot", "hidden")
    b = run(x, clock, [enter()]).book_updates[ETH]
    assert b.status == "OPEN" and x.short == 0.03 and b.spot_qty == pytest.approx(x.spot)


def test_a_refused_resend_is_believed_only_after_one_more_look(clock):
    """The first send filled and used the balance; the resend is refused for
    lack of it. The order exists."""
    class NoBalance(FakeExchange):
        n = 0

        def create_order(self, request):
            if request["body"]["category"] != "spot":
                return super().create_order(request)
            self.n += 1
            if self.n == 1:
                super().create_order(request)
                raise BybitAPIError("HTTP error: timeout")
            raise BybitAPIError("Insufficient balance", ret_code=170131)

    x = NoBalance(clock).script("find:spot", "hidden")
    b = run(x, clock, [enter()]).book_updates[ETH]
    assert b.status == "OPEN" and x.short == 0.03 and b.spot_qty == pytest.approx(x.spot)


# --- 2. an exit keeps the hedge of unsold spot --------------------------------------------- #

@pytest.mark.parametrize("perp", [None, 0.03])
def test_a_refused_spot_sale_keeps_the_short(clock, perp):
    x = FakeExchange(clock, short=0.03, spot=0.03).script("spot:Sell", "reject")
    r = run(x, clock, [exit_(perp=perp)], {ETH: OPEN}, open_snap())
    assert (x.short, x.spot) == (0.03, 0.03)
    b = r.book_updates[ETH]
    assert (b.status, b.perp_qty, b.spot_qty) == ("OPEN", 0.03, 0.03)
    assert any(a.startswith("CRITICAL: HEDGE_KEPT") for a in r.alerts)
    # the next cycle finishes the exit
    r = run(x, clock, [exit_(perp=perp)], {ETH: b}, open_snap(), state="UNWIND")
    assert x.short == 0 and x.spot == 0 and r.book_updates[ETH].status == "FLAT"


def test_a_full_sale_closes_the_whole_short(clock):
    x = FakeExchange(clock, short=0.03, spot=0.03)
    r = run(x, clock, [exit_()], {ETH: OPEN}, open_snap())
    assert x.short == 0 and not any("HEDGE_KEPT" in a for a in r.alerts)


def test_an_exit_with_an_unreadable_wallet_sells_the_books_spot(clock):
    snap = snapshot(positions={ETH: short(size=0.03)}, acct=None, errors={"account": "x"})
    plan = plan_cycle(snap, cfg(SYMBOLS=[ETH]), "UNWIND", {ETH: OPEN}, "c")
    [a] = plan.actions
    assert (a.kind, a.spot_qty) == ("EXIT", 0.03)
    x = FakeExchange(clock, short=0.03, spot=0.03)
    ex.execute_plan(plan, snap, cfg(), "UNWIND", {ETH: OPEN}, "c", x, clock=clock,
                    sleep=clock.sleep)
    assert x.short == 0 and x.spot == 0


# --- live cycles -------------------------------------------------------------------------- #

@pytest.fixture
def sim(isolated_paths, tmp_path, monkeypatch):
    from test_carry_live import DEADMAN, Opener
    from test_mainnet_roundtrip import Sim
    s = Sim(tmp_path, monkeypatch, rate=0.0005, earn=0.0, usdt=200.0)
    s.cfg = cc.load(s.cfg_file, testnet=False)
    live.write(settings.carry_live_file(), KEY, 200.0, s.cfg["SYMBOLS"], "giannis", s.clock_ms)
    s.ping = Opener()

    def cycle(snapshot_fn=None):
        s.clock_ms += 300_000
        s.renew()
        return rcc.run_cycle(s.cfg, {"HERMES_RISK_HMAC_KEY": KEY, "DEADMAN_URL": DEADMAN},
                             s.client, now_ms=s.clock_ms, snapshot_fn=snapshot_fn or s.snapshot,
                             exchange=s.venue, opener=s.ping, sleep=s.sleep)
    s.cycle = cycle
    s.book = lambda: book_store.load(settings.carry_book_file(), KEY)[0].get(ETH, SymbolBook())
    return s


# --- 3. an account that cannot be read ------------------------------------------------------- #

def blind(sim, error):
    def take(*a, **k):
        s = sim.snapshot(*a, **k)
        return replace(s, account=None, errors={**s.errors, "account": error})
    return take


def test_an_unreadable_account_alerts_and_stops_the_ping(sim):
    rec, rc = sim.cycle(blind(sim, "BybitAPIError: retCode=33004 retMsg='expired'"))
    assert rc == 0 and rec["dry_run"] is False
    assert any(a.startswith("ACCOUNT_UNREADABLE: account:") for a in rec["alerts"])
    assert rec["account_unreadable"] == {"sections": ["account"], "key_refused": True,
                                         "open": False}
    assert sim.ping.urls == []
    rec, _ = sim.cycle()
    assert "account_unreadable" not in rec and len(sim.ping.urls) == 1


def telegram(tmp_path, *blinds):
    from notify import Notifier
    sent = []
    n = Notifier({"TELEGRAM_BOT_TOKEN": "t", "ALERT_TELEGRAM_CHAT_ID": "1"},
                 sender=lambda *a: sent.append(a[2]) or True, state_file=tmp_path / "n")
    counts = []
    for b in blinds:
        rec = {"cycle_id": "c", "alerts": ["ACCOUNT_UNREADABLE: account: x"] if b else [],
               "risk_state": "NORMAL", "dry_run": False, "orders": []}
        if b:
            rec["account_unreadable"] = b
        rcc.notify_cycle(rec, n)
        counts.append(len(sent))
    return counts, sent


def b(key=False, open_=False):
    return {"sections": ["account"], "key_refused": key, "open": open_}


def test_telegram_at_once_for_a_refused_key_or_an_open_position(tmp_path):
    counts, sent = telegram(tmp_path, b(key=True))
    assert counts == [1] and "API KEY" in sent[0]
    (tmp_path / "n").unlink()
    counts, sent = telegram(tmp_path, b(open_=True))
    assert counts == [1] and "POSITION IS OPEN" in sent[0]


def test_one_read_error_while_flat_sends_nothing_two_do(tmp_path):
    counts, sent = telegram(tmp_path, b(), None, b(), None, b(), b(), None, None)
    assert counts == [0, 0, 0, 0, 0, 1, 1, 2] and sent[1].startswith("✅")


# --- 4. the book first ----------------------------------------------------------------------- #

def test_a_failure_after_the_orders_leaves_the_position_on_record(sim, monkeypatch):
    def full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(ledger, "write", full)
    rec, rc = sim.cycle()
    assert rc == 4 and any(a.startswith("CYCLE_CRASH") for a in rec["alerts"])
    assert sim.venue.s.shorts[ETH] > 0
    assert sim.book().status == "OPEN" and sim.book().perp_qty == sim.venue.s.shorts[ETH]


def test_no_entry_when_the_book_cannot_be_written(sim, monkeypatch):
    def full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(book_store, "save", full)
    rec, _ = sim.cycle()
    assert any(a.startswith("CRITICAL: STATE_UNWRITABLE") for a in rec["alerts"])
    assert rec["risk_state"] == "NO_NEW_POSITIONS" and not sim.venue.s.shorts.get(ETH)


def test_the_book_is_saved_between_the_two_legs(clock):
    seen = []
    x = FakeExchange(clock)
    ex.execute_plan(plan_of(enter()), snapshot(acct=account(usdt=200.0)), cfg(), "NORMAL", {}, "c",
                    x, clock=clock, sleep=clock.sleep,
                    persist=lambda bk: seen.append((bk[ETH].status, bk[ETH].perp_qty, x.spot)))
    assert seen[0] == ("OPEN", 0.03, 0.0)                   # short on record, spot not bought yet


# --- 5. the buffer --------------------------------------------------------------------------- #

CFG = cfg(SYMBOLS=[ETH], USDT_BUFFER_USD=20, TOTAL_CAPITAL_CAP_USD=200,
          MAX_NOTIONAL_PER_SYMBOL_USD=90, MAX_NOTIONAL_BY_SYMBOL={})


def acts(snap, book=None, state="NORMAL", c=CFG):
    p = plan_cycle(snap, c, state, book if book is not None else {ETH: OPEN}, "c")
    return [(a.kind, a.symbol, a.usdt) for a in p.actions], p


@pytest.mark.parametrize("equity,refill", [(20.0, None), (10.0, None), (9.99, 10.01), (-5.0, 25.0)])
@pytest.mark.parametrize("state", ["NORMAL", "NO_NEW_POSITIONS"])
def test_a_low_buffer_is_refilled_from_earn(equity, refill, state):
    got, p = acts(with_equity(open_snap(), equity), state=state)
    assert got == ([] if refill is None else [("EARN_REDEEM_FOR_MARGIN", None, refill)])
    assert any(a.startswith("BUFFER_LOW") for a in p.alerts) is (refill is not None)


def test_no_refill_while_flat_or_with_an_earn_order_under_way():
    from carry_builders import redeem_order
    snap = with_equity(snapshot(acct=account(usdt=0.0)), -5.0)
    assert acts(snap, {}, state="NO_NEW_POSITIONS")[0] == []
    snap = with_equity(open_snap(), 2.0)
    assert acts(replace(snap, earn=earn(orders=(redeem_order("cy-x"),))))[0] == []


def test_a_refill_takes_at_most_what_earn_has():
    snap = replace(with_equity(open_snap(), 0.0), earn=earn(staked=7.5))
    assert acts(snap)[0] == [("EARN_REDEEM_FOR_MARGIN", None, 7.5)]
    got, p = acts(replace(snap, earn=earn(staked=0.0)))
    assert got == [] and any("nothing left" in a for a in p.alerts)


def test_the_refill_is_a_redeem_order(clock):
    snap = with_equity(open_snap(), 5.0)
    plan = plan_cycle(snap, CFG, "NO_NEW_POSITIONS", {ETH: OPEN}, "c")
    x = FakeExchange(clock, short=0.03, spot=0.03)
    ex.execute_plan(plan, snap, CFG, "NO_NEW_POSITIONS", {ETH: OPEN}, "c", x, clock=clock,
                    sleep=clock.sleep)
    [call] = [c for c in x.calls if c[0] == "earn"]
    assert call[1] == "Redeem" and call[3]["amount"] == "15.00"


TWO = dict(CFG, SYMBOLS=[ETH, "BTCUSDT"])


def two(usdt, eth_open=True, staked=130.0):
    mk = {ETH: market(price=2417.0, rate=0.0005),
          "BTCUSDT": market("BTCUSDT", price=85_300.0, rate=0.0005)}
    return snapshot(markets=mk, positions={ETH: short(size=0.02 if eth_open else 0.0),
                                           "BTCUSDT": short("BTCUSDT")},
                    acct=account(usdt=usdt, coins={"ETH": 0.02} if eth_open else None),
                    earn_=earn(staked=staked))


def test_a_second_entry_never_spends_the_first_ones_buffer():
    eth = {ETH: SymbolBook(status="OPEN", perp_qty=0.02, spot_qty=0.02, entered_ms=NOW - 400 * H)}
    [(kind, sym, usdt)] = acts(two(20.0), eth, c=TWO)[0]
    assert (kind, sym) == ("EARN_REDEEM_FOR_ENTRY", "BTCUSDT")
    assert usdt == pytest.approx(0.001002 * 85_300.01 * 1.005, abs=0.02)      # all of the cost
    assert acts(two(100.0), eth, c=TWO)[0][0][0] == "EARN_REDEEM_FOR_ENTRY"   # 100 < cost + 20
    assert acts(two(106.0), eth, c=TWO)[0] == [("ENTER", "BTCUSDT", pytest.approx(85.47, abs=.01))]


def test_two_redeems_share_one_buffer_and_never_exceed_earn():
    got, _ = acts(two(0.0, eth_open=False, staked=200.0), {}, c=TWO)
    assert [k for k, _, _ in got] == ["EARN_REDEEM_FOR_ENTRY"] * 2
    cost = 0.03004 * 2417.01 + 0.001002 * 85_300.01
    assert sum(u for _, _, u in got) == pytest.approx(cost * 1.005 + 20, abs=0.05)
    got, p = acts(two(0.0, eth_open=False, staked=150.0), {}, c=TWO)
    assert [s for _, s, _ in got] == [ETH]
    assert any("not enough USDT in Earn" in w for w in p.no_entry["BTCUSDT"])


# --- 6. too small to trim -------------------------------------------------------------------- #

@pytest.mark.parametrize("kw", [{"adl": 5}, {"mm_rate": 0.45}])
def test_a_minimum_position_is_closed_instead_of_trimmed(kw):
    sb = replace(OPEN, perp_qty=0.01, spot_qty=0.01)
    p = plan_cycle(open_snap(size=0.01, **kw), CFG, "NORMAL", {ETH: sb}, "c")
    [a] = p.actions
    assert (a.kind, a.legs, a.spot_qty) == ("EXIT", ("spot", "perp"), 0.01)
    assert any(x.startswith("TRIM_IMPOSSIBLE") for x in p.alerts)
    p = plan_cycle(open_snap(size=0.03, **kw), CFG, "NORMAL", {ETH: OPEN}, "c")
    assert [a.kind for a in p.actions] == ["TRIM"]


# --- 7. settlements written down late ---------------------------------------------------------- #

class Log:
    def __init__(self, visible_at, fail_at=()):
        self.now, self.visible_at, self.fail_at = 0, visible_at, fail_at

    def get_transaction_log(self, start, end, currency, type_=None):
        assert end - start <= 7 * 86_400_000
        if self.now in self.fail_at:
            raise BybitAPIError("HTTP error: 502")
        row = {"symbol": ETH, "transactionTime": str(NOW), "change": "0.5"}
        return [row] if self.now >= self.visible_at and start <= NOW <= end else []


@pytest.mark.parametrize("late,fail", [(0, ()), (20_000, ()), (0, (NOW + 3_000,))])
def test_a_settlement_is_booked_once_however_late(late, fail):
    log, rows, last = Log(NOW + late, fail), [], NOW - 297_000
    for k in range(5):
        log.now = NOW + 3_000 + k * 300_000
        try:
            rows += rcc.realized_funding_live(log, last, log.now, rows)
        except BybitAPIError:
            pass
        last = log.now
    assert [(r["ts_ms"], r["amount"]) for r in rows] == [(NOW, 0.5)]


def test_a_long_outage_never_asks_for_more_than_seven_days():
    log = Log(NOW)
    log.now = NOW + 60_000
    assert len(rcc.realized_funding_live(log, NOW - 30 * 86_400_000, log.now)) == 1


def test_expected_funding_finds_a_late_history_row_once_and_never_before_the_entry():
    m = market()
    ts = [t for t, _ in m.settled]
    taken = ts[-1] + 303_000
    snap = snapshot(markets={ETH: m}, positions={ETH: short(size=0.03)}, now=taken)
    book = {ETH: replace(OPEN, entered_ms=ts[-2] + 60_000)}
    rows = risk.expected_funding(snap, book, taken - 300_000 + 1, [])
    assert [r["ts_ms"] for r in rows] == [ts[-1]]
    assert risk.expected_funding(snap, book, taken, rows) == []


# --- 8. the API key ---------------------------------------------------------------------------- #

GOOD = {"readOnly": 0, "ips": ["203.0.113.7"], "isMaster": False,
        "permissions": {"Wallet": [], "Earn": ["Earn"]}}


def problems(**change):
    return " | ".join(keycheck.inspect({**GOOD, **change}, NOW)[0])


def test_a_sound_key_has_no_problems():
    assert keycheck.inspect(GOOD, NOW) == ([], "IP bound to 1 address(es)")


@pytest.mark.parametrize("change,why", [
    ({"ips": ["*"], "expiredAt": "2027-01-01T00:00:00Z"}, "no bound IP"),
    ({"ips": [], "expiredAt": "garbage"}, "expiry unreadable"),
    ({"permissions": {"Wallet": ["AccountTransfer"]}}, "can move funds"),
    ({"permissions": {"Wallet": ["Withdraw"]}}, "can move funds"),
    ({"permissions": None}, "permissions unreadable"),
    ({"readOnly": 1}, "not Read-Write"),
    ({"isMaster": True}, "not a subaccount's")])
def test_an_unsound_key_is_named(change, why):
    assert why in problems(**change)


def test_the_expiry_counts_down():
    from datetime import datetime, timedelta, timezone
    end = datetime.fromtimestamp(NOW / 1000, timezone.utc) + timedelta(days=5, hours=1)
    p, line = keycheck.inspect({**GOOD, "ips": [], "expiredAt": end.isoformat()}, NOW)
    assert "(5 days)" in line and any("expires in 5 days" in x for x in p)


class Client:
    def __init__(self, info):
        self.info = info

    def get_api_key_info(self):
        if isinstance(self.info, Exception):
            raise self.info
        return self.info


def test_live_enable_refuses_an_unsound_or_unreadable_key(isolated_paths):
    from test_carry_live import flat_snap
    env = {"HERMES_RISK_HMAC_KEY": KEY, "BYBIT_CARRY_API_KEY": "k", "BYBIT_CARRY_API_SECRET": "s"}

    def found(info):
        ops = live_ops.LiveOps(cfg(), env, Client(info), now_ms=lambda: NOW,
                               snapshot_fn=flat_snap, roundtrip_active=lambda: False)
        return [p for p in ops.problems(100.0) if p.startswith("API key")]
    assert found(GOOD) == []
    assert "no bound IP" in found({**GOOD, "ips": []})[0]
    assert "could not be checked" in found(BybitAPIError("502"))[0]


def test_the_daily_summary_reports_the_key(isolated_paths, monkeypatch, capsys):
    import notify
    import summary
    sent = []
    monkeypatch.setattr(notify.Notifier, "event", lambda self, t: sent.append(t) or True)
    settings.env_file().write_text("BYBIT_CARRY_API_KEY=thekey\nBYBIT_CARRY_API_SECRET=s\n")
    monkeypatch.setattr(keycheck, "fetch", lambda c: GOOD)
    assert summary.main(["--system", "carry"]) == 0
    assert len(sent) == 1 and "API key: IP bound" in sent[0] and "thekey" not in sent[0]
    monkeypatch.setattr(keycheck, "fetch", lambda c: {**GOOD, "ips": []})
    summary.main(["--system", "carry"])
    assert len(sent) == 3 and sent[2].startswith("🔑 CARRY API KEY") and "no bound IP" in sent[2]


def test_preflight_carry_key(isolated_paths, monkeypatch, capsys):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "deploy"))
    import preflight
    assert preflight.main(["carry-key"]) == 1
    settings.env_file().write_text("BYBIT_CARRY_API_KEY=k\nBYBIT_CARRY_API_SECRET=s\n")
    monkeypatch.setattr(keycheck, "fetch", lambda c: GOOD)
    assert preflight.main(["carry-key"]) == 0
    monkeypatch.setattr(keycheck, "fetch", lambda c: {**GOOD, "ips": []})
    assert preflight.main(["carry-key"]) == 1 and "PROBLEM" in capsys.readouterr().out


# --- second reading of the review (23/12) ---------------------------------------------------- #

def test_a_bound_key_that_still_expires_is_reported():
    """Bybit: the expiry also applies to a key with a bound IP after the
    account's password was changed; -2 / 1970 means it never expires."""
    from datetime import datetime, timedelta, timezone
    never = {**GOOD, "deadlineDay": -2, "expiredAt": "1970-01-01T00:00:00Z"}
    assert keycheck.inspect(never, NOW) == ([], "IP bound to 1 address(es)")
    at = datetime.fromtimestamp(NOW / 1000, timezone.utc)
    p, line = keycheck.inspect({**GOOD, "expiredAt": (at + timedelta(days=5, hours=1)).isoformat()}, NOW)
    assert "(5 days)" in line and p == [f"API key expires in 5 days ({at + timedelta(days=5, hours=1):%Y-%m-%d})"]
    p, line = keycheck.inspect({**GOOD, "expiredAt": (at + timedelta(days=60)).isoformat()}, NOW)
    assert p == [] and "(60 days)" in line


def test_an_unbound_key_without_an_expiry_date_is_a_problem():
    assert "expiry unreadable" in problems(ips=["*"], expiredAt="1970-01-01T00:00:00Z")


@pytest.mark.parametrize("damage", [b"\xff\xfe\x00garbage\n", b"5\n"])
def test_a_damaged_ledger_never_stops_an_exit(sim, damage):
    """The ledger is read before the orders (to book late settlements once):
    a file the disk or a crash damaged must not cost the exit."""
    import risk_state
    sim.cycle()
    assert sim.book().status == "OPEN"
    [f] = ledger.home(sim.log_dir, False).glob("ledger/*.jsonl")
    f.write_bytes(f.read_bytes() + damage)
    sim.renew = lambda: risk_state.write(
        settings.carry_risk_state_file(), KEY, "UNWIND", "test", risk_state.SOURCE_OPERATOR,
        ts_ms=sim.clock_ms, profile=risk_state.CARRY_PROFILE)
    rec, _ = sim.cycle()
    assert not sim.venue.s.shorts.get(ETH) and sim.book().status == "FLAT"
    assert not any(a.startswith("CYCLE_CRASH") for a in rec["alerts"])


def test_an_unreadable_ledger_never_stops_an_exit(sim, monkeypatch):
    import risk_state

    def denied(*a, **k):
        raise PermissionError(13, "Permission denied")
    sim.cycle()
    monkeypatch.setattr(ledger, "read", denied)
    sim.renew = lambda: risk_state.write(
        settings.carry_risk_state_file(), KEY, "UNWIND", "test", risk_state.SOURCE_OPERATOR,
        ts_ms=sim.clock_ms, profile=risk_state.CARRY_PROFILE)
    rec, _ = sim.cycle()
    assert not sim.venue.s.shorts.get(ETH) and sim.book().status == "FLAT"
    assert any(a.startswith("LEDGER_UNREADABLE") for a in rec["alerts"])


def test_without_the_ledger_a_settlement_is_never_booked_twice():
    """booked=None (ledger unreadable): no overlap, only what is new."""
    log = Log(NOW)
    log.now = NOW + 300_000
    assert rcc.realized_funding_live(log, NOW + 1_000, log.now, None) == []
    assert len(rcc.realized_funding_live(log, NOW - 1_000, log.now, None)) == 1


# --- the margin buffer on Telegram ----------------------------------------------------------- #

def test_a_low_buffer_stays_reported_while_the_refill_is_under_way():
    from carry_builders import redeem_order
    snap = with_equity(open_snap(), 2.0)
    got, p = acts(replace(snap, earn=earn(orders=(redeem_order("cy-x"),))))
    assert got == [] and any("BUFFER_LOW" in a and "under way" in a for a in p.alerts)


def test_telegram_announces_a_low_buffer_once_and_again_when_earn_is_empty(tmp_path):
    from notify import Notifier
    sent = []
    n = Notifier({"TELEGRAM_BOT_TOKEN": "t", "ALERT_TELEGRAM_CHAT_ID": "1"},
                 sender=lambda *a: sent.append(a[2]) or True, state_file=tmp_path / "n")

    def cycle(*alerts):
        rcc.notify_cycle({"cycle_id": "c", "alerts": list(alerts), "risk_state": "NORMAL",
                          "dry_run": False, "orders": []}, n)
        return len(sent)
    low = "BUFFER_LOW: USDT equity 5.00 < 50% of the 20 buffer; 15.0 USDT from Easy Earn"
    empty = "BUFFER_LOW: USDT equity 1.00 < 50% of the 20 buffer; nothing left in Easy Earn to refill it"
    assert [cycle(), cycle(low), cycle(low), cycle(empty), cycle(empty), cycle(), cycle()] == \
        [0, 1, 1, 2, 2, 3, 3]
    assert "15.0 USDT from Easy Earn" in sent[0] and "nothing left" in sent[1]
    assert sent[2].startswith("✅")
