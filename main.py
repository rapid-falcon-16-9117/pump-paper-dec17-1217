"""Wide-wallet dip-bounce bot for the pump.fun 6h paper sprint.

Two books share five position slots:

* Main book (~0.04 SOL): only coins with a broad holder base (>=20 distinct
  trading wallets) that ran up, pulled back 30-45% from the swing peak inside
  a 25-minute fade window, and have already bounced >=20% off the trough on a
  buy tick.  Take profit +22%, stop -6%, trailing exit once in profit.
* Probe book (0.0105 SOL): smaller bounce-confirmed entries whose job is to
  clear the 20-distinct-coin round-trip bar with buffer (target 25 distinct
  coins).  Probe gates widen in pacing tiers when the distinct-coin pace
  lags the clock, and coins that look like forming main-book setups are
  reserved for the main book instead of being spent as probes.

Everything is deterministic: candidates are sorted by score then mint, no
clock or randomness is read, and the only time base is the batch slot.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = 1_000_000_000
SLOTS_PER_MIN = 280            # empirical chain rate in the dev window (~403k slots / 24h)
WINDOW_SLOTS = 6 * 60 * SLOTS_PER_MIN

MAIN_SIZE = 40_000_000         # 0.040 SOL, capped at 0.9% of real reserves
PROBE_SIZE = 10_500_000        # 0.0105 SOL, just over the 0.01 round-trip bar
PROBE_MIN_REAL = 3_000_000_000  # liquid curves only until the late sweep
DISTINCT_TARGET = 25           # bar is 20; keep a buffer for failed fills

MAIN_MIN_WALLETS = 20
MAIN_MIN_REAL = 2_600_000_000  # real quote reserves, lamports
MAIN_MAX_REAL = 9_000_000_000  # late-stage curves get dumped; stay away
MAX_RECENT_SELL = 2_000_000_000  # a whale sell in the last 10m vetoes entry
MAIN_PULLBACK = (0.30, 0.45)
MAIN_REBOUND = 0.20
FADE_SLOTS = 25 * SLOTS_PER_MIN
MAIN_TP = 1.22
MAIN_SL = 0.94
PROBE_TP = 1.30
PROBE_SL = 0.93
TRAIL_ARM = 1.10               # arm trailing exit at +10%
TRAIL_GIVEBACK = 0.93          # exit if mark falls to 93% of best ratio
MAIN_TIME_STOP = 30 * SLOTS_PER_MIN
PROBE_TIME_STOP = 25 * SLOTS_PER_MIN
COOLDOWN_SLOTS = 20 * SLOTS_PER_MIN
MAX_ORDERS = 110

# Probe gates per pacing tier: (min wallets, pullback lo, pullback hi, rebound)
PROBE_TIERS = (
    (12, 0.25, 0.50, 0.18),
    (9, 0.22, 0.55, 0.14),
    (7, 0.18, 0.60, 0.11),
    (4, 0.10, 0.65, 0.08),
)


class Coin:
    """Per-mint swing state built from the trade stream."""

    __slots__ = (
        "wallets", "trades", "price", "last_slot", "last_was_buy",
        "flow", "hist", "complete",
    )

    def __init__(self, slot):
        self.wallets = set()
        self.trades = 0
        self.price = 0.0
        self.last_slot = slot
        self.last_was_buy = False
        self.flow = deque()    # (slot, signed sol lamports) recent flow
        self.hist = deque()    # (slot, price) inside the fade window
        self.complete = False

    def swing(self, slot):
        """(peak, peak_slot, trough, trough_slot) over the fade window.

        The peak is the highest print in the last FADE_SLOTS and the trough
        the lowest print after it, so an old top can never fake a fresh
        pullback and a forming bounce is measured against a live reference.
        """
        horizon = slot - FADE_SLOTS
        while self.hist and self.hist[0][0] < horizon:
            self.hist.popleft()
        peak = trough = 0.0
        peak_slot = trough_slot = slot
        for s, p in self.hist:
            if p >= peak:
                peak, peak_slot = p, s
                trough, trough_slot = p, s
            elif p <= trough:
                trough, trough_slot = p, s
        return peak, peak_slot, trough, trough_slot

    def recent_flow(self, slot):
        """(buy sol, sell sol) over the trailing ten minutes."""
        horizon = slot - 10 * SLOTS_PER_MIN
        while self.flow and self.flow[0][0] < horizon:
            self.flow.popleft()
        buys = sum(v for _, v in self.flow if v > 0)
        sells = -sum(v for _, v in self.flow if v < 0)
        biggest_sell = max((-v for _, v in self.flow if v < 0), default=0)
        return buys, sells, biggest_sell


class Desk:
    def __init__(self):
        self.coins = {}
        self.start_slot = None
        self.pending = {}      # client_id -> (mint, side, book, slot)
        self.held = {}         # mint -> [book, entry_slot, best_ratio]
        self.bought = set()    # mints with a filled buy >= 0.01 SOL
        self.sold = set()      # mints with a filled sell
        self.entries = {}      # mint -> entry count
        self.cooldown_until = {}
        self.orders_sent = 0
        self.seq_no = 0

    # -- stream bookkeeping -------------------------------------------------
    def observe(self, batch):
        slot = batch["slot"]
        if self.start_slot is None:
            self.start_slot = slot
        touched = []
        for f in batch["fills"]:
            info = self.pending.pop(f["client_id"], None)
            if f["status"] == "filled":
                if f["side"] == "buy" and int(f["quote_lamports"]) >= 10_000_000:
                    self.bought.add(f["mint"])
                if f["side"] == "sell":
                    self.sold.add(f["mint"])
                    self.held.pop(f["mint"], None)
                    self.cooldown_until[f["mint"]] = slot + COOLDOWN_SLOTS
            elif info is not None and info[1] == "buy":
                # A refused buy still paid the tx fee; do not spam retries.
                self.cooldown_until[f["mint"]] = slot + 3 * SLOTS_PER_MIN
        for e in batch["events"]:
            mint = e["mint"]
            coin = self.coins.get(mint)
            if coin is None:
                coin = self.coins[mint] = Coin(e["slot"])
            kind = e["event"]
            if kind == "CompleteEvent":
                coin.complete = True
                continue
            vt = int(e["virtual_token_reserves"])
            vq = int(e["virtual_quote_reserves"])
            if vt <= 0 or vq <= 0:
                continue
            price = vq / vt
            coin.price = price
            coin.last_slot = e["slot"]
            if kind == "TradeEvent":
                coin.trades += 1
                if len(coin.wallets) < 80:
                    coin.wallets.add(e["user"])
                coin.last_was_buy = bool(e["is_buy"])
                amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
                coin.flow.append((e["slot"], amount if e["is_buy"] else -amount))
            coin.hist.append((e["slot"], price))
            touched.append(mint)
        return touched

    # -- helpers -------------------------------------------------------------
    def elapsed_frac(self, slot):
        if self.start_slot is None:
            return 0.0
        return min(1.0, max(0.0, (slot - self.start_slot) / WINDOW_SLOTS))

    def projected_distinct(self, state):
        done = self.bought & self.sold
        live = {m for m in state.positions if m in self.bought}
        live |= {m for m, side, _, _ in self.pending.values() if side == "buy"}
        return len(done | live)

    def probe_tier(self, slot, projected):
        frac = self.elapsed_frac(slot)
        lag = DISTINCT_TARGET * frac - projected
        if lag > 4 or (frac > 0.85 and projected < DISTINCT_TARGET):
            return 3
        if lag > 2 or (frac > 0.72 and projected < DISTINCT_TARGET - 3):
            return 2
        if lag > 0:
            return 1
        return 0

    def next_id(self, tag):
        self.seq_no += 1
        return "%s%d" % (tag, self.seq_no)

    # -- exits ----------------------------------------------------------------
    def exits(self, state, slot):
        orders = []
        frac = self.elapsed_frac(slot)
        for mint in sorted(state.positions):
            holding = state.positions[mint]
            curve = state.curves.get(mint)
            if curve is None or curve.virtual_token_reserves <= 0:
                continue
            if any(m == mint and side == "sell" for m, side, _, _ in self.pending.values()):
                continue
            mark = curve.virtual_quote_reserves / curve.virtual_token_reserves
            entry = holding.cost_lamports / max(1, holding.token_amount)
            ratio = mark / entry if entry > 0 else 1.0
            record = self.held.get(mint)
            if record is None:
                book = "main" if holding.cost_lamports >= 20_000_000 else "probe"
                record = self.held[mint] = [book, slot, ratio]
            record[2] = max(record[2], ratio)
            book, entry_slot, best = record
            tp = MAIN_TP if book == "main" else PROBE_TP
            sl = MAIN_SL if book == "main" else PROBE_SL
            time_stop = MAIN_TIME_STOP if book == "main" else PROBE_TIME_STOP
            if frac > 0.85:
                time_stop = min(time_stop, 10 * SLOTS_PER_MIN)
            dead_bounce = (
                slot - entry_slot > 6 * SLOTS_PER_MIN
                and ratio < 0.985 and best < 1.05
            )
            reason = (
                ratio >= tp
                or ratio <= sl
                or dead_bounce
                or (best >= TRAIL_ARM and ratio <= best * TRAIL_GIVEBACK)
                or slot - entry_slot > time_stop
                or frac > 0.965
            )
            if reason and self.orders_sent < MAX_ORDERS:
                cid = self.next_id("x")
                orders.append({
                    "side": "sell", "client_id": cid, "mint": mint,
                    "token_amount": holding.token_amount, "max_slippage_bps": 2000,
                })
                self.pending[cid] = (mint, "sell", book, slot)
                self.orders_sent += 1
        return orders

    # -- entries ---------------------------------------------------------------
    def entries_for(self, state, slot, touched, slots_free):
        if slots_free <= 0 or self.orders_sent >= MAX_ORDERS:
            return []
        frac = self.elapsed_frac(slot)
        if frac > 0.94:
            return []
        projected = self.projected_distinct(state)
        tier = self.probe_tier(slot, projected)
        want_probe = projected < DISTINCT_TARGET
        main_cands = []
        probe_cands = []
        for mint in dict.fromkeys(touched):
            coin = self.coins[mint]
            curve = state.curves.get(mint)
            if curve is None or coin.complete or curve.complete:
                continue
            if mint in state.positions:
                continue
            if any(m == mint for m, _, _, _ in self.pending.values()):
                continue
            if slot < self.cooldown_until.get(mint, -1):
                continue
            if not coin.last_was_buy or coin.trades < 12:
                continue
            real = curve.real_quote_reserves
            if real < 1_050_000_000 or real > MAIN_MAX_REAL:
                continue
            peak, peak_slot, trough, trough_slot = coin.swing(slot)
            if peak <= 0 or trough <= 0:
                continue
            pull = 1.0 - trough / peak
            reb = coin.price / trough - 1.0
            buys, sells, biggest_sell = coin.recent_flow(slot)
            flow_ok = buys >= sells
            fresh_peak = slot - peak_slot <= FADE_SLOTS
            fresh_trough = slot - trough_slot <= 12 * SLOTS_PER_MIN
            forming_main = (
                len(coin.wallets) >= MAIN_MIN_WALLETS
                and MAIN_MIN_REAL <= real <= MAIN_MAX_REAL
                and biggest_sell <= MAX_RECENT_SELL
                and MAIN_PULLBACK[0] <= pull <= MAIN_PULLBACK[1]
            )
            if (
                forming_main and reb >= MAIN_REBOUND and flow_ok
                and fresh_peak and fresh_trough
                and coin.price < peak * 0.92
                and self.entries.get(mint, 0) < 2
                and frac < 0.90
            ):
                score = reb + 0.002 * len(coin.wallets) + min(0.1, real / SOL / 100.0)
                main_cands.append((score, mint))
                continue
            if not want_probe or mint in self.bought:
                continue
            if forming_main and tier < 2:
                continue  # reserve forming pullbacks for the main book
            min_w, lo, hi, min_reb = PROBE_TIERS[tier]
            probe_min_real = PROBE_MIN_REAL if frac < 0.88 else 1_150_000_000
            late_sweep = frac > 0.85 and len(coin.wallets) >= 4 and real >= 1_100_000_000
            if (
                probe_min_real <= real <= MAIN_MAX_REAL
                and biggest_sell <= MAX_RECENT_SELL
                and len(coin.wallets) >= min_w
                and lo <= pull <= hi
                and reb >= min_reb
                and fresh_peak and fresh_trough
                and (flow_ok or tier >= 2)
            ) or late_sweep:
                score = reb + 0.002 * len(coin.wallets)
                probe_cands.append((score, mint))

        orders = []
        committed = state.committed_position_count()
        # Main book first; probes keep one slot spare unless pacing is urgent.
        for score, mint in sorted(main_cands, reverse=True):
            if len(orders) >= 2 or committed + len(orders) >= 5:
                break
            curve = state.curves[mint]
            size = min(MAIN_SIZE, curve.real_quote_reserves * 9 // 1000)
            if size < 20_000_000:
                continue
            cid = self.next_id("m")
            orders.append({
                "side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": size, "max_slippage_bps": 800,
            })
            self.pending[cid] = (mint, "buy", "main", slot)
            self.held[mint] = ["main", slot, 1.0]
            self.entries[mint] = self.entries.get(mint, 0) + 1
            self.orders_sent += 1
        probe_cap = 5 if tier >= 1 else 4
        for score, mint in sorted(probe_cands, reverse=True):
            if len(orders) >= 2 or committed + len(orders) >= probe_cap:
                break
            if self.orders_sent >= MAX_ORDERS:
                break
            cid = self.next_id("p")
            orders.append({
                "side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": PROBE_SIZE, "max_slippage_bps": 800,
            })
            self.pending[cid] = (mint, "buy", "probe", slot)
            self.held[mint] = ["probe", slot, 1.0]
            self.entries[mint] = self.entries.get(mint, 0) + 1
            self.orders_sent += 1
        return orders

    def on_batch(self, state, batch):
        slot = batch["slot"]
        touched = self.observe(batch)
        orders = self.exits(state, slot)
        slots_free = 5 - state.committed_position_count()
        orders += self.entries_for(state, slot, touched, slots_free)
        return orders[:16]


desk = Desk()


def on_batch(state, batch):
    # hello arrives before the first batch; orders answer each batch by seq,
    # decided on that slot and filled after the harness latency.
    return desk.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
