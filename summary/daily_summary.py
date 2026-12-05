"""Daily market summary: build from data/latest.json + public RSS news +
GitHub Models (uses built-in GITHUB_TOKEN, no external AI API key required),
render inline-styled HTML, email via Gmail SMTP.

Runs in GitHub Actions (see .github/workflows/daily-summary.yml).
Standard library only.

Environment:
  GITHUB_TOKEN        provided automatically by GitHub Actions (models: read)
  AI_MODEL            default openai/gpt-4o-mini (GitHub Models catalog)
  GMAIL_USER          required unless DRY_RUN=1 (sender Gmail address)
  GMAIL_APP_PASSWORD  required unless DRY_RUN=1
  MAIL_TO             required unless DRY_RUN=1 (comma-separated recipients)
  FEED_REPO           default msmwong/market-data-feed
  DRY_RUN=1           build the report but do not send email
  FORCE=1             send even if today's summary is already in Sent
  SKIP_FRESHNESS=1    use data/latest.json as-is without waiting 15 minutes
  FEED_FILE           read the feed from a local file (testing)
  NARRATIVE_FILE      read the narrative JSON from a local file (testing)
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
AI_MODEL = os.environ.get("AI_MODEL") or "openai/gpt-4o-mini"
AI_ENDPOINT = "https://models.github.ai/inference/chat/completions"
OUT_DIR = os.environ.get("OUT_DIR", "reports")
DRY_RUN = os.environ.get("DRY_RUN", "") not in ("", "0", "false")
FORCE = os.environ.get("FORCE", "") not in ("", "0", "false")
SKIP_FRESHNESS = os.environ.get("SKIP_FRESHNESS", "") not in ("", "0", "false")

FEED_TRIES = 4
FEED_WAIT_S = 300
FRESH_HOURS = 4

GREEN = "#0a7d32"
RED = "#c62828"
GREY = "#6b7280"
BORDER = "#e5e7eb"
FONT = ("-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',"
        "Arial,sans-serif")

BANNED = ["delve", "pivotal", "underscore", "landscape", "notably",
          "it's worth noting", "it is worth noting"]
TONES = ["Risk-on", "Risk-off", "Mixed"]
FOCUSES = ["Macro", "Earnings", "Rates", "Sector leadership"]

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
# HTTP helpers
# --------------------------------------------------------------------------

def http_get(url: str, headers: dict | None = None, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) daily-market-summary",
        **(headers or {}),
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def http_post_json(url: str, payload: dict, headers: dict | None = None,
                   timeout: int = 120) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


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
# Step 2: public RSS news fetcher (no API key required)
# --------------------------------------------------------------------------

def parse_rss(url: str, max_items: int = 8, max_age_hours: int | None = 36) -> list[dict]:
    try:
        raw = http_get(url, timeout=15)
        root = ET.fromstring(raw)
    except Exception as e:
        log(f"RSS fetch failed ({url[:70]}): {e}")
        return []
    now = datetime.now(timezone.utc)
    items = []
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


def yfin_rss(tickers: list[str], max_items: int = 12) -> list[dict]:
    if not tickers:
        return []
    s = urllib.parse.quote(",".join(tickers))
    return parse_rss(
        f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={s}&region=US&lang=en-US",
        max_items=max_items, max_age_hours=36,
    )


def gather_news(feed: dict) -> tuple[str, dict[str, tuple[str, str]]]:
    """Fetch recent public headlines and return (compact prompt text, url map)."""
    top10 = [r["ticker"] for r in feed.get("top10", []) if r.get("ticker")]
    movers = [m["ticker"] for m in feed.get("movers", []) if m.get("ticker")]

    buckets: list[tuple[str, list[dict]]] = [
        ("US market wrap & sectors",
         gnews("US stock market S&P 500 Nasdaq close sectors when:1d", 8) +
         parse_rss("https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=15839069", 5)),
        ("US macro releases (last 24h)",
         gnews("US economic data payrolls OR CPI OR PPI OR PMI OR retail sales OR GDP OR jobless claims when:1d", 6, 30)),
        ("Federal Reserve commentary (last 24h)",
         gnews("Federal Reserve Powell OR Fed governor OR Fed president rates when:1d", 5, 30) +
         parse_rss("https://www.federalreserve.gov/feeds/press_all.xml", 4, 30)),
        ("Upcoming US week-ahead events",
         gnews("US economic calendar week ahead CPI OR Fed OR earnings when:3d", 5, 96)),
        ("Top 10 large-cap news", yfin_rss(top10, 14)),
        ("US market movers news", yfin_rss(movers[:10], 14)),
    ]

    # For movers with no Yahoo headline, do one combined Google News query for top 5.
    if movers:
        mq = " OR ".join(f"{t} stock" for t in movers[:5])
        buckets.append(("Top movers extra headlines", gnews(f"({mq}) when:1d", 8)))

    seen: set[str] = set()
    lines: list[str] = []
    # Map short ID -> (source_name, url) so the model cites exact verified URLs.
    url_map: dict[str, tuple[str, str]] = {}
    idx = 0
    for label, items in buckets:
        section_lines = []
        for it in items:
            key = re.sub(r"\W+", "", it["title"].lower())[:60]
            if key in seen:
                continue
            seen.add(key)
            idx += 1
            ref = f"R{idx}"
            url_map[ref] = (it["source"], it["url"])
            section_lines.append(f"[{ref}] ({it['source']}) {it['title']}")
        if section_lines:
            lines.append(f"## {label}")
            lines.extend(section_lines)
    text = "\n".join(lines)
    # Keep well inside GitHub Models free-tier 8K input token limit.
    if len(text) > 12000:
        text = text[:12000] + "\n...(truncated)"
    log(f"Gathered {idx} unique headlines ({len(text)} chars)")
    return text, url_map


# --------------------------------------------------------------------------
# GitHub Models (uses GITHUB_TOKEN, no external API key)
# --------------------------------------------------------------------------

def call_ai(system_prompt: str, user_prompt: str) -> str:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise RuntimeError("GITHUB_TOKEN is not set (needed for GitHub Models)")
    payload = {
        "model": AI_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.3,
        "response_format": {"type": "json_object"},
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    err = None
    for attempt in range(3):
        try:
            resp = http_post_json(AI_ENDPOINT, payload, headers=headers)
            return resp["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            err = f"HTTP {e.code}: {e.read()[:500]!r}"
        except Exception as e:
            err = repr(e)
        log(f"GitHub Models attempt {attempt + 1} failed: {err}")
        time.sleep(15 * (attempt + 1))
    raise RuntimeError(f"GitHub Models failed: {err}")


def parse_json(text: str) -> dict:
    s, e = text.find("{"), text.rfind("}")
    if s < 0 or e < 0:
        raise ValueError("no JSON object in model output")
    return json.loads(text[s:e + 1])


def fmt_pct(v) -> str:
    return "N/A" if v is None else f"{v:+.2f}%"


def feed_digest(feed: dict) -> str:
    lines = [f"Session date: {feed.get('session_date')}"]
    lines.append("Indices:")
    for r in feed.get("indices", []):
        lines.append(f"- {r['name']} ({r['ticker']}): {fmt_pct(r.get('change_pct'))}")
    lines.append("Large caps:")
    for r in feed.get("top10", []):
        lines.append(f"- {r['ticker']} ({r['name']}): {fmt_pct(r.get('change_pct'))}")
    lines.append("Treasury yields:")
    for k, y in (feed.get("yields") or {}).items():
        cb = y.get("change_bp")
        lines.append(f"- {k}: {y.get('yield')}% ({'N/A' if cb is None else f'{cb:+.1f}'} bp)")
    lines.append("Day gainers (movers):")
    for m in feed.get("movers", []):
        lines.append(f"- {m['ticker']} ({m['name']}): {fmt_pct(m.get('change_pct'))}")
    return "\n".join(lines)


def recent_calendar(feed: dict, now_utc: datetime, hours: int = 24) -> list[dict]:
    out = []
    for c in feed.get("calendar", []):
        try:
            dt = datetime.fromisoformat(c["datetime"])
        except Exception:
            continue
        if timedelta(0) <= now_utc - dt <= timedelta(hours=hours):
            out.append(c)
    return out


SYSTEM_PROMPT = (
    "You are a senior US equity and macro strategist writing for an institutional "
    "investor in Hong Kong. Return ONLY valid JSON matching the requested schema. "
    "Extract facts strictly from the provided market data, calendar, and headlines; "
    "never invent numbers, dates, or catalysts. Plain, natural English, terse and "
    "specific. No em dashes, no emoji, no AI filler words (delve, pivotal, "
    "underscores, landscape, notably, it's worth noting), no tidy groups of three, "
    "no wrap-up sentences."
)

NARRATIVE_PROMPT = """Today is {today_hkt} (Hong Kong). The US cash session covered is {session} (New York).

MARKET DATA (authoritative; copy figures exactly, never invent prices):
{digest}

US calendar entries released in the last 24 hours (from the data feed):
{calendar}

RECENT PUBLIC HEADLINES (each tagged [R#]; cite the matching ref ID in macro_data and fed_comments):
{headlines}

Rules:
- Only state catalysts or facts supported by the headlines or calendar above.
- Paraphrase in your own words; never copy headline text verbatim.
- Mover notes: 15 words or fewer, or exactly "No clear catalyst" if no headline explains the move.
- Large-cap, index, and yield notes: short; empty string "" if there was no specific news.
- macro_data: only releases from the last 24 hours, max 5. Set "ref" to the matching [R#] tag (e.g. "R3") or "" if none.
- fed_comments: only Fed officials' comments in the last 24 hours, max 5, each with "ref" set to the matching [R#] tag. If none in headlines, return [].
- events_to_watch: max 5 upcoming events with dates (YYYY-MM-DD).
- executive_summary: exactly 5 bullets, each under 30 words.
- sector_leadership: exactly 3 bullets.
- market_tone must be one of: Risk-on, Risk-off, Mixed.
- session_focus must be one of: Macro, Earnings, Rates, Sector leadership.

Return ONLY one JSON object in this exact shape:
{{
 "market_tone": "...",
 "session_focus": "...",
 "top_story": "one short line",
 "executive_summary": ["...", "...", "...", "...", "..."],
 "index_notes": {{"<index ticker>": "..."}},
 "yield_notes": {{"2y": "...", "5y": "...", "10y": "...", "30y": "..."}},
 "top10_notes": {{"<ticker>": "..."}},
 "mover_notes": {{"<ticker>": "..."}},
 "sector_leadership": ["...", "...", "..."],
 "macro_data": [{{"name": "...", "actual": "...", "forecast": "...", "source_name": "...", "ref": "R1"}}],
 "fed_comments": [{{"text": "...", "source_name": "...", "ref": "R2"}}],
 "events_to_watch": [{{"date": "YYYY-MM-DD", "text": "..."}}]
}}
"""


def build_narrative(feed: dict, session: date,
                    now_utc: datetime) -> tuple[dict, dict[str, tuple[str, str]]]:
    if os.environ.get("NARRATIVE_FILE"):
        with open(os.environ["NARRATIVE_FILE"], encoding="utf-8") as f:
            return json.load(f), {}
    headlines, url_map = gather_news(feed)
    cal = recent_calendar(feed, now_utc)
    cal_txt = "\n".join(
        f"- {c['title']} at {c['datetime']}: actual={c.get('actual')}, "
        f"forecast={c.get('forecast')}, previous={c.get('previous')}" for c in cal) or "(none)"
    prompt = NARRATIVE_PROMPT.format(
        today_hkt=now_utc.astimezone(HK).strftime("%Y-%m-%d %H:%M"),
        session=session.isoformat(),
        digest=feed_digest(feed),
        calendar=cal_txt,
        headlines=headlines or "(no headlines retrieved)",
    )
    text = call_ai(SYSTEM_PROMPT, prompt)
    nar = parse_json(text)
    blob = json.dumps(nar, ensure_ascii=False).lower()
    hits = [w for w in BANNED if w in blob]
    if hits or "\u2014" in blob:
        log(f"Style fix needed: {hits}")
        try:
            t2 = call_ai(
                "Return only valid JSON.",
                "Rewrite the string values in this JSON so they contain no em dashes and "
                f"none of these words: {', '.join(BANNED)}. Keep all facts, numbers, refs "
                "and keys unchanged.\n" + json.dumps(nar, ensure_ascii=False),
            )
            nar = parse_json(t2)
        except Exception as e:
            log(f"Style rewrite failed: {e}")
    return nar, url_map


def clean(s) -> str:
    s = "" if s is None else str(s)
    s = s.replace("\u2014", ", ").replace(" \u2013 ", ", ").replace("\u2013", "-")
    s = re.sub(r"\s+,", ",", s)
    return re.sub(r"[ \t]{2,}", " ", s).strip()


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


def bad(v) -> bool:
    return v is None


def num(v, nd: int = 2, sep: bool = False) -> str:
    return f"{v:,.{nd}f}" if sep else f"{v:.{nd}f}"


def render(feed: dict, nar: dict, session: date, now_utc: datetime,
           stale_warning: bool, link_for) -> str:
    tone = nar["market_tone"]
    focus = nar["session_focus"]
    parts: list[str] = []
    parts.append(f'<h1 style="font-size:21px;font-weight:700;margin:0 0 4px 0;color:#111827;">'
                 f'Daily market summary, {session.isoformat()}</h1>')
    if stale_warning:
        parts.append(p("Data feed was not refreshed within the last 4 hours; figures below "
                       "are from the most recent available feed.",
                       f"color:{RED};font-weight:600;"))
    parts.append(p(f"Market tone: <b>{esc(tone)}</b>. Session focus: <b>{esc(focus)}</b>",
                   "color:#374151;"))

    parts.append(h2("Executive summary"))
    parts.append(ul([esc(b) for b in nar.get("executive_summary", [])[:5]]))

    # Equities
    parts.append(h2("Equity market performance"))
    stale_hit = False
    rows = []
    notes = nar.get("index_notes", {})
    for r in feed.get("indices", []):
        st = r.get("stale") or bad(r.get("close")) or bad(r.get("change_pct"))
        stale_hit |= bool(st)
        close = "N/A*" if st else num(r["close"], 2, True)
        pct = "N/A*" if st else fmt_pct(r["change_pct"])
        col = "" if st else f"color:{color_for(r['change_pct'])};"
        rows.append([(esc(r.get("name")), "left", "white-space:nowrap;"),
                     (close, "right", "white-space:nowrap;"),
                     (pct, "right", col + "white-space:nowrap;"),
                     (esc(notes.get(r.get("ticker"), "")), "left", "")])
    parts.append(table([("Index", "left"), ("Close", "right"), ("% chg", "right"),
                        ("Note", "left")], rows))
    if stale_hit:
        parts.append(small("* stale feed"))

    # Yields
    parts.append(h2("Treasury yields"))
    rows, srcs, stale_hit = [], [], False
    ynotes = nar.get("yield_notes", {})
    for k in ("2y", "5y", "10y", "30y"):
        y = (feed.get("yields") or {}).get(k) or {}
        st = bad(y.get("yield")) or bad(y.get("change_bp")) or y.get("stale")
        stale_hit |= bool(st)
        cb = y.get("change_bp")
        col = "" if st else f"color:{color_for(cb)};"
        rows.append([(k, "left", ""),
                     ("N/A*" if st else num(y["yield"], 2), "right", ""),
                     ("N/A*" if st else f"{cb:+.1f}", "right", col),
                     (esc(ynotes.get(k, "")), "left", "")])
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
    tnotes = nar.get("top10_notes", {})
    for r in feed.get("top10", []):
        st = r.get("stale") or bad(r.get("close")) or bad(r.get("change_pct"))
        stale_hit |= bool(st)
        col = "" if st else f"color:{color_for(r['change_pct'])};"
        rows.append([(f"<b>{esc(r.get('ticker'))}</b>", "left", ""),
                     ("N/A*" if st else num(r["close"], 2, True), "right", ""),
                     ("N/A*" if st else fmt_pct(r["change_pct"]), "right",
                      col + "white-space:nowrap;"),
                     (esc(tnotes.get(r.get("ticker"), "")), "left", "")])
    parts.append(table([("Ticker", "left"), ("Close", "right"), ("% chg", "right"),
                        ("Note", "left")], rows))
    if stale_hit:
        parts.append(small("* stale feed"))

    # Movers
    parts.append(h2("US market movers"))
    rows, stale_hit = [], False
    mnotes = nar.get("mover_notes", {})
    for m in feed.get("movers", []):
        st = bad(m.get("change_pct"))
        stale_hit |= st
        rows.append([(f"<b>{esc(m.get('ticker'))}</b> "
                      f'<span style="color:{GREY};font-size:11px;">{esc(m.get("name"))}</span>',
                      "left", ""),
                     ("N/A*" if st else fmt_pct(m["change_pct"]), "right",
                      ("" if st else f"color:{color_for(m['change_pct'])};") + "white-space:nowrap;"),
                     (esc(mnotes.get(m.get("ticker")) or "No clear catalyst"), "left", "")])
    if rows:
        parts.append(table([("Ticker", "left"), ("% chg", "right"), ("Notes", "left")], rows))
    else:
        parts.append(p("N/A"))
    if stale_hit:
        parts.append(small("* stale feed"))

    parts.append(h2("Sector leadership"))
    parts.append(ul([esc(s) for s in nar.get("sector_leadership", [])[:3]]))

    parts.append(h2("Key macro data"))
    macro = nar.get("macro_data", [])[:5]
    if macro:
        parts.append(ul([f"{esc(m['name'])}: {esc(m.get('actual') or 'N/A')} vs "
                         f"{esc(m.get('forecast') or 'N/A')} ({link_for(m)})" for m in macro]))
    else:
        parts.append(p("No macro data released in the last 24 hours."))

    parts.append(h2("Fed comments"))
    fed = nar.get("fed_comments", [])[:5]
    if fed:
        parts.append(ul([f"{esc(f['text'])} ({link_for(f)})" for f in fed]))
    else:
        parts.append(p("No Fed commentary released in the last 24 hours."))

    parts.append(h2("Key data and events to watch"))
    ev = nar.get("events_to_watch", [])[:5]
    parts.append(ul([f"<b>{esc(e.get('date'))}</b>: {esc(e.get('text'))}" for e in ev])
                 if ev else p("N/A"))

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


def plain_text(feed: dict, nar: dict, session: date) -> str:
    lines = [f"Daily market summary, {session.isoformat()}",
             f"Market tone: {nar['market_tone']}. Session focus: {nar['session_focus']}", ""]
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
    lines += [f"- {clean(b)}" for b in nar.get("executive_summary", [])[:5]]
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
    subject_base = f"Daily market summary - Gemini, {session.isoformat()}"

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

    nar, url_map = build_narrative(feed, session, now_utc)
    if nar.get("market_tone") not in TONES:
        nar["market_tone"] = "Mixed"
    if nar.get("session_focus") not in FOCUSES:
        nar["session_focus"] = "Macro"

    cal = recent_calendar(feed, now_utc)
    for m in nar.get("macro_data", []):
        for c in cal:
            a_, b_ = c["title"].lower(), str(m.get("name", "")).lower()
            if a_ == b_ or a_ in b_ or b_ in a_:
                if c.get("actual") is not None:
                    m["actual"] = c["actual"]
                if c.get("forecast") is not None:
                    m["forecast"] = c["forecast"]
                break

    def link_for(item: dict) -> str:
        ref = str(item.get("ref") or "").strip().strip("[]")
        if ref in url_map:
            src, url = url_map[ref]
            return a(url, item.get("source_name") or src)
        url = item.get("url") or ""
        name = item.get("source_name") or "Source"
        if url.startswith(("http://", "https://")):
            return a(url, name)
        return esc(name)

    html_doc = render(feed, nar, session, now_utc, stale_warning, link_for)
    os.makedirs(OUT_DIR, exist_ok=True)
    fname = f"daily_market_summary_{session.isoformat()}.html"
    path = os.path.join(OUT_DIR, fname)
    with open(path, "w", encoding="utf-8") as f:
        f.write(html_doc)
    log(f"Wrote {path}")

    spx = next((r for r in feed.get("indices", []) if r.get("ticker") == "^GSPC"), {})
    ten = (feed.get("yields") or {}).get("10y") or {}
    summary(f"Market tone: {nar['market_tone']}")
    summary(f"S&P 500 {fmt_pct(spx.get('change_pct'))}; 10y "
            + ("N/A" if ten.get("change_bp") is None else
               f"{ten['yield']:.2f}% ({ten['change_bp']:+.1f} bp)"))
    summary(f"Top story: {clean(nar.get('top_story', 'N/A'))}")
    summary(f"Data: feed used ({reason}), session_date {feed.get('session_date')}, "
            f"generated_at_utc {feed.get('generated_at_utc')}")

    subject = f"{subject_base} ({nar['market_tone']})"
    if DRY_RUN:
        summary("Email: DRY_RUN, not sent")
        write_step_summary()
        return 0
    try:
        n, mid = send_email(subject, html_doc, plain_text(feed, nar, session), fname)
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
