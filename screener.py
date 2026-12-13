import json
import math
import sqlite3
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

WIB = timezone(timedelta(hours=7))
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "trading_log.db"

TICKER_ENDPOINTS = [
    "https://data-api.binance.vision/api/v3/ticker/24hr",
    "https://api.binance.com/api/v3/ticker/24hr",
]

KLINE_ENDPOINTS = [
    "https://data-api.binance.vision/api/v3/klines",
    "https://api.binance.com/api/v3/klines",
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
            headers={"User-Agent": "crypto-paper-trader-screener/2.1"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"Failed to fetch 24h tickers: {last_err}")


def _load_pump_dna() -> Dict[str, int]:
    """Load 1-year frequent-pumper counts from pump_bank_1y (if DB exists)."""
    if not DB_PATH.exists():
        return {}
    try:
        conn = sqlite3.connect(str(DB_PATH))
        rows = conn.execute(
            "SELECT symbol, COUNT(*) FROM pump_bank_1y GROUP BY symbol HAVING COUNT(*) >= 5"
        ).fetchall()
        conn.close()
        return {str(sym): int(cnt) for sym, cnt in rows}
    except Exception:
        return {}


def _calc_rsi_14(closes: List[float]) -> float:
    if len(closes) < 15:
        return 50.0
    gains = []
    losses = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[-14:]) / 14.0
    avg_loss = sum(losses[-14:]) / 14.0
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _fetch_1d_volume_radar(symbol: str) -> Optional[Dict[str, float]]:
    """Check T-1 / current 1d volume spike vs 20d avg + 1d RSI (based on 267-pump 1y study)."""
    query = urllib.parse.urlencode({"symbol": symbol, "interval": "1d", "limit": 23})
    for base_url in KLINE_ENDPOINTS:
        req = urllib.request.Request(
            f"{base_url}?{query}",
            headers={"User-Agent": "crypto-paper-trader-screener/2.1"},
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            if len(raw) < 10:
                return None
            closes = [float(c[4]) for c in raw]
            vols = [float(c[7]) for c in raw]  # quote asset volume (USDT)
            baseline = vols[:-2] if len(vols) > 5 else vols[:-1]
            avg_vol = sum(baseline) / max(len(baseline), 1)
            if avg_vol <= 0:
                return None
            vol_t1 = vols[-2] / avg_vol
            vol_now = vols[-1] / avg_vol
            vol_spike = max(vol_t1, vol_now)
            rsi_1d = _calc_rsi_14(closes[:-1] if len(closes) > 15 else closes)
            return {
                "vol_spike": round(vol_spike, 2),
                "vol_t1": round(vol_t1, 2),
                "rsi_1d": round(rsi_1d, 1),
            }
        except Exception:
            continue
    return None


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
            # Bucket 2A: Pre-Breakout & T-1 Volume Spike Radar (-2% to +20%, building pressure >= 55% of 24h range)
            if -2.0 <= change_pct <= 20.0 and pos_in_range >= 0.55:
                pb_score = (
                    math.log10(max(quote_vol, 1.0)) * 10.0
                    + pos_in_range * 35.0
                    + max(change_pct, 0.0) * 1.5
                )
                prebreakout_candidates.append(
                    {
                        "symbol": sym,
                        "base": base,
                        "score": pb_score,
                        "quote_vol": quote_vol,
                        "change_pct": change_pct,
                        "range_pct": range_pct,
                        "pos_in_range": pos_in_range,
                        "sub": "PRE_BREAKOUT",
                        "note": f"[PRE-BREAKOUT] PosHigh {pos_in_range*100:.0f}% | Vol ${quote_vol/1e6:.1f}M | Chg {change_pct:+.2f}%",
                    }
                )

            # Bucket 2B: Top 24h Gainers / Momentum Movers (penalize exhausted >+80% parabolics)
            if change_pct >= 5.0 or (range_pct >= 12.0 and quote_vol >= 10_000_000):
                parabolic_penalty = -40.0 if change_pct > 80.0 else 0.0
                mom_score = (
                    math.log10(max(quote_vol, 1.0)) * 8.0
                    + min(max(change_pct, 0.0), 60.0) * 2.5
                    + min(range_pct, 45.0) * 1.2
                    + parabolic_penalty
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

    # Enrich top 20 Pre-Breakout candidates with 1d T-1 Volume Spike Radar + Pump Bank DNA
    pump_dna = _load_pump_dna()
    for c in prebreakout_candidates[:20]:
        radar = _fetch_1d_volume_radar(c["symbol"])
        dna_cnt = pump_dna.get(c["symbol"], 0)
        if dna_cnt >= 5:
            c["score"] += 12.0
        if radar:
            vs = radar["vol_spike"]
            rsi_1d = radar["rsi_1d"]
            c["vol_spike_1d"] = vs
            c["rsi_1d"] = rsi_1d
            if vs >= 3.0:
                c["score"] += 45.0
                c["sub"] = "PRE_BREAKOUT_VOL3X"
            elif vs >= 2.2:
                c["score"] += 22.0
            if 42.0 <= rsi_1d <= 65.0:
                c["score"] += 15.0
            dna_tag = f" | DNA {dna_cnt}x/1y" if dna_cnt >= 5 else ""
            if vs >= 2.2:
                c["note"] = (
                    f"[RADAR PRA-LEDAKAN Vol {vs:.1f}x | RSI1d {rsi_1d:.0f}{dna_tag}] "
                    f"PosHigh {c['pos_in_range']*100:.0f}% | Chg {c['change_pct']:+.2f}%"
                )
            elif dna_cnt >= 5:
                c["note"] += f" | DNA {dna_cnt}x/1y"

    prebreakout_candidates.sort(key=lambda x: x["score"], reverse=True)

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
