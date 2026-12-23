"""carry/plan.py — one cycle's plan (CARRY_PLAN Phase 3). PURE: snapshot +
config + risk state + book -> Plan. No IO, no clock (now = snapshot time).

Per symbol, in this order:
  1. Reconcile what Bybit shows with the book. The spot leg is the book's
     spot_qty (capped by the wallet), never the whole wallet: a balance beyond
     book + dust is FOREIGN_BALANCE — never traded, no entry for the symbol.
     A short outside the book with spot in the wallet is a lost book
     (BOOK_MISMATCH, decision 13.15): no order on either leg except closing
     the part of the short beyond that spot, NO_NEW_POSITIONS, until
     /adopt carry puts min(short, spot) in the book without a trade. A short
     outside the book with no spot at all is an orphan and is closed
     (UNTRACKED_POSITION); a long perp is never ours and is closed; an orphan
     leg (spot without short = liquidation/ADL, or short without spot) is
     closed in this cycle (ORPHAN_LEG); a short smaller than we left it is ADL
     (ADL_DETECTED) and the excess spot is sold (R13, R14). A position that
     cannot be read while the book is OPEN is CRITICAL POSITION_UNREADABLE
     every cycle; after UNREADABLE_EXIT_CYCLES in a row the book's legs are
     closed (spot, then perp reduceOnly) — 17-18/10 the position was blind
     for the whole hold. The book's dust_qty (the remainder of the coin fee)
     is ours: FOREIGN_BALANCE is only what lies beyond book + dust.
  2. Risk exits, allowed in every state and inside the settlement window:
     UNWIND (spot, then perp reduceOnly), MMR >= MMR_EMERGENCY (perp first),
     symbol not Trading (R28), spot coin no longer active collateral (R12).
  3. Risk reductions: hedge drift > MAX_HEDGE_DRIFT_PCT -> rebalance TOWARD
     neutral; ADL rank >= ADL_RANK_REDUCE or MMR >= MMR_REDUCE -> TRIM both
     legs by TRIM_FRACTION (R13, R15); a position too small to halve on the
     perp step (0.001 BTC) is closed instead.
  4. The funding decision (carry.decide.decide_symbol): EXIT / HOLD / ENTER /
     STAY_OUT, with its settlement window and hysteresis.
  5. Entry (decision 13.4): if the UTA lacks the USDT, EARN_REDEEM_FOR_ENTRY
     only; the legs wait for a Success redeem in a later cycle. A redeem that
     fails, outlives REDEEM_TIMEOUT_HOURS (EARN_REDEEM_STUCK) or whose entry
     conditions are gone is abandoned; its USDT goes back to Earn.
  6. Account level (decision 13.5): idle USDT back to Earn — never the
     USDT_BUFFER_USD while a position is open, never a non-USDT coin, never in
     a cycle that also trades or waits for a redeem. The other way, while a
     position is open: a USDT equity under BUFFER_REFILL_BELOW of the buffer is
     refilled from Earn (EARN_REDEEM_FOR_MARGIN, allowed in every state).
Every action is checked against carry/state.is_allowed before it is returned.

Book transitions that need no exchange confirmation (REDEEMING started,
abandoned, adopted, closed) are returned in book_updates; transitions that
depend on fills (ENTER -> OPEN, EXIT -> FLAT) belong to execute.py (Phase 4).
A symbol with spot orders of unknown fate (pending_spot) gets no entry until
execute.resolve_pending settles them.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from types import MappingProxyType
from typing import Dict, List, Mapping, Optional, Tuple

from carry import state as cs
from carry.config import notional_cap, to_params
from carry.decide import Decision, FundingView, PositionView, decide_symbol
from carry.preflight import spot_fee, tradable_symbols
from carry.snapshot import EARN_FAIL, EARN_SUCCESS, Snapshot

TRIM_FRACTION = 0.5
# A position that cannot be read while the book is OPEN: CRITICAL every
# cycle, and after this many cycles in a row a controlled exit on the
# book's quantities (spot sell, perp reduceOnly).
UNREADABLE_EXIT_CYCLES = 6
# While a position is open, a USDT equity under this share of USDT_BUFFER_USD
# is refilled to the full buffer from Easy Earn (a rising price eats it: the
# short's loss is USDT, the spot's gain is coin; below zero Bybit lends).
BUFFER_REFILL_BELOW = 0.5
ENTRY_PRICE_SLACK = 0.005          # USDT kept above the spot cost for price moves
EARN_RETURN_MIN_USD = 1.0
DAY_MS = 86_400_000
FLAT, REDEEMING, OPEN = "FLAT", "REDEEMING", "OPEN"


@dataclass(frozen=True)
class SymbolBook:
    """What the system remembers about a symbol between cycles."""
    status: str = FLAT
    redeem_link: Optional[str] = None
    redeem_started_ms: Optional[int] = None
    redeem_amount: Optional[float] = None
    entered_ms: Optional[int] = None
    perp_qty: float = 0.0                        # short size we left it at (ADL check)
    spot_qty: float = 0.0                        # base coin the system holds (net of fees)
    pending_spot: Tuple[str, ...] = ()           # "Buy:<link>"/"Sell:<link>" of unknown fate
    entry_times: Tuple[int, ...] = ()            # for MAX_ROUND_TRIPS_PER_30D
    collateral_ratio: Optional[float] = None     # last seen (R16)
    # Base coin of ours below the spot minimum, kept across FLAT: the
    # remainder of the coin-denominated buy fee (17-18/10: 0.00000998 ETH).
    # The next entry buys that much less; its exit sells it with the rest.
    dust_qty: float = 0.0
    # Cycles in a row the position could not be read while OPEN.
    unreadable_cycles: int = 0


@dataclass(frozen=True)
class Action:
    kind: str                                    # carry/state.py action names
    symbol: Optional[str]
    reason: str
    legs: Tuple[str, ...] = ()                   # order of the legs
    perp_qty: Optional[float] = None             # None on an exit = all, reduceOnly
    spot_qty: Optional[float] = None
    usdt: Optional[float] = None
    coin: Optional[str] = None                   # Earn actions: always USDT
    order_link_id: Optional[str] = None


@dataclass(frozen=True)
class Plan:
    actions: Tuple[Action, ...]
    alerts: Tuple[str, ...]
    decisions: Mapping[str, Decision]
    book_updates: Mapping[str, SymbolBook]
    no_entry: Mapping[str, Tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({}))
    escalate: Optional[str] = None               # NO_NEW_POSITIONS on a BOOK_MISMATCH
    adopted: Tuple[str, ...] = ()                # symbols put in the book by /adopt carry


def _dec(x) -> Decimal:
    return Decimal(str(x))


def _diff(a: float, b: float) -> float:
    """a - b without binary rounding (0.03 - 0.01 is 0.02, not 0.019999)."""
    return float(_dec(a) - _dec(b))


def _add(a: float, b: float) -> float:
    return float(_dec(a) + _dec(b))


def _floor_to(x: float, step: float) -> float:
    return float((_dec(x) / _dec(step)).to_integral_value(rounding=ROUND_FLOOR) * _dec(step))


def _ceil_to(x: float, step: float) -> float:
    return float((_dec(x) / _dec(step)).to_integral_value(rounding=ROUND_CEILING) * _dec(step))


def link_id(cycle_id: str, tag: str, symbol: str) -> str:
    raw = f"{cycle_id}-{tag}-{symbol}"
    clean = "cy-" + re.sub(r"[^A-Za-z0-9_-]", "_", raw)
    return clean if len(clean) <= 36 else "cy-" + hashlib.sha256(raw.encode()).hexdigest()[:33]


def plan_cycle(snap: Snapshot, cfg: Mapping, risk_state: str, book: Mapping[str, SymbolBook],
               cycle_id: str, adopt: bool = False) -> Plan:
    now = snap.taken_ms
    params = to_params(cfg)
    alerts: List[str] = []
    actions: List[Action] = []
    decisions: Dict[str, Decision] = {}
    updates: Dict[str, SymbolBook] = {}
    no_entry: Dict[str, Tuple[str, ...]] = {}

    state = risk_state if risk_state in cs.STATES else "NO_NEW_POSITIONS"
    acct, earn = snap.account, snap.earn
    buffer = float(cfg["USDT_BUFFER_USD"])

    # ---- account-wide gates -------------------------------------------------
    block: List[str] = []
    if state != "NORMAL":
        block.append(f"risk_state {state}")
    if snap.region_restricted:
        alerts.append("REGION_RESTRICTED: Bybit refused a request for regional reasons")
        block.append("region restricted")
    if snap.foreign_orders:
        alerts.append(f"FOREIGN_ACTIVITY: {len(snap.foreign_orders)} open order(s) without our "
                      f"orderLinkId")
        block.append("foreign activity")
    emergency = reduce = False
    if acct is None:
        block.append("account unreadable")
    else:
        if not acct.cross_margin:
            alerts.append(f"MARGIN_MODE: {acct.margin_mode}, cross/portfolio required (R18)")
            block.append("margin mode")
        borrow = acct.balance("USDT").borrow
        if borrow > 0:
            alerts.append(f"USDT_BORROW: {borrow} USDT borrowed")
            if borrow > float(cfg["MAX_USDT_BORROW_USD"]):
                alerts.append(f"USDT_BORROW_LIMIT: {borrow} > MAX_USDT_BORROW_USD "
                              f"{cfg['MAX_USDT_BORROW_USD']}")
                block.append("USDT borrow over the limit")
        mmr = acct.mm_rate
        if mmr >= cfg["MMR_EMERGENCY"]:
            emergency = True
            alerts.append(f"MARGIN_EMERGENCY: accountMMRate {mmr} >= {cfg['MMR_EMERGENCY']}")
        elif mmr >= cfg["MMR_REDUCE"]:
            reduce = True
            alerts.append(f"MARGIN_REDUCE: accountMMRate {mmr} >= {cfg['MMR_REDUCE']}")
        elif mmr >= cfg["MMR_WARN"]:
            alerts.append(f"MARGIN_WARN: accountMMRate {mmr} >= {cfg['MMR_WARN']}")
        if emergency or reduce:
            block.append("margin")
    if earn is None:
        block.append("earn unreadable")
    if snap.open_orders is None:
        block.append("orders unreadable")
    tradable, pf_alerts = tradable_symbols(snap, cfg)
    alerts.extend(pf_alerts)

    symbols = list(dict.fromkeys(list(cfg["SYMBOLS"]) +
                                 [s for s, b in book.items() if b.status != FLAT]))
    # A short the book does not know, with spot in the wallet (decision
    # 13.15): the book was lost, not the hedge. Closing the short would leave
    # the spot naked, so nothing is traded until /adopt carry; the whole
    # account takes no new exposure meanwhile.
    mismatch = [] if adopt else [s for s in symbols if _lost_book(s, book, snap)]
    if mismatch:
        block.append(f"book mismatch {mismatch}")
    adopted: List[str] = []
    open_notional = 0.0
    for sym in symbols:
        pos = snap.positions.get(sym)
        m = snap.markets.get(sym)
        if pos is not None and pos.side == "Sell" and m is not None:
            open_notional += pos.size * m.mark_price
    wallet_usdt = acct.balance("USDT").wallet if acct else 0.0
    committed_usdt = 0.0            # USDT this plan already spends on entries
    buffer_kept = False             # an entry of this plan already sets the buffer aside
    redeeming_usdt = 0.0            # USDT this plan already takes out of Earn

    for sym in symbols:
        sb = book.get(sym, SymbolBook())
        m = snap.markets.get(sym)
        usable = m if (m is not None and f"market:{sym}" not in snap.stale) else None
        pos = snap.positions.get(sym)
        base = sym[:-len("USDT")]
        wallet_spot = acct.balance(base).wallet if acct else None
        dust = m.spot.min_qty if m else 0.0

        # ---- 0. a position that cannot be read --------------------------------------
        unread = f"positions:{sym}" in snap.errors
        if sb.status == OPEN:
            n = sb.unreadable_cycles + 1 if unread else 0
            if n != sb.unreadable_cycles:
                sb = replace(sb, unreadable_cycles=n)
                updates[sym] = sb
        if sb.status == OPEN and unread:
            exit_now = sb.unreadable_cycles >= UNREADABLE_EXIT_CYCLES
            alerts.append(f"CRITICAL: POSITION_UNREADABLE: {sym} book OPEN (short {sb.perp_qty}, "
                          f"spot {sb.spot_qty}), position unreadable {sb.unreadable_cycles}/"
                          f"{UNREADABLE_EXIT_CYCLES} cycles"
                          + ("; controlled exit on the book's quantities" if exit_now else "")
                          + f": {snap.errors[f'positions:{sym}']}"[:400])
            no_entry[sym] = no_entry.get(sym, ()) + ("position unreadable",)
            if exit_now:
                held_now = sb.spot_qty if wallet_spot is None else min(wallet_spot, sb.spot_qty)
                actions.append(Action("EXIT", sym, f"position unreadable "
                                      f"{sb.unreadable_cycles} cycles in a row",
                                      legs=("spot", "perp"), perp_qty=sb.perp_qty or None,
                                      spot_qty=held_now or None))
                continue

        if acct is not None and base in acct.collateral:
            ratio = acct.collateral[base].ratio
            if sb.collateral_ratio and ratio < sb.collateral_ratio * (1 - cfg["CVR_DROP_ALERT"]):
                alerts.append(f"CVR_DROP: {base} collateral ratio {sb.collateral_ratio} -> {ratio}")
                no_entry.setdefault(sym, ())
                no_entry[sym] += ("collateral ratio dropped",)
            elif ratio != sb.collateral_ratio and sb.status == FLAT and sym not in updates:
                updates[sym] = replace(sb, collateral_ratio=ratio)

        # ---- 1. reconcile -----------------------------------------------------------
        if pos is not None and pos.side == "Buy" and pos.size > 0:
            alerts.append(f"UNTRACKED_POSITION: {sym} long perp {pos.size} is never ours")
            actions.append(Action("EXIT", sym, "long perp is never ours", legs=("perp",)))
            continue
        short_qty = (pos.size if pos is not None else None)
        in_pos = sb.status == OPEN or bool(short_qty)
        if sb.status != OPEN and short_qty and (sym in mismatch or (adopt and _lost_book(
                sym, book, snap))):
            spot_w = wallet_spot or 0.0
            held_spot = min(short_qty, spot_w)
            step = m.perp.qty_step if m is not None else None
            excess = _floor_to(_diff(short_qty, held_spot), step) if step else 0.0
            if adopt:
                alerts.append(f"BOOK_ADOPTED: {sym} short {short_qty}, spot {held_spot} put in the "
                              f"book by /adopt carry; no trade")
                sb = replace(sb, status=OPEN, entered_ms=None, perp_qty=short_qty,
                             spot_qty=held_spot, redeem_link=None, redeem_started_ms=None,
                             redeem_amount=None)
                updates[sym] = sb
                adopted.append(sym)
            else:
                alerts.append(f"BOOK_MISMATCH: {sym} short {short_qty} not in the book with "
                              f"{'an unreadable wallet' if wallet_spot is None else f'{spot_w} {base} in the wallet'}"
                              f"; no order on either leg until /adopt carry")
                no_entry[sym] = no_entry.get(sym, ()) + ("book mismatch",)
            if excess > 0 and wallet_spot is not None:
                actions.append(Action("REBALANCE_TOWARD_NEUTRAL", sym,
                                      f"short {short_qty} beyond the wallet spot {spot_w}",
                                      legs=("perp",), perp_qty=excess))
            continue
        if sb.status != OPEN and short_qty:
            # Short outside the book and no spot at all: a naked short, an
            # orphan, closed below.
            alerts.append(f"UNTRACKED_POSITION: {sym} short {short_qty} not in the book; adopted "
                          f"without spot")
            sb = replace(sb, status=OPEN, entered_ms=None, perp_qty=short_qty, spot_qty=0.0,
                         redeem_link=None, redeem_started_ms=None, redeem_amount=None)
            updates[sym] = sb
        # The spot leg is the book's quantity, capped by what the wallet holds;
        # anything beyond book + dust is foreign: never traded, no entry.
        held = sb.spot_qty if sb.status == OPEN else 0.0
        spot = None if wallet_spot is None else min(wallet_spot, held)
        if wallet_spot is not None and _diff(wallet_spot, held + sb.dust_qty) > dust:
            alerts.append(f"FOREIGN_BALANCE: {sym} {_diff(wallet_spot, held + sb.dust_qty)} "
                          f"{base} beyond the book ({held} + dust {sb.dust_qty}); not traded, "
                          f"no entry")
            no_entry[sym] = no_entry.get(sym, ()) + ("foreign balance",)
        # What an exit sells: with the wallet unreadable, the book's quantity
        # (the exchange refuses what is not there; the short then stays).
        sell_spot = (held if spot is None else spot) or None
        known = short_qty is not None and spot is not None
        if sb.status == OPEN and known:
            if short_qty == 0 and spot > dust:
                alerts.append(f"ORPHAN_LEG: {sym} spot {spot} without a short (liquidation/ADL)")
                actions.append(Action("EXIT", sym, "orphan spot", legs=("spot",), spot_qty=spot))
                continue
            if short_qty > 0 and spot < dust:
                alerts.append(f"ORPHAN_LEG: {sym} short {short_qty} without spot")
                actions.append(Action("EXIT", sym, "orphan short", legs=("perp",)))
                continue
            if short_qty == 0:
                updates[sym] = SymbolBook(entry_times=sb.entry_times,
                                          collateral_ratio=sb.collateral_ratio,
                                          dust_qty=_add(sb.dust_qty, spot))
                sb, in_pos = updates[sym], False

        # ---- 2. risk exits ------------------------------------------------------------
        if in_pos:
            why = None
            legs = ("spot", "perp")
            if state == "UNWIND":
                why = "risk_state UNWIND"
            if emergency:
                why, legs = "margin emergency", ("perp", "spot")
            if why is None and m is not None and not (m.perp.trading and m.spot.trading):
                why = f"not Trading (perp {m.perp.status}, spot {m.spot.status})"
            if why is None and acct is not None and base in acct.collateral \
                    and not acct.collateral[base].active:
                why = f"{base} is not active UTA collateral (R12)"
            if why:
                actions.append(Action("EXIT", sym, why, legs=legs, spot_qty=sell_spot))
                continue

            # ---- 3. risk reductions -------------------------------------------------
            if known and m is not None:
                if sb.perp_qty and short_qty < sb.perp_qty - m.perp.qty_step / 2:
                    alerts.append(f"ADL_DETECTED: {sym} short {sb.perp_qty} -> {short_qty} "
                                  f"without our order")
                drift = (spot - short_qty) / short_qty * 100
                if abs(drift) > cfg["MAX_HEDGE_DRIFT_PCT"]:
                    if spot > short_qty:
                        qty = _floor_to(_diff(spot, short_qty), m.spot.qty_step)
                        actions.append(Action("REBALANCE_TOWARD_NEUTRAL", sym,
                                              f"spot {spot} over short {short_qty}",
                                              legs=("spot",), spot_qty=qty))
                    else:
                        qty = _floor_to(_diff(short_qty, spot), m.perp.qty_step)
                        actions.append(Action("REBALANCE_TOWARD_NEUTRAL", sym,
                                              f"short {short_qty} over spot {spot}",
                                              legs=("perp",), perp_qty=qty))
                    continue
                adl_high = pos is not None and pos.adl_rank >= cfg["ADL_RANK_REDUCE"]
                if adl_high or reduce:
                    perp_trim = _floor_to(short_qty * TRIM_FRACTION, m.perp.qty_step)
                    if perp_trim > 0:
                        actions.append(Action(
                            "TRIM", sym, "ADL rank high" if adl_high else "margin reduce",
                            legs=("spot", "perp"), perp_qty=perp_trim,
                            spot_qty=_floor_to(min(perp_trim, spot), m.spot.qty_step)))
                    else:
                        alerts.append(f"TRIM_IMPOSSIBLE: {sym} short {short_qty} cannot be halved "
                                      f"on the {m.perp.qty_step} step; closing it")
                        actions.append(Action(
                            "EXIT", sym, ("ADL rank high" if adl_high else "margin reduce")
                            + ", too small to trim", legs=("spot", "perp"), spot_qty=spot))
                    continue

        # ---- 4. funding decision -------------------------------------------------------
        if usable is None:
            no_entry[sym] = no_entry.get(sym, ()) + ("market unreadable or stale",)
            if sb.status == REDEEMING:
                _redeem_step(sym, sb, None, False, now, cfg, earn, alerts, actions, updates)
            continue
        recent = sum(1 for t in sb.entry_times if now - 30 * DAY_MS < t <= now)
        room = float(cfg["TOTAL_CAPITAL_CAP_USD"]) - buffer - open_notional
        view = FundingView(sym, now, usable.next_funding_time_ms, usable.funding_interval_min,
                           usable.previous_interval_min, usable.predicted_rate,
                           usable.settled_rates,
                           layer_a_apr(earn, cfg, sym, wallet_usdt - committed_usdt, room),
                           usable.basis_bps, usable.spread_bps)
        d = decide_symbol(view, PositionView(in_pos, sb.entered_ms, recent), params, risk_state=state)
        decisions[sym] = d
        if in_pos:
            if d.action == "EXIT":
                actions.append(Action("EXIT", sym, d.reason, legs=("spot", "perp"),
                                      spot_qty=sell_spot))
            continue

        # ---- 5. entry ---------------------------------------------------------------------
        why_not = list(block) + snap.missing_for_entry(sym) + list(no_entry.get(sym, ()))
        if sym not in tradable:
            why_not.append("preflight: minimum position does not fit or market unusable")
        if acct is not None and base in acct.collateral and not acct.collateral[base].active:
            why_not.append(f"{base} not active collateral")
        if sb.pending_spot:
            why_not.append(f"unresolved spot orders {list(sb.pending_spot)}")
        no_entry[sym] = tuple(why_not)
        wants = d.action == "ENTER" and not why_not
        own_dust = sb.dust_qty if wallet_spot is None else min(sb.dust_qty, wallet_spot)
        size = _entry_size(usable, cfg, spot_fee(snap, sym, cfg), own_dust) if wants else None
        if size is not None:
            perp_qty, spot_qty, cost = size
            room = float(cfg["TOTAL_CAPITAL_CAP_USD"]) - buffer - open_notional
            if cost > room:
                no_entry[sym] += (f"capital: {cost:.2f} > room {room:.2f}",)
                size = None
        redeemed = False
        if sb.status == REDEEMING:
            enter = _redeem_step(sym, sb, d, bool(size), now, cfg, earn, alerts, actions, updates)
            if not (enter and size is not None):
                continue
            redeemed = True
            sb = updates.get(sym, sb)
        if size is None:
            continue
        # The entry needs the spot cost (+ the buffer for a first position);
        # the slack is only added to what is redeemed, so that a price move
        # between the redeem and the entry is already paid for.
        # The buffer is asked for once per plan, and also when a position is
        # already open: the USDT in the UTA then IS its buffer, never spent.
        reserve = 0.0 if buffer_kept else buffer
        need = size[2] + reserve
        free = wallet_usdt - committed_usdt
        if free >= need:
            actions.append(Action("ENTER", sym, d.reason, legs=("perp", "spot"),
                                  perp_qty=size[0], spot_qty=size[1], usdt=size[2]))
            committed_usdt += need
            buffer_kept = True
            open_notional += size[2]
            continue
        if redeemed:
            alerts.append(f"ENTRY_FUNDS_SHORT: {sym} redeem complete but {free:.2f} USDT < "
                          f"{need:.2f} needed now; redeeming the difference")
        want = size[2] * (1 + ENTRY_PRICE_SLACK) + reserve
        amount = _ceil_to(want - max(free, 0.0), 0.01)
        left = earn.staked - redeeming_usdt if earn else 0.0
        if left < amount:
            no_entry[sym] += (f"not enough USDT in Earn ({left if earn else '?'} < {amount})",)
            continue
        redeeming_usdt += amount
        committed_usdt += min(max(free, 0.0), want)
        buffer_kept = True
        link = link_id(cycle_id, "R", sym)
        actions.append(Action("EARN_REDEEM_FOR_ENTRY", sym, d.reason, usdt=amount, coin="USDT",
                              order_link_id=link))
        updates[sym] = replace(sb, status=REDEEMING, redeem_link=link, redeem_started_ms=now,
                               redeem_amount=amount)

    # ---- 6. the buffer, and idle USDT back to Earn ------------------------------------------
    final = {s: updates.get(s, book.get(s, SymbolBook())) for s in set(book) | set(updates)}
    busy = any(a.kind != "EARN_RETURN" for a in actions)
    waiting = any(b.status == REDEEMING for b in final.values())
    is_open = any(b.status == OPEN for b in final.values())
    if acct is not None and earn is not None and is_open and not mismatch \
            and not any(a.kind in ("EXIT", "ENTER") for a in actions):
        equity = acct.balance("USDT").equity
        if equity < buffer * BUFFER_REFILL_BELOW:
            amount = _floor_to(min(_ceil_to(_diff(buffer, equity), 0.01),
                                   earn.staked - redeeming_usdt), 0.01)
            if earn.unfinished:                     # reported until the buffer is back
                how = "an Easy Earn order is under way"
            elif amount < EARN_RETURN_MIN_USD:
                how = "nothing left in Easy Earn to refill it"
            else:
                how = f"{amount} USDT from Easy Earn"
                actions.append(Action("EARN_REDEEM_FOR_MARGIN", None, "margin buffer low",
                                      usdt=amount, coin="USDT"))
                busy = True
            alerts.append(f"BUFFER_LOW: USDT equity {equity:.2f} < {BUFFER_REFILL_BELOW:.0%} of the "
                          f"{buffer} buffer; {how}")
    if acct is not None and earn is not None and not busy and not waiting and not earn.unfinished \
            and acct.balance("USDT").borrow == 0 and not mismatch and not adopted:
        any_open = any(b.status == OPEN for b in final.values()) or any(
            p.size > 0 for p in snap.positions.values())
        keep = buffer if any_open else 0.0
        amount = _floor_to(min(wallet_usdt, acct.balance("USDT").equity) - keep, 0.01)
        if amount >= max(EARN_RETURN_MIN_USD, earn.min_stake or 0.0):
            actions.append(Action("EARN_RETURN", None, "idle USDT back to Easy Earn", usdt=amount,
                                  coin="USDT"))

    permitted = []
    for a in actions:
        if cs.is_allowed(state, a.kind):
            permitted.append(a)
        else:
            alerts.append(f"CRITICAL: {a.kind} {a.symbol} planned in {state}; dropped")
    return Plan(tuple(permitted), tuple(alerts), MappingProxyType(decisions),
                MappingProxyType(updates), MappingProxyType(no_entry),
                escalate="NO_NEW_POSITIONS" if mismatch else None, adopted=tuple(adopted))


def _lost_book(sym: str, book: Mapping[str, SymbolBook], snap: Snapshot) -> bool:
    """A short the book does not hold, next to spot in the wallet (or a
    wallet that cannot be read, so the spot cannot be ruled out)."""
    sb = book.get(sym, SymbolBook())
    pos = snap.positions.get(sym)
    if sb.status == OPEN or pos is None or pos.side != "Sell" or not pos.size:
        return False
    if snap.account is None:
        return True
    m = snap.markets.get(sym)
    dust = m.spot.min_qty if m is not None else 0.0
    return snap.account.balance(sym[:-len("USDT")]).wallet > dust


def layer_a_apr(earn, cfg: Mapping, sym: str, idle_usdt: float,
                room: Optional[float] = None) -> Optional[float]:
    """Layer A as the entry's opportunity cost (18/10, approved): an entry
    takes its cost off the TOP of what would earn (Earn + idle USDT, which
    goes back to Earn), so it gives up the rate of that top slice. With
    tiers (6.94 % up to 100 USDT, 1.94 % above) that is the marginal rate,
    not the average; with a flat rate both are the same."""
    if earn is None:
        return None
    if not earn.tiers:
        return earn.apr
    total = earn.staked + max(idle_usdt, 0.0)
    cost = min(notional_cap(cfg, sym), total)
    if room is not None:
        cost = min(cost, max(room, 0.0))
    return earn.slice_apr(total - cost, total)


def _entry_size(m, cfg: Mapping, fee: float, dust: float = 0.0
                ) -> Optional[Tuple[float, float, float]]:
    """(perp_qty, spot_buy_qty, spot_cost_usdt) within the symbol's notional
    limit, or None when not even the minimum fits. The book's dust (ours,
    already in the wallet) is bought that much less."""
    from carry.preflight import min_position
    limit = notional_cap(cfg, m.symbol)
    ask = m.spot_ask
    perp_qty = _floor_to(limit * (1 - fee) / ask, m.perp.qty_step)
    mp = min_position(m, fee)
    if perp_qty < mp.perp_qty:
        return None
    for _ in range(1000):
        spot_qty = max(_ceil_to(max(_diff(perp_qty, dust), 0.0) / (1 - fee), m.spot.qty_step),
                       m.spot.min_qty)
        cost = spot_qty * ask
        if cost <= limit:
            return perp_qty, spot_qty, cost
        perp_qty = _floor_to(_diff(perp_qty, m.perp.qty_step), m.perp.qty_step)
        if perp_qty < mp.perp_qty:
            return None
    return None


def _redeem_step(sym, sb: SymbolBook, d: Optional[Decision], can_enter: bool, now: int, cfg,
                 earn, alerts, actions, updates) -> bool:
    """One cycle of an entry waiting for its redeem. True = enter now."""
    order = earn.order(sb.redeem_link) if (earn and sb.redeem_link) else None
    st = order.state if order else None
    elapsed = now - (sb.redeem_started_ms or now)
    timeout = float(cfg["REDEEM_TIMEOUT_HOURS"]) * 3_600_000

    def abandon(reason):
        updates[sym] = SymbolBook(entry_times=sb.entry_times, collateral_ratio=sb.collateral_ratio,
                                  dust_qty=sb.dust_qty)
        return False

    if st == EARN_FAIL:
        alerts.append(f"EARN_REDEEM_FAILED: {sym} redeem {sb.redeem_link} failed; entry abandoned")
        return abandon("failed")
    if st == EARN_SUCCESS:
        if d is not None and d.action == "ENTER" and can_enter:
            updates[sym] = replace(sb, status=FLAT, redeem_link=None, redeem_started_ms=None,
                                   redeem_amount=None)
            return True
        waiting_window = d is not None and "settlement window" in d.reason
        if waiting_window and elapsed < timeout:
            return False
        return abandon("conditions gone")
    if elapsed >= timeout:
        alerts.append(f"EARN_REDEEM_STUCK: {sym} redeem {sb.redeem_link} not complete after "
                      f"{elapsed / 3_600_000:.1f} h; entry abandoned")
        return abandon("timeout")
    if d is not None and d.action != "ENTER" and "settlement window" not in d.reason:
        return abandon("conditions gone")
    return False
