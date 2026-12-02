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
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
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
        # Explicit start/end: the period="10d" form sometimes drops the
        # latest daily bar for stocks once after-hours trading has ended.
        start = (date.today() - timedelta(days=14)).isoformat()
        end = (date.today() + timedelta(days=1)).isoformat()
        hist = yf.Ticker(ticker).history(start=start, end=end, interval="1d",
                                         auto_adjust=False, prepost=False)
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


def quote_from_meta(ticker: str, session: str) -> dict | None:
    """Close for `session` from Yahoo's regular-market quote metadata.

    Used when the daily bars stop one day short (Yahoo drops the current
    day's stock bar after the after-hours session ends). regularMarketPrice
    is the official regular-session close once the market has shut, and the
    last daily bar is then the previous session's close.
    """
    try:
        t = yf.Ticker(ticker)
        start = (date.today() - timedelta(days=14)).isoformat()
        end = (date.today() + timedelta(days=1)).isoformat()
        hist = t.history(start=start, end=end, interval="1d",
                         auto_adjust=False, prepost=False)
        meta = t.get_history_metadata() or {}
        price = meta.get("regularMarketPrice")
        ts = meta.get("regularMarketTime")
        if price is None or ts is None or hist is None or not len(hist):
            log.info("%s: metadata incomplete (price=%s, time=%s)", ticker, price, ts)
            return None
        tz = meta.get("exchangeTimezoneName") or "America/New_York"
        from zoneinfo import ZoneInfo
        if hasattr(ts, "to_pydatetime"):          # pandas Timestamp
            ts_dt = ts.to_pydatetime()
            ts_dt = ts_dt.astimezone(ZoneInfo(tz)) if ts_dt.tzinfo else ts_dt
        else:                                       # epoch seconds
            ts_dt = datetime.fromtimestamp(int(ts), ZoneInfo(tz))
        mkt_date = ts_dt.date().isoformat()
        if mkt_date != session:
            log.info("%s: metadata says %s @ %s, not session %s",
                     ticker, price, mkt_date, session)
            return None
        closes = hist["Close"].dropna()
        prev_date = closes.index[-1].date().isoformat()
        if prev_date >= session:
            return None
        prev = float(closes.iloc[-1])
        last = float(price)
        return {
            "close": round(last, 4),
            "prev_close": round(prev, 4),
            "change": round(last - prev, 4),
            "change_pct": round((last - prev) / prev * 100.0, 2) if prev else None,
            "close_date": session,
            "prev_date": prev_date,
            "via": "regularMarketPrice",
        }
    except Exception as e:  # noqa: BLE001
        log.info("%s: metadata fallback failed: %s", ticker, e)
        return None


def fetch_indices() -> list[dict]:
    return [{"ticker": tk, "name": name, **quote(tk)} for tk, name in INDICES.items()]


def fetch_top10() -> list[dict]:
    return [{"ticker": tk, "name": name, **quote(tk)} for tk, name in TOP10]


# --------------------------------------------------------------------- yields

TREASURY_BASE = ("https://home.treasury.gov/resource-center/data-chart-center/"
                 "interest-rates")
# Yahoo yield indices, quoted in percent. No 2y index exists on Yahoo.
YAHOO_YIELDS = {"5y": "^FVX", "10y": "^TNX", "30y": "^TYX"}


def _months_back(n: int) -> list[str]:
    d = date.today().replace(day=1)
    out = []
    for _ in range(n):
        out.append(f"{d.year}{d.month:02d}")
        d = (d.replace(day=1) - timedelta(days=1)).replace(day=1)
    return out


def _treasury_rows() -> list[dict]:
    """Daily par yield curve rows, trying the Treasury's current URL forms.

    Each row: {"date": date, "2y": float, "5y": ..., "10y": ..., "30y": ...}.
    """
    cols = {"2 Yr": "2y", "5 Yr": "5y", "10 Yr": "10y", "30 Yr": "30y"}
    rows: list[dict] = []

    def add_csv(text: str) -> None:
        for raw in csv.DictReader(io.StringIO(text)):
            try:
                d = datetime.strptime(raw.get("Date", ""), "%m/%d/%Y").date()
                rows.append({"date": d, **{v: float(raw[k]) for k, v in cols.items()}})
            except (KeyError, TypeError, ValueError):
                continue

    months = _months_back(2)
    year = date.today().year
    candidates = [
        # The form the user's local Treasury monitor uses (year filter).
        ("xml", f"{TREASURY_BASE}/pages/xml?data=daily_treasury_yield_curve"
                f"&field_tdr_date_value={year}"),
        ("csv", f"{TREASURY_BASE}/daily-treasury-rates.csv/{year}/all"
                f"?type=daily_treasury_yield_curve&field_tdr_date_value={year}"
                "&submit=time+series+1"),
        ("csv", f"{TREASURY_BASE}/daily-treasury-rates.csv/{year}/all"
                f"?type=daily_treasury_yield_curve&field_tdr_date_value={year}"
                "&page&_format=csv"),
    ]
    for m in months:
        candidates.append((
            "csv",
            f"{TREASURY_BASE}/daily-treasury-rates.csv/all/{m}"
            f"?type=daily_treasury_yield_curve&field_tdr_date_value_month={m}"
            "&page&_format=csv"))
    for m in months:
        candidates.append((
            "xml",
            f"{TREASURY_BASE}/pages/xml?data=daily_treasury_yield_curve"
            f"&field_tdr_date_value_month={m}"))

    seen_xml_ok = False
    for kind, url in candidates:
        if len(rows) >= 2:
            break
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT)
            r.raise_for_status()
        except Exception as e:  # noqa: BLE001
            log.info("Treasury %s %s: %s", kind, url, e)
            continue
        if kind == "csv":
            add_csv(r.text)
        else:
            seen_xml_ok = True
            rows.extend(_parse_treasury_xml(r.text))
    if not rows and not seen_xml_ok:
        _err("Treasury: every URL form failed")
    # One row per date, oldest first.
    by_date = {row["date"]: row for row in rows}
    return [by_date[d] for d in sorted(by_date)]


def _parse_treasury_xml(text: str) -> list[dict]:
    tags = {"BC_2YEAR": "2y", "BC_5YEAR": "5y", "BC_10YEAR": "10y", "BC_30YEAR": "30y"}
    out = []
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        log.info("Treasury XML parse failed: %s", e)
        return out
    for props in root.iter():
        if not props.tag.endswith("properties"):
            continue
        rec: dict = {}
        for child in props:
            name = child.tag.split("}")[-1]
            if name == "NEW_DATE" and child.text:
                rec["date"] = datetime.fromisoformat(child.text[:10]).date()
            elif name in tags and child.text:
                rec[tags[name]] = float(child.text)
        if "date" in rec and all(v in rec for v in tags.values()):
            out.append(rec)
    return out


def _cnbc_yield(symbol: str) -> dict | None:
    """Last yield and previous close from CNBC's quote service (e.g. US2Y)."""
    url = ("https://quote.cnbc.com/quote-html-webservice/restQuote/"
           f"symbolType/symbol?symbols={symbol}&requestMethod=itv"
           "&noform=1&partnerId=2&fund=1&exthrs=1&output=json&events=1")
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT)
        r.raise_for_status()
        q = r.json()["FormattedQuoteResult"]["FormattedQuote"][0]
        last = float(str(q["last"]).rstrip("%"))
        prev = float(str(q["previous_day_closing"]).rstrip("%"))
        stamp = q.get("last_time") or ""
        close_date = stamp[:10] if len(stamp) >= 10 else None
    except Exception as e:  # noqa: BLE001
        _err(f"CNBC {symbol}: {e}")
        return None
    return {"yield": last, "prev_yield": prev,
            "change_bp": round((last - prev) * 100, 1),
            "close_date": close_date, "as_of": stamp or None,
            "source": f"CNBC {symbol} (last quote, not an official close)"}


def _fred_yield(series: str) -> dict | None:
    """Last two observations of a FRED series (CSV, no key needed)."""
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}"
    r = None
    for attempt in range(3):
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=60)
            r.raise_for_status()
            break
        except Exception as e:  # noqa: BLE001
            r = None
            log.info("FRED %s attempt %d: %s", series, attempt + 1, e)
            time.sleep(10)
    if r is None:
        _err(f"FRED {series}: failed after 3 attempts")
        return None
    obs = []
    for row in csv.reader(io.StringIO(r.text)):
        if len(row) != 2:
            continue
        try:
            obs.append((date.fromisoformat(row[0]), float(row[1])))
        except ValueError:
            continue  # header row or "." for missing days
    if len(obs) < 2:
        _err(f"FRED {series}: fewer than 2 observations")
        return None
    (d1, y1), (d0, y0) = obs[-1], obs[-2]
    return {"yield": y1, "prev_yield": y0, "change_bp": round((y1 - y0) * 100, 1),
            "close_date": d1.isoformat(), "source": f"FRED {series}"}


def fetch_yields() -> dict:
    tenors = ["2y", "5y", "10y", "30y"]
    out = {t: {"yield": None, "prev_yield": None, "change_bp": None,
               "close_date": None, "source": None} for t in tenors}
    rows = _treasury_rows()
    if len(rows) >= 2:
        last, prev = rows[-1], rows[-2]
        for t in tenors:
            out[t] = {"yield": last[t], "prev_yield": prev[t],
                      "change_bp": round((last[t] - prev[t]) * 100, 1),
                      "close_date": last["date"].isoformat(),
                      "source": "US Treasury par yield curve"}
        return out

    _err("Treasury: fewer than 2 rows; using Yahoo yield indices and FRED")
    two = _cnbc_yield("US2Y") or _fred_yield("DGS2")
    if two:
        out["2y"] = two
    for t, tk in YAHOO_YIELDS.items():
        q = quote(tk)
        if q["close"] is None:
            continue
        out[t] = {"yield": round(q["close"], 3), "prev_yield": round(q["prev_close"], 3),
                  "change_bp": round((q["close"] - q["prev_close"]) * 100, 1),
                  "close_date": q["close_date"], "source": f"Yahoo {tk}"}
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

    # The session is the latest close date any ticker reports; a ticker
    # (including the S&P 500 itself) can come back a day behind.
    dates = [r["close_date"] for r in indices + top10 if r.get("close_date")]
    if not dates:
        _err("No close dates returned; nothing reliable to publish")
        return 1
    session = max(dates)

    # Yahoo sometimes hands back the previous day's bar for a ticker. Re-fetch
    # anything behind the S&P 500 a few times before giving up on it.
    for attempt in range(4):
        behind = [r for r in indices + top10
                  if r.get("close_date") != session]
        if not behind:
            break
        log.info("Re-fetching %d ticker(s) behind %s (attempt %d)",
                 len(behind), session, attempt + 1)
        time.sleep(20)
        for row in behind:
            fresh = quote(row["ticker"])
            if fresh.get("close_date") == session:
                row.update(fresh)

    # Still behind: take the session close from the quote metadata.
    for row in indices + top10:
        if row.get("close_date") != session:
            alt = quote_from_meta(row["ticker"], session)
            if alt:
                row.update(alt)
                log.info("%s: used regularMarketPrice for %s", row["ticker"], session)

    # Flag anything whose last close still isn't the same session.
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
            "yields": "U.S. Treasury daily par yield curve (CSV or XML); Yahoo ^FVX/^TNX/^TYX, 2y from CNBC US2Y or FRED DGS2",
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
