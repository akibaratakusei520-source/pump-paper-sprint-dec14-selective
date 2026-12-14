"""Selective-momentum paper bot for the Pump.fun 6H replay.

Capital preservation first: most fresh pump.fun coins die, and round-trip
fees (~1.25% each way plus the transaction fee) punish churn. So this bot
only buys a coin after the market itself has confirmed interest:

- the curve has attracted real SOL (real_quote_reserves above a floor), so
  the 1%-of-reserve size cap still allows a meaningful ticket;
- enough trades have printed that one wallet cannot be the whole story;
- price is well above where the coin started (momentum exists) but not so
  far above it that we are buying the vertical part of the move;
- price is still near its recent high (no buying a coin already rolling
  over), judged from the peak price observed since creation.

Exits are mechanical and symmetric: take profit, stop loss, a trailing
give-back from the peak since entry, and a hard time stop so a slot in the
five-position book is never parked in a dead coin. Position size is small
relative to the 10 SOL bankroll, which keeps drawdown far from the 50%
guardrail while still clearing the 0.01 SOL round-trip minimum on at
least twenty coins over six hours.

Everything is deterministic: no clock, no randomness, iteration only over
insertion-ordered dicts and the batch's own event order.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -------------------------------------------------------
MIN_REAL_RESERVE = 2 * SOL          # curve must hold >= 2 SOL of real quote
MIN_TRADES = 12                     # prints seen before we trust the move
MIN_AGE_SLOTS = 25                  # ~10s: skip the create-block scramble
MAX_AGE_SLOTS = 6000                # ~40min: stale coins rarely restart
MIN_MOMENTUM = 1.8                  # price >= 1.8x its first observed price
MAX_MOMENTUM = 12.0                 # ...but not already up 12x (too late)
MAX_PULLBACK_FROM_PEAK = 0.25       # within 25% of the observed peak
MAX_BUYS = 60                       # plenty for the 20-coin guardrail, bounded fee bleed

# --- sizing --------------------------------------------------------------
TICKET = SOL * 6 // 100             # 0.06 SOL target ticket
MIN_TICKET = SOL // 50              # 0.02 SOL floor (above 0.01 round-trip min)
MAX_CASH_FRACTION = 0.5             # never commit more than half the bankroll

# --- exits ---------------------------------------------------------------
TAKE_PROFIT = 0.45                  # +45% over entry price
STOP_LOSS = -0.20                   # -20% under entry price
TRAIL_GIVEBACK = 0.22               # sell if 22% below peak since entry,
TRAIL_ARM = 0.15                    # once the trade has been up 15%
MAX_HOLD_SLOTS = 3000               # ~20min hard time stop
SLIPPAGE_BPS = 800                  # wide enough to fill, tight enough to matter


class Coin:
    __slots__ = ("first_price", "peak_price", "bought", "entry_price",
                 "entry_slot", "peak_since_entry", "selling")

    def __init__(self, price):
        self.first_price = price
        self.peak_price = price
        self.bought = False
        self.entry_price = 0.0
        self.entry_slot = 0
        self.peak_since_entry = 0.0
        self.selling = False


coins = {}
buys_sent = 0


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def observe(state, batch):
    """Fold this batch's events into per-coin price memory."""
    touched = []
    for event in batch["events"]:
        mint = event["mint"]
        curve = state.curves.get(mint)
        if curve is None:
            continue
        price = price_of(curve)
        if price <= 0:
            continue
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(price)
        if price > coin.peak_price:
            coin.peak_price = price
        if coin.bought and price > coin.peak_since_entry:
            coin.peak_since_entry = price
        touched.append(mint)
    return touched


def exit_orders(state, orders):
    """Mechanical exits for every held position, checked every batch."""
    for mint, holding in list(state.positions.items()):
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete or coin.selling:
            continue
        price = price_of(curve)
        if price <= 0 or coin.entry_price <= 0:
            continue
        change = price / coin.entry_price - 1.0
        peak_change = coin.peak_since_entry / coin.entry_price - 1.0
        giveback = 1.0 - price / coin.peak_since_entry if coin.peak_since_entry > 0 else 0.0
        held = state.slot - coin.entry_slot
        reason = (
            change >= TAKE_PROFIT
            or change <= STOP_LOSS
            or (peak_change >= TRAIL_ARM and giveback >= TRAIL_GIVEBACK)
            or held >= MAX_HOLD_SLOTS
        )
        if reason and len(orders) < state.hello["caps"]["max_orders_per_batch"]:
            coin.selling = True
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SLIPPAGE_BPS,
            })


def entry_orders(state, touched, orders):
    global buys_sent
    if buys_sent >= MAX_BUYS:
        return
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    bankroll = int(state.hello["capital"]["lamports"])
    committed = bankroll - free
    slots = caps["max_open_positions"] - state.committed_position_count()
    seen = set()
    for mint in touched:
        if slots <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        if mint in seen:
            continue
        seen.add(mint)
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete or coin.bought:
            continue
        if mint in state.positions:
            continue
        if curve.created_slot is None:
            continue
        age = state.slot - curve.created_slot
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
            continue
        if curve.real_quote_reserves < MIN_REAL_RESERVE:
            continue
        if curve.trades < MIN_TRADES:
            continue
        price = price_of(curve)
        if price <= 0 or coin.first_price <= 0:
            continue
        momentum = price / coin.first_price
        if momentum < MIN_MOMENTUM or momentum > MAX_MOMENTUM:
            continue
        if coin.peak_price > 0 and price < coin.peak_price * (1.0 - MAX_PULLBACK_FROM_PEAK):
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(TICKET, cap)
        if amount < MIN_TICKET:
            continue
        if free < amount + tx:
            continue
        if committed + amount > bankroll * MAX_CASH_FRACTION:
            continue
        coin.bought = True
        coin.entry_price = price
        coin.entry_slot = state.slot
        coin.peak_since_entry = price
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": SLIPPAGE_BPS,
        })
        free -= amount + tx
        committed += amount
        slots -= 1
        buys_sent += 1
        if buys_sent >= MAX_BUYS:
            break


def on_batch(state, batch):
    touched = observe(state, batch)
    orders = []
    exit_orders(state, orders)
    entry_orders(state, touched, orders)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
