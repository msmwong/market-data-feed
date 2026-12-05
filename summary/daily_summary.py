"""Daily market summary: pure Python (zero AI, zero AI API keys).
Builds from data/latest.json + public RSS headlines, renders inline-styled
HTML, and emails via Gmail SMTP.

Runs in GitHub Actions (see .github/workflows/daily-summary.yml).
Standard library only.

Environment:
  GMAIL_USER          required unless DRY_RUN=1 (sender Gmail address)
  GMAIL_APP_PASSWORD  required unless DRY_RUN=1
  MAIL_TO             required unless DRY_RUN=1 (comma-separated recipients)
  FEED_REPO           default msmwong/market-data-feed
  GITHUB_TOKEN        optional, used for the GitHub contents API
  DRY_RUN=1           build the report but do not send email
  FORCE=1             send even if today's summary is already in Sent
  SKIP_FRESHNESS=1    use data/latest.json as-is without waiting 15 minutes
  SKIP_RSS=1          skip RSS fetching (offline testing)
  FEED_FILE           read the feed from a local file (testing)
  OUT_DIR             default reports
"""

from __future__ import annotations

import html
import imaplib
import json
import os
import re
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import make_msgid, parsedate_to_datetime
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
HK = ZoneInfo("Asia/Hong_Kong")

FEED_REPO = os.environ.get("FEED_REPO", "msmwong/market-data-feed")
GMAIL_USER = os.environ.get("GMAIL_USER", "").strip()
MAIL_TO = [a.strip() for a in os.environ.get("MAIL_TO", "").split(",") if a.strip()]
OUT_DIR = os.environ.get("OUT_DIR", "reports")
DRY_RUN = os.environ.get("DRY_RUN", "") not in ("", "0", "false")
FORCE = os.environ.get("FORCE", "") not in ("", "0", "false")
SKIP_FRESHNESS = os.environ.get("SKIP_FRESHNESS", "") not in ("", "0", "false")
SKIP_RSS = os.environ.get("SKIP_RSS", "") not in ("", "0", "false")

FEED_TRIES = 4
FEED_WAIT_S = 300
FRESH_HOURS = 4

GREEN = "#0a7d32"
RED = "#c62828"
GREY = "#6b7280"
BORDER = "#e5e7eb"
FONT = ("-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',"
        "Arial,sans-serif")

SUMMARY_LINES: list[str] = []


def log(msg: str) -> None:
    print(msg, flush=True)


# --------------------------------------------------------------------------
# NYSE calendar
# --------------------------------------------------------------------------

def _easter(y: int) -> date:
    a = y % 19
    b, c = divmod(y, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    month = (h + l_ - 7 * m + 114) // 31
    day = (h + l_ - 7 * m + 114) % 31 + 1
    return date(y, month, day)


def _nth_weekday(y: int, month: int, weekday: int, n: int) -> date:
    d = date(y, month, 1)
    d += timedelta(days=(weekday - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_weekday(y: int, month: int, weekday: int) -> date:
    d = date(y, month + 1, 1) - timedelta(days=1) if month < 12 else date(y, 12, 31)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def nyse_holidays(y: int) -> dict[date, str]:
    h: dict[date, str] = {}
    ny = date(y, 1, 1)
    if ny.weekday() == 6:
        h[ny + timedelta(days=1)] = "New Year's Day"
    elif ny.weekday() != 5:
        h[ny] = "New Year's Day"
    h[_nth_weekday(y, 1, 0, 3)] = "Martin Luther King Jr. Day"
    h[_nth_weekday(y, 2, 0, 3)] = "Washington's Birthday"
    h[_easter(y) - timedelta(days=2)] = "Good Friday"
    h[_last_weekday(y, 5, 0)] = "Memorial Day"
    if y >= 2022:
        h[_observed(date(y, 6, 19))] = "Juneteenth"
    h[_observed(date(y, 7, 4))] = "Independence Day"
    h[_nth_weekday(y, 9, 0, 1)] = "Labor Day"
    h[_nth_weekday(y, 11, 3, 4)] = "Thanksgiving Day"
    h[_observed(date(y, 12, 25))] = "Christmas Day"
    return h


def is_holiday(d: date) -> str | None:
    return nyse_holidays(d.year).get(d)


def last_completed_weekday(now_ny: datetime) -> date:
    d = now_ny.date()
    if now_ny.hour * 60 + now_ny.minute < 16 * 60 + 15:
        d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


# --------------------------------------------------------------------------
# HTTP & RSS helpers
# --------------------------------------------------------------------------

def http_get(url: str, headers: dict | None = None, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) daily-market-summary",
        **(headers or {}),
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def clean(s) -> str:
    s = "" if s is None else str(s)
    s = s.replace("\u2014", ", ").replace(" \u2013 ", ", ").replace("\u2013", "-")
    s = re.sub(r"\s+,", ",", s)
    return re.sub(r"[ \t]{2,}", " ", s).strip()


def strip_source_suffix(title: str, source: str) -> str:
    t = clean(title)
    if source and t.endswith(f" - {source}"):
        t = t[: -(len(source) + 3)].strip()
    return t


def parse_rss(url: str, max_items: int = 8, max_age_hours: int | None = 36) -> list[dict]:
    if SKIP_RSS:
        return []
    try:
        raw = http_get(url, timeout=15)
        root = ET.fromstring(raw)
    except Exception as e:
        log(f"RSS fetch failed ({url[:70]}): {e}")
        return []
    now = datetime.now(timezone.utc)
    items = []
    seen: set[str] = set()
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        src_el = item.find("source")
        source = (src_el.text or "").strip() if src_el is not None else ""
        if not title or not link:
            continue
        if max_age_hours is not None and pub:
            try:
                dt = parsedate_to_datetime(pub)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if now - dt > timedelta(hours=max_age_hours):
                    continue
            except Exception:
                pass
        if not source:
            source = urllib.parse.urlparse(link).netloc.replace("www.", "")
        title = strip_source_suffix(title, source)
        key = re.sub(r"\W+", "", title.lower())[:55]
        if key in seen:
            continue
        seen.add(key)
        items.append({"title": title, "url": link, "source": source, "pub": pub})
        if len(items) >= max_items:
            break
    return items


def gnews(query: str, max_items: int = 6, max_age_hours: int | None = 36) -> list[dict]:
    q = urllib.parse.quote(query)
    return parse_rss(
        f"https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en",
        max_items=max_items, max_age_hours=max_age_hours,
    )


def yfin_ticker_news(ticker: str) -> dict | None:
    items = parse_rss(
        f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={urllib.parse.quote(ticker)}&region=US&lang=en-US",
        max_items=2, max_age_hours=36,
    )
    return items[0] if items else None


def truncate_words(text: str, max_words: int = 15) -> str:
    words = clean(text).split()
    if len(words) <= max_words:
        return " ".join(words)
    return " ".join(words[:max_words]).rstrip(",;:") + "..."


# --------------------------------------------------------------------------
# Step 1: feed
# --------------------------------------------------------------------------

def fetch_feed() -> dict:
    if os.environ.get("FEED_FILE"):
        with open(os.environ["FEED_FILE"], encoding="utf-8") as f:
            return json.load(f)
    url = (f"https://api.github.com/repos/{FEED_REPO}/contents/data/latest.json"
           f"?ref=main&t={int(time.time())}")
    headers = {"Accept": "application/vnd.github.raw+json"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    try:
        return json.loads(http_get(url, headers))
    except Exception as e:
        log(f"GitHub API fetch failed ({e}); trying raw URL")
        raw = (f"https://raw.githubusercontent.com/{FEED_REPO}/main/data/"
               f"latest.json?t={int(time.time())}")
        return json.loads(http_get(raw))


def feed_fresh(feed: dict, expected: date) -> tuple[bool, str]:
    try:
        gen = datetime.fromisoformat(feed["generated_at_utc"])
        if gen.tzinfo is None:
            gen = gen.replace(tzinfo=timezone.utc)
    except Exception:
        return False, "generated_at_utc missing or unreadable"
    age = datetime.now(timezone.utc) - gen
    if age > timedelta(hours=FRESH_HOURS):
        return False, f"generated_at_utc {feed['generated_at_utc']} is {age} old"
    if feed.get("session_date") != expected.isoformat():
        return False, f"session_date {feed.get('session_date')} != {expected}"
    return True, "fresh"


def load_feed(expected: date) -> tuple[dict | None, str]:
    if SKIP_FRESHNESS:
        feed = fetch_feed()
        log("SKIP_FRESHNESS=1: using latest.json without freshness wait")
        return feed, "skip_freshness"
    last_reason = ""
    for attempt in range(1, FEED_TRIES + 1):
        try:
            feed = fetch_feed()
            ok, reason = feed_fresh(feed, expected)
        except Exception as e:
            feed, ok, reason = None, False, f"fetch error: {e}"
        log(f"Feed attempt {attempt}/{FEED_TRIES}: {reason}")
        if ok:
            return feed, reason
        last_reason = reason
        if attempt < FEED_TRIES and not os.environ.get("FEED_FILE"):
            time.sleep(FEED_WAIT_S)
    return None, last_reason


def print_feed(feed: dict) -> None:
    log(f"session_date={feed.get('session_date')} "
        f"generated_at_utc={feed.get('generated_at_utc')}")
    for r in feed.get("indices", []) + feed.get("top10", []):
        log(f"  {r.get('ticker'):>6} close={r.get('close')} "
            f"chg%={r.get('change_pct')} stale={r.get('stale')}")
    for k, y in (feed.get("yields") or {}).items():
        log(f"  {k:>4} yield={y.get('yield')} chg_bp={y.get('change_bp')} "
            f"src={y.get('source')}")
    for m in feed.get("movers", []):
        log(f"  mover {m.get('ticker')} chg%={m.get('change_pct')}")
    log(f"  errors={feed.get('errors')}")


# --------------------------------------------------------------------------
# Step 2: deterministic analysis + RSS headlines (zero AI)
# --------------------------------------------------------------------------

def fmt_pct(v) -> str:
    return "N/A" if v is None else f"{v:+.2f}%"


def bad(v) -> bool:
    return v is None


def num(v, nd: int = 2, sep: bool = False) -> str:
    return f"{v:,.{nd}f}" if sep else f"{v:.{nd}f}"


def calendar_splits(feed: dict, now_utc: datetime) -> tuple[list[dict], list[dict]]:
    recent, upcoming = [], []
    for c in feed.get("calendar", []):
        try:
            dt = datetime.fromisoformat(c["datetime"])
        except Exception:
            continue
        delta = now_utc - dt
        if timedelta(0) <= delta <= timedelta(hours=24):
            recent.append((dt, c))
        elif delta < timedelta(0):
            upcoming.append((dt, c))
    recent.sort(key=lambda x: x[0])
    upcoming.sort(key=lambda x: x[0])
    return [c for _, c in recent], [c for _, c in upcoming]


def determine_tone_and_focus(feed: dict, recent_cal: list[dict]) -> tuple[str, str]:
    idx = {r.get("ticker"): r for r in feed.get("indices", [])}
    spx = (idx.get("^GSPC") or {}).get("change_pct")
    ixic = (idx.get("^IXIC") or {}).get("change_pct")
    dji = (idx.get("^DJI") or {}).get("change_pct")
    if spx is not None and ixic is not None:
        if spx >= 0.30 and ixic >= 0.30:
            tone = "Risk-on"
        elif spx <= -0.30 and ixic <= -0.30:
            tone = "Risk-off"
        else:
            tone = "Mixed"
    else:
        tone = "Mixed"

    y = feed.get("yields") or {}
    bp2 = abs(((y.get("2y") or {}).get("change_bp")) or 0.0)
    bp10 = abs(((y.get("10y") or {}).get("change_bp")) or 0.0)
    has_high_macro = any(str(c.get("impact", "")).lower() == "high" for c in recent_cal)
    if max(bp2, bp10) >= 8.0:
        focus = "Rates"
    elif has_high_macro:
        focus = "Macro"
    elif ixic is not None and dji is not None and abs(ixic - dji) >= 1.0:
        focus = "Sector leadership"
    else:
        focus = "Macro"
    return tone, focus


def gather_context(feed: dict, now_utc: datetime) -> dict:
    recent_cal, upcoming_cal = calendar_splits(feed, now_utc)
    tone, focus = determine_tone_and_focus(feed, recent_cal)

    market_news = (
        gnews("US stock market S&P 500 Nasdaq close when:1d", 5, 36) +
        parse_rss("https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=15839069", 4, 36)
    )
    sector_news = gnews("S&P 500 sectors tech energy financials healthcare stock market when:1d", 5, 36)
    macro_news = gnews("US economic data payrolls OR CPI OR PPI OR PMI OR retail sales OR GDP OR jobless claims when:1d", 6, 30)
    fed_news = (
        parse_rss("https://www.federalreserve.gov/feeds/press_all.xml", 3, 24) +
        gnews("Federal Reserve Powell OR Fed governor OR Fed president interest rates when:1d", 5, 24)
    )
    upcoming_news = gnews("US economic calendar week ahead CPI OR Fed OR earnings when:3d", 5, 96)

    top10_news: dict[str, dict] = {}
    for r in feed.get("top10", []):
        t = r.get("ticker")
        if t:
            item = yfin_ticker_news(t)
            if item:
                top10_news[t] = item

    mover_news: dict[str, dict] = {}
    for m in feed.get("movers", [])[:10]:
        t = m.get("ticker")
        if t:
            item = yfin_ticker_news(t)
            if not item:
                gn = gnews(f"{t} stock when:1d", 1, 36)
                item = gn[0] if gn else None
            if item:
                mover_news[t] = item

    # Build 5 concise executive summary bullets from authoritative numbers + top headline.
    idx = {r.get("ticker"): r for r in feed.get("indices", [])}
    spx = idx.get("^GSPC") or {}
    dji = idx.get("^DJI") or {}
    ixic = idx.get("^IXIC") or {}
    rut = idx.get("^RUT") or {}
    b1 = (f"US equities closed {tone.lower()}: S&P 500 {fmt_pct(spx.get('change_pct'))}, "
          f"Dow {fmt_pct(dji.get('change_pct'))}, Nasdaq {fmt_pct(ixic.get('change_pct'))}, "
          f"Russell 2000 {fmt_pct(rut.get('change_pct'))}.")

    y = feed.get("yields") or {}
    y2, y10 = y.get("2y") or {}, y.get("10y") or {}
    if not bad(y2.get("yield")) and not bad(y10.get("yield")):
        spread = (y10["yield"] - y2["yield"]) * 100
        b2 = (f"Treasuries: 2y at {num(y2['yield'])}% ({y2.get('change_bp', 0):+.1f} bp), "
              f"10y at {num(y10['yield'])}% ({y10.get('change_bp', 0):+.1f} bp); "
              f"2s10s spread at {spread:+.0f} bp.")
    else:
        b2 = "Treasury yield data partially unavailable from feed."

    top10_valid = [r for r in feed.get("top10", []) if not r.get("stale") and r.get("change_pct") is not None]
    if top10_valid:
        up = sum(1 for r in top10_valid if r["change_pct"] > 0)
        down = sum(1 for r in top10_valid if r["change_pct"] < 0)
        best = max(top10_valid, key=lambda r: r["change_pct"])
        worst = min(top10_valid, key=lambda r: r["change_pct"])
        b3 = (f"Top 10 large caps: {up} up, {down} down; led by {best['ticker']} "
              f"({fmt_pct(best['change_pct'])}), lagged by {worst['ticker']} ({fmt_pct(worst['change_pct'])}).")
    else:
        b3 = "Top 10 large-cap breadth unavailable from feed."

    movers = feed.get("movers", [])[:3]
    if movers:
        ms = ", ".join(f"{m['ticker']} ({fmt_pct(m.get('change_pct'))})" for m in movers)
        b4 = f"Top US gainers (>=$5, >=$2bn mkt cap): {ms}."
    else:
        b4 = "No qualifying US day gainers reported in feed."

    if market_news:
        top_item = market_news[0]
        b5_html = f"Top headline: {truncate_words(top_item['title'], 22)} ({a(top_item['url'], top_item['source'])})."
        b5_text = f"Top headline: {truncate_words(top_item['title'], 22)} ({top_item['source']})."
        top_story = f"{truncate_words(top_item['title'], 18)} ({top_item['source']})"
    elif recent_cal:
        names = ", ".join(c["title"] for c in recent_cal[:3])
        b5_html = b5_text = f"Last-24h US macro releases on calendar: {names}."
        top_story = b5_text
    else:
        b5_html = b5_text = f"Session focus centered on {focus.lower()}."
        top_story = f"S&P 500 {fmt_pct(spx.get('change_pct'))}, Nasdaq {fmt_pct(ixic.get('change_pct'))}"

    log(f"RSS gathered: market={len(market_news)}, sector={len(sector_news)}, "
        f"macro={len(macro_news)}, fed={len(fed_news)}, "
        f"top10={len(top10_news)}, movers={len(mover_news)}")

    return {
        "tone": tone,
        "focus": focus,
        "top_story": top_story,
        "exec_html": [esc(b1), esc(b2), esc(b3), esc(b4), b5_html],
        "exec_text": [b1, b2, b3, b4, b5_text],
        "market_news": market_news,
        "sector_news": sector_news,
        "macro_news": macro_news,
        "fed_news": fed_news,
        "upcoming_news": upcoming_news,
        "top10_news": top10_news,
        "mover_news": mover_news,
        "recent_cal": recent_cal,
        "upcoming_cal": upcoming_cal,
    }


# --------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------

def esc(s) -> str:
    return html.escape(clean(s))


def color_for(v) -> str:
    if v is None:
        return "#111827"
    return GREEN if v > 0 else RED if v < 0 else "#111827"


def a(url: str, text: str) -> str:
    return (f'<a href="{html.escape(url, quote=True)}" style="color:#1d4ed8;'
            f'text-decoration:underline;">{esc(text)}</a>')


TH = (f'style="text-align:{{al}};padding:6px 8px;border-bottom:2px solid #d1d5db;'
      f'font-weight:600;font-size:12px;color:#374151;white-space:nowrap;"')
TD = f'style="text-align:{{al}};padding:6px 8px;border-bottom:1px solid {BORDER};vertical-align:top;{{extra}}"'


def table(headers: list[tuple[str, str]], rows: list[list[tuple[str, str, str]]]) -> str:
    h = "".join(f"<th {TH.format(al=al)}>{esc(t)}</th>" for t, al in headers)
    body = ""
    for row in rows:
        body += "<tr>" + "".join(
            f"<td {TD.format(al=al, extra=extra)}>{cell}</td>" for cell, al, extra in row) + "</tr>"
    return ('<div style="overflow-x:auto;-webkit-overflow-scrolling:touch;">'
            '<table cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;'
            f'font-size:13px;line-height:1.35;"><thead><tr>{h}</tr></thead>'
            f'<tbody>{body}</tbody></table></div>')


def h2(t: str) -> str:
    return (f'<h2 style="font-size:16px;font-weight:600;margin:22px 0 8px 0;'
            f'color:#111827;">{esc(t)}</h2>')


def ul(items: list[str]) -> str:
    li = "".join(f'<li style="margin:0 0 5px 0;">{i}</li>' for i in items)
    return f'<ul style="margin:0;padding-left:20px;font-size:14px;line-height:1.45;">{li}</ul>'


def p(t: str, extra: str = "") -> str:
    return f'<p style="margin:0 0 8px 0;font-size:14px;line-height:1.45;{extra}">{t}</p>'


def small(t: str, extra: str = "") -> str:
    return f'<p style="margin:4px 0 0 0;font-size:11px;color:{GREY};{extra}">{t}</p>'


def match_macro_link(title: str, macro_news: list[dict]) -> dict | None:
    words = [w for w in re.findall(r"[a-z]+", title.lower()) if len(w) > 3]
    for item in macro_news:
        low = item["title"].lower()
        if any(w in low for w in words):
            return item
    return None


def render(feed: dict, ctx: dict, session: date, now_utc: datetime,
           stale_warning: bool) -> str:
    parts: list[str] = []
    parts.append(f'<h1 style="font-size:21px;font-weight:700;margin:0 0 4px 0;color:#111827;">'
                 f'Daily market summary, {session.isoformat()}</h1>')
    if stale_warning:
        parts.append(p("Data feed was not refreshed within the last 4 hours; figures below "
                       "are from the most recent available feed.",
                       f"color:{RED};font-weight:600;"))
    parts.append(p(f"Market tone: <b>{esc(ctx['tone'])}</b>. Session focus: <b>{esc(ctx['focus'])}</b>",
                   "color:#374151;"))

    parts.append(h2("Executive summary"))
    parts.append(ul(ctx["exec_html"]))

    # Equities
    parts.append(h2("Equity market performance"))
    stale_hit = False
    rows = []
    for r in feed.get("indices", []):
        st = r.get("stale") or bad(r.get("close")) or bad(r.get("change_pct"))
        stale_hit |= bool(st)
        close = "N/A*" if st else num(r["close"], 2, True)
        pct = "N/A*" if st else fmt_pct(r["change_pct"])
        col = "" if st else f"color:{color_for(r['change_pct'])};"
        chg_pts = "" if st or bad(r.get("change")) else f"{r['change']:+,.2f} pts"
        rows.append([(esc(r.get("name")), "left", "white-space:nowrap;"),
                     (close, "right", "white-space:nowrap;"),
                     (pct, "right", col + "white-space:nowrap;"),
                     (esc(chg_pts), "left", f"color:{GREY};")])
    parts.append(table([("Index", "left"), ("Close", "right"), ("% chg", "right"),
                        ("Note", "left")], rows))
    if stale_hit:
        parts.append(small("* stale feed"))

    # Yields
    parts.append(h2("Treasury yields"))
    rows, srcs, stale_hit = [], [], False
    for k in ("2y", "5y", "10y", "30y"):
        y = (feed.get("yields") or {}).get(k) or {}
        st = bad(y.get("yield")) or bad(y.get("change_bp")) or y.get("stale")
        stale_hit |= bool(st)
        cb = y.get("change_bp")
        col = "" if st else f"color:{color_for(cb)};"
        prev = "" if st or bad(y.get("prev_yield")) else f"Prev {num(y['prev_yield'], 2)}%"
        rows.append([(k, "left", ""),
                     ("N/A*" if st else num(y["yield"], 2), "right", ""),
                     ("N/A*" if st else f"{cb:+.1f}", "right", col),
                     (esc(prev), "left", f"color:{GREY};")])
        src = y.get("source") or "N/A"
        if k == "2y" and "cnbc" in src.lower() and y.get("as_of"):
            src = f"{src}, as of {y['as_of']}"
        srcs.append(f"{k}: {src}")
    parts.append(table([("Tenor", "left"), ("Yield", "right"), ("Chg (bp)", "right"),
                        ("Note", "left")], rows))
    parts.append(small(esc("Sources: " + "; ".join(srcs))))
    if stale_hit:
        parts.append(small("* stale feed"))

    # Top 10
    parts.append(h2("Top 10 large caps"))
    rows, stale_hit = [], False
    tnews = ctx["top10_news"]
    for r in feed.get("top10", []):
        st = r.get("stale") or bad(r.get("close")) or bad(r.get("change_pct"))
        stale_hit |= bool(st)
        col = "" if st else f"color:{color_for(r['change_pct'])};"
        it = tnews.get(r.get("ticker"))
        note = f"{a(it['url'], truncate_words(it['title'], 14))} ({esc(it['source'])})" if it else ""
        rows.append([(f"<b>{esc(r.get('ticker'))}</b>", "left", ""),
                     ("N/A*" if st else num(r["close"], 2, True), "right", ""),
                     ("N/A*" if st else fmt_pct(r["change_pct"]), "right",
                      col + "white-space:nowrap;"),
                     (note, "left", "")])
    parts.append(table([("Ticker", "left"), ("Close", "right"), ("% chg", "right"),
                        ("Note", "left")], rows))
    if stale_hit:
        parts.append(small("* stale feed"))

    # Movers
    parts.append(h2("US market movers"))
    rows, stale_hit = [], False
    mnews = ctx["mover_news"]
    for m in feed.get("movers", []):
        st = bad(m.get("change_pct"))
        stale_hit |= st
        it = mnews.get(m.get("ticker"))
        note = (f"{a(it['url'], truncate_words(it['title'], 14))} ({esc(it['source'])})"
                if it else "No clear catalyst")
        rows.append([(f"<b>{esc(m.get('ticker'))}</b> "
                      f'<span style="color:{GREY};font-size:11px;">{esc(m.get("name"))}</span>',
                      "left", ""),
                     ("N/A*" if st else fmt_pct(m["change_pct"]), "right",
                      ("" if st else f"color:{color_for(m['change_pct'])};") + "white-space:nowrap;"),
                     (note, "left", "")])
    if rows:
        parts.append(table([("Ticker", "left"), ("% chg", "right"), ("Notes", "left")], rows))
    else:
        parts.append(p("N/A"))
    if stale_hit:
        parts.append(small("* stale feed"))

    # Sector leadership (3 bullets from sector/market RSS)
    parts.append(h2("Sector leadership"))
    sec_items = (ctx["sector_news"] + ctx["market_news"])[:3]
    if sec_items:
        parts.append(ul([f"{esc(truncate_words(it['title'], 24))} ({a(it['url'], it['source'])})"
                         for it in sec_items]))
    else:
        parts.append(p("No sector headlines retrieved."))

    # Key macro data
    parts.append(h2("Key macro data"))
    macro_bullets = []
    for c in ctx["recent_cal"][:5]:
        actual = c.get("actual") or "N/A"
        forecast = c.get("forecast") or "N/A"
        hit = match_macro_link(c["title"], ctx["macro_news"])
        src_html = a(hit["url"], hit["source"]) if hit else "Forex Factory"
        macro_bullets.append(f"{esc(c['title'])}: {esc(actual)} vs {esc(forecast)} ({src_html})")
    if macro_bullets:
        parts.append(ul(macro_bullets))
    else:
        parts.append(p("No macro data released in the last 24 hours."))

    # Fed comments
    parts.append(h2("Fed comments"))
    fed = ctx["fed_news"][:5]
    if fed:
        parts.append(ul([f"{esc(truncate_words(it['title'], 24))} ({a(it['url'], it['source'])})"
                         for it in fed]))
    else:
        parts.append(p("No Fed commentary released in the last 24 hours."))

    # Key data and events to watch
    parts.append(h2("Key data and events to watch"))
    ev_bullets = []
    for c in ctx["upcoming_cal"][:5]:
        dt_str = str(c.get("datetime", ""))[:10]
        fc = f" (est. {c['forecast']})" if c.get("forecast") else ""
        ev_bullets.append(f"<b>{esc(dt_str)}</b>: {esc(c['title'])}{esc(fc)}")
    if len(ev_bullets) < 5:
        for it in ctx["upcoming_news"][: 5 - len(ev_bullets)]:
            ev_bullets.append(f"{esc(truncate_words(it['title'], 22))} ({a(it['url'], it['source'])})")
    parts.append(ul(ev_bullets) if ev_bullets else p("N/A"))

    notes = data_notes(feed)
    if notes:
        parts.append(small(esc("Data notes: " + "; ".join(notes)), "margin-top:20px;"))

    gen_hkt = now_utc.astimezone(HK).strftime("%Y-%m-%d %H:%M HKT")
    parts.append(f'<p style="margin:16px 0 0 0;padding-top:10px;border-top:1px solid {BORDER};'
                 f'font-size:11px;color:{GREY};line-height:1.4;">Generated {gen_hkt}. Prices and '
                 'yields from the market-data-feed (Yahoo Finance, CNBC, US Treasury where '
                 'available); news from public web pages.</p>')

    body = "\n".join(parts)
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>Daily market summary, {session.isoformat()}</title></head>'
            f'<body style="margin:0;padding:0;background:#ffffff;">'
            f'<div style="max-width:780px;margin:0 auto;padding:16px 14px;font-family:{FONT};'
            f'color:#111827;background:#ffffff;">{body}</div></body></html>')


def data_notes(feed: dict) -> list[str]:
    out = []
    for e in feed.get("errors") or []:
        low = str(e).lower()
        if "treasury" in low and any(w in low for w in (
                "unreachable", "timed out", "timeout", "connection", "failed to fetch",
                "could not reach", "http error", "unavailable")):
            continue
        out.append(str(e))
    return out


def plain_text(feed: dict, ctx: dict, session: date) -> str:
    lines = [f"Daily market summary, {session.isoformat()}",
             f"Market tone: {ctx['tone']}. Session focus: {ctx['focus']}", ""]
    for r in feed.get("indices", []):
        st = r.get("stale") or bad(r.get("close")) or bad(r.get("change_pct"))
        lines.append(f"{r['name']}: " + ("N/A (stale feed)" if st else
                     f"{num(r['close'], 2, True)} ({fmt_pct(r['change_pct'])})"))
    y = (feed.get("yields") or {}).get("10y") or {}
    if bad(y.get("yield")) or bad(y.get("change_bp")):
        lines.append("10y Treasury: N/A (stale feed)")
    else:
        lines.append(f"10y Treasury: {num(y['yield'], 2)}% ({y['change_bp']:+.1f} bp)")
    lines += ["", "Executive summary:"]
    lines += [f"- {clean(b)}" for b in ctx["exec_text"]]
    lines += ["", "Full report in the HTML version and attachment."]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Email
# --------------------------------------------------------------------------

def find_sent(subject: str) -> bool:
    if not GMAIL_USER:
        raise RuntimeError("GMAIL_USER secret is not set")
    pw = os.environ["GMAIL_APP_PASSWORD"]
    M = imaplib.IMAP4_SSL("imap.gmail.com")
    try:
        M.login(GMAIL_USER, pw)
        typ, boxes = M.list()
        sent = None
        for b in boxes or []:
            line = b.decode(errors="replace")
            if "\\Sent" in line:
                m = re.search(r'"([^"]+)"\s*$', line) or re.search(r"(\S+)\s*$", line)
                sent = m.group(1)
                break
        if not sent:
            log("IMAP: no \\Sent mailbox found")
            return False
        M.select(f'"{sent}"', readonly=True)
        typ, data = M.search(None, "SUBJECT", f'"{subject}"')
        return bool(data and data[0].split())
    finally:
        try:
            M.logout()
        except Exception:
            pass


def send_email(subject: str, html_body: str, text_body: str, fname: str) -> tuple[int, str]:
    if not GMAIL_USER or not MAIL_TO:
        raise RuntimeError("GMAIL_USER and MAIL_TO secrets must be set")
    msg = EmailMessage()
    msg["From"] = GMAIL_USER
    msg["To"] = ", ".join(MAIL_TO)
    msg["Subject"] = subject
    mid = make_msgid(domain="daily-market-summary.local")
    msg["Message-ID"] = mid
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    msg.add_attachment(html_body.encode("utf-8"), maintype="text", subtype="html",
                       filename=fname)
    attempts = 0
    for attempt in (1, 2):
        attempts = attempt
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as s:
                s.login(GMAIL_USER, os.environ["GMAIL_APP_PASSWORD"])
                s.send_message(msg)
            return attempts, mid
        except Exception as e:
            log(f"SMTP attempt {attempt} failed: {e!r}")
            if attempt == 2:
                raise
            time.sleep(30)
            try:
                if find_sent(subject):
                    log("Message found in Sent after error; not retrying.")
                    return attempts, mid
            except Exception as e2:
                log(f"IMAP check after SMTP error failed: {e2!r}; not retrying")
                raise
    return attempts, mid


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def summary(line: str) -> None:
    SUMMARY_LINES.append(line)
    log(line)


def write_step_summary() -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n\n".join(SUMMARY_LINES) + "\n")


def main() -> int:
    now_utc = datetime.now(timezone.utc)
    now_ny = now_utc.astimezone(NY)
    target = last_completed_weekday(now_ny)
    if os.environ.get("SESSION_OVERRIDE"):
        target = date.fromisoformat(os.environ["SESSION_OVERRIDE"])
    hol = is_holiday(target)
    if hol:
        summary(f"{target.isoformat()} was a US market holiday ({hol}); no report today.")
        write_step_summary()
        return 0
    session = target
    subject_base = f"Daily market summary - Auto, {session.isoformat()}"

    if not DRY_RUN and not FORCE:
        try:
            if find_sent(subject_base):
                summary(f"Summary for {session} is already in Sent; nothing to do.")
                write_step_summary()
                return 0
        except Exception as e:
            log(f"Warning: could not check Sent folder: {e!r}")

    feed, reason = load_feed(session)
    stale_warning = False
    if feed is None:
        log(f"Feed not fresh after {FEED_TRIES} tries ({reason}); using latest available feed")
        feed = fetch_feed()
        stale_warning = True
    print_feed(feed)

    ctx = gather_context(feed, now_utc)
    html_doc = render(feed, ctx, session, now_utc, stale_warning)
    os.makedirs(OUT_DIR, exist_ok=True)
    fname = f"daily_market_summary_{session.isoformat()}.html"
    path = os.path.join(OUT_DIR, fname)
    with open(path, "w", encoding="utf-8") as f:
        f.write(html_doc)
    log(f"Wrote {path}")

    spx = next((r for r in feed.get("indices", []) if r.get("ticker") == "^GSPC"), {})
    ten = (feed.get("yields") or {}).get("10y") or {}
    summary(f"Market tone: {ctx['tone']}")
    summary(f"S&P 500 {fmt_pct(spx.get('change_pct'))}; 10y "
            + ("N/A" if ten.get("change_bp") is None else
               f"{ten['yield']:.2f}% ({ten['change_bp']:+.1f} bp)"))
    summary(f"Top story: {clean(ctx['top_story'])}")
    summary(f"Data: feed used ({reason}), session_date {feed.get('session_date')}, "
            f"generated_at_utc {feed.get('generated_at_utc')}")

    subject = f"{subject_base} ({ctx['tone']})"
    if DRY_RUN:
        summary("Email: DRY_RUN, not sent")
        write_step_summary()
        return 0
    try:
        n, mid = send_email(subject, html_doc, plain_text(feed, ctx, session), fname)
        summary(f"Email: sent via Gmail SMTP to {len(MAIL_TO)} recipients, "
                f"send attempts {n}, Message-ID {mid}")
    except Exception as e:
        summary(f"Email: FAILED, {e!r}")
        write_step_summary()
        return 1
    write_step_summary()
    return 0


if __name__ == "__main__":
    sys.exit(main())
