"""Fetch end-of-day US market data and save it as JSON.

Runs on GitHub Actions after the US close. The Daily Market Summary scheduled
task in Claude reads data/latest.json, so every number in the report comes
from here instead of from web pages.

Output: data/latest.json and data/YYYY-MM-DD.json (keyed by session date).

Sources
  * Indices and the top-10 large caps: Yahoo Finance daily bars via yfinance
    (regular-session close; % change computed from the previous close)
  * Treasury yields 2y/5y/10y/30y: U.S. Treasury daily par yield curve CSV
  * Day gainers: Yahoo Finance predefined "day_gainers" screener
  * USD economic calendar (actual / forecast / previous): Forex Factory feed

Each section fails on its own: a broken source leaves nulls plus an entry in
"errors", and the rest of the file is still written.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import requests
import yfinance as yf

log = logging.getLogger("feed")

OUT_DIR = Path(__file__).resolve().parent / "data"
UA = "Mozilla/5.0 (X11; Linux x86_64) market-data-feed/1.0"
TIMEOUT = 25

INDICES = {
    "^GSPC": "S&P 500",
    "^DJI": "Dow Jones Industrial Average",
    "^IXIC": "Nasdaq Composite",
    "^RUT": "Russell 2000",
}

TOP10 = [
    ("NVDA", "Nvidia"),
    ("GOOG", "Alphabet"),
    ("AAPL", "Apple"),
    ("MSFT", "Microsoft"),
    ("SPCX", "SPCX"),
    ("AMZN", "Amazon"),
    ("META", "Meta Platforms"),
    ("TSLA", "Tesla"),
    ("AVGO", "Broadcom"),
    ("MU", "Micron Technology"),
]

# Day gainers: skip penny stocks and micro caps so the list is worth reading.
MOVERS_FETCH = 50
MOVERS_KEEP = 10
MOVERS_MIN_PRICE = 5.0
MOVERS_MIN_MCAP = 2_000_000_000

CAL_URLS = [
    "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
]

errors: list[str] = []


def _err(msg: str) -> None:
    log.warning(msg)
    errors.append(msg)


# --------------------------------------------------------------------- prices

def quote(ticker: str) -> dict:
    """Last two regular-session daily closes for one ticker."""
    empty = {"close": None, "prev_close": None, "change": None,
             "change_pct": None, "close_date": None, "prev_date": None}
    try:
        hist = yf.Ticker(ticker).history(period="10d", interval="1d",
                                         auto_adjust=False)
        closes = hist["Close"].dropna() if hist is not None and len(hist) else None
        if closes is None or len(closes) < 2:
            _err(f"{ticker}: fewer than 2 daily closes returned")
            return empty
        last, prev = float(closes.iloc[-1]), float(closes.iloc[-2])
        return {
            "close": round(last, 4),
            "prev_close": round(prev, 4),
            "change": round(last - prev, 4),
            "change_pct": round((last - prev) / prev * 100.0, 2) if prev else None,
            "close_date": closes.index[-1].date().isoformat(),
            "prev_date": closes.index[-2].date().isoformat(),
        }
    except Exception as e:  # noqa: BLE001
        _err(f"{ticker}: yfinance error {e}")
        return empty


def fetch_indices() -> list[dict]:
    return [{"ticker": tk, "name": name, **quote(tk)} for tk, name in INDICES.items()]


def fetch_top10() -> list[dict]:
    return [{"ticker": tk, "name": name, **quote(tk)} for tk, name in TOP10]


# --------------------------------------------------------------------- yields

def fetch_yields() -> dict:
    want = {"2 Yr": "2y", "5 Yr": "5y", "10 Yr": "10y", "30 Yr": "30y"}
    out = {v: {"yield": None, "prev_yield": None, "change_bp": None,
               "close_date": None} for v in want.values()}
    rows = []
    year = date.today().year
    for y in (year, year - 1):
        url = ("https://home.treasury.gov/resource-center/data-chart-center/"
               f"interest-rates/daily-treasury-rates.csv/{y}/all"
               f"?type=daily_treasury_yield_curve&field_tdr_date_value={y}"
               "&page&_format=csv")
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT)
            r.raise_for_status()
            rows.extend(csv.DictReader(io.StringIO(r.text)))
        except Exception as e:  # noqa: BLE001
            _err(f"Treasury CSV {y}: {e}")
        if len(rows) >= 2:
            break
    if len(rows) < 2:
        _err("Treasury: fewer than 2 rows, yields left empty")
        return out

    def _d(row):
        try:
            return datetime.strptime(row.get("Date", ""), "%m/%d/%Y")
        except ValueError:
            return datetime.min

    rows.sort(key=_d)
    last, prev = rows[-1], rows[-2]
    cdate = _d(last).date().isoformat()
    for col, label in want.items():
        try:
            now, before = float(last[col]), float(prev[col])
        except (KeyError, TypeError, ValueError):
            _err(f"Treasury: missing {col}")
            continue
        out[label] = {"yield": now, "prev_yield": before,
                      "change_bp": round((now - before) * 100, 1),
                      "close_date": cdate}
    return out


# --------------------------------------------------------------------- movers

def _raw(v):
    return v.get("raw") if isinstance(v, dict) else v


def _movers_from_quotes(quotes: list[dict]) -> list[dict]:
    out = []
    for q in quotes:
        sym = q.get("symbol")
        price = _raw(q.get("regularMarketPrice"))
        pct = _raw(q.get("regularMarketChangePercent"))
        mcap = _raw(q.get("marketCap"))
        if not sym or price is None or pct is None:
            continue
        if price < MOVERS_MIN_PRICE or (mcap is not None and mcap < MOVERS_MIN_MCAP):
            continue
        out.append({
            "ticker": sym,
            "name": q.get("shortName") or q.get("longName") or sym,
            "close": round(float(price), 4),
            "change_pct": round(float(pct), 2),
            "market_cap": mcap,
        })
    out.sort(key=lambda m: -m["change_pct"])
    return out[:MOVERS_KEEP]


def fetch_movers() -> list[dict]:
    # yfinance's own screener handles Yahoo's cookie/crumb.
    try:
        res = yf.screen("day_gainers", count=MOVERS_FETCH)
        movers = _movers_from_quotes(res.get("quotes", []))
        if movers:
            return movers
    except Exception as e:  # noqa: BLE001
        log.info("yf.screen failed (%s); trying the public endpoint", e)
    try:
        r = requests.get(
            "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved",
            params={"scrIds": "day_gainers", "count": MOVERS_FETCH,
                    "formatted": "true", "region": "US", "lang": "en-US"},
            headers={"User-Agent": UA}, timeout=TIMEOUT)
        r.raise_for_status()
        return _movers_from_quotes(r.json()["finance"]["result"][0]["quotes"])
    except Exception as e:  # noqa: BLE001
        _err(f"Day gainers: {e}")
        return []


# ------------------------------------------------------------------- calendar

def fetch_calendar() -> list[dict]:
    out = []
    for url in CAL_URLS:
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT)
            r.raise_for_status()
            events = r.json()
        except Exception as e:  # noqa: BLE001
            _err(f"Economic calendar: {e}")
            continue
        for ev in events:
            if (ev.get("country") or "").upper() != "USD":
                continue
            if (ev.get("impact") or "").title() not in ("High", "Medium"):
                continue
            out.append({
                "title": ev.get("title", ""),
                "datetime": ev.get("date", ""),
                "impact": ev.get("impact", ""),
                "actual": ev.get("actual") or None,
                "forecast": ev.get("forecast") or None,
                "previous": ev.get("previous") or None,
            })
    out.sort(key=lambda e: e["datetime"])
    return out


# ----------------------------------------------------------------------- main

def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    indices = fetch_indices()
    top10 = fetch_top10()
    yields = fetch_yields()
    movers = fetch_movers()
    calendar = fetch_calendar()

    spx = next((i for i in indices if i["ticker"] == "^GSPC"), {})
    session = spx.get("close_date")
    if not session:
        _err("S&P 500 close date missing; nothing reliable to publish")
        return 1

    # Flag anything whose last close isn't the same session as the S&P 500.
    for row in indices + top10:
        row["stale"] = bool(row.get("close_date") and row["close_date"] != session)
        if row["stale"]:
            _err(f"{row['ticker']}: last close {row['close_date']} != session {session}")
    for tenor, y in yields.items():
        if y.get("close_date") and y["close_date"] != session:
            _err(f"Treasury {tenor}: curve date {y['close_date']} != session {session}")

    data = {
        "session_date": session,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "sources": {
            "prices": "Yahoo Finance daily bars via yfinance (regular-session close)",
            "yields": "U.S. Treasury daily par yield curve CSV",
            "movers": "Yahoo Finance day_gainers screener, price >= $5, mkt cap >= $2bn",
            "calendar": "Forex Factory weekly calendar, USD high/medium impact",
        },
        "indices": indices,
        "top10": top10,
        "yields": yields,
        "movers": movers,
        "calendar": calendar,
        "errors": errors,
    }
    OUT_DIR.mkdir(exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False)
    (OUT_DIR / "latest.json").write_text(text, encoding="utf-8")
    (OUT_DIR / f"{session}.json").write_text(text, encoding="utf-8")
    log.info("Wrote session %s with %d error(s)", session, len(errors))
    return 0


if __name__ == "__main__":
    sys.exit(main())
