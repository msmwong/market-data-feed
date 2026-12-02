# market-data-feed

End-of-day US market data for the Daily Market Summary.

A GitHub Actions job runs `fetch_data.py` at 21:23 UTC Monday to Friday
(05:23 Hong Kong time, Tuesday to Saturday), after the US close. It writes:

- `data/latest.json`: the most recent session
- `data/YYYY-MM-DD.json`: one file per session, kept as history

The Daily Market Summary scheduled task in Claude clones this repo and takes
every index level, yield, large-cap close and mover from `latest.json`, so the
numbers in the report come from data feeds and not from web pages.

## What's in the file

| Key | Contents | Source |
|---|---|---|
| `indices` | S&P 500, Dow, Nasdaq Composite, Russell 2000: close, previous close, % change | Yahoo Finance via yfinance |
| `top10` | NVDA, GOOG, AAPL, MSFT, SPCX, AMZN, META, TSLA, AVGO, MU: same fields | Yahoo Finance via yfinance |
| `yields` | 2y, 5y, 10y, 30y: yield, previous, change in bp | U.S. Treasury par yield curve when reachable; otherwise Yahoo ^FVX/^TNX/^TYX and CNBC US2Y (or FRED DGS2) |
| `movers` | Top 10 day gainers, price >= $5 and market cap >= $2bn | Yahoo Finance day_gainers screener |
| `calendar` | This week's USD high/medium-impact releases with actual / forecast / previous | Forex Factory |
| `errors` | Anything that failed or looked stale | |

Closes are regular-session closes. `% change` is computed from the last two
daily closes. A row whose last close is not the same day as the S&P 500 gets
`"stale": true`.

## Running it by hand

Actions tab -> "Fetch market data" -> Run workflow. Or locally:

```
pip install -r requirements.txt
python fetch_data.py
```

## Changing the stock list

Edit `TOP10` (or `INDICES`) at the top of `fetch_data.py` and commit. Update
the ticker list in the Daily Market Summary task prompt to match.
