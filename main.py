"""Reserve-gated convex accumulation bot for pumpfun-replay/v2 (paper trading).

Idea: a coin only becomes interesting once real buyers have already pushed its
real quote reserve to a meaningful level -- that is traction you do not have to
guess at.  From there the target exposure grows convexly with the reserve, so
the bot pyramids into coins that keep attracting money and stays tiny in coins
that stall.  Adds are only made on pullbacks from the local price peak once
the reserve is high, most of a position is harvested before the curve can
complete, and a hard stop, a trailing exit and a reserve-collapse (dump) guard
cut losers fast so the five position slots recycle across many coins.

Deterministic: no clock, no environment, no randomness.  Only mints appearing
in the current batch plus currently held positions are evaluated, so the bot
stays fast over a full 6h replay.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry / sizing -------------------------------------------------------
ENTRY_MIN_REAL_SOL = 25.0       # traction gate: real reserve before first buy
ENTRY_MAX_REAL_SOL = 60.0       # too close to graduation to start fresh
TARGET_K = 0.006               # target exposure = K * real_sol ** TARGET_P
TARGET_P = 1.3                  # convex: winners get sized up as reserve grows
TARGET_CAP_SOL = 1.5            # per-coin exposure ceiling
RESERVE_NEAR_PEAK = 0.85        # buy only while reserve >= 85% of its peak
MIN_ORDER_SOL = 0.02           # ignore dust orders (fees would eat them)
ENTRY_PULLBACK = 0.93           # first buy only <= 93% of local price peak
PULLBACK = 0.85                 # adds only at <= 85% of local price peak
PULLBACK_MIN_REAL_SOL = 35.0    # ...and only once reserve is this high
REENTRY_COOLDOWN_SLOTS = 2000    # wait after an exit before re-entering a mint
MAX_BUYS_PER_MINT = 8           # repeated entries, but bounded

# --- exits ----------------------------------------------------------------
STOP_RATIO = 0.88               # hard stop: mark value <= 88% of cost
TRIM_RATIO = 1.20               # first take-profit trim
TRIM_FRACTION = 1.0             # bank the whole +20%: recycling beats riding
FULL_TP_RATIO = 1.5             # take it all off the table
TRAIL_ARM_RATIO = 1.2           # trailing exit arms once up 20%
TRAIL_DROP = 0.88               # exit if value falls to 88% of its peak ratio
HARVEST_REAL_SOL = 50.0         # harvest most of the position pre-graduation
HARVEST_FRACTION = 0.80
FINAL_HARVEST_REAL_SOL = 70.0   # ...and everything before completion
DUMP_RESERVE_DROP = 0.82        # reserve collapses to <=82% of peak: get out
STALE_SLOTS = 2500              # recycle slots from positions going nowhere
STALE_MAX_RATIO = 1.05

SLIPPAGE_BPS = 1500             # refuse fills that gap far past the decision

# per-mint memory: peak price/reserve, buy count, cooldown, peak value ratio,
# first-buy slot, whether the trim/harvest already fired for this holding.
mem = {}


def _m(mint):
    m = mem.get(mint)
    if m is None:
        m = {
            "peak_price": 0.0,
            "peak_slot": -10**9,
            "peak_real": 0,
            "buys": 0,
            "cooldown_until": -1,
            "peak_ratio": 0.0,
            "held_since": None,
            "trimmed": False,
            "harvested": False,
        }
        mem[mint] = m
    return m


def _price(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def _mark_value(curve, tokens):
    """Approximate SOL proceeds of selling `tokens` into the curve (pre-fee)."""
    denom = curve.virtual_token_reserves + tokens
    if denom <= 0:
        return 0
    return curve.virtual_quote_reserves * tokens // denom


def _target_lamports(real_lamports):
    real_sol = real_lamports / SOL
    target = TARGET_K * (real_sol ** TARGET_P)
    return int(min(target, TARGET_CAP_SOL) * SOL)


def on_batch(state, batch):
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    slot = state.slot
    free = state.free_cash_lamports()
    orders = []
    pending_mints = {p.order["mint"] for p in state.pending.values()}

    def room():
        return len(orders) < caps["max_orders_per_batch"]

    # -- 1. manage held positions first: exits free slots and lock in PnL --
    for mint in sorted(state.positions):
        if not room():
            break
        if mint in pending_mints:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        pos = state.positions[mint]
        m = _m(mint)
        if m["held_since"] is None:
            m["held_since"] = slot
            m["peak_ratio"] = 0.0
            m["trimmed"] = False
            m["harvested"] = False
        value = _mark_value(curve, pos.token_amount)
        ratio = value / pos.cost_lamports if pos.cost_lamports > 0 else 0.0
        if ratio > m["peak_ratio"]:
            m["peak_ratio"] = ratio
        real_sol = curve.real_quote_reserves / SOL

        sell_fraction = None
        if curve.real_quote_reserves <= DUMP_RESERVE_DROP * m["peak_real"] and m["peak_real"] > 0:
            sell_fraction = 1.0                      # creator / whale dump guard
        elif ratio <= STOP_RATIO:
            sell_fraction = 1.0                      # hard stop
        elif real_sol >= FINAL_HARVEST_REAL_SOL:
            sell_fraction = 1.0                      # never ride into completion
        elif ratio >= FULL_TP_RATIO:
            sell_fraction = 1.0
        elif m["peak_ratio"] >= TRAIL_ARM_RATIO and ratio <= TRAIL_DROP * m["peak_ratio"]:
            sell_fraction = 1.0                      # trailing exit
        elif real_sol >= HARVEST_REAL_SOL and not m["harvested"]:
            sell_fraction = HARVEST_FRACTION
            m["harvested"] = True
        elif ratio >= TRIM_RATIO and not m["trimmed"]:
            sell_fraction = TRIM_FRACTION
            m["trimmed"] = True
        elif slot - m["held_since"] >= STALE_SLOTS and ratio <= STALE_MAX_RATIO:
            sell_fraction = 1.0                      # stale: recycle the slot

        if sell_fraction is not None:
            tokens = int(pos.token_amount * sell_fraction)
            if tokens <= 0:
                continue
            if free < tx:
                continue
            orders.append({"side": "sell", "mint": mint, "token_amount": tokens,
                           "max_slippage_bps": SLIPPAGE_BPS})
            free -= tx
            if sell_fraction >= 1.0:
                m["cooldown_until"] = slot + REENTRY_COOLDOWN_SLOTS
                m["held_since"] = None
                m["buys"] = 0
            continue

    # -- 2. entries / pyramid adds from this batch's events -----------------
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    # positions we just fully sold still count as committed until the fill
    # lands, which is fine: it only delays a replacement by the latency.
    seen = set()
    for e in batch["events"]:
        if not room():
            break
        mint = e["mint"]
        if mint in seen or mint in pending_mints:
            continue
        seen.add(mint)
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        m = _m(mint)
        price = _price(curve)
        if price > m["peak_price"]:
            m["peak_price"] = price
            m["peak_slot"] = slot
        if curve.real_quote_reserves > m["peak_real"]:
            m["peak_real"] = curve.real_quote_reserves
        # A stale peak means the move is over: never buy a coin whose price
        # peak is old or whose reserve has already rolled over from its peak.
        if slot - m["peak_slot"] > 2000:
            continue
        if curve.real_quote_reserves < RESERVE_NEAR_PEAK * m["peak_real"]:
            continue

        real_sol = curve.real_quote_reserves / SOL
        held = state.positions.get(mint)
        if held is None:
            if slots_free <= 0:
                continue
            if not (ENTRY_MIN_REAL_SOL <= real_sol <= ENTRY_MAX_REAL_SOL):
                continue
            if slot < m["cooldown_until"]:
                continue
            # never chase a vertical candle: first entry is a pullback entry
            if m["peak_price"] <= 0 or price > ENTRY_PULLBACK * m["peak_price"]:
                continue
            current = 0
        else:
            if m["buys"] >= MAX_BUYS_PER_MINT:
                continue
            # pyramid only on a pullback, and only at high reserve
            if real_sol < PULLBACK_MIN_REAL_SOL:
                continue
            if m["peak_price"] <= 0 or price > PULLBACK * m["peak_price"]:
                continue
            current = held.cost_lamports

        target = _target_lamports(curve.real_quote_reserves)
        want = target - current
        cap = state.max_buy_lamports(mint)      # 1% of real reserve: self-impact ceiling
        amount = min(want, cap)
        if amount < MIN_ORDER_SOL * SOL:
            continue
        if free < amount + tx:
            amount = free - tx
            if amount < MIN_ORDER_SOL * SOL:
                continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": int(amount),
                       "max_slippage_bps": SLIPPAGE_BPS})
        free -= amount + tx
        m["buys"] += 1
        if held is None:
            slots_free -= 1
            m["held_since"] = slot
            m["peak_ratio"] = 0.0
            m["trimmed"] = False
            m["harvested"] = False
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
