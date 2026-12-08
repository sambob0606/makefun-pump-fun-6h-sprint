"""Pump.fun 6H paper-trading bot for make.fun (agent-fun/replay/v2).

A deterministic, stdlib-only Python bot. The grader runs it as
``python3 -P -s /bot/main.py`` with ``PYTHONHASHSEED=0``.

Strategy: early-momentum sniper with tight exits.
  * Watch every newly created bonding curve. Once a coin shows real early
    momentum (several distinct buyers, positive net buy flow that is
    accelerating, price up a bounded amount from its creation price and
    still near its window high), buy a small fixed stake.
  * Hold at most 5 coins at once, one buy per coin, ever.
  * Exit a position on take-profit (+35%), stop-loss (-20%), a trailing
    stop once it ran up (+15% peak, give back 15%), a hard max hold age,
    or a single large sell trade on the coin (panic exit).
  * Never read the clock, the environment or unseeded randomness, so two
    runs produce byte-identical action logs.

Protocol (agent-fun/replay/v2): newline-delimited JSON on stdin, one
reply per batch on stdout. A "hello" opens the run, "batch" messages
carry the slot's events/marks/fills/account, "done" ends it.
"""

import json
import re
import sys

PROTOCOL = "agent-fun/replay/v2"
LAMPORTS_PER_SOL = 1_000_000_000
BPS = 10_000

# --- strategy parameters (all in lamports / slots / ratios) -----------------
STAKE_LAMPORTS = 50_000_000          # 0.05 SOL per buy
MIN_BUY_LAMPORTS = 10_000_000        # guardrail: round trip >= 0.01 SOL
MIN_AGE_SLOTS = 20                   # ignore a coin until it has traded a little
MAX_AGE_SLOTS = 600                  # ... and stop considering it after this age
WINDOW_SLOTS = 300                   # momentum window, in slots
MIN_BUYS = 8                         # distinct buy trades in the window
MIN_BUYERS = 5                       # distinct buyers in the window
MIN_NET_BUY_LAMPORTS = 100_000_000   # net buy flow (buys - sells) in window
MIN_PRICE_UP = 0.10                  # price must be up >= 10% from creation
MAX_PRICE_UP = 0.80                  # ... but not already up > 80%
NEAR_HIGH = 0.95                     # price within 5% of the window high
MIN_REAL_SOL = 300_000_000           # real SOL reserves between 0.3 ...
MAX_REAL_SOL = 60_000_000_000        # ... and 60 SOL
TAKE_PROFIT = 1.25                 # sell when marked value >= 1.25x cost
STOP_LOSS = 0.85                     # sell when marked value <= 0.85x cost
TRAIL_TRIGGER = 1.15                 # arm the trailing stop at +15%
TRAIL_GIVEBACK = 0.90                # ... sell when value falls to 90% of peak
MAX_HOLD_SLOTS = 1200                # hard exit after this many slots held
PANIC_SELL_LAMPORTS = 500_000_000    # one sell trade >= 0.5 SOL -> exit
CURVE_FEE = 0.0125                   # protocol + creator fee on the sell side
BUY_SLIPPAGE_BPS = 1000
SELL_SLIPPAGE_BPS = 2000
TAPE_KEEP_SLOTS = 1200               # drop trades older than this from tapes


# --- wire protocol ----------------------------------------------------------

_PUBKEY_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9-][A-Za-z0-9_-]{0,63}")


class ProtocolError(Exception):
    pass


class OrderError(Exception):
    pass


def _to_u64(value, what="amount"):
    n = None
    if type(value) is int:
        n = value
    elif isinstance(value, str) and re.fullmatch(r"0|[1-9][0-9]{0,19}", value):
        n = int(value)
    if n is None or n < 0 or n > 2**64 - 1:
        raise OrderError("%s must be a u64, got %r" % (what, value))
    return str(n)


def _check_order(order, where):
    if not isinstance(order, dict):
        raise OrderError("%s: expected an order dict" % where)
    side = order.get("side")
    if side not in ("buy", "sell"):
        raise OrderError("%s: side must be buy or sell" % where)
    allowed = ("side", "client_id", "mint", "quote_lamports", "max_slippage_bps") \
        if side == "buy" else \
        ("side", "client_id", "mint", "token_amount", "max_slippage_bps")
    for key in order:
        if key not in allowed:
            raise OrderError("%s: unknown key %r on a %s order" % (where, key, side))
    mint = order.get("mint")
    if not isinstance(mint, str) or not _PUBKEY_RE.fullmatch(mint):
        raise OrderError("%s: mint must be a base58 address" % where)
    amount_key = "quote_lamports" if side == "buy" else "token_amount"
    amount = _to_u64(order.get(amount_key), "%s: %s" % (where, amount_key))
    bps = order.get("max_slippage_bps")
    if type(bps) is not int or not 0 <= bps <= BPS:
        raise OrderError("%s: max_slippage_bps must be an int 0..10000" % where)
    cid = order.get("client_id")
    if cid is not None and (not isinstance(cid, str) or not _CLIENT_ID_RE.fullmatch(cid)):
        raise OrderError("%s: bad client_id" % where)
    return {"side": side, "client_id": cid, "mint": mint,
            "amount": amount, "amount_key": amount_key,
            "max_slippage_bps": bps}


class Curve:
    """One bonding curve at its latest known reserves (all ints)."""

    __slots__ = ("mint", "created_slot", "created_price", "vt", "vq", "rt", "rq",
                 "reserves_slot", "trades", "complete")

    def __init__(self, mint, created_slot, slot):
        self.mint = mint
        self.created_slot = created_slot
        self.created_price = None
        self.vt = 0
        self.vq = 0
        self.rt = 0
        self.rq = 0
        self.reserves_slot = slot
        self.trades = 0
        self.complete = False

    def price(self):
        if self.vt <= 0:
            return 0.0
        return self.vq / self.vt


class Tape:
    """Per-mint trade tape: recent trades kept for the momentum signal."""

    __slots__ = ("trades",)

    def __init__(self):
        # Each trade: (slot, price, sol_lamports, is_buy, user)
        self.trades = []

    def add(self, slot, price, sol, is_buy, user):
        self.trades.append((slot, price, sol, is_buy, user))

    def prune(self, now):
        cut = now - TAPE_KEEP_SLOTS
        trades = self.trades
        i = 0
        while i < len(trades) and trades[i][0] <= cut:
            i += 1
        if i:
            del trades[:i]


class Held:
    """Bookkeeping for one open position."""

    __slots__ = ("mint", "buy_slot", "peak_value")

    def __init__(self, mint, buy_slot):
        self.mint = mint
        self.buy_slot = buy_slot
        self.peak_value = 0


class BotState:
    """Everything the bot knows, kept current before each batch callback."""

    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.slot = -1
        self.cash = int(hello["capital"]["lamports"])
        self.positions = {}   # mint -> (token_amount, cost_lamports)
        self.curves = {}      # mint -> Curve, first-seen order
        self.tapes = {}       # mint -> Tape
        self.pending = {}     # client_id -> order dict, in send order
        self.held = {}        # mint -> Held
        self.decided = set()  # mints already bought or skipped for good
        self._used_ids = set()
        self._next_id = 1

    def client_id(self):
        while True:
            cid = "o%d" % self._next_id
            self._next_id += 1
            if cid not in self._used_ids:
                self._used_ids.add(cid)
                return cid

    def tx_fee_lamports(self):
        fees = self.hello["fees"]
        return int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])

    def max_buy_lamports(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.rq * self.hello["caps"]["max_order_bps_of_real_reserve"] // BPS

    def committed_position_count(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def free_cash_lamports(self):
        tx = self.tx_fee_lamports()
        free = self.cash
        for order in self.pending.values():
            free -= tx
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        for fill in batch["fills"]:
            self.pending.pop(fill["client_id"], None)
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for pos in account["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                self.positions[pos["mint"]] = (tokens, int(pos["cost_lamports"]))
        for mark in batch["marks"]:
            curve = self.curves.get(mark["mint"])
            if curve is not None and mark["slot"] < curve.reserves_slot:
                continue
            if curve is None:
                curve = self._new_curve(mark["mint"], None, mark["slot"])
            curve.vt = int(mark["virtual_token_reserves"])
            curve.vq = int(mark["virtual_quote_reserves"])
            curve.rt = int(mark["real_token_reserves"])
            curve.rq = int(mark["real_quote_reserves"])
            curve.reserves_slot = mark["slot"]
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                curve = self._new_curve(mint, event["slot"], event["slot"])
                curve.vt = int(event["virtual_token_reserves"])
                curve.vq = int(event["virtual_quote_reserves"])
                curve.rt = int(event["real_token_reserves"])
                curve.rq = 0
                if curve.vt > 0:
                    curve.created_price = curve.vq / curve.vt
            elif kind == "TradeEvent":
                curve = self.curves.get(mint)
                if curve is None:
                    curve = self._new_curve(mint, None, event["slot"])
                curve.vt = int(event["virtual_token_reserves"])
                curve.vq = int(event["virtual_quote_reserves"])
                curve.rt = int(event["real_token_reserves"])
                curve.rq = int(event["real_quote_reserves"])
                curve.reserves_slot = event["slot"]
                curve.trades += 1
                if curve.created_price is None and curve.vt > 0:
                    curve.created_price = curve.vq / curve.vt
                tape = self.tapes.get(mint)
                if tape is None:
                    tape = Tape()
                    self.tapes[mint] = tape
                price = curve.vq / curve.vt if curve.vt > 0 else 0.0
                tape.add(event["slot"], price, int(event["sol_amount"]),
                         bool(event["is_buy"]), event.get("user", ""))
            else:  # CompleteEvent
                curve = self.curves.get(mint)
                if curve is None:
                    curve = self._new_curve(mint, None, event["slot"])
                curve.complete = True

    def _new_curve(self, mint, created_slot, slot):
        curve = Curve(mint, created_slot, slot)
        self.curves[mint] = curve
        return curve

    def validate_orders(self, result):
        if result is None:
            return []
        if not isinstance(result, (list, tuple)):
            raise OrderError("on_batch must return a list of orders")
        cap = self.hello["caps"]["max_orders_per_batch"]
        if len(result) > cap:
            raise OrderError("too many orders: %d over cap %d" % (len(result), cap))
        checked = [_check_order(o, "batch %d order %d" % (self.seq, i))
                   for i, o in enumerate(result)]
        taken = set(o["client_id"] for o in checked if o["client_id"] is not None)
        orders = []
        for o in checked:
            cid = o["client_id"]
            if cid is None:
                cid = self.client_id()
            taken.add(cid)
            orders.append({"side": o["side"], "client_id": cid, "mint": o["mint"],
                           o["amount_key"]: o["amount"],
                           "max_slippage_bps": o["max_slippage_bps"]})
        return orders

    def record_orders(self, orders):
        for order in orders:
            self._used_ids.add(order["client_id"])
            self.pending[order["client_id"]] = order


# --- strategy ----------------------------------------------------------------

def _sell_value_lamports(tokens, curve):
    """Lamports a full sell of `tokens` would return, net of curve fees."""
    if curve.vt <= 0 or tokens <= 0:
        return 0
    gross = (tokens * curve.vq) // (curve.vt + tokens)
    return int(gross * (1.0 - CURVE_FEE))


def _entry_signal(state, mint, now):
    """True when `mint` shows early momentum worth a small buy."""
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return False
    if curve.created_slot is None:
        return False
    age = now - curve.created_slot
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return False
    if curve.rq < MIN_REAL_SOL or curve.rq > MAX_REAL_SOL:
        return False
    if curve.created_price is None or curve.created_price <= 0:
        return False
    tape = state.tapes.get(mint)
    if tape is None:
        return False
    tape.prune(now)
    window_from = now - WINDOW_SLOTS
    mid = now - WINDOW_SLOTS // 2
    buys = 0
    buyers = set()
    buy_sol = 0
    sell_sol = 0
    net_old = 0
    net_new = 0
    high = 0.0
    for (slot, price, sol, is_buy, user) in tape.trades:
        if slot <= window_from:
            continue
        if price > high:
            high = price
        signed = sol if is_buy else -sol
        if slot <= mid:
            net_old += signed
        else:
            net_new += signed
        if is_buy:
            buys += 1
            buyers.add(user)
            buy_sol += sol
        else:
            sell_sol += sol
    if buys < MIN_BUYS or len(buyers) < MIN_BUYERS:
        return False
    if buy_sol - sell_sol < MIN_NET_BUY_LAMPORTS:
        return False
    # Buys must dominate the window's flow, not just edge out sells: a
    # coin whose tape is half sells is churn, not momentum.
    if buy_sol < 2 * sell_sol:
        return False
    last = curve.price()
    if last <= 0:
        return False
    up = last / curve.created_price - 1.0
    if up < MIN_PRICE_UP or up > MAX_PRICE_UP:
        return False
    if last < high * NEAR_HIGH:
        return False
    # Flow must be ACCELERATING, not merely flat: the second half of the
    # window needs at least 1.5x the first half's net buy flow. Round 1
    # accepted any non-decreasing flow and bought into stalling coins.
    if net_new <= 0 or net_new < net_old * 3 // 2:
        return False
    return True


def on_batch(state, batch):
    now = batch["slot"]
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()
    orders = []
    big_sells = set()
    for event in batch["events"]:
        if event["event"] == "TradeEvent" and not event["is_buy"]:
            if int(event["sol_amount"]) >= PANIC_SELL_LAMPORTS:
                big_sells.add(event["mint"])

    # Exits first: every held position is re-priced on this batch's marks.
    for mint in list(state.positions):
        tokens, cost = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        held = state.held.get(mint)
        if held is None:
            held = Held(mint, now)
            state.held[mint] = held
        value = _sell_value_lamports(tokens, curve) - tx
        if value > held.peak_value:
            held.peak_value = value
        reason = None
        if value >= int(cost * TAKE_PROFIT):
            reason = "take-profit"
        elif value <= int(cost * STOP_LOSS):
            reason = "stop-loss"
        elif held.peak_value >= int(cost * TRAIL_TRIGGER) and \
                value <= int(held.peak_value * TRAIL_GIVEBACK):
            reason = "trailing-stop"
        elif now - held.buy_slot >= MAX_HOLD_SLOTS:
            reason = "max-hold"
        elif mint in big_sells:
            reason = "panic-sell"
        if reason is not None:
            if len(orders) >= caps["max_orders_per_batch"]:
                continue
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": tokens,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            state.held.pop(mint, None)
            state.decided.add(mint)

    # Entries: coins that traded in this batch, in event order.
    for event in batch["events"]:
        if len(orders) >= caps["max_orders_per_batch"] or slots <= 0:
            break
        mint = event["mint"]
        if mint in state.decided or mint in state.positions:
            continue
        if event["event"] not in ("CreateEvent", "TradeEvent"):
            continue
        if not _entry_signal(state, mint, now):
            continue
        cap = state.max_buy_lamports(mint)
        if cap < MIN_BUY_LAMPORTS:
            continue
        amount = STAKE_LAMPORTS if STAKE_LAMPORTS < cap else cap
        if free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        state.decided.add(mint)
        state.held[mint] = Held(mint, now)
        free -= amount + tx
        slots -= 1
    return orders


# --- main loop ---------------------------------------------------------------

def main():
    state = None
    batches = 0
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            raise ProtocolError("input line is not JSON")
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            if state is not None:
                raise ProtocolError("a second hello")
            if msg.get("protocol") != PROTOCOL:
                raise ProtocolError("harness speaks another protocol")
            state = BotState(msg)
        elif kind == "batch":
            if state is None:
                raise ProtocolError("a batch before hello")
            state.apply_batch(msg)
            orders = state.validate_orders(on_batch(state, msg))
            reply = json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                               separators=(",", ":"), ensure_ascii=False)
            if len(reply.encode("utf-8")) > 65_536:
                raise OrderError("reply over 64 KiB")
            state.record_orders(orders)
            sys.stdout.write(reply + "\n")
            sys.stdout.flush()
            batches += 1
        elif kind == "done":
            if state is None:
                raise ProtocolError("done before hello")
            sys.stderr.write("done after %d batches\n" % batches)
            return 0
        else:
            raise ProtocolError("unknown message type %r" % (kind,))
    if state is None:
        raise ProtocolError("input ended before hello")
    raise ProtocolError("input ended before done (after %d batches)" % batches)


if __name__ == "__main__":
    sys.exit(main())
