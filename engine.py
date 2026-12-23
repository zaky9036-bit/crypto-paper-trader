import argparse
import json
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from db import (
    get_latest_intel,
    get_latest_watchlist,
    get_open_predictions,
    has_open_position,
    init_db,
    save_daily_watchlist,
    save_intel_snapshot,
    save_prediction,
    save_snapshot,
    update_prediction_result,
)
from intel import collect_market_intel
from screener import select_daily_pairs
from shared_brain import check_shared_brain_block, get_sim_learner_profile, load_shared_brain

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LEARNED_PATH = BASE_DIR / "learned_params.json"
WIB = timezone(timedelta(hours=7))


def load_learned_params() -> Dict[str, Any]:
    if LEARNED_PATH.exists():
        try:
            return json.loads(LEARNED_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"min_volume_ratio": 1.30, "buy_threshold_adj": 0, "sell_threshold_adj": 0}


def load_config() -> Dict[str, Any]:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def maybe_rotate_daily_pairs(cfg: Dict[str, Any], force: bool = False) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    today_wib = now_wib().strftime("%Y-%m-%d")
    if not force and cfg.get("watchlist_date_wib") == today_wib and get_latest_watchlist() is not None:
        return cfg, None
    try:
        pairs, meta = select_daily_pairs(n_low=5, n_high=5)
        if len(pairs) >= 6:
            cfg["pairs"] = pairs
            cfg["watchlist_date_wib"] = today_wib
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2, ensure_ascii=False)
            save_daily_watchlist(meta)
            return cfg, meta
    except Exception:
        pass
    return cfg, None


def now_wib() -> datetime:
    return datetime.now(WIB)


def ms_to_wib_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000.0, tz=WIB).isoformat(timespec="seconds")


def fetch_klines(
    symbol: str,
    interval: str,
    endpoints: List[str],
    limit: int = 120,
    start_time_ms: Optional[int] = None,
) -> List[Dict[str, Any]]:
    params: Dict[str, Any] = {
        "symbol": symbol,
        "interval": interval,
        "limit": limit,
    }
    if start_time_ms is not None:
        params["startTime"] = start_time_ms
    query = urllib.parse.urlencode(params)

    last_err: Optional[Exception] = None
    for base_url in endpoints:
        url = f"{base_url}?{query}"
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "crypto-paper-trader/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
                candles = []
                for c in raw:
                    candles.append(
                        {
                            "open_time": int(c[0]),
                            "open": float(c[1]),
                            "high": float(c[2]),
                            "low": float(c[3]),
                            "close": float(c[4]),
                            "volume": float(c[5]),
                            "close_time": int(c[6]),
                        }
                    )
                return candles
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"Failed to fetch klines for {symbol} {interval}: {last_err}")


def calc_ema(values: List[float], period: int) -> List[float]:
    if not values:
        return []
    k = 2.0 / (period + 1)
    ema = [values[0]]
    for v in values[1:]:
        ema.append(v * k + ema[-1] * (1.0 - k))
    return ema


def calc_rsi(closes: List[float], period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    gains = []
    losses = []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def calc_atr(candles: List[Dict[str, Any]], period: int = 14) -> float:
    if len(candles) < period + 1:
        return 0.0
    trs = []
    for i in range(1, len(candles)):
        h = candles[i]["high"]
        l = candles[i]["low"]
        pc = candles[i - 1]["close"]
        tr = max(h - l, abs(h - pc), abs(l - pc))
        trs.append(tr)
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def calc_macd(closes: List[float]) -> Tuple[float, float, float]:
    ema12 = calc_ema(closes, 12)
    ema26 = calc_ema(closes, 26)
    macd_line = [a - b for a, b in zip(ema12, ema26)]
    signal_line = calc_ema(macd_line, 9)
    hist = macd_line[-1] - signal_line[-1]
    return macd_line[-1], signal_line[-1], hist


def analyze_candles(candles: List[Dict[str, Any]]) -> Dict[str, Any]:
    # Use closed candles (exclude the currently forming last candle)
    closed = candles[:-1] if len(candles) > 2 else candles
    closes = [c["close"] for c in closed]
    vols = [c["volume"] for c in closed]

    ema9 = calc_ema(closes, 9)
    ema21 = calc_ema(closes, 21)
    ema50 = calc_ema(closes, 50)
    ema200 = calc_ema(closes, 200) if len(closes) >= 200 else ema50
    rsi = calc_rsi(closes, 14)
    atr = calc_atr(closed, 14)
    macd_val, macd_sig, macd_hist = calc_macd(closes)

    avg_vol20 = sum(vols[-21:-1]) / 20.0 if len(vols) >= 21 else (sum(vols) / max(len(vols), 1))
    vol_ratio = vols[-1] / avg_vol20 if avg_vol20 > 0 else 1.0

    last = closed[-1]
    prev = closed[-2] if len(closed) >= 2 else last

    # Trend classification
    if ema9[-1] > ema21[-1] > ema50[-1] and last["close"] > ema21[-1]:
        trend = "BULLISH"
    elif ema9[-1] < ema21[-1] < ema50[-1] and last["close"] < ema21[-1]:
        trend = "BEARISH"
    else:
        trend = "SIDEWAYS"

    # Macro 4h trend classification (using EMA50 & EMA200)
    if last["close"] > ema200[-1] and ema21[-1] > ema50[-1]:
        macro_trend = "BULLISH"
    elif last["close"] < ema200[-1] and ema21[-1] < ema50[-1]:
        macro_trend = "BEARISH"
    else:
        macro_trend = "SIDEWAYS"

    return {
        "candle": last,
        "prev_candle": prev,
        "ema9": ema9[-1],
        "ema21": ema21[-1],
        "ema50": ema50[-1],
        "ema200": ema200[-1],
        "ema9_prev": ema9[-2] if len(ema9) >= 2 else ema9[-1],
        "ema21_prev": ema21[-2] if len(ema21) >= 2 else ema21[-1],
        "rsi": rsi,
        "atr": atr,
        "macd_hist": macd_hist,
        "vol_ratio": vol_ratio,
        "trend": trend,
        "macro_trend": macro_trend,
    }


def _is_stophunt_window_wib(close_time_ms: int) -> bool:
    dt = datetime.fromtimestamp(close_time_ms / 1000.0, tz=WIB)
    mins = dt.hour * 60 + dt.minute
    # Block 06:00 - 07:30 WIB (23:00 - 00:30 UTC daily candle rollover stop-hunt window)
    return 360 <= mins <= 450


def generate_signal(
    metrics: Dict[str, Any],
    trend_1h: str,
    pair_cfg: Dict[str, Any],
    timeframe: str,
    coin_intel: Optional[Dict[str, Any]] = None,
    fng_value: int = 50,
    trend_4h: str = "SIDEWAYS",
    macro_bias: str = "NEUTRAL",
) -> Dict[str, Any]:
    c = metrics["candle"]
    close = c["close"]
    atr = metrics["atr"]
    rsi = metrics["rsi"]
    ema9 = metrics["ema9"]
    ema21 = metrics["ema21"]
    ema50 = metrics["ema50"]
    macd_hist = metrics["macd_hist"]
    vol_ratio = metrics["vol_ratio"]
    tf_trend = metrics["trend"]

    sl_mult = pair_cfg["sl_atr_mult"]
    tp_mult = pair_cfg["tp_atr_mult"]

    # 0a. Block daily rollover stop-hunt window (06:00 - 07:30 WIB)
    if _is_stophunt_window_wib(c["close_time"]):
        return {
            "signal": "WAIT",
            "entry_price": close,
            "tp_price": None,
            "sl_price": None,
            "confidence": 10,
            "reason": "v3.0 Filter: jam transisi daily candle (06:00–07:30 WIB) rawan stop-hunt/wick.",
            "status": "SKIPPED",
        }

    # 0b. Volatility sanity check (also block extreme parabolic 15m traps like ATUSDT +267% where ATR > 5.5%)
    atr_pct = (atr / close) * 100.0 if close > 0 else 0.0
    if atr_pct < 0.15:
        return {
            "signal": "WAIT",
            "entry_price": close,
            "tp_price": None,
            "sl_price": None,
            "confidence": 15,
            "reason": f"v3.2 Filter: volatilitas terlalu rendah (ATR {atr_pct:.2f}%), rawan habis di fee.",
            "status": "SKIPPED",
        }
    chg_24h = float(pair_cfg.get("change_24h_pct") or 0.0)
    if timeframe == "15m" and (atr_pct > 5.5 or chg_24h > 100.0):
        return {
            "signal": "WAIT",
            "entry_price": close,
            "tp_price": None,
            "sl_price": None,
            "confidence": 15,
            "reason": f"v3.2 Anti-Parabolic Filter: 15m terlalu ekstrem (ATR {atr_pct:.2f}%, Chg24j {chg_24h:+.1f}%), rawan banting SL besar.",
            "status": "SKIPPED",
        }

    buy_score = 0
    sell_score = 0
    reasons_buy = []
    reasons_sell = []

    # 1. Macro 4h trend alignment (heavyweight)
    if trend_4h == "BULLISH":
        buy_score += 25
        reasons_buy.append("Tren 4h BULLISH (di atas EMA200)")
    elif trend_4h == "BEARISH":
        sell_score += 25
        reasons_sell.append("Tren 4h BEARISH (di bawah EMA200)")

    # 2. 1h trend alignment
    if trend_1h == "BULLISH":
        buy_score += 20
        reasons_buy.append("Tren 1h BULLISH")
    elif trend_1h == "BEARISH":
        sell_score += 20
        reasons_sell.append("Tren 1h BEARISH")

    # 3. Pullback zone near EMA21 (stop chasing tops/bottoms!)
    dist_ema21 = (close - ema21) / atr if atr > 0 else 0.0
    in_buy_pullback = -0.5 <= dist_ema21 <= 1.0 and close > ema50
    in_sell_pullback = -1.0 <= dist_ema21 <= 0.5 and close < ema50

    if in_buy_pullback and ema9 >= ema21:
        buy_score += 20
        reasons_buy.append(f"Pullback sehat dekat EMA21 ({dist_ema21:+.2f} ATR)")
    if in_sell_pullback and ema9 <= ema21:
        sell_score += 20
        reasons_sell.append(f"Pullback bearish dekat EMA21 ({dist_ema21:+.2f} ATR)")

    # 4. Pullback RSI sweet spot (avoid overbought BUY >= 60 and oversold SELL <= 40)
    if 38 <= rsi <= 58:
        buy_score += 18
        reasons_buy.append(f"RSI zona pullback ({rsi:.1f})")
    if 42 <= rsi <= 62:
        sell_score += 18
        reasons_sell.append(f"RSI zona pullback bearish ({rsi:.1f})")

    # 5. MACD momentum + Volume confirmation
    if macd_hist > 0:
        buy_score += 10
        reasons_buy.append("MACD positif")
    elif macd_hist < 0:
        sell_score += 10
        reasons_sell.append("MACD negatif")

    if vol_ratio >= 1.15:
        if c["close"] > c["open"]:
            buy_score += 15
            reasons_buy.append(f"Volume konfirmasi beli ({vol_ratio:.2f}x)")
        elif c["close"] < c["open"]:
            sell_score += 15
            reasons_sell.append(f"Volume konfirmasi jual ({vol_ratio:.2f}x)")

    # 6. News & Smart Money Sentiment Modifier
    news_score = int((coin_intel or {}).get("score", 0))
    if news_score >= 15:
        buy_score += 7
        reasons_buy.append(f"Berita/Smart-Money positif ({news_score:+d})")
    elif news_score <= -15:
        sell_score += 7
        reasons_sell.append(f"Berita negatif/FUD ({news_score:+d})")

    # Load MAIN_V33 independent learner profile directly from trading_log.db (fallback to learned_params.json)
    lp = load_learned_params()
    db_prof = get_sim_learner_profile("MAIN_V33")
    min_vol = float(db_prof.get("min_vol_ratio") or lp.get("min_volume_ratio", 1.30))
    buy_adj = int(db_prof.get("buy_score_adj") if db_prof.get("sample_trades", 0) > 0 else lp.get("buy_threshold_adj", 0))
    sell_adj = int(db_prof.get("sell_score_adj") if db_prof.get("sample_trades", 0) > 0 else lp.get("sell_threshold_adj", 0))

    # Hard Macro, Strict Alignment (NO 1h SIDEWAYS!), Pullback & v3.3 Anti-Parabolic BUY Gate (block BUY if Chg24h > +35%)
    buy_allowed = (
        trend_4h == "BULLISH"
        and trend_1h == "BULLISH"
        and not (timeframe == "15m" and macro_bias == "BEARISH")
        and chg_24h <= 35.0
        and in_buy_pullback
        and (38 <= rsi <= 58)
        and vol_ratio >= min_vol
        and c["close"] > c["open"]
    )
    # Anti-Short-at-Bottom: in extreme panic (F&G <= 12), require stronger volume >= 1.6x to SELL
    min_sell_vol = max(min_vol, 1.60) if fng_value <= 12 else min_vol
    sell_allowed = (
        trend_4h == "BEARISH"
        and trend_1h == "BEARISH"
        and not (timeframe == "15m" and macro_bias == "BULLISH")
        and in_sell_pullback
        and (42 <= rsi <= 62)
        and vol_ratio >= min_sell_vol
        and c["close"] < c["open"]
    )

    buy_threshold = (82 if fng_value <= 20 else 78) + buy_adj
    sell_threshold = (92 if fng_value <= 12 else (82 if fng_value >= 80 else 78)) + sell_adj

    if buy_allowed and buy_score >= buy_threshold and buy_score > sell_score + 20:
        sl = close - atr * sl_mult
        tp = close + atr * tp_mult
        return {
            "signal": "BUY",
            "entry_price": close,
            "tp_price": round(tp, 8),
            "sl_price": round(sl, 8),
            "confidence": min(buy_score, 95),
            "reason": "; ".join(reasons_buy),
            "status": "OPEN",
        }

    if sell_allowed and sell_score >= sell_threshold and sell_score > buy_score + 20:
        sl = close + atr * sl_mult
        tp = close - atr * tp_mult
        return {
            "signal": "SELL",
            "entry_price": close,
            "tp_price": round(tp, 8),
            "sl_price": round(sl, 8),
            "confidence": min(sell_score, 95),
            "reason": "; ".join(reasons_sell),
            "status": "OPEN",
        }

    return {
        "signal": "WAIT",
        "entry_price": close,
        "tp_price": None,
        "sl_price": None,
        "confidence": max(buy_score, sell_score),
        "reason": f"v3.0 Filter: belum masuk zona pullback/tren (4h={trend_4h}, 1h={trend_1h}, {timeframe}={tf_trend}, RSI={rsi:.1f}, distEMA21={dist_ema21:+.2f}ATR, vol={vol_ratio:.2f}x, macro={macro_bias}, BUY={buy_score}/{buy_threshold} SELL={sell_score}/{sell_threshold}).",
        "status": "SKIPPED",
    }


def classify_loss(
    pred: Dict[str, Any],
    candles_after: List[Dict[str, Any]],
    hit_idx: int,
) -> Tuple[str, str]:
    hit_c = candles_after[hit_idx]
    signal = pred["signal"]
    entry = pred["entry_price"]
    sl = pred["sl_price"]
    tp = pred["tp_price"]

    # Check if price later moved toward TP (stop-hunt / SL too tight)
    later = candles_after[hit_idx + 1 :]
    reversed_to_tp = False
    for c in later:
        if signal == "BUY" and c["high"] >= tp:
            reversed_to_tp = True
            break
        if signal == "SELL" and c["low"] <= tp:
            reversed_to_tp = True
            break

    if reversed_to_tp:
        return (
            "STOP_HUNT_SL_SEMPIT",
            "Harga sempat kena SL lalu berbalik arah menuju TP. Indikasi SL terlalu sempit atau terkena wick/stop-hunt.",
        )

    if hit_idx == 0:
        return (
            "FAKEOUT_ENTRY_TERLALU_CEPAT",
            "Langsung kena SL di candle pertama setelah entry. Kemungkinan sinyal breakout palsu (fakeout) atau momentum sudah habis.",
        )

    if pred.get("trend_1h") == "SIDEWAYS":
        return (
            "MARKET_SIDEWAYS",
            "Tren 1h sedang sideways/choppy sehingga arah harga bolak-balik tanpa follow-through.",
        )

    if pred.get("volume_ratio") is not None and pred["volume_ratio"] < 0.85:
        return (
            "VOLUME_LEMAH",
            f"Volume saat entry rendah ({pred['volume_ratio']:.2f}x rata-rata), kurang dorongan untuk mencapai TP.",
        )

    body = abs(hit_c["close"] - hit_c["open"])
    rng = max(hit_c["high"] - hit_c["low"], 1e-12)
    if (body / rng) > 0.75:
        return (
            "REVERSAL_MOMENTUM_KUAT",
            "Terjadi candle pembalikan besar yang langsung menembus SL (kemungkinan news/lonjakan volatilitas mendadak).",
        )

    return (
        "TREND_BERUBAH",
        f"Struktur harga berubah melawan posisi {signal} (entry {entry}, SL {sl}) sebelum sempat menyentuh TP.",
    )


def evaluate_open_trades(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    open_trades = get_open_predictions()
    fee_pct = float(cfg.get("fee_round_trip_pct", 0.2))
    endpoints = cfg["binance_endpoints"]
    results = []

    for pred in open_trades:
        symbol = pred["symbol"]
        tf = pred["timeframe"]

        # Pure TP & SL mode (no time expiry): scan all closed candles since entry (up to 1000 candles per page)
        tf_ms = 15 * 60 * 1000 if tf == "15m" else 60 * 60 * 1000
        start_ms = pred["candle_open_time_ms"] + tf_ms
        now_ms = int(now_wib().timestamp() * 1000)

        closed_after: List[Dict[str, Any]] = []
        cursor_ms = start_ms
        for _ in range(5):  # Up to 5,000 candles (~52 days on 15m, ~208 days on 1h)
            batch = fetch_klines(symbol, tf, endpoints, limit=1000, start_time_ms=cursor_ms)
            if not batch:
                break
            batch_closed = [c for c in batch if c["close_time"] <= now_ms]
            closed_after.extend(batch_closed)
            if len(batch) < 1000:
                break
            cursor_ms = batch[-1]["open_time"] + tf_ms

        if not closed_after:
            continue

        signal = pred["signal"]
        entry = pred["entry_price"]
        tp = pred["tp_price"]
        sl = pred["sl_price"]

        outcome = None
        exit_price = None
        exit_time = None
        hit_idx = -1

        for idx, c in enumerate(closed_after):
            if signal == "BUY":
                hit_sl = c["low"] <= sl
                hit_tp = c["high"] >= tp
            else:
                hit_sl = c["high"] >= sl
                hit_tp = c["low"] <= tp

            # Conservative rule: if both hit in same candle, count as LOSS
            if hit_sl:
                outcome = "LOSS"
                exit_price = sl
                exit_time = ms_to_wib_iso(c["close_time"])
                hit_idx = idx
                break
            if hit_tp:
                outcome = "WIN"
                exit_price = tp
                exit_time = ms_to_wib_iso(c["close_time"])
                hit_idx = idx
                break

        if outcome is None:
            continue

        if signal == "BUY":
            pnl_gross = ((exit_price - entry) / entry) * 100.0
        else:
            pnl_gross = ((entry - exit_price) / entry) * 100.0
        pnl_net = pnl_gross - fee_pct

        loss_cat = None
        loss_note = None
        win_note = None
        if outcome == "LOSS":
            loss_cat, loss_note = classify_loss(pred, closed_after, hit_idx)
        elif outcome == "WIN":
            win_note = (
                f"MENANG +{pnl_net:.2f}% ({pred['signal']} {symbol} {tf}) dalam {hit_idx + 1} candle · "
                f"1h={pred.get('trend_1h')}, RSI={pred.get('rsi')}, Vol={pred.get('volume_ratio')}x · "
                f"Alasan: {pred.get('reason')}"
            )

        eval_ts = now_wib().isoformat(timespec="seconds")
        update_prediction_result(
            pred_id=pred["id"],
            status=outcome,
            exit_price=round(exit_price, 8),
            exit_time=exit_time,
            pnl_gross_pct=round(pnl_gross, 4),
            pnl_net_pct=round(pnl_net, 4),
            loss_category=loss_cat,
            loss_analysis=loss_note,
            evaluated_at=eval_ts,
            win_analysis=win_note,
        )
        results.append(
            {
                "id": pred["id"],
                "symbol": symbol,
                "timeframe": tf,
                "signal": signal,
                "status": outcome,
                "entry": entry,
                "exit": round(exit_price, 8),
                "pnl_net_pct": round(pnl_net, 3),
                "loss_category": loss_cat,
                "loss_analysis": loss_note,
            }
        )

    return results


def get_or_refresh_intel(cfg: Dict[str, Any], max_age_minutes: int = 45) -> Dict[str, Any]:
    latest = get_latest_intel()
    if latest and latest.get("recorded_at"):
        try:
            prev_dt = datetime.fromisoformat(latest["recorded_at"])
            if (now_wib() - prev_dt) < timedelta(minutes=max_age_minutes):
                return latest
        except Exception:
            pass
    intel = collect_market_intel(cfg["pairs"])
    save_intel_snapshot(intel)
    return intel


def scan_market(cfg: Dict[str, Any], catchup_15m: int = 72, catchup_1h: int = 18) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    endpoints = cfg["binance_endpoints"]
    new_records = []
    ts_now = now_wib().isoformat(timespec="seconds")

    intel = get_or_refresh_intel(cfg)
    fng_val = int(intel.get("fear_greed", {}).get("value", 50))
    macro_bias = str(intel.get("macro_bias", "NEUTRAL"))
    coin_sent_map = intel.get("coin_sentiment", {})
    shared_brain = load_shared_brain()

    for pair in cfg["pairs"]:
        symbol = pair["symbol"]
        risk_tier = pair["risk_tier"]
        c_intel = coin_sent_map.get(symbol, {})

        # Fetch 4h (for EMA200 macro filter), 1h, and 15m with enough history for 18h deep catchup
        candles_4h = fetch_klines(symbol, "4h", endpoints, limit=230)
        candles_1h = fetch_klines(symbol, "1h", endpoints, limit=160)
        candles_15m = fetch_klines(symbol, "15m", endpoints, limit=180)

        closed_4h = candles_4h[:-1] if len(candles_4h) > 2 else candles_4h
        closed_1h = candles_1h[:-1] if len(candles_1h) > 2 else candles_1h
        closed_15m = candles_15m[:-1] if len(candles_15m) > 2 else candles_15m

        def trend_4h_at(close_time_ms: int) -> str:
            sub = [c for c in closed_4h if c["close_time"] <= close_time_ms]
            if len(sub) < 60:
                sub = closed_4h
            return analyze_candles(sub + [sub[-1]])["macro_trend"]

        def trend_1h_at(close_time_ms: int) -> str:
            sub = [c for c in closed_1h if c["close_time"] <= close_time_ms]
            if len(sub) < 55:
                sub = closed_1h
            return analyze_candles(sub + [sub[-1]])["trend"]

        for tf, closed_all, n_back in [("15m", closed_15m, catchup_15m), ("1h", closed_1h, catchup_1h)]:
            total = len(closed_all)
            start_idx = max(55, total - n_back)
            for idx in range(start_idx, total):
                slice_candles = closed_all[: idx + 1]
                metrics = analyze_candles(slice_candles + [slice_candles[-1]])
                c = metrics["candle"]
                trend_1h = trend_1h_at(c["close_time"]) if tf == "15m" else metrics["trend"]
                trend_4h = trend_4h_at(c["close_time"])

                save_snapshot(
                    {
                        "recorded_at": ts_now,
                        "candle_open_time_ms": c["open_time"],
                        "symbol": symbol,
                        "timeframe": tf,
                        "open_price": c["open"],
                        "high_price": c["high"],
                        "low_price": c["low"],
                        "close_price": c["close"],
                        "volume": c["volume"],
                        "rsi": round(metrics["rsi"], 2),
                        "ema_fast": round(metrics["ema9"], 8),
                        "ema_slow": round(metrics["ema21"], 8),
                        "atr": round(metrics["atr"], 8),
                    }
                )

                sig = generate_signal(
                    metrics,
                    trend_1h,
                    pair,
                    tf,
                    coin_intel=c_intel,
                    fng_value=fng_val,
                    trend_4h=trend_4h,
                    macro_bias=macro_bias,
                )

                candle_ts = ms_to_wib_iso(c["close_time"])

                # Cross-Simulation Shared Brain Guard (block toxic / post-overpump / recent-SL coins across all sims)
                if sig["signal"] in ("BUY", "SELL"):
                    sb_block = check_shared_brain_block(symbol, sig["signal"], ref_time_wib=candle_ts, brain=shared_brain)
                    if sb_block:
                        sig = {
                            "signal": "WAIT",
                            "entry_price": sig["entry_price"],
                            "tp_price": None,
                            "sl_price": None,
                            "confidence": sig["confidence"],
                            "reason": sb_block,
                            "status": "SKIPPED",
                        }

                # Anti-stacking lock: max 1 OPEN position per (symbol, timeframe)
                if sig["signal"] in ("BUY", "SELL") and has_open_position(symbol, tf):
                    sig = {
                        "signal": "WAIT",
                        "entry_price": sig["entry_price"],
                        "tp_price": None,
                        "sl_price": None,
                        "confidence": sig["confidence"],
                        "reason": f"Anti-stacking aktif: sudah ada posisi OPEN untuk {symbol} ({tf}), tidak menumpuk entry baru.",
                        "status": "SKIPPED",
                    }
                row = {
                    "created_at": candle_ts,
                    "candle_open_time_ms": c["open_time"],
                    "symbol": symbol,
                    "risk_tier": risk_tier,
                    "timeframe": tf,
                    "signal": sig["signal"],
                    "entry_price": round(sig["entry_price"], 8),
                    "tp_price": sig["tp_price"],
                    "sl_price": sig["sl_price"],
                    "atr": round(metrics["atr"], 8),
                    "rsi": round(metrics["rsi"], 2),
                    "ema_fast": round(metrics["ema9"], 8),
                    "ema_slow": round(metrics["ema21"], 8),
                    "ema_trend": round(metrics["ema50"], 8),
                    "trend_1h": trend_1h,
                    "volume_ratio": round(metrics["vol_ratio"], 2),
                    "confidence": sig["confidence"],
                    "reason": sig["reason"],
                    "status": sig["status"],
                }
                inserted_id = save_prediction(row)
                if inserted_id is not None or idx == total - 1:
                    new_records.append(
                        {
                            "id": inserted_id,
                            "inserted": inserted_id is not None,
                            "symbol": symbol,
                            "risk_tier": risk_tier,
                            "timeframe": tf,
                            "candle_time_wib": ms_to_wib_iso(c["open_time"]),
                            "signal": sig["signal"],
                            "entry_price": row["entry_price"],
                            "tp_price": row["tp_price"],
                            "sl_price": row["sl_price"],
                            "rsi": row["rsi"],
                            "trend_1h": trend_1h,
                            "confidence": sig["confidence"],
                            "reason": sig["reason"],
                        }
                    )

    return new_records, intel


def main() -> None:
    parser = argparse.ArgumentParser(description="Crypto Paper-Trading Engine")
    parser.add_argument(
        "action",
        choices=["run", "scan", "evaluate"],
        default="run",
        nargs="?",
        help="run = evaluate open trades then scan new candles",
    )
    args = parser.parse_args()

    init_db()
    cfg = load_config()
    cfg, rotated_meta = maybe_rotate_daily_pairs(cfg)

    output: Dict[str, Any] = {
        "timestamp_wib": now_wib().isoformat(timespec="seconds"),
        "watchlist_rotated": rotated_meta,
        "evaluated": [],
        "scanned": [],
        "open_count": 0,
    }

    if args.action in ("run", "evaluate"):
        output["evaluated"] = evaluate_open_trades(cfg)
    if args.action in ("run", "scan"):
        scanned, intel = scan_market(cfg)
        output["scanned"] = scanned
        output["market_intel_summary"] = {
            "fear_greed": intel.get("fear_greed"),
            "macro_news_score": intel.get("macro_news_score"),
            "macro_bias": intel.get("macro_bias"),
            "smart_money_count": len(intel.get("smart_money_moves", [])),
            "ipo_radar_count": len(intel.get("ipo_radar", [])),
        }

    output["open_count"] = len(get_open_predictions())
    print(json.dumps(output, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
