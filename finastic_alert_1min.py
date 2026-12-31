#!/usr/bin/env python3
"""
Gold (XAU/USD) 1-minute  EMA 20 / EMA 50  cross + touch alerts  ->  Telegram + Discord

Alerts (all on CLOSED 1m bars):
  1. CROSS         EMA20 crosses EMA50 (same as TradingView ta.crossover / ta.crossunder).
  2. 1st TOUCH     first time price touches EMA20 (or EMA50) after that cross.
  3. 2nd TOUCH     second touch, only if price left the EMAs in between and there was NO opposite cross.
  Nothing more after the 2nd touch. A new (opposite) cross resets everything.

Touch rule:  after a BULLISH cross the bar's LOW reaches an EMA (pullback);
             after a BEARISH cross the bar's HIGH reaches an EMA (bounce).
             Bars that keep touching count as ONE touch; a new touch needs at least one bar clear of the EMAs.
             The cross bar itself is not checked.

Data: Twelve Data 1min XAU/USD, EMAs calculated locally. 1m needs ~1,380 requests/day but the free plan
allows 800, so when the daily budget (780) is used the script switches to Yahoo Finance (GC=F futures,
a few $ above spot - EMAs are rebuilt from Yahoo history, crosses/touches are unaffected by the constant
offset) and returns to Twelve Data after 00:00 UTC. You get a message at each switch.

Run:  python gold_1m_ema_alert.py            |   python gold_1m_ema_alert.py --test-alert
Needs: pip install pandas requests
"""
from __future__ import annotations

import argparse
import logging
import math
import time
from collections import deque

import pandas as pd
import requests

# --- CONFIGURATION PACKETS ---
DISCORD_WEBHOOK_URL = "https://discord.com/api/webhooks/1516498223944962058/UD6AFnaCF1RJFAn92AUVA9tIrc1j7jf3ZW3BrNK1vTcsA7VKmO64BLQ_IT-iebxQvaiy"
TELEGRAM_TOKEN = "8794952355:AAEoZfhAomXe_Y18KmiLeKIb6RESOnfQ_uA"
TELEGRAM_CHAT_ID = "786053316"
TWELVEDATA_API_KEY = "3410684668ac4b138d3c2485ac3a9c3b"

SYMBOL = "XAU/USD"
YAHOO_SYMBOL = "GC=F"
FAST, SLOW = 20, 50
MAX_TOUCHES = 2           # alert the 1st and 2nd touch after a cross
TF = 1                    # minutes
DAILY_BUDGET = 780        # Twelve Data free plan = 800 / day
PER_MIN_LIMIT = 8
WARMUP_BARS = 1500        # history replayed silently at start (1 request)
IST = pd.Timedelta(hours=5, minutes=30)
ONE = pd.Timedelta(minutes=TF)
log = logging.getLogger("gold1m")


def _now() -> pd.Timestamp:                          # naive UTC everywhere
    return pd.Timestamp.now(tz="UTC").tz_localize(None)


def fmt(ts: pd.Timestamp) -> str:
    return f"{ts:%Y-%m-%d %H:%M} UTC  ({(ts + IST):%H:%M} IST)"


# ───────────────────────── EMA (Pine ta.ema: seeded with the SMA) ─────────────────────────
class EMA:
    def __init__(self, n: int):
        self.n, self.alpha, self.cnt, self.sum, self.val = n, 2.0 / (n + 1), 0, 0.0, float("nan")

    def update(self, x: float) -> float:
        self.cnt += 1
        if self.cnt < self.n:
            self.sum += x
            self.val = float("nan")
        elif self.cnt == self.n:
            self.sum += x
            self.val = self.sum / self.n
        else:
            self.val = self.alpha * x + (1 - self.alpha) * self.val
        return self.val


# ───────────────────────── cross + touch state machine ─────────────────────────
class Watcher:
    def __init__(self):
        self.ef, self.es = EMA(FAST), EMA(SLOW)
        self.pf = self.ps = self.fast = self.slow = float("nan")
        self.watch = None          # 'BULL' / 'BEAR' while touches are still being tracked
        self.touches = 0
        self.in_touch = False
        self.since = 0             # bars since the cross

    def on_bar(self, high: float, low: float, close: float):
        """One CLOSED bar. Returns None, ('CROSS', dir) or ('TOUCH', n, dir, [EMA names])."""
        self.fast, self.slow = self.ef.update(close), self.es.update(close)
        ok = not any(math.isnan(v) for v in (self.pf, self.ps, self.fast, self.slow))
        sig = None
        if ok and self.fast > self.slow and self.pf <= self.ps:
            sig = "BULL"
        elif ok and self.fast < self.slow and self.pf >= self.ps:
            sig = "BEAR"
        self.pf, self.ps = self.fast, self.slow
        if sig:                                           # new cross: forget everything about the old one
            self.watch, self.touches, self.in_touch, self.since = sig, 0, False, 0
            return ("CROSS", sig)
        if self.watch is None:
            return None
        self.since += 1
        hit = []
        if self.watch == "BULL":                          # price above the EMAs -> pullback: LOW reaches the EMA
            if low <= self.fast: hit.append(f"EMA{FAST}")
            if low <= self.slow: hit.append(f"EMA{SLOW}")
        else:                                             # price below the EMAs -> bounce: HIGH reaches the EMA
            if high >= self.fast: hit.append(f"EMA{FAST}")
            if high >= self.slow: hit.append(f"EMA{SLOW}")
        touching = bool(hit)
        ev = None
        if touching and not self.in_touch:
            self.touches += 1
            ev = ("TOUCH", self.touches, self.watch, hit)
            if self.touches >= MAX_TOUCHES:
                self.watch = None                         # done until the next cross
        self.in_touch = touching
        return ev


# ───────────────────────── notifications ─────────────────────────
def notify(text: str):
    try:
        requests.post(DISCORD_WEBHOOK_URL, json={"content": text[:1990]}, timeout=10).raise_for_status()
        log.info("Discord sent")
    except Exception as e:                                # never log the URL: it holds the secret
        log.error("Discord failed: %s", type(e).__name__)
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                      data={"chat_id": TELEGRAM_CHAT_ID, "text": text[:4000]}, timeout=10).raise_for_status()
        log.info("Telegram sent")
    except Exception as e:
        log.error("Telegram failed: %s", type(e).__name__)


def message(ev, ts, bar, w: Watcher, src: str) -> str:
    when = f"Bar closed: {fmt(ts + ONE)}"
    emas = f"EMA{FAST}: {w.fast:.2f}   EMA{SLOW}: {w.slow:.2f}"
    if ev[0] == "CROSS":
        up = ev[1] == "BULL"
        return (f"{'🟢 GOLD BULLISH CROSS' if up else '🔴 GOLD BEARISH CROSS'}  ({TF}m)\n"
                f"EMA{FAST} crossed {'ABOVE' if up else 'BELOW'} EMA{SLOW}\n{when}\nClose: {bar[2]:.2f}\n{emas}\n({src})")
    _, n, d, hit = ev
    word = {1: "1ST", 2: "2ND"}.get(n, f"#{n}")
    ext = f"Low: {bar[1]:.2f}" if d == "BULL" else f"High: {bar[0]:.2f}"
    return (f"{'🟡' if n == 1 else '🟠'} GOLD {word} TOUCH AFTER {'BULLISH' if d == 'BULL' else 'BEARISH'} CROSS  ({TF}m)\n"
            f"Price touched {' and '.join(hit)}   (no opposite cross since)\n{when}\n"
            f"{ext}   Close: {bar[2]:.2f}\n{emas}\nBars since cross: {w.since}   ({src})")


# ───────────────────────── data sources ─────────────────────────
class TD:
    def __init__(self):
        self.day, self.used, self.recent = None, 0, deque()

    def _throttle(self):
        while True:
            now = _now()
            if self.day != now.date():                    # credits reset at 00:00 UTC
                self.day, self.used = now.date(), 0
            if self.used >= DAILY_BUDGET:
                raise RuntimeError("daily request budget used")
            while self.recent and (now - self.recent[0]).total_seconds() >= 60:
                self.recent.popleft()
            if len(self.recent) >= PER_MIN_LIMIT:
                time.sleep(max(1.0, 60 - (now - self.recent[0]).total_seconds() + 0.5))
                continue
            self.recent.append(now)
            self.used += 1
            return

    def bars(self, n=0, since=None):
        self._throttle()
        if since is not None:                             # computed AFTER any throttle sleep -> no bar skipped
            n = int((_now() - since) / ONE) + 3
        j = requests.get("https://api.twelvedata.com/time_series", timeout=20, params=dict(
            symbol=SYMBOL, interval="1min", outputsize=int(min(max(n, 2), 5000)), timezone="UTC",
            order="asc", apikey=TWELVEDATA_API_KEY)).json()
        if j.get("status") == "error" or "values" not in j:
            raise RuntimeError(f"TwelveData: {j.get('message', j)}")
        df = pd.DataFrame(j["values"])
        df.index = pd.to_datetime(df["datetime"])
        df = df[["open", "high", "low", "close"]].astype(float).dropna()
        df = df[~df.index.duplicated(keep="last")].sort_index()
        return df[df.index + ONE <= _now()]               # closed bars only


class Yahoo:
    def bars(self, n=0, since=None):
        r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{YAHOO_SYMBOL}",
                         params=dict(interval="1m", range="5d"), headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        res = r.json()["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        df = pd.DataFrame({k: q[k] for k in ("open", "high", "low", "close")},
                          index=pd.to_datetime(res["timestamp"], unit="s")).dropna()
        df = df[~df.index.duplicated(keep="last")].sort_index()
        df = df[df.index + ONE <= _now()]
        return df.iloc[-n:] if n else df


TDN, YHN = "Twelve Data", "Yahoo GC=F"


class Feed:
    def __init__(self):
        self.td, self.yh, self.until, self.fails = TD(), Yahoo(), None, 0

    def get(self, n=0, since=None):
        """(bars, source). Yahoo takes over when the TD budget is used up (until 00:00 UTC) or TD keeps failing."""
        now = _now()
        if self.until is not None and now < self.until:
            return self.yh.bars(n, since), YHN
        try:
            df = self.td.bars(n, since)
            self.fails, self.until = 0, None
            return df, TDN
        except Exception as e:
            m = str(e).lower()
            self.fails += 1
            log.error("Twelve Data: %s", str(e)[:120])
            if "budget" in m:
                self.until, self.fails = pd.Timestamp(now.date()) + pd.Timedelta(days=1, seconds=10), 0
            elif self.fails >= 3 or any(w in m for w in ("credit", "limit", "quota")):
                self.until, self.fails = now + pd.Timedelta(minutes=30), 0
            else:
                raise
            return self.yh.bars(n, since), YHN


# ───────────────────────── main loop ─────────────────────────
def pos_text(w: Watcher) -> str:
    if w.watch is None:
        return "no touch pending"
    return f"after {'BULLISH' if w.watch == 'BULL' else 'BEARISH'} cross: {w.touches}/{MAX_TOUCHES} touches done"


def process(w, df, src, alert=True):
    last = None
    for ts, o, h, l, c in zip(df.index, df.open, df.high, df.low, df.close):
        ev = w.on_bar(h, l, c)
        last = ts
        if ev and alert:
            log.info("%s at %s", ev[:3] if ev[0] == "TOUCH" else ev, ts)
            notify(message(ev, ts, (h, l, c), w, src))
    return last


def run(delay: int):
    feed = Feed()
    df, src = feed.get(n=WARMUP_BARS)
    if len(df) < SLOW + 5:
        raise SystemExit("not enough history from the data source")
    w = Watcher()
    last = process(w, df, src, alert=False)                        # silent replay: rebuilds EMAs AND touch state
    state = f"EMA{FAST} is ABOVE EMA{SLOW} (bullish)" if w.fast > w.slow else f"EMA{FAST} is BELOW EMA{SLOW} (bearish)"
    notify(f"✅ Gold EMA {FAST}/{SLOW} cross + touch alert STARTED  ({TF}m)\nLast closed bar: {fmt(last + ONE)}\n"
           f"Close: {df.close.iloc[-1]:.2f}\nEMA{FAST}: {w.fast:.2f}   EMA{SLOW}: {w.slow:.2f}\nNow: {state}\n"
           f"Touch tracking: {pos_text(w)}\nAlerts: every cross, then 1st and 2nd touch (if no opposite cross).  Source: {src}")
    log.info("running. last closed bar %s UTC (%s)", last, src)

    retry = 3
    while True:
        try:
            now = _now()
            due = last + 2 * ONE + pd.Timedelta(seconds=delay)     # close of the next bar + delay
            if now < due:
                time.sleep(min((due - now).total_seconds(), 30))
                continue
            df, s = feed.get(since=last)
            if s != src:                                           # source switched: rebuild EMAs from the new source
                hist, s2 = feed.get(n=WARMUP_BARS)
                if s2 != s:
                    continue
                notify(f"⚠️ Data source switched: {src} → {s2}. EMAs rebuilt from {s2} history.")
                w = Watcher()
                process(w, hist[hist.index <= last], s2, alert=False)
                live = hist[hist.index > last]
                src = s2
                if not live.empty:
                    last = process(w, live, src)
                continue
            new = df[df.index > last]
            if new.empty:                                          # data lag / market closed
                time.sleep(retry)
                retry = min(retry * 2, 600)
                continue
            retry = 3
            last = process(w, new, src)
            log.info("bar %s | close %.2f | EMA%d %.2f EMA%d %.2f | %s | %s | TD API today %d", last,
                     new.close.iloc[-1], FAST, w.fast, SLOW, w.slow, src, pos_text(w), feed.td.used)
        except KeyboardInterrupt:
            log.info("Stopped.")
            return
        except Exception as e:
            log.error("loop error: %s: %s", type(e).__name__, str(e)[:200])
            time.sleep(20)


def main():
    ap = argparse.ArgumentParser(description="Gold 1m EMA 20/50 cross + touch alerts")
    ap.add_argument("--delay", type=int, default=3, help="seconds to wait after a bar closes before fetching")
    ap.add_argument("--test-alert", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    if a.test_alert:
        notify("✅ Test alert - Discord and Telegram are connected (gold 1m EMA cross + touch).")
        return
    run(a.delay)


if __name__ == "__main__":
    main()
