# Price Alert App

A desktop app that tracks stock and crypto prices, charts them, tracks a portfolio,
and pops up alerts when your conditions are met.

## Run it

```
pip install -r requirements.txt
python app.py            # live prices (Yahoo Finance + CoinGecko)
python app.py --demo     # simulated prices, works offline
```

Needs Python 3.9+. On Linux, also run `sudo apt install python3-tk`.

## Features

| Tab | What it does |
|---|---|
| **Dashboard** | Live watchlist (price, change %, day high/low, volume, green/red), add/remove symbols, chart with 20/50-day averages, alert levels and RSI |
| **Alerts** | Price above/below, day move ≥ %, RSI above/below, volume spike; fire once and re-arm automatically |
| **Portfolio** | Holdings with live value and profit/loss, plus totals |
| **Alert history** | Every alert that fired, also saved to CSV |
| **Toolbar** | USD/EUR switch, check interval, sound on/off, refresh, daily summary (exportable to CSV) |

Alerts show a pop-up, play a sound (high = up, low = down), and send a system notification if `plyer` is installed.

## Files

| File | Purpose |
|---|---|
| `app.py` | The window (Tkinter) |
| `core.py` | Data sources, indicators (RSI, volume ratio), alert logic, portfolio maths, chart, storage |
| `app_data.json` | Your watchlist, alerts, holdings and settings (created automatically) |
| `app_data_prices.csv` | Every price check, timestamped |
| `app_data_alerts.csv` | Alert history |

Demo mode uses `demo_data*` files instead, so it never mixes with your real data.

## Symbols

- **Stocks:** Yahoo Finance tickers, e.g. `AAPL`, `MSFT`, `^GSPC`, `VOD.L`
- **Crypto:** CoinGecko ids, e.g. `bitcoin`, `ethereum`, `solana` (the id is in the coin's coingecko.com URL)

## Notes

- Yahoo data is unofficial and can be delayed up to ~15 minutes.
- CoinGecko's free API is rate-limited; keep the interval at 30 seconds or more for live data.
- Only USD↔EUR conversion is supported; stocks in other currencies are shown in their own currency.
- This is a personal project, not financial advice. Prices can be delayed or wrong, so don't trade on them alone.

