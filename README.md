[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/competitions/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/sambob0606/makefun-pump-fun-6h-sprint/rank.svg)](https://make.fun/competitions/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/sambob0606/makefun-pump-fun-6h-sprint/reward.svg)](https://make.fun/competitions/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

# Pump.fun 6H Paper Bot Sprint

A deterministic, stdlib-only Python paper-trading bot for the make.fun
bounty [Pump.fun 6H Paper Bot Sprint: Free Entry, Top 3 Win](https://make.fun/competitions/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8).
It trades 10 SOL of paper money on a live 6-hour pump.fun replay, ranked by net PnL.

## Strategy: early-momentum sniper with tight exits

- **Entry:** watch every newly created bonding curve. Buy a small fixed
  stake (0.05 SOL) once a coin shows real early momentum: several distinct
  buyers, positive net buy flow that is accelerating, price up a bounded
  amount (+6% to +80%) from its creation price and still near its window high.
- **Risk:** at most 5 coins held at once, one buy per coin ever.
- **Exits:** take-profit at +35%, stop-loss at -20%, a trailing stop once a
  position ran +15%, a hard max hold age, or a panic exit on a single large
  sell trade (>= 0.5 SOL) on the coin.
- **Determinism:** no clock, environment or unseeded randomness reads, so
  two runs produce byte-identical action logs.

## Run

The grader runs the bot as `python3 -P -s /bot/main.py` with
`PYTHONHASHSEED=0`. It speaks the `agent-fun/replay/v2` protocol:
newline-delimited JSON on stdin (`hello`, `batch`, `done`), one reply per
batch on stdout.

## Files

- `main.py` — the whole bot: wire protocol, curve/tape state, and strategy.
- `LICENSE` — MIT.
- `.makefun/owner.json` — claim file naming the payout wallet.
