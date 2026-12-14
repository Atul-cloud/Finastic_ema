#!/usr/bin/env python3
"""
XAU/USD level scanner -> Telegram

Levels (built once from ONE 30-minute request, refreshed only when a period ends):
  * Previous 4H candle High/Low   (4H candles start 00:00 IST: 00,04,08,12,16,20 IST)
  * PDH / PDL                     (previous IST day, 00:00-24:00 IST)
  * Asian / London / New York session High/Low (last completed session)
        Asian 00:00-08:00 UTC (05:30-13:30 IST)   London 08:00-16:00 UTC (13:30-21:30 IST)
        New York 13:00-21:00 UTC (18:30-02:30 IST)

Alerts (checked on each CLOSED 5m candle, each level/event once):
  BREAK  : 5m candle CLOSES above a High / below a Low   (session levels, previous 4H levels)
  SWEEP  : 5m candle wicks past a level but CLOSES back inside (PDH/PDL, session, previous 4H)

Data: Twelve Data (1 request per 5m bar, ~300/day). If it fails or the quota is used, falls back to
Yahoo Finance (GC=F futures - price is a few $ above spot, so levels are rebuilt from Yahoo) and
returns to Twelve Data automatically.

Run:  python gold_level_scanner.py            |   python gold_level_scanner.py --test-alert
Needs: pip install pandas requests
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
from collections import deque
from dataclasses import dataclass

import pandas as pd
import requests

# --- CONFIGURATION PACKETS ---
TELEGRAM_TOKEN = "8794952355:AAEoZfhAomXe_Y18KmiLeKIb6RESOnfQ_uA"
TELEGRAM_CHAT_ID = "786053316"
TWELVEDATA_API_KEY = "3410684668ac4b138d3c2485ac3a9c3b"

SYMBOL = "XAU/USD"
YAHOO_SYMBOL = "GC=F"
DAILY_BUDGET = 780          # stay under 800 free requests / day
PER_MIN_LIMIT = 8
DELAY = 4                   # seconds to wait after a 5m bar closes
PD_BREAK_ALERT = False      # True = also alert PDH/PDL breaks (you asked for PDH/PDL sweeps only)
STATE_FILE = "scanner_state.json"
SESSIONS = {"Asian": (0, 8), "London": (8, 16), "New York": (13, 21)}     # UTC hours [start, end)
BOUNDS_MIN = sorted({(18 * 60 + 30 + 240 * k) % 1440 for k in range(6)} | {8 * 60, 16 * 60, 21 * 60})   # UTC minutes when a level can change

IST = pd.Timedelta(hours=5, minutes=30)
M5, M30 = pd.Timedelta(minutes=5), pd.Timedelta(minutes=30)
log = logging.getLogger("scanner")


def _now() -> pd.Timestamp:                      # naive UTC everywhere
    return pd.Timestamp.now(tz="UTC").tz_localize(None)


def ist(ts: pd.Timestamp, f="%d %b %H:%M") -> str:
    return (ts + IST).strftime(f)


# ───────────────────────── Telegram ─────────────────────────
def notify(text: str) -> bool:
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
                      data={"chat_id": TELEGRAM_CHAT_ID, "text": text[:4000]}, timeout=10).raise_for_status()
        log.info("Telegram sent")
        return True
    except Exception as e:                       # never log the URL: it holds the token
        log.error("Telegram failed: %s", type(e).__name__)
        return False


# ───────────────────────── data sources ─────────────────────────
class TD:
    MIN = {"5min": 5, "30min": 30}

    def __init__(self):
        self.day, self.used, self.recent = None, 0, deque()

    def _throttle(self):
        while True:
            now = _now()
            if self.day != now.date():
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

    def bars(self, interval, n=0, since=None):
        bmin = self.MIN[interval]
        self._throttle()
        if since is not None:                    # computed AFTER any throttle sleep -> no bar skipped
            n = int((_now() - since) / pd.Timedelta(minutes=bmin)) + 3
        j = requests.get("https://api.twelvedata.com/time_series", timeout=20, params=dict(
            symbol=SYMBOL, interval=interval, outputsize=int(min(max(n, 2), 5000)), timezone="UTC",
            order="asc", apikey=TWELVEDATA_API_KEY)).json()
        if j.get("status") == "error" or "values" not in j:
            raise RuntimeError(f"TwelveData: {j.get('message', j)}")
        df = pd.DataFrame(j["values"])
        df.index = pd.to_datetime(df["datetime"])
        df = df[["open", "high", "low", "close"]].astype(float).dropna()
        df = df[~df.index.duplicated(keep="last")].sort_index()
        return df[df.index + pd.Timedelta(minutes=bmin) <= _now()]          # closed bars only


class Yahoo:
    MAP = {"5min": ("5m", "5d", 5), "30min": ("30m", "30d", 30)}

    def bars(self, interval, n=0, since=None):
        iv, rng, bmin = self.MAP[interval]
        r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{YAHOO_SYMBOL}",
                         params=dict(interval=iv, range=rng), headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
        res = r.json()["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        df = pd.DataFrame({k: q[k] for k in ("open", "high", "low", "close")},
                          index=pd.to_datetime(res["timestamp"], unit="s")).dropna()
        df = df[~df.index.duplicated(keep="last")].sort_index()
        return df[df.index + pd.Timedelta(minutes=bmin) <= _now()]


TDN, YHN = "Twelve Data", "Yahoo GC=F"


class Feed:
    def __init__(self):
        self.td, self.yh, self.until, self.fails = TD(), Yahoo(), None, 0

    def get(self, interval, n=0, since=None):
        """returns (bars, source_name). Falls back to Yahoo for 30 min after failures / quota."""
        now = _now()
        if self.until is not None and now < self.until:
            return self.yh.bars(interval, n, since), YHN
        try:
            df = self.td.bars(interval, n, since)
            self.fails, self.until = 0, None
            return df, TDN
        except Exception as e:
            self.fails += 1
            m = str(e).lower()
            log.error("Twelve Data failed (%d): %s", self.fails, str(e)[:120])
            if self.fails >= 3 or any(w in m for w in ("credit", "budget", "limit", "quota")):
                self.until, self.fails = now + pd.Timedelta(minutes=30), 0
                return self.yh.bars(interval, n, since), YHN
            raise


# ───────────────────────── levels ─────────────────────────
@dataclass
class Level:
    key: str
    name: str      # e.g. "Asian High"
    info: str      # e.g. "13 Dec"
    side: str      # "H" / "L"
    price: float
    cat: str       # SESS / H4 / PD


def build_levels(df: pd.DataFrame, now: pd.Timestamp) -> list:
    out = []
    if df.empty:
        return out
    isti = (df.index + IST)
    # previous completed 4H candle (IST grid)
    g = df.groupby(isti.floor("4h")).agg(high=("high", "max"), low=("low", "min"))
    for start, r in g.iloc[::-1].iterrows():
        if start + pd.Timedelta(hours=4) - IST <= now:
            k, info = f"H4@{start:%Y%m%d%H%M}", f"{start:%H:%M}-{start + pd.Timedelta(hours=4):%H:%M} IST"
            out += [Level(k + "|H", "Prev 4H High", info, "H", r.high, "H4"), Level(k + "|L", "Prev 4H Low", info, "L", r.low, "H4")]
            break
    # previous completed IST day (needs >= 8h of data: skips the thin Saturday stub)
    g = df.groupby(isti.floor("1D")).agg(high=("high", "max"), low=("low", "min"), n=("high", "size"))
    for day, r in g.iloc[::-1].iterrows():
        if day + pd.Timedelta(days=1) - IST <= now and r.n >= 16:
            k, info = f"PD@{day:%Y%m%d}", f"{day:%d %b}"
            out += [Level(k + "|H", "PDH", info, "H", r.high, "PD"), Level(k + "|L", "PDL", info, "L", r.low, "PD")]
            break
    # last completed session of each type
    for sname, (h0, h1) in SESSIONS.items():
        for back in range(8):
            d = now.normalize() - pd.Timedelta(days=back)
            s, e = d + pd.Timedelta(hours=h0), d + pd.Timedelta(hours=h1)
            if e > now:
                continue
            seg = df[(df.index >= s) & (df.index < e)]
            if len(seg) >= 4:
                k, info = f"{sname}@{s:%Y%m%d%H}", f"{ist(s, '%d %b %H:%M')}-{ist(e, '%H:%M')} IST"
                out += [Level(k + "|H", f"{sname} High", info, "H", float(seg.high.max()), "SESS"),
                        Level(k + "|L", f"{sname} Low", info, "L", float(seg.low.min()), "SESS")]
                break
    return out


def scan(levels, st, o, h, l, c):
    """one closed 5m candle -> list of ('BREAK'|'SWEEP', Level). Updates `st` so each fires once."""
    ev = []
    for lv in levels:
        f = st.setdefault(lv.key, {"b": False, "s": False})
        if lv.side == "H":
            brk, swp = c > lv.price, (h > lv.price and c <= lv.price)
        else:
            brk, swp = c < lv.price, (l < lv.price and c >= lv.price)
        if brk and not f["b"] and (lv.cat != "PD" or PD_BREAK_ALERT):
            f["b"] = True
            ev.append(("BREAK", lv))
        if swp and not f["s"]:
            f["s"] = True
            ev.append(("SWEEP", lv))
    return ev


def premark(levels, st, o, h, l, c):
    """levels seen for the first time start 'already done' if the latest candle is already past them (no late alerts)."""
    for lv in levels:
        if lv.key not in st:
            scan([lv], st, o, h, l, c)


def boundary_passed(last_build, now):
    for day in pd.date_range(last_build.normalize(), now.normalize()):
        for m in BOUNDS_MIN:
            b = day + pd.Timedelta(minutes=m)
            if last_build < b and b + pd.Timedelta(seconds=DELAY) <= now:
                return b
    return None


# ───────────────────────── messages ─────────────────────────
def levels_text(levels) -> str:
    rows = []
    for nm in ("Prev 4H", "PD", "Asian", "London", "New York"):
        hi = next((x for x in levels if x.side == "H" and (x.name.startswith(nm) if nm != "PD" else x.name == "PDH")), None)
        lo = next((x for x in levels if x.side == "L" and (x.name.startswith(nm) if nm != "PD" else x.name == "PDL")), None)
        if hi and lo:
            rows.append(f"{'PDH/PDL' if nm == 'PD' else nm}  ({hi.info}):  H {hi.price:.2f}   L {lo.price:.2f}")
    return "\n".join(rows)


def alert_text(events, ts, o, h, l, c, src) -> str:
    L = [f"⚡ XAU/USD 5m   {ist(ts, '%H:%M')} → {ist(ts + M5, '%H:%M')} IST   ({src})"]
    for kind, lv in events:
        hi = lv.side == "H"
        if kind == "BREAK":
            L.append(f"{'🟢' if hi else '🔴'} BREAK {'ABOVE' if hi else 'BELOW'} — {lv.name} {lv.price:.2f} ({lv.info})")
            L.append(f"    5m closed {c:.2f}")
        else:
            L.append(f"🟣 SWEEP — {lv.name} {lv.price:.2f} ({lv.info})")
            L.append(f"    wick {(h if hi else l):.2f}, closed back inside {c:.2f}")
    L.append(f"O {o:.2f}  H {h:.2f}  L {l:.2f}  C {c:.2f}")
    return "\n".join(L)


# ───────────────────────── state ─────────────────────────
def load_state():
    try:
        return json.load(open(STATE_FILE))
    except Exception:
        return {}


def save_state(st):
    if len(st) > 600:
        for k in list(st)[: len(st) - 400]:
            st.pop(k)
    try:
        json.dump(st, open(STATE_FILE, "w"))
    except Exception as e:
        log.error("state save failed: %s", type(e).__name__)


# ───────────────────────── main loop ─────────────────────────
def make_levels(feed, src_want=None):
    df, src = feed.get("30min", 400)
    return build_levels(df, _now()), src, df


def run():
    feed, st = Feed(), load_state()
    c5, src = feed.get("5min", 6)
    levels, s30, df30 = make_levels(feed)
    if s30 != src:                                            # source flipped between the two calls
        c5, src = feed.get("5min", 6)
        levels, s30, df30 = make_levels(feed)
    if c5.empty or not levels:
        raise SystemExit("no data / levels from the data source")
    last, last_build = c5.index[-1], _now()
    b = c5.iloc[-1]
    premark(levels, st, b.open, b.high, b.low, b.close)
    save_state(st)
    notify(f"✅ XAU/USD level scanner STARTED  ({src})\nLast closed 5m: {ist(last + M5)} IST   close {b.close:.2f}\n"
           f"Watching:\n{levels_text(levels)}")
    log.info("running; last closed 5m bar %s UTC", last)

    retry = 5
    while True:
        try:
            now = _now()
            due = last + 2 * M5 + pd.Timedelta(seconds=DELAY)
            if now < due:
                time.sleep(min((due - now).total_seconds(), 60))
                continue
            c5, src_now = feed.get("5min", since=last)
            new = c5[c5.index > last]
            if new.empty:
                time.sleep(retry)
                retry = min(retry * 2, 600)
                continue
            retry = 5
            if src_now != src:                                # data source changed -> levels must come from the same source
                notify(f"⚠️ Data source switched: {src} → {src_now}. Levels rebuilt from {src_now}.")
                levels, s30, df30 = make_levels(feed)
                if s30 == src_now:
                    src, last_build = src_now, _now()
                    b = new.iloc[-1]
                    premark(levels, st, b.open, b.high, b.low, b.close)
                    last = new.index[-1]
                    save_state(st)
                continue
            for ts, o, h, l, c in zip(new.index, new.open, new.high, new.low, new.close):
                ev = scan(levels, st, o, h, l, c)
                last = ts
                if ev:
                    log.info("%d event(s) on candle %s", len(ev), ts)
                    notify(alert_text(ev, ts, o, h, l, c, src))
            save_state(st)
            bnd = boundary_passed(last_build, _now())
            if bnd is not None:                               # a 4H / day / session period just ended -> refresh levels
                df, s = feed.get("30min", 400)
                if s == src and (df.index[-1] + M30 >= bnd or _now() - bnd > pd.Timedelta(minutes=3)):
                    levels = build_levels(df, _now())
                    last_build = _now()
                    b = new.iloc[-1]
                    premark(levels, st, b.open, b.high, b.low, b.close)
                    save_state(st)
                    log.info("levels refreshed")
            log.info("5m %s close %.2f | %s | API today %d", last, new.close.iloc[-1], src, feed.td.used)
        except KeyboardInterrupt:
            return
        except Exception as e:
            log.error("loop error: %s: %s", type(e).__name__, str(e)[:200])
            time.sleep(30)


def main():
    ap = argparse.ArgumentParser(description="XAU/USD level break + liquidity sweep scanner")
    ap.add_argument("--test-alert", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    if a.test_alert:
        notify("✅ Test alert - Telegram connected (XAU/USD level scanner).")
        return
    run()


if __name__ == "__main__":
    main()
