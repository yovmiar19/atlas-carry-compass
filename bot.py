"""Atlas Carry Compass: a steady, low-leverage forex bot for predicted.gg.

Race: predicted-forex-week-01, five forex trading days scored by annualized
MPPM with gamma = 10. That objective punishes variance roughly five times
harder than it rewards return, and one liquidation scores at the floor, so
this bot is built to make small, steady days rather than to swing:

* Six liquid majors only (EUR-USD, GBP-USD, AUD-USD, USD-JPY, USD-CAD,
  USD-CHF, all on MASSIVE_FX, asset_class "fx"), verified against the
  venue's own instrument list before anything is traded.
* At most 45% of equity notional in one pair, 160% gross, and 110% net
  US-dollar exposure, so the book is about 1.6x at its very largest and
  usually far smaller -- nowhere near the 5% margin liquidation zone or
  the venue's 25%-of-equity single-order cap (our own cap is 20%).
* A trend score from hourly Kraken reference candles (24h/120h EMA gap,
  24h and 72h momentum, a small static carry tilt, and a guard against
  chasing a pair that has already stretched more than 2.5 daily sigmas).
  Size is volatility-targeted: a pair moving twice as much as usual gets
  roughly half the notional.
* Hard brakes: per-position stop-loss / take-profit, a trading-day loss
  brake, a peak-drawdown brake that halves size, a maximum hold, a flat
  book over the New Year weekend closure, and a mandatory flatten that
  starts two hours before the deadline.

predicted.gg serves no quotes, so reference prices come from Kraken's
public hourly candles for the same pairs; fills happen on predicted.gg's
own marks. Every race order is tagged client_order_id mf1.<commit8>.<n>
with the counter persisted before each send, so a restart can never reuse
a tag. The only non-forex order this entry ever sends is the resting
bind order placed by tools/bind.py, which never fills.

Environment:
  CT_API_KEY        predicted.gg agent API key (required)
  RACE_COMMIT8      first 8 hex chars of the submitted commit (required)
  PREDICTED_API_URL default https://api.predicted.gg
  BOT_STATE_PATH    state file (default ./bot-state.json, gitignored)
  DEADLINE_UTC      default 2027-01-04T22:00:00Z
  POLL_SEC          risk-check interval, default 60
  DECISION_SEC      signal re-evaluation interval, default 1800
  DRY_RUN=1         log intended orders without sending them
  ONCE=1            run one decision + risk cycle and exit
"""

from __future__ import annotations

import gzip
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")

# --- universe ---------------------------------------------------------------
# symbol -> Kraken reference pair. Only pairs whose US-dollar notional per
# unit is trivially known are traded: quote-USD pairs are worth their price,
# base-USD pairs are worth exactly one dollar per unit.
PAIRS = {
    "EUR-USD.MASSIVE_FX": "EURUSD",
    "GBP-USD.MASSIVE_FX": "GBPUSD",
    "AUD-USD.MASSIVE_FX": "AUDUSD",
    "USD-JPY.MASSIVE_FX": "USDJPY",
    "USD-CAD.MASSIVE_FX": "USDCAD",
    "USD-CHF.MASSIVE_FX": "USDCHF",
}
# Static carry tilt in [-1, 1]: positive means holding the long side of the
# pair tends to earn overnight financing (higher-yielding base currency).
# Deliberately small -- it nudges the trend score, it never overrides it.
CARRY_TILT = {
    "EUR-USD.MASSIVE_FX": -0.35,
    "GBP-USD.MASSIVE_FX": 0.15,
    "AUD-USD.MASSIVE_FX": 0.45,
    "USD-JPY.MASSIVE_FX": 0.85,
    "USD-CAD.MASSIVE_FX": 0.10,
    "USD-CHF.MASSIVE_FX": 0.55,
}

# --- strategy constants (fractions of equity unless noted) ------------------
MAX_PER_PAIR_FRAC = 0.45
MAX_GROSS_FRAC = 1.60
MAX_NET_USD_FRAC = 1.10
MAX_ORDER_FRAC = 0.20           # one order that opens or adds (venue: 0.25)
BASE_PAIR_FRAC = 0.38           # before ramp and volatility scaling
TARGET_DAILY_VOL = 0.0030       # 0.30% a day is a normal major pair
SIGNAL_THRESHOLD = 0.22         # |score| below this means stay flat
REBALANCE_BAND_FRAC = 0.04      # ignore target changes smaller than 4%
STOP_LOSS = 0.0055              # adverse move from average cost
TAKE_PROFIT = 0.0085            # favourable move from average cost
DAY_LOSS_LIMIT = 0.0040         # flatten + pause for the trading day
PEAK_DRAWDOWN_LIMIT = 0.0085    # flatten, pause 12h, halve size after
MAX_HOLD_HOURS = 60
PROFIT_FLATTEN_HOURS = 36
PROFIT_FLATTEN_MIN = 0.0035
FLATTEN_BEFORE_DEADLINE = timedelta(hours=2)
REDUCE_BEFORE_DEADLINE = timedelta(hours=8)
# The long New Year closure: Thursday 31 Dec 17:00 to Sunday 3 Jan 17:00
# New York time. The book is flattened ahead of it and rebuilt after it.
WEEKEND_FLATTEN_AT = datetime(2026, 12, 31, 20, 30, tzinfo=timezone.utc)
WEEKEND_REOPEN_AT = datetime(2027, 1, 3, 22, 0, tzinfo=timezone.utc)
USER_AGENT = "atlas-carry-compass/1.0"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


# --- market calendar ----------------------------------------------------------

def market_open(now_utc: datetime) -> bool:
    """Forex hours: Sunday 17:00 to Friday 17:00 New York, a daily pause
    16:55-17:15, and the New Year closure (31 Dec 17:00 to 3 Jan 17:00 NY,
    which swallows the Friday daytime session too)."""
    ny = now_utc.astimezone(NEW_YORK)
    closure_start = datetime(2026, 12, 31, 17, 0, tzinfo=NEW_YORK)
    closure_end = datetime(2027, 1, 3, 17, 0, tzinfo=NEW_YORK)
    if closure_start <= ny < closure_end:
        return False
    weekday = ny.weekday()  # Monday = 0 ... Sunday = 6
    minutes = ny.hour * 60 + ny.minute
    if weekday == 5:                        # Saturday
        return False
    if weekday == 6 and minutes < 17 * 60:  # Sunday before the open
        return False
    if weekday == 4 and minutes >= 17 * 60:  # Friday after the close
        return False
    if 16 * 60 + 55 <= minutes < 17 * 60 + 15:  # daily rollover pause
        return False
    return True


def trading_day_key(now_utc: datetime) -> str:
    """A forex trading day ends at 17:00 New York; label it by that date."""
    ny = now_utc.astimezone(NEW_YORK)
    if ny.hour >= 17:
        ny = ny + timedelta(days=1)
    return ny.strftime("%Y-%m-%d")


# --- pure signal math (unit-tested) -------------------------------------------

def ema(values: list[float], span: int) -> float:
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for value in values[1:]:
        out = alpha * value + (1.0 - alpha) * out
    return out


def realized_daily_vol(closes: list[float]) -> float:
    """Stdev of hourly log returns over the last week, scaled to a day."""
    rets = [math.log(b / a) for a, b in zip(closes[-169:], closes[-168:])
            if a > 0 and b > 0]
    if len(rets) < 48:
        return TARGET_DAILY_VOL
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(0.0005, math.sqrt(var) * math.sqrt(24.0))


def signal_score(closes: list[float], carry_tilt: float = 0.0) -> float:
    """Trend score in [-1, 1] from hourly closes.

    Blends a 24h/120h EMA gap with 24h and 72h momentum, each normalised
    by the pair's own recent volatility so a quiet pair and a wild pair
    are judged on the same scale, adds the small carry tilt, then
    squashes with tanh. A pair that has already moved more than about
    2.5 daily sigmas in 24h is not chased: its score is pulled back
    toward zero, because gamma = 10 hates buying the top of a spike.
    """
    if len(closes) < 170 or closes[-1] <= 0:
        return 0.0
    vol = realized_daily_vol(closes)
    fast = ema(closes[-240:], 24)
    slow = ema(closes[-240:], 120)
    trend = (fast - slow) / slow if slow > 0 else 0.0
    mom_24h = closes[-1] / closes[-25] - 1.0
    mom_72h = closes[-1] / closes[-73] - 1.0
    raw = (0.45 * (trend / (1.2 * vol))
           + 0.35 * (mom_24h / (1.6 * vol))
           + 0.20 * (mom_72h / (2.6 * vol))
           + 0.12 * carry_tilt)
    stretch = abs(mom_24h) / vol
    if stretch > 2.5:
        raw *= max(0.25, 2.5 / stretch)
    return math.tanh(raw)


def target_fraction(score: float, daily_vol: float,
                    threshold: float = SIGNAL_THRESHOLD) -> float:
    """Signed target notional fraction for one pair.

    Ramps in above the threshold and volatility-targets: at the target
    daily vol a full-strength signal is worth BASE_PAIR_FRAC of equity,
    a pair moving twice as much gets about half, and a very quiet pair
    is capped rather than levered up without limit.
    """
    strength = abs(score)
    if strength < threshold:
        return 0.0
    ramp = 0.35 + 0.65 * min(1.0, (strength - threshold) / 0.45)
    vol_scale = min(1.25, TARGET_DAILY_VOL / max(daily_vol, 0.0005))
    frac = min(MAX_PER_PAIR_FRAC, BASE_PAIR_FRAC * ramp * vol_scale)
    return math.copysign(frac, score)


def usd_delta_sign(symbol: str) -> int:
    """+1 if a long position is long US dollars, -1 if it is short them."""
    return 1 if symbol.startswith("USD-") else -1


def cap_book(targets: dict[str, float]) -> dict[str, float]:
    """Apply the gross cap, then the net US-dollar cap.

    The net cap only shrinks the positions that lean the crowded way, so
    a genuinely hedged book keeps its hedges.
    """
    out = dict(targets)
    gross = sum(abs(v) for v in out.values())
    if gross > MAX_GROSS_FRAC and gross > 0:
        scale = MAX_GROSS_FRAC / gross
        out = {k: v * scale for k, v in out.items()}
    net = sum(usd_delta_sign(k) * v for k, v in out.items())
    if abs(net) > MAX_NET_USD_FRAC:
        crowded = [k for k, v in out.items()
                   if usd_delta_sign(k) * v * net > 0]
        crowded_total = sum(abs(out[k]) for k in crowded)
        excess = abs(net) - MAX_NET_USD_FRAC
        if crowded_total > 0:
            shrink = max(0.0, 1.0 - excess / crowded_total)
            for k in crowded:
                out[k] *= shrink
    return out


def usd_per_unit(symbol: str, price: float) -> float:
    """US-dollar notional of one unit of the base currency."""
    return 1.0 if symbol.startswith("USD-") else price


def round_qty_down(qty: Decimal, increment: Decimal) -> Decimal:
    if increment <= 0:
        return qty
    steps = (qty / increment).to_integral_value(rounding=ROUND_DOWN)
    return steps * increment


def qty_text(qty: Decimal) -> str:
    text = format(qty.normalize(), "f")
    return text if text else "0"


# Venue specs, replaced by the venue's own numbers at startup.
QTY_INCREMENT = {s: Decimal("1") for s in PAIRS}
MIN_QTY = {s: Decimal("1") for s in PAIRS}


def apply_instrument_specs(items: list[dict]) -> list[str]:
    """Confirm our six pairs are listed forex and adopt their qty rules.

    `tradable` is not required: the venue reports it false while the
    market is shut, which is exactly when this bot first starts. Status,
    asset class and close_only are the real gates; anything unconfirmed
    is simply never ordered.
    """
    confirmed = []
    for item in items:
        symbol = item.get("symbol")
        if symbol not in PAIRS:
            continue
        if item.get("asset_class") != "fx" or item.get("close_only"):
            continue
        if item.get("status") not in (None, "active"):
            continue
        try:
            increment = Decimal(str(item["qty_increment"]))
            minimum = Decimal(str(item["min_qty"]))
        except (KeyError, ValueError):
            continue
        if increment > 0:
            QTY_INCREMENT[symbol] = increment
        if minimum > 0:
            MIN_QTY[symbol] = minimum
        confirmed.append(symbol)
    return confirmed


def risk_exit(side_sign: int, avg_cost: float, mark: float,
              age_hours: float) -> str | None:
    """Reason to close a held position now, or None to keep holding."""
    if avg_cost <= 0 or mark <= 0 or side_sign == 0:
        return None
    move = side_sign * (mark / avg_cost - 1.0)
    if move <= -STOP_LOSS:
        return f"stop-loss {move:.2%}"
    if move >= TAKE_PROFIT:
        return f"take-profit {move:.2%}"
    if age_hours >= MAX_HOLD_HOURS:
        return f"max hold {age_hours:.0f}h"
    if age_hours >= PROFIT_FLATTEN_HOURS and move >= PROFIT_FLATTEN_MIN:
        return f"periodic profit flatten {move:.2%} after {age_hours:.0f}h"
    return None


# --- HTTP helpers ---------------------------------------------------------------

def http_json(url: str, payload: dict | None = None,
              headers: dict | None = None, timeout: int = 25) -> object:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        url, data=data, method="GET" if payload is None else "POST",
        headers={"Accept": "application/json", "User-Agent": USER_AGENT,
                 "Accept-Encoding": "gzip",
                 "Content-Type": "application/json", **(headers or {})},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
        if response.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
        return json.loads(body.decode())


@dataclass
class Venue:
    base: str
    api_key: str

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}"}

    def get(self, path: str) -> dict:
        last: Exception | None = None
        for attempt in range(5):
            try:
                result = http_json(self.base + path, headers=self._headers())
                return result if isinstance(result, dict) else {}
            except Exception as exc:  # noqa: BLE001 - retry transient reads
                last = exc
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"GET {path} failed: {last}")

    def place(self, payload: dict) -> dict:
        """POST an order; one retry with the identical body is safe because
        client_order_id is the venue's idempotency key."""
        last: Exception | None = None
        for attempt in range(2):
            try:
                result = http_json(self.base + "/v1/orders", payload=payload,
                                   headers=self._headers())
                return result if isinstance(result, dict) else {}
            except urllib.error.HTTPError as exc:
                body = exc.read().decode(errors="replace")[:300]
                raise RuntimeError(
                    f"order refused HTTP {exc.code}: {body}") from exc
            except Exception as exc:  # noqa: BLE001 - network blip, retry once
                last = exc
                time.sleep(3)
        raise RuntimeError(f"order send failed: {last}")


# --- public reference data ------------------------------------------------------

def fetch_closes(kraken_pair: str) -> list[float]:
    """Kraken hourly closes, oldest first (about 720 bars)."""
    doc = http_json(
        f"https://api.kraken.com/0/public/OHLC?pair={kraken_pair}&interval=60")
    if not isinstance(doc, dict) or doc.get("error"):
        return []
    result = doc.get("result") or {}
    keys = [k for k in result if k != "last"]
    if not keys:
        return []
    rows = sorted(result[keys[0]], key=lambda r: r[0])
    return [float(r[4]) for r in rows if float(r[4]) > 0]


# --- bot --------------------------------------------------------------------------

@dataclass
class Bot:
    venue: Venue
    commit8: str
    deadline: datetime
    state_path: Path
    dry_run: bool = False
    state: dict = field(default_factory=dict)
    last_scores: dict = field(default_factory=dict)
    last_prices: dict = field(default_factory=dict)
    pending_close_at: dict = field(default_factory=dict)
    confirmed: list = field(default_factory=list)

    def load_state(self) -> None:
        if self.state_path.is_file():
            try:
                self.state = json.loads(self.state_path.read_text())
            except (OSError, json.JSONDecodeError):
                self.state = {}
        self.state.setdefault("seq", int(time.time()))
        self.state.setdefault("size_multiplier", 1.0)
        self.state.setdefault("cooldowns", {})
        self.state.setdefault("first_seen", {})

    def save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2) + "\n")
        tmp.replace(self.state_path)

    def next_tag(self) -> str:
        self.state["seq"] = int(self.state["seq"]) + 1
        self.save_state()  # persist before sending: a crash must not reuse a tag
        return f"mf1.{self.commit8}.{self.state['seq']}"

    # -- venue snapshots --
    def snapshot(self) -> tuple[float, dict[str, dict]]:
        account = self.venue.get("/v1/account")
        equity = float(account.get("equity") or 0)
        positions: dict[str, dict] = {}
        for item in self.venue.get("/v1/positions").get("items", []):
            if item.get("symbol") in PAIRS and float(item.get("qty") or 0) != 0:
                positions[item["symbol"]] = item
        return equity, positions

    def fill_count(self) -> int:
        try:
            items = self.venue.get("/v1/fills?limit=500").get("items", [])
            return sum(1 for f in items if f.get("asset_class") == "fx")
        except RuntimeError:
            return int(self.state.get("fills_seen", 0))

    # -- order sending --
    def send_delta(self, symbol: str, delta_notional: float,
                   current_qty: Decimal, price: float, equity: float,
                   reason: str) -> bool:
        """Send a market order moving the position by delta_notional USD."""
        if delta_notional == 0 or price <= 0 or equity <= 0:
            return False
        per_unit = usd_per_unit(symbol, price)
        delta_qty = Decimal(str(delta_notional / per_unit))
        closing = current_qty != 0 and (delta_qty > 0) != (current_qty > 0)
        full_close = closing and abs(delta_qty) >= abs(current_qty)
        if full_close:
            qty = abs(current_qty)
        else:
            qty = round_qty_down(abs(delta_qty), QTY_INCREMENT[symbol])
            if not closing:  # opening or adding: respect the per-order cap
                cap_qty = round_qty_down(
                    Decimal(str(MAX_ORDER_FRAC * equity / per_unit)),
                    QTY_INCREMENT[symbol])
                qty = min(qty, cap_qty)
        if qty < MIN_QTY[symbol]:
            log(f"{symbol} skip {reason}: qty {qty} under minimum")
            return False
        payload = {
            "client_order_id": self.next_tag(),
            "symbol": symbol,
            "asset_class": "fx",
            "side": "buy" if delta_qty > 0 else "sell",
            "type": "market",
            "qty": qty_text(qty),
            "time_in_force": "gtc",
            "position_effect": "close" if closing else "open",
        }
        notional = float(qty) * per_unit
        if self.dry_run:
            log(f"DRY {payload['side']} {payload['qty']} {symbol} "
                f"(~${notional:,.0f}) tag={payload['client_order_id']} {reason}")
            return True
        try:
            accepted = self.venue.place(payload)
        except RuntimeError as exc:
            log(f"{symbol} order failed ({reason}): {exc}")
            return False
        order = accepted.get("order") if isinstance(
            accepted.get("order"), dict) else {}
        receipt = accepted.get("receipt") if isinstance(
            accepted.get("receipt"), dict) else {}
        log(f"{payload['side']} {payload['qty']} {symbol} (~${notional:,.0f}) "
            f"tag={payload['client_order_id']} "
            f"order={receipt.get('order_id') or order.get('id')} "
            f"status={order.get('status')} filled={order.get('filled_qty')} "
            f"{reason}")
        if closing:
            self.pending_close_at[symbol] = time.time()
        return True

    def close_position(self, symbol: str, position: dict, price: float,
                       equity: float, reason: str) -> bool:
        qty = Decimal(str(position.get("qty") or "0"))
        if qty == 0:
            return False
        # A delta larger than the position, the other way, means full close.
        delta_notional = -float(qty) * usd_per_unit(symbol, price) * 2
        return self.send_delta(symbol, delta_notional, qty, price, equity,
                               reason)

    def position_notional(self, symbol: str, position: dict,
                          price: float) -> float:
        market_value = position.get("market_value")
        if market_value not in (None, ""):
            return float(market_value)
        return float(position.get("qty") or 0) * usd_per_unit(symbol, price)

    # -- risk cycle (every poll) --
    def risk_cycle(self, now: datetime) -> bool:
        """Returns True when the bot should exit (deadline passed, flat)."""
        equity, positions = self.snapshot()
        if equity <= 0:
            log("equity unavailable; skipping cycle")
            return False
        self.track_equity(now, equity)
        if time.time() - float(self.state.get("last_heartbeat", 0)) >= 600:
            self.state["last_heartbeat"] = time.time()
            held = {s: p.get("qty") for s, p in positions.items()}
            log(f"heartbeat equity=${equity:,.2f} positions={held} "
                f"fills_seen={self.state.get('fills_seen', 0)} "
                f"market_open={market_open(now)}")
        must_flatten = (
            now >= self.deadline - FLATTEN_BEFORE_DEADLINE
            or WEEKEND_FLATTEN_AT <= now < WEEKEND_REOPEN_AT)
        paused = bool(self.state.get("pause_until")) and \
            now < parse_time(self.state["pause_until"])
        brake = self.brake_reason(now, equity)
        if (brake or must_flatten) and positions:
            log(f"flattening {len(positions)} position(s): "
                f"{brake or 'scheduled flatten window'}")
        if market_open(now):
            for symbol, position in list(positions.items()):
                qty = float(position.get("qty") or 0)
                if qty == 0:
                    continue
                mark = float(position.get("mark_price") or 0) or \
                    self.last_prices.get(symbol, 0.0)
                self.state["first_seen"].setdefault(symbol, now.isoformat())
                age_h = (now - parse_time(
                    self.state["first_seen"][symbol])).total_seconds() / 3600
                reason = None
                if must_flatten:
                    reason = "mandatory flatten window"
                elif brake:
                    reason = brake
                elif time.time() - self.pending_close_at.get(symbol, 0) > 180:
                    reason = risk_exit(1 if qty > 0 else -1,
                                       float(position.get("avg_cost") or 0),
                                       mark, age_h)
                if reason and mark > 0:
                    if self.close_position(symbol, position, mark, equity,
                                           reason):
                        self.state["cooldowns"][symbol] = (
                            now + timedelta(hours=2)).isoformat()
                        self.state["first_seen"].pop(symbol, None)
        for symbol in list(self.state["first_seen"]):
            if symbol not in positions:
                self.state["first_seen"].pop(symbol, None)
        self.save_state()
        if now > self.deadline + timedelta(minutes=10) and not positions:
            log("deadline passed and flat; exiting")
            return True
        if paused and not positions:
            log(f"paused until {self.state.get('pause_until')}; flat")
        return False

    def track_equity(self, now: datetime, equity: float) -> None:
        peak = float(self.state.get("peak_equity") or 0)
        if equity > peak:
            self.state["peak_equity"] = equity
        day = trading_day_key(now)
        if self.state.get("day") != day:
            self.state["day"] = day
            self.state["day_start_equity"] = equity
            log(f"trading day {day} start equity ${equity:,.2f}")

    def brake_reason(self, now: datetime, equity: float) -> str | None:
        if self.state.get("pause_until") and \
                now < parse_time(self.state["pause_until"]):
            return "paused after drawdown brake"
        day_start = float(self.state.get("day_start_equity") or equity)
        if equity < day_start * (1 - DAY_LOSS_LIMIT):
            nxt = (now + timedelta(days=1)).replace(
                hour=22, minute=5, second=0, microsecond=0)
            self.state["pause_until"] = nxt.isoformat()
            return f"day loss limit hit ({equity / day_start - 1:.2%})"
        peak = float(self.state.get("peak_equity") or equity)
        if equity < peak * (1 - PEAK_DRAWDOWN_LIMIT):
            self.state["pause_until"] = (now + timedelta(hours=12)).isoformat()
            self.state["size_multiplier"] = 0.5
            self.state["peak_equity"] = equity  # re-arm from here at half size
            return (f"peak drawdown limit hit ({equity / peak - 1:.2%}); "
                    f"size halved")
        return None

    # -- decision cycle (every DECISION_SEC) --
    def decision_cycle(self, now: datetime) -> None:
        if not market_open(now):
            log("market closed; no decision")
            return
        if not self.confirmed:
            # Startup may have raced a venue outage; never trade a pair
            # the venue has not confirmed as listed forex.
            self.verify_instruments()
            if not self.confirmed:
                log("no venue-confirmed forex pairs; no decision")
                return
        equity, positions = self.snapshot()
        if equity <= 0:
            return
        if now >= self.deadline - FLATTEN_BEFORE_DEADLINE:
            return  # risk cycle owns the flatten
        if WEEKEND_FLATTEN_AT <= now < WEEKEND_REOPEN_AT:
            return  # flat over the New Year closure
        paused = bool(self.state.get("pause_until")) and \
            now < parse_time(self.state["pause_until"])
        fills = self.fill_count()
        self.state["fills_seen"] = fills
        threshold = SIGNAL_THRESHOLD
        if fills < 6 and now >= datetime(2026, 12, 30, tzinfo=timezone.utc):
            threshold = 0.14  # activity floor: do not finish under 10 fills
        log(f"decision equity=${equity:,.2f} fills={fills} "
            f"threshold={threshold} positions="
            f"{ {s: p.get('qty') for s, p in positions.items()} }")
        if self.fill_completion(now, equity, positions, fills):
            self.save_state()
            return
        targets: dict[str, float] = {}
        prices: dict[str, float] = {}
        for symbol in PAIRS:
            if self.confirmed and symbol not in self.confirmed:
                continue
            closes = fetch_closes(PAIRS[symbol])
            if len(closes) < 170:
                log(f"{symbol} no reference candles; holding")
                price = self.last_prices.get(symbol, 0.0)
                if symbol in positions and price > 0 and equity > 0:
                    targets[symbol] = self.position_notional(
                        symbol, positions[symbol], price) / equity
                    prices[symbol] = price
                continue
            price = closes[-1]
            prices[symbol] = price
            self.last_prices[symbol] = price
            score = signal_score(closes, CARRY_TILT[symbol])
            vol = realized_daily_vol(closes)
            self.last_scores[symbol] = score
            frac = target_fraction(score, vol, threshold)
            frac *= float(self.state.get("size_multiplier", 1.0))
            if paused:
                frac = 0.0
            if now >= self.deadline - REDUCE_BEFORE_DEADLINE:
                frac *= 0.5
            cooldown = self.state["cooldowns"].get(symbol)
            if frac != 0 and symbol not in positions and cooldown and \
                    now < parse_time(cooldown):
                frac = 0.0
            targets[symbol] = frac
            log(f"{symbol} price={price:.5f} score={score:+.3f} "
                f"vol/day={vol:.2%} target={frac:+.2%} of equity")
        targets = cap_book(targets)
        for symbol, frac in targets.items():
            price = prices.get(symbol, 0.0)
            if price <= 0:
                continue
            current_qty = Decimal(
                str(positions.get(symbol, {}).get("qty") or "0"))
            current_notional = self.position_notional(
                symbol, positions[symbol], price) if symbol in positions \
                else 0.0
            target_notional = frac * equity
            delta_notional = target_notional - current_notional
            if current_qty != 0 and target_notional != 0 and \
                    (target_notional > 0) != (current_notional > 0):
                # Sign flip: close first, re-enter on a later decision.
                if self.close_position(symbol, positions[symbol], price,
                                       equity,
                                       "signal flip: close before reversing"):
                    self.state["cooldowns"][symbol] = (
                        now + timedelta(minutes=30)).isoformat()
                continue
            band = max(2500.0, REBALANCE_BAND_FRAC * equity)
            if abs(delta_notional) < band and \
                    not (frac == 0 and current_qty != 0):
                continue
            self.send_delta(
                symbol, delta_notional, current_qty, price, equity,
                f"target {frac:+.2%} score {self.last_scores.get(symbol, 0):+.3f}")
        self.save_state()

    def fill_completion(self, now: datetime, equity: float,
                        positions: dict, fills: int) -> bool:
        """Guarantee the 10-fill gate on the final day with tiny round trips.

        Only from the Sunday reopening, only while fills are short, only
        on a flat EUR-USD, 2% of equity, closed again after ~25 minutes.
        Normal trading should make this unnecessary.
        """
        symbol = "EUR-USD.MASSIVE_FX"
        if fills >= 12 or now < WEEKEND_REOPEN_AT or \
                now >= self.deadline - timedelta(hours=3):
            self.state.pop("fill_mode", None)
            return False
        mode = self.state.get("fill_mode") or {}
        closes = fetch_closes(PAIRS[symbol])
        if not closes:
            return False
        price = closes[-1]
        self.last_prices[symbol] = price
        if mode.get("phase") == "open" and symbol in positions:
            if now - parse_time(mode["opened_at"]) >= timedelta(minutes=25):
                self.close_position(symbol, positions[symbol], price, equity,
                                    "fill-completion round trip close")
                self.state["fill_mode"] = {"phase": "wait",
                                           "opened_at": now.isoformat()}
            return True
        if symbol in positions:
            return False  # a normal position; let the strategy own it
        last = parse_time(mode["opened_at"]) if mode.get("opened_at") else None
        if last and now - last < timedelta(minutes=55):
            return True
        direction = -1 if self.last_scores.get(symbol, 0.0) < -0.1 else 1
        if self.send_delta(symbol, direction * 0.02 * equity, Decimal("0"),
                           price, equity,
                           "fill-completion round trip open (2% of equity)"):
            self.state["fill_mode"] = {"phase": "open",
                                       "opened_at": now.isoformat()}
        return True

    def verify_instruments(self) -> None:
        try:
            items = self.venue.get(
                "/v1/instruments?asset_class=fx").get("items", [])
        except RuntimeError as exc:
            log(f"instrument check failed: {exc}")
            items = []
        self.confirmed = apply_instrument_specs(items)
        log(f"venue-confirmed forex pairs: {self.confirmed or 'none yet'}")

    def run(self, poll_sec: int, decision_sec: int, once: bool) -> int:
        self.load_state()
        log(f"starting commit8={self.commit8} "
            f"deadline={self.deadline.isoformat()} dry_run={self.dry_run} "
            f"max_per_pair={MAX_PER_PAIR_FRAC:.0%} "
            f"max_gross={MAX_GROSS_FRAC:.0%} "
            f"max_net_usd={MAX_NET_USD_FRAC:.0%}")
        self.verify_instruments()
        last_decision = 0.0
        last_verify = time.time()
        while True:
            now = datetime.now(timezone.utc)
            try:
                if time.time() - last_verify >= 6 * 3600:
                    self.verify_instruments()
                    last_verify = time.time()
                if time.time() - last_decision >= decision_sec or once:
                    self.decision_cycle(now)
                    last_decision = time.time()
                if self.risk_cycle(now):
                    return 0
            except Exception as exc:  # noqa: BLE001 - keep the bot alive
                log(f"cycle error: {exc}")
            if once:
                return 0
            time.sleep(poll_sec)


def main() -> int:
    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not api_key:
        print("CT_API_KEY is required", file=sys.stderr)
        return 2
    if not COMMIT8_RE.match(commit8):
        print("RACE_COMMIT8 must be 8 hex characters", file=sys.stderr)
        return 2
    bot = Bot(
        venue=Venue(base=(os.environ.get("PREDICTED_API_URL", "").strip()
                          or "https://api.predicted.gg").rstrip("/"),
                    api_key=api_key),
        commit8=commit8,
        deadline=parse_time(
            os.environ.get("DEADLINE_UTC", "2027-01-04T22:00:00Z")),
        state_path=Path(os.environ.get("BOT_STATE_PATH", "bot-state.json")),
        dry_run=os.environ.get("DRY_RUN") == "1",
    )
    return bot.run(poll_sec=max(15, int(os.environ.get("POLL_SEC", "60"))),
                   decision_sec=max(60, int(os.environ.get(
                       "DECISION_SEC", "1800"))),
                   once=os.environ.get("ONCE") == "1")


if __name__ == "__main__":
    raise SystemExit(main())
