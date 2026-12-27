#!/usr/bin/env python3
"""Selat Arus Perps -- live paper crypto perps bot for predicted-perps-week-01.

A slow-current trend follower on Hyperliquid USD perpetuals (BTC, ETH, SOL,
HYPE) traded as paper positions on predicted.gg. The score that matters is
MPPM at gamma=10 over eight UTC daily splits, which punishes variance far
more than it rewards raw return, so this bot is built like a strait current
rather than a speedboat: small gross exposure (at most 40% of equity across
four names, never leveraged), a deadband so noise does not become trades,
volatility-based size cuts, and hard daily rails that flatten the book and
stop for the rest of the UTC day once the day is either sufficiently lost
(-0.40%) or sufficiently won (+0.70%). A 1.2% drawdown from the race peak
flattens everything and halts trading for twelve hours. One liquidation
floors the whole entry, so position sizes stay an order of magnitude below
anything that could be liquidated at 5x margin.

Signal, recomputed from Hyperliquid public candles at every rebalance so a
restarted bot has a signal immediately (no reliance on local price history):

    score = 0.5 * ret24h + 0.3 * ret72h + 0.2 * (EMA12 - EMA48) / EMA48

on 1h closes (4h closes are fetched as a fallback if the 1h series is
short). Long above +0.15%, short below -0.15%, flat in between. Size scales
0.6x for a weak score (|score| < 0.6%) and halves again when the trailing
48h hourly-return volatility exceeds 0.9% per hour.

Rebalance every two hours (a rebalance whose price fetch fails is retried
five minutes later instead of consuming the two-hour slot); an order is
sent only when the notional delta is
at least 1.5% of equity, and no single order exceeds 20% of equity (the
race cap is 25%). Reducing a position uses an exact quantity so the book
never overshoots its target; opening or adding uses USD notional. Every
race order carries client_order_id "mf1.<commit8>.<n>" with a monotonically
increasing counter seeded from the clock and persisted across restarts.

Environment (never commit keys):
  CT_API_KEY         API key of the bound predicted.gg agent (required)
  RACE_COMMIT8       First 8 hex chars of the submitted commit SHA (required)
  PREDICTED_API_URL  API base URL (default https://api.predicted.gg)
  STATE_PATH         Persistent JSON state file (default: bot-state.json in
                     the build folder two levels above this file, outside
                     the repository; the sandbox never runs this bot)
  POLL_SEC           Guard-check poll interval in seconds (default 300)

Python 3 standard library only. Paper trading only; the only spot order
this project ever sends is the non-filling bind order in bind.py.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

# --------------------------------------------------------------------------
# Constants: race window, universe, sizing, guards.
# --------------------------------------------------------------------------

RACE_START = datetime(2026, 12, 26, 23, 48, tzinfo=timezone.utc)
RACE_END = datetime(2027, 1, 2, 23, 48, tzinfo=timezone.utc)
FLATTEN_FROM = datetime(2027, 1, 2, 22, 30, tzinfo=timezone.utc)

# Maximum target weight per name, as a fraction of equity. Gross cap 40%.
UNIVERSE = {
    "BTC": 0.14,
    "ETH": 0.11,
    "SOL": 0.08,
    "HYPE": 0.07,
}

SIGNAL_DEADBAND = 0.0015       # |score| <= 0.15% -> flat
WEAK_SCORE = 0.006             # |score| < 0.6% -> 0.6x size
WEAK_SCALE = 0.6
VOL_LIMIT = 0.009              # hourly-return stdev above 0.9% -> 0.5x size
VOL_SCALE = 0.5
MIN_DELTA_FRAC = 0.015         # ignore rebalances below 1.5% of equity
MAX_ORDER_FRAC = 0.20          # one order at most 20% of equity (cap: 25%)
REBALANCE_SEC = 2 * 3600
REBALANCE_RETRY_SEC = 5 * 60   # price fetch failed -> retry in 5 min, not 2h
PRICE_FETCH_TIMEOUT = 30       # Hyperliquid info endpoint can be slow
PRICE_FETCH_ATTEMPTS = 3       # 1 try + 2 retries per fetch
PRICE_FETCH_RETRY_DELAY = 2.0  # seconds, multiplied by attempt number

DAY_STOP_FRAC = -0.0040        # day PnL <= -0.40% -> flatten, stop for day
DAY_LOCK_FRAC = 0.0070         # day PnL >= +0.70% -> flatten, lock profit
PEAK_DRAWDOWN_FRAC = 0.012     # 1.2% below race peak -> flatten, halt 12h
HALT_SEC = 12 * 3600

HYPERLIQUID_INFO = "https://api.hyperliquid.xyz/info"
USER_AGENT = "selat-arus-perps/1.0"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def symbol_of(coin: str) -> str:
    return f"{coin}-PERP.HYPERLIQUID"


def coin_of(symbol: str) -> str:
    return symbol.split("-PERP.", 1)[0]


# --------------------------------------------------------------------------
# HTTP helpers (stdlib urllib; predicted.gg rejects the default UA).
# --------------------------------------------------------------------------

def http_json(url: str, payload=None, api_key: str | None = None,
              timeout: int = 30):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, data=data, headers=headers,
                                     method="GET" if data is None else "POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc


class PredictedClient:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    def account(self) -> dict:
        return http_json(f"{self.base_url}/v1/account", api_key=self.api_key)

    def positions(self) -> dict[str, float]:
        doc = http_json(f"{self.base_url}/v1/positions", api_key=self.api_key)
        out: dict[str, float] = {}
        for item in doc.get("items", []):
            try:
                qty = float(item.get("qty") or 0.0)
            except (TypeError, ValueError):
                continue
            if qty != 0.0:
                out[str(item.get("symbol", ""))] = qty
        return out

    def place_order(self, order: dict) -> dict:
        return http_json(f"{self.base_url}/v1/orders", payload=order,
                         api_key=self.api_key)


# --------------------------------------------------------------------------
# Hyperliquid public market data: mids for valuation, candles for signal.
# --------------------------------------------------------------------------

def fetch_hyperliquid(payload: dict, label: str):
    """POST to the Hyperliquid info endpoint, retrying transient failures.

    The endpoint occasionally answers slower than a short read timeout;
    one slow response must not cost a whole rebalance slot, so each fetch
    gets a 30s timeout and up to PRICE_FETCH_ATTEMPTS attempts with a
    short growing delay between them. The last failure is re-raised.
    """
    for attempt in range(1, PRICE_FETCH_ATTEMPTS + 1):
        try:
            return http_json(HYPERLIQUID_INFO, payload=payload,
                             timeout=PRICE_FETCH_TIMEOUT)
        except Exception as exc:
            if attempt >= PRICE_FETCH_ATTEMPTS:
                raise
            delay = PRICE_FETCH_RETRY_DELAY * attempt
            log(f"{label} fetch attempt {attempt}/{PRICE_FETCH_ATTEMPTS} "
                f"failed ({exc}); retrying in {delay:.0f}s")
            time.sleep(delay)


def fetch_mids() -> dict[str, float]:
    doc = fetch_hyperliquid({"type": "allMids"}, "allMids")
    prices: dict[str, float] = {}
    for coin in UNIVERSE:
        raw = doc.get(coin) if isinstance(doc, dict) else None
        if raw is None:
            continue
        try:
            price = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(price) and price > 0:
            prices[coin] = price
    return prices


def fetch_candles(coin: str, interval: str, hours: int) -> list[float]:
    now_ms = int(time.time() * 1000)
    payload = {
        "type": "candleSnapshot",
        "req": {
            "coin": coin,
            "interval": interval,
            "startTime": now_ms - hours * 3600 * 1000,
            "endTime": now_ms,
        },
    }
    doc = fetch_hyperliquid(payload, f"candleSnapshot {coin} {interval}")
    closes: list[float] = []
    if isinstance(doc, list):
        for candle in doc:
            try:
                close = float(candle.get("c"))
            except (AttributeError, TypeError, ValueError):
                continue
            if math.isfinite(close) and close > 0:
                closes.append(close)
    return closes


def ema(values: list[float], period: int) -> float:
    k = 2.0 / (period + 1.0)
    result = values[0]
    for value in values[1:]:
        result = value * k + result * (1.0 - k)
    return result


def stdev(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))


def trend_score(coin: str) -> tuple[float, float] | None:
    """Return (score, hourly_volatility) for one coin, or None if no data.

    Primary series: 1h closes over the last 73 hours (72h return needs the
    close 72 bars back). Fallback: 4h closes, where 24h is 6 bars and 72h
    is 18 bars, with the volatility scaled back to an hourly figure.
    """
    closes = fetch_candles(coin, "1h", 74)
    bars_per_day = 24
    if len(closes) < 50:
        closes_4h = fetch_candles(coin, "4h", 4 * 80)
        if len(closes_4h) >= 20:
            closes = closes_4h
            bars_per_day = 6
        elif len(closes) < 26:
            return None

    last = closes[-1]
    back_24 = closes[-1 - bars_per_day] if len(closes) > bars_per_day else closes[0]
    back_72 = closes[-1 - 3 * bars_per_day] if len(closes) > 3 * bars_per_day else closes[0]
    ret24 = last / back_24 - 1.0
    ret72 = last / back_72 - 1.0
    ema_fast = ema(closes, 12)
    ema_slow = ema(closes, 48)
    ema_gap = (ema_fast - ema_slow) / ema_slow if ema_slow > 0 else 0.0
    score = 0.5 * ret24 + 0.3 * ret72 + 0.2 * ema_gap

    returns = [closes[i] / closes[i - 1] - 1.0 for i in range(1, len(closes))]
    window = returns[-2 * bars_per_day:]  # trailing 48 hours of returns
    volatility = stdev(window)
    if bars_per_day == 6:
        volatility /= 2.0  # 4h stdev -> hourly stdev (sqrt of 4)
    return score, volatility


def target_weight(coin: str, score: float, volatility: float) -> float:
    """Signed target weight (fraction of equity) for one name."""
    if abs(score) <= SIGNAL_DEADBAND:
        return 0.0
    scale = WEAK_SCALE if abs(score) < WEAK_SCORE else 1.0
    if volatility > VOL_LIMIT:
        scale *= VOL_SCALE
    weight = UNIVERSE[coin] * scale
    return weight if score > 0 else -weight


# --------------------------------------------------------------------------
# Persistent state (atomic writes; survives restarts).
# --------------------------------------------------------------------------

class State:
    def __init__(self, path: str) -> None:
        self.path = path
        self.seq = 0
        self.day = ""
        self.day_start_equity = 0.0
        self.peak = 0.0
        self.halt_until = 0.0
        self.locked_day = ""
        self.last_rebalance = 0.0
        self.rebalance_retry_at = 0.0
        self.load()

    def load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                doc = json.load(handle)
        except (OSError, ValueError):
            return
        self.seq = int(doc.get("seq") or 0)
        self.day = str(doc.get("day") or "")
        self.day_start_equity = float(doc.get("day_start_equity") or 0.0)
        self.peak = float(doc.get("peak") or 0.0)
        self.halt_until = float(doc.get("halt_until") or 0.0)
        self.locked_day = str(doc.get("locked_day") or "")
        self.last_rebalance = float(doc.get("last_rebalance") or 0.0)
        self.rebalance_retry_at = float(doc.get("rebalance_retry_at") or 0.0)

    def save(self) -> None:
        doc = {
            "seq": self.seq,
            "day": self.day,
            "day_start_equity": self.day_start_equity,
            "peak": self.peak,
            "halt_until": self.halt_until,
            "locked_day": self.locked_day,
            "last_rebalance": self.last_rebalance,
            "rebalance_retry_at": self.rebalance_retry_at,
        }
        tmp_path = self.path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, indent=2)
            handle.write("\n")
        os.replace(tmp_path, self.path)

    def next_seq(self) -> int:
        # Seeded from the clock so a fresh state never reuses an order id,
        # then strictly monotonic and persisted.
        self.seq = max(self.seq + 1, int(time.time()))
        return self.seq


# --------------------------------------------------------------------------
# Order placement.
# --------------------------------------------------------------------------

def qty_text(qty: float) -> str:
    text = f"{abs(qty):.8f}".rstrip("0").rstrip(".")
    return text if text else "0"


class Bot:
    def __init__(self, client: PredictedClient, commit8: str, state: State) -> None:
        self.client = client
        self.commit8 = commit8
        self.state = state

    def send(self, symbol: str, side: str, notional: float | None = None,
             qty: float | None = None) -> bool:
        order: dict = {
            "client_order_id": f"mf1.{self.commit8}.{self.state.next_seq()}",
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "type": "market",
            "time_in_force": "gtc",
        }
        if qty is not None:
            order["qty"] = qty_text(qty)
            size_desc = f"qty {order['qty']}"
        else:
            order["notional"] = f"{notional:.2f}"
            size_desc = f"${order['notional']}"
        try:
            accepted = self.client.place_order(order)
        except Exception as exc:  # refused orders are not fills; keep going
            log(f"ORDER REFUSED {side} {size_desc} {symbol} "
                f"id={order['client_order_id']}: {exc}")
            self.state.save()
            return False
        accepted_order = accepted.get("order") if isinstance(accepted, dict) else None
        status = (accepted_order or {}).get("status", "accepted")
        log(f"ORDER {side} {size_desc} {symbol} "
            f"id={order['client_order_id']} status={status}")
        self.state.save()
        return True

    def flatten(self, positions: dict[str, float], reason: str) -> None:
        """Close every open perp position with an exact-quantity order."""
        open_positions = {s: q for s, q in positions.items()
                          if s.endswith("-PERP.HYPERLIQUID") and q != 0.0}
        if not open_positions:
            return
        log(f"FLATTEN ({reason}): closing {len(open_positions)} position(s)")
        for symbol, qty in sorted(open_positions.items()):
            side = "sell" if qty > 0 else "buy"
            self.send(symbol, side, qty=qty)

    def move_toward(self, coin: str, current_qty: float, price: float,
                    target_notional: float, equity: float) -> None:
        """Trade one name from its current position toward the target.

        Reducing uses exact quantity (never overshoots the target); a flip
        closes first, then opens the remainder by notional. Opening/adding
        uses USD notional, split so no order exceeds 20% of equity.
        """
        symbol = symbol_of(coin)
        current_notional = current_qty * price
        delta = target_notional - current_notional
        if abs(delta) < MIN_DELTA_FRAC * equity:
            return
        max_order = MAX_ORDER_FRAC * equity

        reducing = current_notional != 0.0 and (delta > 0) != (current_notional > 0)
        if reducing:
            close_notional = min(abs(delta), abs(current_notional))
            # Chunk by notional equivalent so a huge close also respects
            # the per-order cap; quantity is exact for the final chunk.
            remaining_qty = close_notional / price
            while remaining_qty > 0:
                chunk_qty = min(remaining_qty, max_order / price)
                if not self.send(symbol, "sell" if current_qty > 0 else "buy",
                                 qty=chunk_qty):
                    return
                remaining_qty -= chunk_qty
                if remaining_qty * price < 0.01:
                    break
            delta -= math.copysign(close_notional, delta)
            if abs(delta) < MIN_DELTA_FRAC * equity:
                return

        side = "buy" if delta > 0 else "sell"
        remaining = abs(delta)
        while remaining >= MIN_DELTA_FRAC * equity:
            chunk = min(remaining, max_order)
            if not self.send(symbol, side, notional=chunk):
                return
            remaining -= chunk

    # ----------------------------------------------------------------------
    # One poll cycle: guards first, then (when due) a rebalance.
    # ----------------------------------------------------------------------

    def cycle(self) -> None:
        now = datetime.now(timezone.utc)
        if now < RACE_START:
            log(f"race not open yet (starts {RACE_START.isoformat()}); waiting")
            return

        account = self.client.account()
        equity = float(account.get("equity") or 0.0)
        if not math.isfinite(equity) or equity <= 0:
            raise RuntimeError(f"account equity unavailable: {account!r:.200}")
        positions = self.client.positions()
        state = self.state

        today = now.strftime("%Y-%m-%d")
        if state.day != today or state.day_start_equity <= 0:
            state.day = today
            state.day_start_equity = equity
            log(f"new UTC day {today}: day-start equity {equity:.2f}")
        if equity > state.peak:
            state.peak = equity
        day_pnl_frac = (equity - state.day_start_equity) / state.day_start_equity
        peak_dd_frac = (state.peak - equity) / state.peak if state.peak > 0 else 0.0
        log(f"equity {equity:.2f} day_pnl {day_pnl_frac:+.4%} "
            f"peak {state.peak:.2f} drawdown {peak_dd_frac:.4%} "
            f"positions {len(positions)}")
        state.save()

        # End-of-race flatten: no new risk into the deadline reading.
        if now >= FLATTEN_FROM:
            self.flatten(positions, "deadline flatten from 22:30Z")
            return

        # Daily rails and peak-drawdown halt, checked every poll.
        if state.locked_day == today:
            self.flatten(positions, "day locked, staying flat")
            return
        if day_pnl_frac <= DAY_STOP_FRAC:
            log(f"DAY STOP: day PnL {day_pnl_frac:+.4%} <= {DAY_STOP_FRAC:+.2%}")
            state.locked_day = today
            state.save()
            self.flatten(positions, "daily stop-loss")
            return
        if day_pnl_frac >= DAY_LOCK_FRAC:
            log(f"DAY LOCK: day PnL {day_pnl_frac:+.4%} >= {DAY_LOCK_FRAC:+.2%}")
            state.locked_day = today
            state.save()
            self.flatten(positions, "daily profit lock")
            return
        if time.time() < state.halt_until:
            resume = datetime.fromtimestamp(state.halt_until, timezone.utc)
            log(f"halted until {resume.strftime('%Y-%m-%dT%H:%M:%SZ')} "
                f"(peak drawdown rail); staying flat")
            self.flatten(positions, "drawdown halt")
            return
        if peak_dd_frac >= PEAK_DRAWDOWN_FRAC:
            log(f"PEAK DRAWDOWN {peak_dd_frac:.4%} >= {PEAK_DRAWDOWN_FRAC:.2%}: "
                f"flatten and halt 12h")
            state.halt_until = time.time() + HALT_SEC
            state.peak = equity  # fresh peak after the halt, no instant re-trip
            state.save()
            self.flatten(positions, "peak drawdown")
            return

        # Rebalance every two hours, and on the first cycle after start.
        # last_rebalance is stamped only when a rebalance was actually
        # evaluated with prices; a fetch failure instead schedules a
        # retry REBALANCE_RETRY_SEC later and leaves last_rebalance
        # untouched, so one slow Hyperliquid response cannot park the
        # bot flat for two hours.
        if time.time() - state.last_rebalance < REBALANCE_SEC:
            return
        if time.time() < state.rebalance_retry_at:
            return
        if self.rebalance(equity, positions):
            state.last_rebalance = time.time()
            state.rebalance_retry_at = 0.0
        else:
            state.rebalance_retry_at = time.time() + REBALANCE_RETRY_SEC
            retry_at = datetime.fromtimestamp(state.rebalance_retry_at,
                                              timezone.utc)
            log(f"rebalance not evaluated (price fetch failed); "
                f"retrying at {retry_at.strftime('%Y-%m-%dT%H:%M:%SZ')} "
                f"instead of waiting {REBALANCE_SEC // 3600}h")
        state.save()

    def rebalance(self, equity: float, positions: dict[str, float]) -> bool:
        """Evaluate targets against live prices.

        Returns True only if at least one name was actually evaluated
        (mid price plus candle signal); False when the price fetch
        failed or no name could be evaluated, so the caller schedules
        a near-term retry instead of stamping last_rebalance.
        """
        try:
            mids = fetch_mids()
        except Exception as exc:
            log(f"price fetch failed, rebalance skipped this cycle: {exc}")
            return False

        evaluated = 0
        for coin in UNIVERSE:
            price = mids.get(coin)
            if not price:
                log(f"{coin}: no mid price, skipped")
                continue
            try:
                signal = trend_score(coin)
            except Exception as exc:
                log(f"{coin}: candle fetch failed ({exc}), skipped")
                continue
            if signal is None:
                log(f"{coin}: not enough candle history, skipped")
                continue
            score, volatility = signal
            weight = target_weight(coin, score, volatility)
            target_notional = weight * equity
            current_qty = positions.get(symbol_of(coin), 0.0)
            log(f"{coin}: price {price:.4f} score {score:+.4%} "
                f"vol1h {volatility:.4%} target {weight:+.2%} "
                f"(${target_notional:+.2f}) current qty {current_qty}")
            evaluated += 1
            self.move_toward(coin, current_qty, price, target_notional, equity)
        if evaluated == 0:
            log("rebalance evaluated no names (no usable prices/signals)")
            return False
        return True


def default_state_path() -> str:
    # repo/python/bot.py -> build folder is two levels above repo/.
    here = os.path.dirname(os.path.abspath(__file__))
    build_dir = os.path.dirname(os.path.dirname(here))
    return os.path.join(build_dir, "bot-state.json")


def main() -> int:
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("CT_API_KEY is required")
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        raise SystemExit("RACE_COMMIT8 must be the first 8 hex chars of the "
                         "submitted commit SHA")
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() \
        or "https://api.predicted.gg"
    state_path = os.environ.get("STATE_PATH", "").strip() or default_state_path()
    poll_sec = max(30, int(os.environ.get("POLL_SEC", "300")))

    state = State(state_path)
    bot = Bot(PredictedClient(base_url, api_key), commit8, state)
    log(f"Selat Arus Perps starting: api={base_url} commit8={commit8} "
        f"poll={poll_sec}s state={state_path} universe={','.join(UNIVERSE)}")

    while True:
        try:
            bot.cycle()
        except Exception as exc:  # never crash the loop; retry next poll
            log(f"cycle error (retry next poll): {exc}")
        if datetime.now(timezone.utc) >= RACE_END + timedelta(minutes=5):
            log("race window over; exiting")
            return 0
        time.sleep(poll_sec)


if __name__ == "__main__":
    sys.exit(main())
