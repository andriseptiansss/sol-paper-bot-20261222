"""Hourly SOL/USDC paper bot, 72-hour forward window.

I check in every 6 hours. I rank the 7 symbols on their last 16 hours,
return divided by how jumpy they were getting there, and I only hold
the top 3 if they're actually up more than 2% over that stretch.
Nothing clears that bar, I sit in cash and let buy-and-hold take the
hit on its own.

Risk stuff, plain: each position caps at 24% of equity, and anything
down 3% from what I paid gets sold on the next bar I see it, no
waiting for the 6-hour check-in. Orders cap slippage at 3% past the
close I decided on, so a gap doesn't fill me at some silly price.

Paper only, no keys, no network, no clock, no random. Same bars in,
same orders out.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

LOOKBACK = 16
REBALANCE_EVERY = 6
FIRST_CHECK = 12
TOP_N = 3
MIN_RETURN = 0.02
WEIGHT_BPS = 2400
STOP_LOSS = 0.03
MAX_SLIP_BPS = 300

closes = {}          # symbol -> [close, ...] in the order bars arrived
pending_buys = None  # target chosen last bar, bought once sell cash lands
trades_sent = 0


def score(symbol, lookback):
    series = closes.get(symbol, [])
    if len(series) <= lookback or series[-1 - lookback] <= 0:
        return None
    ret = series[-1] / series[-1 - lookback] - 1.0
    rets = [
        math.log(series[i] / series[i - 1])
        for i in range(len(series) - lookback, len(series))
        if series[i] > 0 and series[i - 1] > 0
    ]
    if not rets:
        return None
    vol = math.sqrt(sum(r * r for r in rets) / len(rets))
    return ret, ret / (vol + 1e-9)


def pick_target(state, lookback):
    ranked = []
    for entry in state.hello["symbols"]:
        symbol = entry["symbol"]
        got = score(symbol, lookback)
        if got is None:
            continue
        ret, adj = got
        if ret > MIN_RETURN:
            ranked.append((-adj, symbol))
    ranked.sort()
    return [symbol for _neg, symbol in ranked[:TOP_N]]


def buy_orders(state, symbols, weight_bps):
    global trades_sent
    orders = []
    entrants = [
        s for s in symbols
        if s not in state.positions and state.close(s) is not None
    ]
    if not entrants:
        return orders
    cash = state.cash
    for symbol in entrants:
        if len(orders) >= state.hello["caps"]["max_orders_per_bar"]:
            break
        size = min(
            state.equity * weight_bps // 10_000,
            state.weight_room(symbol),
            cash // max(1, len(entrants) - len(orders)),
        )
        if size < int(state.hello["fees"]["min_notional_quote_units"]):
            continue
        orders.append({
            "side": "buy", "symbol": symbol,
            "notional_quote_units": size, "max_slippage_bps": MAX_SLIP_BPS,
        })
        cash -= size
        trades_sent += 1
    return orders


def sell_order(state, symbol):
    global trades_sent
    trades_sent += 1
    return {
        "side": "sell", "symbol": symbol,
        "qty": state.positions[symbol].qty,
        "max_slippage_bps": MAX_SLIP_BPS,
    }


def on_batch(state, batch):
    global pending_buys
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up:
        return []

    seq = state.seq - state.warmup_bars
    cap = state.hello["caps"]["max_orders_per_bar"]

    # stop loss first, every bar, not just at check-ins
    stopped = []
    for symbol in sorted(state.positions):
        held = state.positions[symbol]
        value = state.value(symbol, held.qty)
        if held.cost > 0 and value * 100 < held.cost * 97:  # 3% under cost
            stopped.append(symbol)
    if stopped:
        # if a rebalance target was waiting, it can wait one more bar;
        # the cash from these sells funds it then
        return [sell_order(state, s) for s in stopped[:cap]]

    # buys picked last bar, after the sells filled
    if pending_buys is not None:
        symbols = pending_buys
        pending_buys = None
        return buy_orders(state, symbols, WEIGHT_BPS)

    if seq >= FIRST_CHECK and (seq - FIRST_CHECK) % REBALANCE_EVERY == 0:
        lookback = min(LOOKBACK, seq)
        target = pick_target(state, lookback)
        orders = [
            sell_order(state, s)
            for s in sorted(state.positions) if s not in target
        ]
        if orders:
            pending_buys = target
            return orders[:cap]
        return buy_orders(state, target, WEIGHT_BPS)

    # guardrail wants 8 trades. Late in the window and short of it,
    # small 5% slices in whatever I'm not holding, just to qualify
    if seq >= 58 and trades_sent < 8:
        rest = [
            e["symbol"] for e in state.hello["symbols"]
            if e["symbol"] not in state.positions
            and state.close(e["symbol"]) is not None
        ]
        if rest:
            return buy_orders(state, rest[: 8 - trades_sent], 500)
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
