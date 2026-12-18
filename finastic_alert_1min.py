#!/usr/bin/env python3
"""
EMA Slope & Widening (Early Trigger)  -  Python port of slopeema.txt (Pine v5)  ->  Telegram + Discord

Same maths as the Pine indicator (defaults identical):
  EMA 9 / EMA 21 (ta.ema), ATR 50 (ta.atr = RMA of true range), slope lookback 2 bars,
  angle = atan((EMA - EMA[2]) / ATR) in degrees, fast angle >= 22, slow angle >= 8,
  spread >= 0.15 ATR, spread widening vs previous bar, 1 confirmation bar.
  "Highlighted" on TradingView = strongUp / strongDown turns true  ->  you get ONE alert at that moment
  (no repeat while it stays active; a new alert only after it ended or flipped direction).

Timeframe 3m (built from Twelve Data 1m bars; EMAs/ATR calculated locally).
  default            : checks every CLOSED 3m bar (matches TradingView after the bar closes)
  --early K          : also K checks inside the forming bar (like TradingView's live highlight).
                       Early alerts can disappear before the bar closes (same as on TradingView).
                       Each check costs 1 API request: free plan = 800/day, 3m bar close alone = ~460/day.

Run:  python ema_slope_alert.py            |  python ema_slope_alert.py --early 1  |  --test-alert
Needs: pip install pandas requests
"""
from __future__ import annotations

import argparse
import copy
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
TF = 3                                  # minutes (built from 1m)
# --- Pine inputs (defaults identical to the indicator) ---
FAST_LEN, SLOW_LEN = 9, 21
SLOPE_LEN = 2
ATR_LEN = 50
MIN_ANGLE = 22.0
MIN_SLOW_ANGLE = 8.0
MIN_SPREAD = 0.15
REQ_WIDENING = True
CONFIRM_BARS = 1

DAILY_BUDGET = 780
PER_MIN_LIMIT = 8
WARMUP_BARS = 1500
IST = pd.Timedelta(hours=5, minutes=30)
NAN = float("nan")
log = logging.getLogger("slope")


def _now() -> pd.Timestamp:             # naive UTC
    return pd.Timestamp.now(tz="UTC").tz_localize(None)


def ist(ts, f="%H:%M") -> str:
    return (ts + IST).strftime(f)


# ───────────────────────── Pine ta.ema / ta.rma (both seeded with the SMA) ─────────────────────────
class MA:
    def __init__(self, n, alpha):
        self.n, self.alpha, self.cnt, self.sum, self.val = n, alpha, 0, 0.0, NAN

    def update(self, x):
        self.cnt += 1
        if self.cnt < self.n:
            self.sum += x
            self.val = NAN
        elif self.cnt == self.n:
            self.sum += x
            self.val = self.sum / self.n
        else:
            self.val = self.alpha * x + (1 - self.alpha) * self.val
        return self.val


class Slope:
    """One call to step() == one Pine bar. NaN behaves like Pine's na (comparisons are false)."""

    def __init__(self):
        self.ef, self.es = MA(FAST_LEN, 2.0 / (FAST_LEN + 1)), MA(SLOW_LEN, 2.0 / (SLOW_LEN + 1))
        self.atr = MA(ATR_LEN, 1.0 / ATR_LEN)
        self.pc = None
        self.fh, self.sh = deque(maxlen=SLOPE_LEN + 1), deque(maxlen=SLOPE_LEN + 1)
        self.prev_spread = NAN
        self.up = self.down = 0

    def step(self, h, l, c):
        tr = h - l if self.pc is None else max(h - l, abs(h - self.pc), abs(l - self.pc))     # ta.tr(true)
        self.pc = c
        atr = self.atr.update(tr)                                   # ta.atr(50)
        f, s = self.ef.update(c), self.es.update(c)
        self.fh.append(f)
        self.sh.append(s)
        fprev = self.fh[0] if len(self.fh) == SLOPE_LEN + 1 else NAN
        sprev = self.sh[0] if len(self.sh) == SLOPE_LEN + 1 else NAN
        pos = atr > 0                                               # NaN -> False -> 0.0 (as Pine)
        fang = math.degrees(math.atan(((f - fprev) / atr) if pos else 0.0))
        sang = math.degrees(math.atan(((s - sprev) / atr) if pos else 0.0))
        spread = abs(f - s)
        sprat = (spread / atr) if pos else 0.0
        widening = spread > self.prev_spread
        self.prev_spread = spread
        raw_up = f > s and sang >= MIN_SLOW_ANGLE and fang >= MIN_ANGLE and sprat >= MIN_SPREAD and (not REQ_WIDENING or widening)
        raw_dn = f < s and sang <= -MIN_SLOW_ANGLE and fang <= -MIN_ANGLE and sprat >= MIN_SPREAD and (not REQ_WIDENING or widening)
        self.up = self.up + 1 if raw_up else 0
        self.down = self.down + 1 if raw_dn else 0
        return dict(fast=f, slow=s, atr=atr, fang=fang, sang=sang, sprat=sprat, close=c,
                    strong_up=self.up >= CONFIRM_BARS, strong_dn=self.down >= CONFIRM_BARS)


class Watcher:
    """Turns the highlight state into ONE alert per activation."""

    def __init__(self):
        self.ind, self.active = Slope(), None

    def evaluate(self, bar, commit=True):
        ind = self.ind if commit else copy.deepcopy(self.ind)       # early check never changes real state
        r = ind.step(*bar)
        d = "UP" if r["strong_up"] else "DOWN" if r["strong_dn"] else None
        fire = d if (d is not None and d != self.active) else None
        if commit:
            self.active = d
        elif fire:
            self.active = d                                         # remember: early alert already sent
        return fire, r


# ───────────────────────── notifications ─────────────────────────
def notify(text):
    try:
        requests.post(DISCORD_WEBHOOK_URL, json={"content": text[:1990]}, timeout=10).raise_for_status()
        log.info("Discord sent")
    except Exception as e:
        log.error("Discord failed: %s", type(e).__name__)
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                      data={"chat_id": TELEGRAM_CHAT_ID, "text": text[:4000]}, timeout=10).raise_for_status()
        log.info("Telegram sent")
    except Exception as e:
        log.error("Telegram failed: %s", type(e).__name__)


def fire_alert(direction, r, bucket, early):
    up = direction == "UP"
    when = (f"Bar still FORMING (closes {ist(bucket + pd.Timedelta(minutes=TF))} IST)  - early alert, can disappear"
            if early else f"Bar closed {ist(bucket + pd.Timedelta(minutes=TF))} IST ({(bucket + pd.Timedelta(minutes=TF)):%H:%M} UTC)")
    notify(f"{'🟢' if up else '🔴'} GOLD EMA SLOPE ACTIVE - WIDENING {direction}  ({TF}m)\n"
           f"EMA{FAST_LEN} angle: {r['fang']:.1f}°   EMA{SLOW_LEN} angle: {r['sang']:.1f}°\n"
           f"Spread: {r['sprat']:.2f} ATR   (min {MIN_SPREAD})\n"
           f"Price {r['close']:.2f}   EMA{FAST_LEN} {r['fast']:.2f}   EMA{SLOW_LEN} {r['slow']:.2f}\n{when}")


# ───────────────────────── Twelve Data ─────────────────────────
class TD:
    def __init__(self):
        self.day, self.used, self.early_used, self.recent = None, 0, 0, deque()

    def _throttle(self):
        while True:
            now = _now()
            if self.day != now.date():
                self.day, self.used, self.early_used = now.date(), 0, 0
            if self.used >= DAILY_BUDGET:
                wait = (pd.Timestamp(now.date()) + pd.Timedelta(days=1) - now).total_seconds() + 5
                log.warning("Daily request budget used - sleeping until 00:00 UTC (%.0f min)", wait / 60)
                time.sleep(min(wait, 600))
                continue
            while self.recent and (now - self.recent[0]).total_seconds() >= 60:
                self.recent.popleft()
            if len(self.recent) >= PER_MIN_LIMIT:
                time.sleep(max(1.0, 60 - (now - self.recent[0]).total_seconds() + 0.5))
                continue
            self.recent.append(now)
            self.used += 1
            return

    def _raw(self, n=0, since=None):
        """1m bars incl. the forming one. n is computed AFTER any throttle sleep (no bar can be skipped)."""
        self._throttle()
        if since is not None:
            n = int((_now() - since) / pd.Timedelta(minutes=1)) + 3
        j = requests.get("https://api.twelvedata.com/time_series", timeout=20, params=dict(
            symbol=SYMBOL, interval="1min", outputsize=int(min(max(n, 2), 5000)), timezone="UTC",
            order="asc", apikey=TWELVEDATA_API_KEY)).json()
        if j.get("status") == "error" or "values" not in j:
            raise RuntimeError(f"TwelveData: {j.get('message', j)}")
        df = pd.DataFrame(j["values"])
        df.index = pd.to_datetime(df["datetime"])
        df = df[["open", "high", "low", "close"]].astype(float).dropna()
        return df[~df.index.duplicated(keep="last")].sort_index()

    def bars(self, n=0, since=None):
        """closed 3m bars (built locally from closed 1m bars)."""
        k = TF
        df = self._raw(n * k + k, None if since is None else since)
        df = df[df.index + pd.Timedelta(minutes=1) <= _now()]
        if df.empty:
            return df
        last_close = df.index[-1] + pd.Timedelta(minutes=1)
        out = df.resample(f"{TF}min", origin="epoch").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
        return out[out.index + pd.Timedelta(minutes=TF) <= last_close]

    def early_ok(self):
        """early checks only spend SPARE budget (closed-bar checks are always funded), paced over the UTC day."""
        now = _now()
        if self.day != now.date():
            return True
        frac = (now - pd.Timestamp(now.date())).total_seconds() / 86400
        spare = DAILY_BUDGET - int(1440 / TF) - 10
        return self.early_used < spare * frac + 1 and self.used < DAILY_BUDGET - 5

    def forming(self, bucket):
        """provisional OHLC of the forming 3m bar (what TradingView shows live)."""
        raw = self._raw(n=TF + 3)
        self.early_used += 1
        seg = raw[raw.index >= bucket]
        if seg.empty:
            return None
        return float(seg.high.max()), float(seg.low.min()), float(seg.close.iloc[-1])


# ───────────────────────── main loop ─────────────────────────
def run(early, delay):
    tfd = pd.Timedelta(minutes=TF)
    td, w = TD(), Watcher()
    per_day = int(460 * (1 + early))
    log.info("3m, %d early check(s)/bar -> would need ~%d requests/day%s", early, per_day,
             f"; free plan = {DAILY_BUDGET}: bar-close checks always run, early checks use only the spare ~{DAILY_BUDGET - 480} requests/day"
             if per_day > DAILY_BUDGET else "")
    n = min(WARMUP_BARS, 5000 // TF - 2)
    df = td.bars(n)
    if len(df) < ATR_LEN + 5:
        raise SystemExit("not enough history from Twelve Data")
    for h, l, c in zip(df.high, df.low, df.close):
        _, r = w.evaluate((h, l, c))                                # warm-up: silent
    last = df.index[-1]
    state = {"UP": "WIDENING UP (already active - next alert on the next activation)",
             "DOWN": "WIDENING DOWN (already active - next alert on the next activation)", None: "FLAT / CHOP"}[w.active]
    notify(f"✅ Gold EMA slope alert STARTED  ({TF}m)\nLast closed bar: {ist(last + tfd)} IST\nClose {r['close']:.2f}\n"
           f"EMA{FAST_LEN} angle {r['fang']:.1f}°   EMA{SLOW_LEN} angle {r['sang']:.1f}°   spread {r['sprat']:.2f} ATR\n"
           f"Now: {state}\nRules: fast ≥ {MIN_ANGLE:g}°, slow ≥ {MIN_SLOW_ANGLE:g}°, spread ≥ {MIN_SPREAD} ATR, widening, "
           f"{CONFIRM_BARS} bar(s){'  |  early checks: ' + str(early) if early else ''}")
    log.info("running; last closed bar %s UTC", last)

    done, retry = set(), 5
    while True:
        try:
            now = _now()
            bucket = last + tfd
            close_at = bucket + tfd + pd.Timedelta(seconds=delay)
            checks = [bucket + tfd * i / (early + 1) + pd.Timedelta(seconds=delay) for i in range(1, early + 1)]
            pend = [t for t in checks if t not in done]
            nxt = min(pend + [close_at])
            if now < nxt:
                time.sleep(min((nxt - now).total_seconds(), 60))
                continue
            if nxt != close_at:                                     # ---- early check inside the forming bar
                done.add(nxt)
                fb = td.forming(bucket) if td.early_ok() else None          # over spare budget -> skip, never pause
                if fb is None and not td.early_ok():
                    log.debug("early check skipped (budget pacing)")
                if fb:
                    fire, r = w.evaluate(fb, commit=False)
                    if fire:
                        log.info("EARLY %s at %s", fire, bucket)
                        fire_alert(fire, r, bucket, early=True)
                continue
            df = td.bars(since=last)                                # ---- closed bar(s)
            new = df[df.index > last]
            if new.empty:
                time.sleep(retry)
                retry = min(retry * 2, 600)
                continue
            retry = 5
            for ts, h, l, c in zip(new.index, new.high, new.low, new.close):
                fire, r = w.evaluate((h, l, c))
                last = ts
                if fire:
                    log.info("%s at %s", fire, ts)
                    fire_alert(fire, r, ts, early=False)
            done.clear()
            log.info("bar %s close %.2f | EMA%d %.1f° EMA%d %.1f° spread %.2f ATR | %s | API today %d", last, r["close"],
                     FAST_LEN, r["fang"], SLOW_LEN, r["sang"], r["sprat"], w.active or "flat/chop", td.used)
        except KeyboardInterrupt:
            return
        except Exception as e:
            log.error("loop error: %s: %s", type(e).__name__, str(e)[:200])
            time.sleep(30)


def main():
    ap = argparse.ArgumentParser(description="EMA slope & widening alerts (3m)")
    ap.add_argument("--early", type=int, default=0, choices=[0, 1, 2, 3], help="extra checks inside the forming bar")
    ap.add_argument("--delay", type=int, default=3)
    ap.add_argument("--test-alert", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    if a.test_alert:
        notify("✅ Test alert - Telegram and Discord connected (EMA slope alert).")
        return
    run(a.early, a.delay)


if __name__ == "__main__":
    main()
