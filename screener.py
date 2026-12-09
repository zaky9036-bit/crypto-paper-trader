import json
import math
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Tuple

WIB = timezone(timedelta(hours=7))

TICKER_ENDPOINTS = [
    "https://data-api.binance.vision/api/v3/ticker/24hr",
    "https://api.binance.com/api/v3/ticker/24hr",
]

EXCLUDED_BASES = {
    "USDC", "FDUSD", "TUSD", "USDP", "BUSD", "DAI", "EUR", "EURI", "AEUR",
    "PAXG", "XAUT", "USD1", "RLUSD", "USDE", "BFUSD", "PYUSD", "USTC",
    "WBTC", "WBETH", "BNSOL", "STETH", "CBETH", "TRY", "BRL", "GBP", "AUD",
    "RUB", "UAH", "ZAR", "NGN", "PLN", "RON", "ARS", "MXN", "JPY", "BIDR",
}

LOW_RISK_UNIVERSE = {
    "BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "LINK", "AVAX", "SUI", "TRX",
    "TON", "DOT", "LTC", "BCH", "NEAR", "UNI", "AAVE", "APT", "ARB", "OP",
    "HBAR", "TAO", "RENDER", "FET", "INJ", "ATOM", "ETC", "FIL", "ICP", "XLM",
    "ALGO", "VET", "MKR", "RUNE", "SEI", "TIA", "STX", "IMX", "GRT", "LDO",
}


def fetch_24h_tickers() -> List[Dict[str, Any]]:
    last_err = None
    for url in TICKER_ENDPOINTS:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "crypto-paper-trader-screener/2.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"Failed to fetch 24h tickers: {last_err}")


def _make_pair_cfg(
    symbol: str,
    base: str,
    risk_tier: str,
    metrics: Dict[str, Any],
    sub_strategy: str = "",
) -> Dict[str, Any]:
    is_low = risk_tier == "LOW_RISK"
    kw_extra = []
    if base == "BTC":
        kw_extra = ["bitcoin", "saylor", "microstrategy", "bitcoin etf", "blackrock"]
    elif base == "ETH":
        kw_extra = ["ethereum", "vitalik", "ether etf"]
    elif base == "SOL":
        kw_extra = ["solana"]
    elif base == "DOGE":
        kw_extra = ["dogecoin", "elon musk"]
    elif base == "LINK":
        kw_extra = ["chainlink"]
    elif base == "BNB":
        kw_extra = ["binance"]

    return {
        "symbol": symbol,
        "label": f"{base}/USDT",
        "keywords": list(dict.fromkeys([base.lower()] + kw_extra)),
        "risk_tier": risk_tier,
        "sub_strategy": sub_strategy,
        "sl_atr_mult": 1.4 if is_low else 1.7,
        "tp_atr_mult": 2.1 if is_low else 2.7,
        "max_candles_15m": 16,
        "max_candles_1h": 16,
        "screener_note": metrics["note"],
        "quote_volume_24h": round(metrics["quote_vol"], 0),
        "change_24h_pct": round(metrics["change_pct"], 2),
        "range_24h_pct": round(metrics["range_pct"], 2),
    }


def select_daily_pairs(
    n_low: int = 5,
    n_high: int = 5,
    n_high_prebreakout: int = 3,
    n_high_momentum: int = 2,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    tickers = fetch_24h_tickers()
    low_candidates = []
    prebreakout_candidates = []
    momentum_candidates = []

    for t in tickers:
        sym = t.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        base = sym[:-4]
        if (
            base in EXCLUDED_BASES
            or base.endswith("UP")
            or base.endswith("DOWN")
            or base.endswith("BULL")
            or base.endswith("BEAR")
        ):
            continue

        try:
            last_p = float(t["lastPrice"])
            high_p = float(t["highPrice"])
            low_p = float(t["lowPrice"])
            quote_vol = float(t["quoteVolume"])
            change_pct = float(t["priceChangePercent"])
            trades_cnt = int(t.get("count", 0))
        except Exception:
            continue

        if last_p <= 0 or low_p <= 0 or high_p <= low_p or quote_vol < 8_000_000 or trades_cnt < 5_000:
            continue

        range_pct = ((high_p - low_p) / low_p) * 100.0
        pos_in_range = (last_p - low_p) / (high_p - low_p)
        abs_chg = abs(change_pct)

        if base in LOW_RISK_UNIVERSE and quote_vol >= 25_000_000:
            vol_score = math.log10(max(quote_vol, 1.0)) * 10.0
            mom_score = min(abs_chg, 12.0) * 3.0 + min(range_pct, 12.0) * 1.5
            anchor_bonus = 1000.0 if base == "BTC" else 0.0
            total_score = anchor_bonus + vol_score + mom_score
            low_candidates.append(
                {
                    "symbol": sym,
                    "base": base,
                    "score": total_score,
                    "quote_vol": quote_vol,
                    "change_pct": change_pct,
                    "range_pct": range_pct,
                    "sub": "LOW_RISK",
                    "note": f"Vol 24h ${quote_vol/1e6:.1f}M | Chg {change_pct:+.2f}% | Range {range_pct:.1f}%",
                }
            )
        elif base not in LOW_RISK_UNIVERSE and quote_vol >= 8_000_000:
            # Bucket 2A: Pre-Breakout Hunter (early accumulation: +1.5% to +20%, pressing near 24h high >= 70%)
            if 1.5 <= change_pct <= 20.0 and pos_in_range >= 0.70:
                pb_score = (
                    math.log10(max(quote_vol, 1.0)) * 10.0
                    + pos_in_range * 40.0
                    + min(change_pct, 18.0) * 2.0
                )
                prebreakout_candidates.append(
                    {
                        "symbol": sym,
                        "base": base,
                        "score": pb_score,
                        "quote_vol": quote_vol,
                        "change_pct": change_pct,
                        "range_pct": range_pct,
                        "sub": "PRE_BREAKOUT",
                        "note": f"[PRE-BREAKOUT] PosHigh {pos_in_range*100:.0f}% | Vol ${quote_vol/1e6:.1f}M | Chg {change_pct:+.2f}%",
                    }
                )

            # Bucket 2B: Top 24h Gainers / Momentum Movers (existing rule)
            if change_pct >= 5.0 or (range_pct >= 12.0 and quote_vol >= 10_000_000):
                mom_score = (
                    math.log10(max(quote_vol, 1.0)) * 8.0
                    + max(change_pct, 0.0) * 2.5
                    + min(range_pct, 45.0) * 1.2
                )
                momentum_candidates.append(
                    {
                        "symbol": sym,
                        "base": base,
                        "score": mom_score,
                        "quote_vol": quote_vol,
                        "change_pct": change_pct,
                        "range_pct": range_pct,
                        "sub": "TOP_24H_MOVER",
                        "note": f"[TOP 24H] Vol ${quote_vol/1e6:.1f}M | Chg {change_pct:+.2f}% | Range {range_pct:.1f}%",
                    }
                )

    low_candidates.sort(key=lambda x: x["score"], reverse=True)
    prebreakout_candidates.sort(key=lambda x: x["score"], reverse=True)
    momentum_candidates.sort(key=lambda x: x["score"], reverse=True)

    picked_low = low_candidates[:n_low]
    picked_high: List[Dict[str, Any]] = []
    seen_high = set()

    # Pick 3 Pre-Breakout Hunter coins first
    for c in prebreakout_candidates:
        if len(picked_high) >= n_high_prebreakout:
            break
        if c["symbol"] not in seen_high:
            picked_high.append(c)
            seen_high.add(c["symbol"])

    # Pick 2 Top 24h Movers (deduplicated)
    for c in momentum_candidates:
        if len(picked_high) >= n_high_prebreakout + n_high_momentum:
            break
        if c["symbol"] not in seen_high:
            picked_high.append(c)
            seen_high.add(c["symbol"])

    # Fill any remaining high-risk slots if prebreakout pool was small
    for c in momentum_candidates + prebreakout_candidates:
        if len(picked_high) >= n_high:
            break
        if c["symbol"] not in seen_high:
            picked_high.append(c)
            seen_high.add(c["symbol"])

    pairs = [
        _make_pair_cfg(c["symbol"], c["base"], "LOW_RISK", c, sub_strategy="LOW_RISK")
        for c in picked_low
    ] + [
        _make_pair_cfg(c["symbol"], c["base"], "HIGH_RISK", c, sub_strategy=c["sub"])
        for c in picked_high
    ]

    meta = {
        "date_wib": datetime.now(WIB).strftime("%Y-%m-%d"),
        "selected_at_wib": datetime.now(WIB).isoformat(timespec="seconds"),
        "low_risk": [
            {
                "symbol": c["symbol"],
                "sub": c["sub"],
                "change_24h_pct": round(c["change_pct"], 2),
                "range_24h_pct": round(c["range_pct"], 2),
                "vol_m": round(c["quote_vol"] / 1e6, 1),
            }
            for c in picked_low
        ],
        "high_risk": [
            {
                "symbol": c["symbol"],
                "sub": c["sub"],
                "change_24h_pct": round(c["change_pct"], 2),
                "range_24h_pct": round(c["range_pct"], 2),
                "vol_m": round(c["quote_vol"] / 1e6, 1),
            }
            for c in picked_high
        ],
    }
    return pairs, meta


if __name__ == "__main__":
    pairs, meta = select_daily_pairs()
    print(json.dumps(meta, indent=2, ensure_ascii=False))
