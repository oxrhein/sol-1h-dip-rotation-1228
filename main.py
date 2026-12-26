"""Cash-default dip rotation for Solana 1h paper bars (Dec 26 sprint).

Protocol: agent-fun/bars-replay/v1, newline JSON over stdin/stdout.
Standard library only, fully deterministic: no clock, env or random.

Universe: 7 symbols, $10k paper capital, 25% max weight, 10 bps fees,
72h forward final; a paid place needs Net PnL above buy-and-hold and
at least 8 trades with max drawdown at most 25%.

Strategy, carried over from the Dec 25 sprint tuning and re-checked on
this window's dev data:
- Cash is the default. Exposure must be earned by a signal, so a
  falling universe cannot drag the book down with it.
- Dip entry: a name down at least 2.5% over the last 8 hourly bars
  whose latest bar stopped falling. Deepest dip first, 20% of equity
  per name, four names at most.
- Rally override: if nothing dipped but the median 6h return across
  the universe is +3% or better, the move is broad and cash is the
  risk, so buy the two strongest 6h names at 20% each.
- Exits: +4% take profit, -5% stop, 36-bar time exit. A stopped-out
  name is benched for 8 bars before it can be bought again.
- Entries wait one quiet bar after exits so sizing uses settled cash.
- Slippage caps: 300 bps buys, 500 bps profit/time exits, 1000 stops.
- Trade count: dip entries plus rally entries clear the 8-trade
  minimum comfortably on the dev window without forcing trades.
"""

import json
import sys

DIP_WINDOW = 8
DIP_TRIGGER = -0.025
RALLY_WINDOW = 6
RALLY_MEDIAN = 0.03
TAKE_PROFIT = 1.04
STOP_LOSS = 0.95
MAX_HOLD_BARS = 36
BENCH_BARS = 8
MAX_POSITIONS = 4
POSITION_FRACTION = 0.20
BUY_SLIPPAGE_BPS = 300
EXIT_SLIPPAGE_BPS = 500
STOP_SLIPPAGE_BPS = 1000


class DipRotationBot:
    """One bot instance per replay; state comes only from the feed."""

    def __init__(self, hello):
        self.caps = hello["caps"]
        self.symbols = [row["symbol"] for row in hello["symbols"]]
        self.meta = {row["symbol"]: row for row in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.closes = {symbol: [] for symbol in self.symbols}
        self.latest_bar = {}
        self.entry_seq = {}
        self.benched_until = {}
        self.seq = -1
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}

    def position_value(self, symbol, qty):
        bar = self.latest_bar.get(symbol)
        if bar is None or qty <= 0:
            return 0
        meta = self.meta[symbol]
        numerator = qty * int(bar["c"]) * 10 ** self.quote_scale
        denominator = 10 ** (meta["qty_scale"] + meta["price_scale"])
        return numerator // denominator

    def trailing_return(self, symbol, bars):
        closes = self.closes[symbol]
        if len(closes) <= bars or closes[-1 - bars] <= 0:
            return None
        return closes[-1] / closes[-1 - bars] - 1.0

    def ingest(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                self.closes[symbol].append(int(bar["c"]))
                self.latest_bar[symbol] = bar
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            pos["symbol"]: (int(pos["qty"]), int(pos["cost_quote_units"]))
            for pos in account["positions"]
        }
        for symbol in list(self.entry_seq):
            if symbol not in self.positions:
                del self.entry_seq[symbol]
        for symbol in self.positions:
            self.entry_seq.setdefault(symbol, self.seq)

    def exit_orders(self):
        orders = []
        for symbol in sorted(self.positions):
            qty, cost = self.positions[symbol]
            if qty <= 0 or cost <= 0:
                continue
            value = self.position_value(symbol, qty)
            age = self.seq - self.entry_seq.get(symbol, self.seq)
            if value >= cost * TAKE_PROFIT:
                slippage = EXIT_SLIPPAGE_BPS
            elif value <= cost * STOP_LOSS:
                slippage = STOP_SLIPPAGE_BPS
                self.benched_until[symbol] = self.seq + BENCH_BARS
            elif age >= MAX_HOLD_BARS:
                slippage = EXIT_SLIPPAGE_BPS
            else:
                continue
            orders.append(
                {
                    "side": "sell",
                    "symbol": symbol,
                    "qty": str(qty),
                    "max_slippage_bps": slippage,
                }
            )
        return orders

    def entry_orders(self, leaving):
        free_slots = MAX_POSITIONS - (len(self.positions) - len(leaving))
        if free_slots <= 0 or self.cash <= 0:
            return []

        def buyable(symbol):
            return (
                symbol not in self.positions
                and symbol not in leaving
                and self.seq >= self.benched_until.get(symbol, -1)
            )

        dips = []
        for symbol in self.symbols:
            if not buyable(symbol):
                continue
            drop = self.trailing_return(symbol, DIP_WINDOW)
            closes = self.closes[symbol]
            steadied = len(closes) >= 2 and closes[-1] >= closes[-2]
            if drop is not None and drop <= DIP_TRIGGER and steadied:
                dips.append((drop, symbol))
        dips.sort()
        picks = [symbol for _, symbol in dips[:free_slots]]

        if not picks:
            moves = []
            for symbol in self.symbols:
                move = self.trailing_return(symbol, RALLY_WINDOW)
                if move is not None:
                    moves.append((move, symbol))
            if len(moves) >= 4:
                ranked = sorted(move for move, _ in moves)
                median = ranked[len(ranked) // 2]
                if median >= RALLY_MEDIAN:
                    moves.sort(reverse=True)
                    picks = [
                        symbol
                        for move, symbol in moves
                        if move > 0 and buyable(symbol)
                    ][: min(2, free_slots)]

        orders = []
        budget = self.cash
        weight_cap = self.caps["max_weight_bps"] * self.equity // 10000
        for symbol in picks:
            size = min(int(self.equity * POSITION_FRACTION), weight_cap, budget)
            if size < self.min_notional or size <= 0:
                continue
            budget -= size
            orders.append(
                {
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": str(size),
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                }
            )
        return orders

    def decide(self, batch):
        self.ingest(batch)
        if self.seq < self.warmup_bars:
            return []
        exits = self.exit_orders()
        leaving = {order["symbol"] for order in exits}
        entries = self.entry_orders(leaving) if not exits else []
        orders = (exits + entries)[: self.caps["max_orders_per_bar"]]
        for index, order in enumerate(orders):
            order["client_id"] = "h%d-%d" % (self.seq, index)
        return orders


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = DipRotationBot(message)
        elif kind == "batch" and bot is not None:
            reply = {
                "type": "reply",
                "seq": message["seq"],
                "orders": bot.decide(message),
            }
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
