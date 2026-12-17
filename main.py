#!/usr/bin/env python3
"""Pump.fun 6h paper sprint bot (agent-fun/replay/v2), self-contained stdlib only.

Strategy in one line: follow only coins whose recent net buy flow is strong
relative to their real reserve, enter small, pyramid into confirmed winners
up to the per-order reserve cap, and exit mechanically (trailing stop, hard
stop, flow reversal, time stop, near-graduation, end-of-window flatten),
while pacing small round trips so the 20-coin guardrail is met early.

Determinism: no clock, no randomness, no network, no environment reads.
Iteration that affects orders is explicitly sorted. Floats are used only for
decayed flow / scores (same IEEE arithmetic in both graded executions).
"""

import json
import sys

SOL = 1_000_000_000
MIN_ROUNDTRIP = 10_000_000          # 0.01 SOL guardrail buy size
GUARDRAIL_COINS = 20
WINDOW_SLOTS = 54_000               # ~6h at ~0.4s/slot; only used for pacing
NO_NEW_BUY_AFTER = 50_000           # elapsed slots
FLATTEN_AFTER = 51_500
MAX_ORDERS = 16
MAX_POSITIONS = 5
FEE_BPS = 125                       # 95 protocol + 30 creator fallback
TX_FEE = 105_000                    # base + priority lamports


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Coin:
    __slots__ = (
        "mint", "created", "last_slot", "vq", "vt", "rq", "complete",
        "buy_flow", "sell_flow", "flow_slot", "ema_price", "ref_price",
        "ref_slot", "buyers", "trades", "peak_rq",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created = slot
        self.last_slot = slot
        self.vq = 0
        self.vt = 0
        self.rq = 0
        self.complete = False
        self.buy_flow = 0.0
        self.sell_flow = 0.0
        self.flow_slot = slot
        self.ema_price = 0.0
        self.ref_price = 0.0
        self.ref_slot = slot
        self.buyers = set()
        self.trades = 0
        self.peak_rq = 0

    def price(self):
        if self.vt <= 0 or self.vq <= 0:
            return 0.0
        return self.vq / self.vt

    def decayed_flows(self, slot):
        dt = slot - self.flow_slot
        if dt <= 0:
            return self.buy_flow, self.sell_flow
        # half-life ~150 slots (~60s)
        f = 0.5 ** (dt / 150.0)
        return self.buy_flow * f, self.sell_flow * f


class PositionMeta:
    __slots__ = ("entry_slot", "last_add_slot", "peak_value", "adds", "probe")

    def __init__(self, slot, probe):
        self.entry_slot = slot
        self.last_add_slot = slot
        self.peak_value = 0
        self.adds = 0
        self.probe = probe


class ConvexBot:
    def __init__(self, hello=None):
        hello = hello or {}
        caps = hello.get("caps") or {}
        self.max_positions = _int(caps.get("max_open_positions"), MAX_POSITIONS) or MAX_POSITIONS
        self.max_orders = _int(caps.get("max_orders_per_batch"), MAX_ORDERS) or MAX_ORDERS
        self.order_bps = _int(caps.get("max_order_bps_of_real_reserve"), 100)
        capital = (hello.get("capital") or {}).get("lamports")
        self.capital = _int(capital, 10 * SOL)
        self.cash = self.capital
        self.positions = {}          # mint -> (token_amount, cost_lamports)
        self.coins = {}              # mint -> Coin
        self.meta = {}               # mint -> PositionMeta
        self.pending = {}            # client_id -> (mint, side, amount, slot)
        self.pending_buy_mints = set()
        self.pending_sell_mints = set()
        self.bought_ok = set()       # mints with a filled buy >= 0.01 SOL
        self.roundtrips = set()      # mints with buy_ok + a filled sell
        self.start_slot = None
        self.slot = 0
        self.seq = -1
        self.order_counter = 0
        self.peak_equity = self.capital
        self.last_prune_slot = 0

    # ---------- state intake ----------
    def _coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def _set_reserves(self, coin, vq, vt, rq, slot):
        if vq > 0:
            coin.vq = vq
        if vt > 0:
            coin.vt = vt
        if rq >= 0:
            coin.rq = rq
            if rq > coin.peak_rq:
                coin.peak_rq = rq
        coin.last_slot = slot
        p = coin.price()
        if p > 0:
            if coin.ema_price <= 0:
                coin.ema_price = p
                coin.ref_price = p
                coin.ref_slot = slot
            else:
                coin.ema_price += (p - coin.ema_price) * 0.02
            if slot - coin.ref_slot >= 400:
                coin.ref_price = coin.ema_price
                coin.ref_slot = slot

    def apply_batch(self, batch):
        self.seq = _int(batch.get("seq"), self.seq + 1)
        self.slot = _int(batch.get("slot"), self.slot)
        if self.start_slot is None:
            self.start_slot = self.slot
        touched = []

        for fill in batch.get("fills") or []:
            if not isinstance(fill, dict):
                continue
            cid = fill.get("client_id")
            self.pending.pop(cid, None)
            mint = fill.get("mint")
            if not isinstance(mint, str):
                continue
            if fill.get("status") == "filled":
                if fill.get("side") == "buy":
                    if _int(fill.get("quote_lamports")) >= MIN_ROUNDTRIP:
                        self.bought_ok.add(mint)
                elif fill.get("side") == "sell":
                    if mint in self.bought_ok:
                        self.roundtrips.add(mint)
        self._rebuild_pending_sets()

        account = batch.get("account") or {}
        if "cash_lamports" in account:
            self.cash = _int(account.get("cash_lamports"), self.cash)
        new_positions = {}
        for pos in account.get("positions") or []:
            if not isinstance(pos, dict):
                continue
            mint = pos.get("mint")
            tokens = _int(pos.get("token_amount"))
            if isinstance(mint, str) and tokens > 0:
                new_positions[mint] = (tokens, _int(pos.get("cost_lamports")))
        # drop meta for positions that are gone (and not merely pending a buy)
        for mint in list(self.meta):
            if mint not in new_positions and mint not in self.pending_buy_mints:
                del self.meta[mint]
        self.positions = new_positions

        for mark in batch.get("marks") or []:
            if not isinstance(mark, dict):
                continue
            mint = mark.get("mint")
            if not isinstance(mint, str):
                continue
            coin = self._coin(mint, self.slot)
            self._set_reserves(
                coin,
                _int(mark.get("virtual_quote_reserves")),
                _int(mark.get("virtual_token_reserves")),
                _int(mark.get("real_quote_reserves")),
                _int(mark.get("slot"), self.slot),
            )
            touched.append(mint)

        for ev in batch.get("events") or []:
            if not isinstance(ev, dict):
                continue
            mint = ev.get("mint")
            if not isinstance(mint, str) or not mint:
                continue
            kind = ev.get("event")
            eslot = _int(ev.get("slot"), self.slot)
            coin = self._coin(mint, eslot)
            if kind == "CreateEvent":
                coin.created = eslot
                self._set_reserves(
                    coin,
                    _int(ev.get("virtual_quote_reserves") or ev.get("virtual_sol_reserves")),
                    _int(ev.get("virtual_token_reserves")),
                    0,
                    eslot,
                )
                touched.append(mint)
            elif kind == "TradeEvent":
                self._set_reserves(
                    coin,
                    _int(ev.get("virtual_quote_reserves") or ev.get("virtual_sol_reserves")),
                    _int(ev.get("virtual_token_reserves")),
                    _int(ev.get("real_quote_reserves") or ev.get("real_sol_reserves")),
                    eslot,
                )
                amount = _int(ev.get("quote_amount") or ev.get("sol_amount"))
                buy_flow, sell_flow = coin.decayed_flows(eslot)
                if ev.get("is_buy"):
                    buy_flow += amount
                    user = ev.get("user")
                    if isinstance(user, str) and len(coin.buyers) < 96:
                        coin.buyers.add(user)
                else:
                    sell_flow += amount
                coin.buy_flow = buy_flow
                coin.sell_flow = sell_flow
                coin.flow_slot = eslot
                coin.trades += 1
                touched.append(mint)
            elif kind == "CompleteEvent":
                coin.complete = True
                coin.last_slot = eslot
                touched.append(mint)
            # unknown event kinds are ignored
        return touched

    def _rebuild_pending_sets(self):
        self.pending_buy_mints = {m for (m, side, _a, _s) in self.pending.values() if side == "buy"}
        self.pending_sell_mints = {m for (m, side, _a, _s) in self.pending.values() if side == "sell"}

    # ---------- valuation ----------
    def sell_value(self, mint):
        pos = self.positions.get(mint)
        coin = self.coins.get(mint)
        if not pos or coin is None or coin.vq <= 0 or coin.vt <= 0:
            return 0
        tokens = pos[0]
        # constant-product gross out, then protocol+creator fee
        gross = coin.vq * tokens // (coin.vt + tokens)
        return gross * (10_000 - FEE_BPS) // 10_000

    def equity(self):
        total = self.cash
        for mint in self.positions:
            total += self.sell_value(mint)
        for mint, side, amount, _slot in self.pending.values():
            if side == "buy":
                total -= TX_FEE  # quote is still in cash until fill; fee is the leak
        return total

    def free_cash(self):
        free = self.cash
        for mint, side, amount, _slot in self.pending.values():
            free -= TX_FEE
            if side == "buy":
                free -= amount
        return free

    def max_buy(self, coin):
        if coin.complete or coin.rq <= 0:
            return 0
        return coin.rq * self.order_bps // 10_000

    # ---------- decisions ----------
    def _next_id(self):
        self.order_counter += 1
        return "o%d" % self.order_counter

    def _score(self, coin, slot):
        """Momentum/flow score; -1 means not a candidate."""
        if coin.complete or coin.vq <= 0 or coin.vt <= 0:
            return -1.0
        rq_sol = coin.rq / SOL
        if rq_sol < 1.2 or rq_sol > 74.0:
            return -1.0
        age = slot - coin.created
        if age < 0 or age > 22_500:
            return -1.0
        if slot - coin.last_slot > 250:
            return -1.0
        buy_flow, sell_flow = coin.decayed_flows(slot)
        net = (buy_flow - sell_flow) / SOL
        gross = (buy_flow + sell_flow) / SOL
        if gross < 0.25:
            return -1.0
        buy_share = buy_flow / (buy_flow + sell_flow) if gross > 0 else 0.0
        if buy_share < 0.60:
            return -1.0
        net_rel = net / max(rq_sol, 1.0)
        if net < 0.18 or net_rel < 0.035:
            return -1.0
        price = coin.price()
        mom = 0.0
        if coin.ref_price > 0 and slot - coin.ref_slot >= 0:
            mom = price / coin.ref_price - 1.0
        if mom < -0.05:
            return -1.0
        # room left on the curve is convex fuel; near graduation is exit zone
        room = max(0.0, (80.0 - rq_sol) / 80.0)
        buyers = min(len(coin.buyers), 40) / 40.0
        return (
            3.0 * min(net_rel, 0.6)
            + 1.6 * (buy_share - 0.5)
            + 1.2 * min(max(mom, -0.2), 1.0)
            + 0.5 * room
            + 0.4 * buyers
            + 0.3 * min(gross / max(rq_sol, 1.0), 1.0)
        )

    def decide(self, touched):
        slot = self.slot
        elapsed = slot - (self.start_slot if self.start_slot is not None else slot)
        orders = []
        equity = self.equity()
        if equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 0.0
        if self.peak_equity > 0:
            drawdown = 1.0 - equity / self.peak_equity
        # Backtest edit (60 synthetic slices): guardrail pass was only 88%
        # and worst slice -5.7 SOL, so brake earlier and pace round trips
        # on completed trips only (held winners do not count as done).
        brake = 1.0
        if drawdown > 0.20:
            brake = 0.35
        elif drawdown > 0.12:
            brake = 0.6
        guardrail_frac = elapsed / WINDOW_SLOTS if WINDOW_SLOTS else 1.0
        guardrail_target = GUARDRAIL_COINS * min(1.0, max(0.0, guardrail_frac / 0.45))
        guardrail_behind = len(self.roundtrips) + len(
            self.pending_buy_mints - self.roundtrips) < guardrail_target - 2

        held = sorted(self.positions)
        # ---- exits first ----
        sold_this_batch = set()
        for mint in held:
            if len(orders) >= self.max_orders:
                break
            if mint in self.pending_sell_mints:
                continue
            coin = self.coins.get(mint)
            tokens, cost = self.positions[mint]
            value = self.sell_value(mint)
            meta = self.meta.get(mint)
            if meta is None:
                meta = PositionMeta(slot, False)
                self.meta[mint] = meta
            if value > meta.peak_value:
                meta.peak_value = value
            held_slots = slot - meta.entry_slot
            buy_flow, sell_flow = coin.decayed_flows(slot) if coin else (0.0, 0.0)
            net_flow = (buy_flow - sell_flow) / SOL
            rq_sol = (coin.rq / SOL) if coin else 0.0

            sell = False
            if elapsed >= FLATTEN_AFTER:
                sell = True
            elif coin is not None and coin.complete:
                sell = False  # harness closes completes; ordering would reject
            elif rq_sol >= 78.0:
                sell = True
            elif cost > 0 and value <= cost * 0.70:
                sell = True  # hard stop
            elif meta.peak_value > cost * 1.30 and value <= meta.peak_value * (0.82 if brake < 1.0 else 0.76):
                sell = True  # trailing stop on a winner
            elif (
                held_slots >= 120
                and net_flow < -max(0.45, 0.09 * rq_sol)
                and meta.peak_value > 0
                and value <= meta.peak_value * 0.90
            ):
                sell = True  # flow reversal
            elif meta.probe and held_slots >= 300 and value <= cost * 1.20:
                sell = True  # probe did not confirm: rotate + bank the round trip
            elif guardrail_behind and held_slots >= 150 and value <= cost * 1.25:
                sell = True  # free a slot so guardrail probes are not blocked
            elif held_slots >= 2_750 and value <= cost * 1.18:
                sell = True  # time stop on a non-runner
            if sell and tokens > 0:
                orders.append({
                    "side": "sell",
                    "client_id": self._next_id(),
                    "mint": mint,
                    "token_amount": str(tokens),
                    "max_slippage_bps": 3000,
                })
                sold_this_batch.add(mint)

        if elapsed >= NO_NEW_BUY_AFTER and len(self.roundtrips) >= GUARDRAIL_COINS:
            return orders[: self.max_orders]

        committed = set(self.positions) | self.pending_buy_mints
        committed -= sold_this_batch
        free = self.free_cash()
        for order in orders:
            free -= TX_FEE
        deployed_cost = sum(cost for _t, cost in self.positions.values())

        def try_buy(mint, amount, probe):
            nonlocal free, deployed_cost
            if len(orders) >= self.max_orders or amount < MIN_ROUNDTRIP:
                return False
            if mint in self.pending_buy_mints or mint in sold_this_batch:
                return False
            if amount + TX_FEE > free:
                amount = free - TX_FEE
                if amount < MIN_ROUNDTRIP:
                    return False
            orders.append({
                "side": "buy",
                "client_id": self._next_id(),
                "mint": mint,
                "quote_lamports": str(int(amount)),
                "max_slippage_bps": 2000,
            })
            free -= int(amount) + TX_FEE
            deployed_cost += int(amount)
            if mint not in self.meta:
                self.meta[mint] = PositionMeta(slot, probe)
            else:
                self.meta[mint].last_add_slot = slot
                self.meta[mint].adds += 1
                if not probe:
                    self.meta[mint].probe = False
            self.pending_buy_mints.add(mint)
            committed.add(mint)
            return True

        # ---- pyramid into confirmed winners ----
        if elapsed < NO_NEW_BUY_AFTER and drawdown <= 0.34:
            winners = []
            for mint in held:
                if mint in sold_this_batch or mint in self.pending_sell_mints:
                    continue
                coin = self.coins.get(mint)
                if coin is None or coin.complete:
                    continue
                tokens, cost = self.positions[mint]
                value = self.sell_value(mint)
                meta = self.meta.get(mint)
                if meta is None or cost <= 0:
                    continue
                if slot - meta.last_add_slot < 40:
                    continue
                if value < cost * 1.22:
                    continue
                buy_flow, sell_flow = coin.decayed_flows(slot)
                if buy_flow <= sell_flow:
                    continue
                if coin.rq / SOL > 72.0:
                    continue
                winners.append((-(value / cost), mint))
            for _neg, mint in sorted(winners):
                coin = self.coins[mint]
                cap = self.max_buy(coin) * 95 // 100
                # 220-slice edit: 11 slices breached 50% drawdown (two rugs
                # on 42%-of-equity positions), so cap single-coin cost lower
                budget = int(equity * 0.055 * brake)
                pos_cap = int(equity * 0.32) - self.positions[mint][1]
                amount = min(cap, budget, pos_cap)
                if deployed_cost + amount > equity * 0.82:
                    amount = int(equity * 0.82) - deployed_cost
                try_buy(mint, amount, probe=False)

        # ---- new entries from coins touched in this batch ----
        if elapsed < NO_NEW_BUY_AFTER and drawdown <= 0.42 and len(committed) < self.max_positions:
            candidates = []
            seen = set()
            for mint in touched:
                if mint in seen or mint in committed:
                    continue
                seen.add(mint)
                coin = self.coins.get(mint)
                if coin is None:
                    continue
                score = self._score(coin, slot)
                if score > 0:
                    candidates.append((-score, mint))
            for _neg, mint in sorted(candidates):
                if len(committed) >= self.max_positions:
                    break
                coin = self.coins[mint]
                cap = self.max_buy(coin) * 95 // 100
                rq_sol = coin.rq / SOL
                if rq_sol >= 6.0:
                    budget = int(equity * 0.045 * brake)
                    probe = False
                else:
                    budget = int(equity * 0.010 * brake)
                    probe = True
                amount = min(cap, budget)
                if amount < MIN_ROUNDTRIP and cap >= MIN_ROUNDTRIP:
                    amount = MIN_ROUNDTRIP
                if deployed_cost + amount > equity * 0.82:
                    continue
                try_buy(mint, amount, probe=probe)

        # ---- guardrail pacing: finish 20 round trips by ~65% of window ----
        # completed trips + in-flight buys only; a held winner is not done
        pipeline = len(self.roundtrips) + len(self.pending_buy_mints - self.roundtrips)
        target = guardrail_target
        if pipeline < target and elapsed < FLATTEN_AFTER and len(committed) < self.max_positions:
            options = []
            seen = set()
            for mint in touched:
                if mint in seen or mint in committed or mint in self.roundtrips:
                    continue
                seen.add(mint)
                coin = self.coins.get(mint)
                if coin is None or coin.complete:
                    continue
                if coin.rq < 13 * SOL // 10:  # cap must allow >= 0.0123 SOL
                    continue
                if slot - coin.last_slot > 120:
                    continue
                options.append((-coin.rq, mint))
            for _neg, mint in sorted(options):
                if pipeline >= target or len(committed) >= self.max_positions:
                    break
                cap = self.max_buy(self.coins[mint]) * 95 // 100
                amount = min(cap, 16_000_000)
                if try_buy(mint, amount, probe=True):
                    pipeline += 1

        self._maybe_prune(slot)
        return orders[: self.max_orders]

    def _maybe_prune(self, slot):
        if len(self.coins) <= 6000 or slot - self.last_prune_slot < 500:
            return
        self.last_prune_slot = slot
        keep = set(self.positions) | self.pending_buy_mints | self.pending_sell_mints
        stale = [c for m, c in self.coins.items() if m not in keep and slot - c.last_slot > 4000]
        stale.sort(key=lambda c: (c.last_slot, c.mint))
        for coin in stale[: len(self.coins) - 4000]:
            del self.coins[coin.mint]

    def handle_batch(self, batch):
        touched = self.apply_batch(batch)
        orders = self.decide(touched)
        for order in orders:
            amount = _int(order.get("quote_lamports") or order.get("token_amount"))
            self.pending[order["client_id"]] = (order["mint"], order["side"], amount, self.slot)
        self._rebuild_pending_sets()
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue  # bad line: never crash the run
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            if bot is None:
                bot = ConvexBot(msg)
        elif kind == "batch":
            if bot is None:
                bot = ConvexBot()
            seq = _int(msg.get("seq"), 0)
            try:
                orders = bot.handle_batch(msg)
            except Exception:
                orders = []  # a reply with no orders beats a dead bot
            out.write(json.dumps(
                {"type": "reply", "seq": seq, "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            break
        # unknown message types are ignored
    return 0


if __name__ == "__main__":
    sys.exit(main())
