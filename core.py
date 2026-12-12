"""
core.py - everything except the window:
data sources (live + demo), indicators, alert checking, portfolio maths,
and saving/loading files.  app.py builds the GUI on top of this.
"""

from __future__ import annotations  # lets this run on Python 3.9 too

import csv
import json
import math
import random
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd
import requests

BASE_DIR = Path(__file__).parent
COINGECKO = "https://api.coingecko.com/api/v3"

# --------------------------------------------------------------------- alerts

ALERT_KINDS = {
    "price_above":  "Price above",
    "price_below":  "Price below",
    "day_move":     "Day move ≥ %",
    "rsi_above":    "RSI above",
    "rsi_below":    "RSI below",
    "volume_spike": "Volume ≥ × average",
}
LABEL_TO_KIND = {v: k for k, v in ALERT_KINDS.items()}
NEEDS_HISTORY = {"rsi_above", "rsi_below", "volume_spike"}

DEFAULT_DATA = {
    "settings": {"currency": "USD", "interval": 60, "sound": True},
    "watchlist": [
        {"symbol": "AAPL", "type": "stock"},
        {"symbol": "TSLA", "type": "stock"},
        {"symbol": "bitcoin", "type": "crypto"},
        {"symbol": "ethereum", "type": "crypto"},
    ],
    "alerts": [
        {"symbol": "AAPL", "type": "stock", "kind": "price_below", "value": 200, "currency": "USD"},
        {"symbol": "bitcoin", "type": "crypto", "kind": "price_below", "value": 80000, "currency": "USD"},
        {"symbol": "ethereum", "type": "crypto", "kind": "day_move", "value": 5},
        {"symbol": "TSLA", "type": "stock", "kind": "rsi_above", "value": 70},
        {"symbol": "AAPL", "type": "stock", "kind": "volume_spike", "value": 2},
    ],
    "holdings": [
        {"symbol": "AAPL", "type": "stock", "qty": 10, "cost": 180, "currency": "USD"},
        {"symbol": "bitcoin", "type": "crypto", "qty": 0.05, "cost": 60000, "currency": "USD"},
    ],
}


@dataclass
class Quote:
    symbol: str
    type: str
    price: float
    prev_close: float | None
    open: float | None
    high: float | None
    low: float | None
    change_pct: float | None
    volume: float | None
    currency: str


def _num(x):
    """Convert to float, returning None for missing/NaN values."""
    try:
        x = float(x)
        return None if math.isnan(x) else x
    except (TypeError, ValueError):
        return None


def convert(amount, frm, to, usd_eur):
    """Convert between USD and EUR. Other currencies are left as they are."""
    if amount is None or frm == to or {frm, to} != {"USD", "EUR"}:
        return amount
    return amount * usd_eur if frm == "USD" else amount / usd_eur


# --------------------------------------------------------------- data: live

class LiveSource:
    """Real prices: Yahoo Finance for stocks, CoinGecko for crypto."""

    def __init__(self):
        import yfinance  # imported here so --demo works without it installed
        self.yf = yfinance
        self._hist_cache = {}      # key -> (time fetched, DataFrame)
        self._stock_currency = {}  # e.g. AAPL -> USD, VOD.L -> GBp
        self._fx = (0.0, 0.92)     # (time fetched, USD->EUR rate)

    def usd_to_eur(self):
        if time.time() - self._fx[0] > 600:
            try:
                eurusd = float(self.yf.Ticker("EURUSD=X").fast_info["last_price"])
                self._fx = (time.time(), 1 / eurusd)
            except Exception:
                pass  # keep the last known rate
        return self._fx[1]

    def quotes(self, items, currency):
        """items: list of (symbol, type). Returns ({(symbol, type): Quote}, [errors])."""
        out, errors = {}, []
        fx = self.usd_to_eur()

        for sym, kind in items:
            if kind != "stock":
                continue
            try:
                fi = self.yf.Ticker(sym).fast_info
                cur = fi["currency"] or "USD"
                self._stock_currency[sym] = cur
                vals = [_num(fi[k]) for k in
                        ("last_price", "previous_close", "open", "day_high", "day_low")]
                if vals[0] is None:
                    raise ValueError("no price returned")
                if currency == "EUR" and cur == "USD":
                    vals = [convert(v, "USD", "EUR", fx) for v in vals]
                    cur = "EUR"
                price, prev, opn, hi, lo = vals
                chg = (price / prev - 1) * 100 if prev else None
                out[(sym, kind)] = Quote(sym, kind, price, prev, opn, hi, lo, chg,
                                         _num(fi["last_volume"]), cur)
            except Exception as e:
                errors.append(f"{sym}: {e}")

        coins = [s for s, k in items if k == "crypto"]
        if coins:
            try:
                r = requests.get(f"{COINGECKO}/coins/markets", timeout=15, params={
                    "vs_currency": currency.lower(), "ids": ",".join(coins)})
                r.raise_for_status()
                found = {c["id"]: c for c in r.json()}
                for sym in coins:
                    c = found.get(sym)
                    if not c:
                        errors.append(f"{sym}: unknown CoinGecko id")
                        continue
                    price = _num(c["current_price"])
                    change_24h = _num(c.get("price_change_24h"))
                    day_ago = price - change_24h if change_24h is not None else None
                    out[(sym, "crypto")] = Quote(
                        sym, "crypto", price, day_ago, day_ago,
                        _num(c.get("high_24h")), _num(c.get("low_24h")),
                        _num(c.get("price_change_percentage_24h")),
                        _num(c.get("total_volume")), currency)
            except Exception as e:
                errors.append(f"crypto: {e}")
        return out, errors

    def history(self, sym, kind, currency, days=180):
        """Daily closes and volumes as a DataFrame with columns close, volume.
        Cached for 15 minutes to stay inside free API limits."""
        key = (sym, kind, currency)
        cached = self._hist_cache.get(key)
        if cached and time.time() - cached[0] < 900:
            return cached[1]

        if kind == "stock":
            h = self.yf.Ticker(sym).history(period="6mo", interval="1d")
            df = pd.DataFrame({"close": h["Close"], "volume": h["Volume"]})
            df.index = df.index.tz_localize(None)
            cur = self._stock_currency.get(sym, "USD")
            if currency == "EUR" and cur == "USD":
                df["close"] = df["close"] * self.usd_to_eur()
        else:
            r = requests.get(f"{COINGECKO}/coins/{sym}/market_chart", timeout=15, params={
                "vs_currency": currency.lower(), "days": days, "interval": "daily"})
            r.raise_for_status()
            j = r.json()
            idx = pd.to_datetime([p[0] for p in j["prices"]], unit="ms")
            df = pd.DataFrame({"close": [p[1] for p in j["prices"]],
                               "volume": [v[1] for v in j["total_volumes"]]}, index=idx)

        df = df.dropna()
        self._hist_cache[key] = (time.time(), df)
        return df


# --------------------------------------------------------------- data: demo

class DemoSource:
    """Simulated prices (random walk) so the app works offline and in demos."""

    BASES = {"AAPL": 203, "TSLA": 420, "MSFT": 480, "NVDA": 180,
             "bitcoin": 82000, "ethereum": 3300, "solana": 190}

    def __init__(self, seed=None):
        self.rng = random.Random(seed)
        self.state = {}  # symbol -> dict(price, open, high, low, prev, volume)

    def usd_to_eur(self):
        return 0.92

    def _vol(self, kind):
        return 0.012 if kind == "crypto" else 0.006

    def _get(self, sym, kind):
        if sym not in self.state:
            base = self.BASES.get(sym, 50 + (sum(map(ord, sym)) % 400))
            self.state[sym] = {"price": base, "open": base, "high": base, "low": base,
                               "prev": base * (1 + self.rng.uniform(-0.02, 0.02)),
                               "volume": self.rng.uniform(1e6, 5e7)}
        return self.state[sym]

    def quotes(self, items, currency):
        fx = 0.92 if currency == "EUR" else 1.0
        out = {}
        for sym, kind in items:
            s = self._get(sym, kind)
            s["price"] *= 1 + self.rng.gauss(0, self._vol(kind))
            s["high"] = max(s["high"], s["price"])
            s["low"] = min(s["low"], s["price"])
            # normal volume, with an occasional spike so volume alerts can fire
            spike = 3.0 if self.rng.random() < 0.05 else 1.0
            s["today_volume"] = s["volume"] * self.rng.uniform(0.7, 1.3) * spike
            p = s["price"]
            out[(sym, kind)] = Quote(sym, kind, p * fx, s["prev"] * fx, s["open"] * fx,
                                     s["high"] * fx, s["low"] * fx,
                                     (p / s["prev"] - 1) * 100, s["today_volume"], currency)
        return out, []

    def history(self, sym, kind, currency, days=180):
        s = self._get(sym, kind)
        rng = random.Random(sym)  # same shape every time for a given symbol
        closes = [s["price"]]
        for _ in range(days - 1):  # walk backwards from today's price
            closes.append(closes[-1] / (1 + rng.gauss(0.0005, self._vol(kind) * 2.5)))
        closes.reverse()
        vols = ([s["volume"] * rng.uniform(0.7, 1.3) for _ in range(days - 1)]
                + [s.get("today_volume", s["volume"])])
        fx = 0.92 if currency == "EUR" else 1.0
        idx = pd.date_range(end=datetime.now().date(), periods=days, freq="D")
        return pd.DataFrame({"close": [c * fx for c in closes], "volume": vols}, index=idx)


# --------------------------------------------------------------- indicators

def rsi(closes, period=14):
    """Relative Strength Index (Wilder's smoothing). Returns a Series."""
    delta = pd.Series(closes).diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, float("nan"))
    out = (100 - 100 / (1 + rs)).fillna(100)   # no losses at all -> 100
    return out.mask((gain == 0) & (loss == 0), 50.0)  # flat price -> neutral


def volume_ratio(volumes, window=20):
    """Latest volume divided by the average of the previous `window` days."""
    v = list(volumes)
    if len(v) < window + 1:
        return None
    avg = sum(v[-window - 1:-1]) / window
    return v[-1] / avg if avg else None


# --------------------------------------------------------------- alert checks

def alert_text(a):
    if a["kind"] in ("price_above", "price_below"):
        return f'{ALERT_KINDS[a["kind"]]} {fmt_money(a["value"], a.get("currency", "USD"))}'
    if a["kind"] == "day_move":
        return f'Day move ≥ {a["value"]}%'
    if a["kind"] == "volume_spike":
        return f'Volume ≥ {a["value"]}× average'
    return f'{ALERT_KINDS[a["kind"]]} {a["value"]}'


def check_alerts(alerts, quotes, histories, usd_eur):
    """Update each alert's current reading and fire it if its condition is met.
    An alert fires once, then re-arms when the condition stops being true.
    Returns a list of (message, direction) where direction is 'up' or 'down'."""
    fired = []
    for a in alerts:
        key = (a["symbol"], a["type"])
        q = quotes.get(key)
        if q is None:
            continue
        kind, target = a["kind"], float(a["value"])
        hit, reading, direction = None, None, "up"

        if kind in ("price_above", "price_below"):
            level = convert(target, a.get("currency", q.currency), q.currency, usd_eur)
            reading = q.price
            hit = q.price >= level if kind == "price_above" else q.price <= level
            direction = "up" if kind == "price_above" else "down"
        elif kind == "day_move" and q.change_pct is not None:
            reading = q.change_pct
            hit = abs(q.change_pct) >= target
            direction = "up" if q.change_pct >= 0 else "down"
        elif kind in NEEDS_HISTORY:
            h = histories.get(key)
            if h is None or len(h) < 20:
                continue
            if kind == "volume_spike":
                reading = volume_ratio(h["volume"])
                hit = reading is not None and reading >= target
            else:
                closes = list(h["close"][:-1]) + [q.price]  # use live price as today
                reading = float(rsi(closes).iloc[-1])
                hit = reading >= target if kind == "rsi_above" else reading <= target
                direction = "up" if kind == "rsi_above" else "down"

        a["reading"] = reading
        if hit is None:
            continue
        if hit and not a.get("fired"):
            a["fired"] = True
            fired.append((f"{a['symbol'].upper()}: {alert_text(a)}  "
                          f"(now {fmt_reading(kind, reading, q.currency)})", direction))
        elif not hit and a.get("fired"):
            a["fired"] = False
    return fired


# --------------------------------------------------------------- portfolio

def portfolio(holdings, quotes, usd_eur, currency):
    """Returns (rows, totals). Each row: symbol, qty, cost, price, value, pnl, pnl_pct, cur."""
    rows, tot_value, tot_cost = [], 0.0, 0.0
    for h in holdings:
        q = quotes.get((h["symbol"], h["type"]))
        cur = q.currency if q else currency
        cost = convert(float(h["cost"]), h.get("currency", "USD"), cur, usd_eur)
        qty = float(h["qty"])
        price = q.price if q else None
        value = qty * price if price is not None else None
        pnl = value - qty * cost if value is not None else None
        pnl_pct = (price / cost - 1) * 100 if price is not None and cost else None
        rows.append(dict(symbol=h["symbol"], qty=qty, cost=cost, price=price,
                         value=value, pnl=pnl, pnl_pct=pnl_pct, cur=cur))
        if value is not None and cur == currency:  # only total same-currency rows
            tot_value += value
            tot_cost += qty * cost
    pnl = tot_value - tot_cost
    return rows, dict(value=tot_value, cost=tot_cost, pnl=pnl,
                      pnl_pct=(pnl / tot_cost * 100) if tot_cost else 0.0)


def daily_summary(quotes):
    """Rows for the daily summary, best performer first."""
    rows = [q for q in quotes.values()]
    return sorted(rows, key=lambda q: q.change_pct if q.change_pct is not None else -1e9,
                  reverse=True)


# --------------------------------------------------------------- chart

def draw_chart(fig, sym, df, alerts, quote, usd_eur, currency):
    """Draw price (with 20/50-day averages and alert levels) and RSI onto a
    matplotlib Figure. Works for both the Tk window and saving to an image."""
    fig.clear()
    ax, ax_rsi = fig.subplots(2, 1, sharex=True, gridspec_kw={"height_ratios": [3, 1]})
    closes = df["close"].copy()
    if quote is not None:            # replace today's close with the live price
        closes.iloc[-1] = quote.price
    cur = quote.currency if quote else currency

    ax.plot(closes.index, closes, color="#2563eb", lw=1.6, label="Price")
    ax.plot(closes.index, closes.rolling(20).mean(), color="#f59e0b", lw=1, label="20-day avg")
    ax.plot(closes.index, closes.rolling(50).mean(), color="#8b5cf6", lw=1, label="50-day avg")

    for a in alerts:
        if a["symbol"] != sym or a["kind"] not in ("price_above", "price_below"):
            continue
        level = convert(float(a["value"]), a.get("currency", cur), cur, usd_eur)
        color = "#16a34a" if a["kind"] == "price_above" else "#dc2626"
        ax.axhline(level, color=color, ls="--", lw=1)
        ax.annotate(f'{ALERT_KINDS[a["kind"]]} {fmt_money(level, cur)}',
                    xy=(closes.index[0], level), fontsize=8, color=color,
                    va="bottom")

    ax.set_title(f"{sym.upper()}  {fmt_money(closes.iloc[-1], cur)}", loc="left",
                 fontsize=11, fontweight="bold")
    ax.legend(loc="upper left", fontsize=8, frameon=False)
    ax.grid(alpha=0.25)

    r = rsi(list(closes))
    r.iloc[:14] = float("nan")          # first 14 days are just warm-up
    ax_rsi.plot(closes.index, r.values, color="#0f766e", lw=1.2)
    ax_rsi.axhline(70, color="#dc2626", ls=":", lw=1)
    ax_rsi.axhline(30, color="#16a34a", ls=":", lw=1)
    ax_rsi.set_ylim(0, 100)
    ax_rsi.set_ylabel("RSI", fontsize=9)
    ax_rsi.grid(alpha=0.25)
    for a_ in (ax, ax_rsi):
        a_.tick_params(labelsize=8)
    fig.autofmt_xdate()
    fig.tight_layout()


# --------------------------------------------------------------- formatting

SYMBOLS = {"USD": "$", "EUR": "€"}


def fmt_money(x, cur="USD"):
    if x is None:
        return "—"
    digits = 2 if abs(x) >= 1 else 6
    s = f"{abs(x):,.{digits}f}"
    sign = "-" if x < 0 else ""
    return f"{sign}{SYMBOLS[cur]}{s}" if cur in SYMBOLS else f"{sign}{s} {cur}"


def fmt_pct(x):
    return "—" if x is None else f"{x:+.2f}%"


def fmt_big(x):
    if x is None:
        return "—"
    for unit, size in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(x) >= size:
            return f"{x / size:.2f}{unit}"
    return f"{x:.0f}"


def fmt_reading(kind, reading, cur):
    if reading is None:
        return "—"
    if kind in ("price_above", "price_below"):
        return fmt_money(reading, cur)
    if kind == "day_move":
        return fmt_pct(reading)
    if kind == "volume_spike":
        return f"{reading:.2f}×"
    return f"{reading:.1f}"


# --------------------------------------------------------------- storage

class Store:
    """Saves settings/watchlist/alerts/holdings to JSON and writes CSV logs."""

    def __init__(self, name="app_data"):
        self.path = BASE_DIR / f"{name}.json"
        self.price_log = BASE_DIR / f"{name}_prices.csv"
        self.alert_log = BASE_DIR / f"{name}_alerts.csv"
        self.is_new = not self.path.exists()
        if self.path.exists():
            with open(self.path, encoding="utf-8") as f:
                self.data = json.load(f)
            for k, v in DEFAULT_DATA.items():   # fill anything missing
                self.data.setdefault(k, json.loads(json.dumps(v)))
        else:
            self.data = json.loads(json.dumps(DEFAULT_DATA))
            self.save()

    def save(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2)

    @staticmethod
    def _append(path, header, rows):
        new = not path.exists()
        with open(path, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(header)
            w.writerows(rows)

    def log_prices(self, quotes):
        now = datetime.now().isoformat(timespec="seconds")
        self._append(self.price_log,
                     ["timestamp", "symbol", "type", "price", "currency", "change_pct"],
                     [[now, q.symbol, q.type, round(q.price, 6), q.currency,
                       None if q.change_pct is None else round(q.change_pct, 3)]
                      for q in quotes.values()])

    def log_alert(self, message):
        now = datetime.now().isoformat(timespec="seconds")
        self._append(self.alert_log, ["timestamp", "message"], [[now, message]])
        return now

    def recent_alerts(self, n=200):
        if not self.alert_log.exists():
            return []
        with open(self.alert_log, encoding="utf-8") as f:
            rows = list(csv.reader(f))[1:]
        return rows[-n:]

    def all_items(self):
        """Every (symbol, type) the app needs prices for."""
        d = self.data
        items = {(x["symbol"], x["type"]) for x in d["watchlist"] + d["alerts"] + d["holdings"]}
        return sorted(items)
