# Crypto Paper-Trader (24/7 GitHub Actions)

Automated paper-trading logger & self-evaluator for **BTC/USDT (Low Risk)** and **DOGE/USDT (High Risk)** on **15m** and **1h** timeframes using Binance public klines API + SQLite.

## How It Works
- **GitHub Actions** runs every 15 minutes 24/7 (`.github/workflows/paper_trader.yml`), even when your local PC is turned off.
- `engine.py` evaluates all `OPEN` trades (with catchup & 0.2% round-trip fee simulation), classifies `LOSS` causes, and scans the latest closed 15m/1h candles (`BUY` / `SELL` / `WAIT`).
- `report.py` generates daily, weekly, and all-time HTML dashboards in `reports/`.
- Results are committed automatically to `trading_log.db` and `reports/`.
