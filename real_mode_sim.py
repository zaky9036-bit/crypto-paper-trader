import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from db import get_conn, init_db
from engine import analyze_candles, calc_ema, calc_rsi, fetch_klines, load_config, ms_to_wib_iso
from screener import EXCLUDED_BASES, LOW_RISK_UNIVERSE, fetch_24h_tickers
from shared_brain import check_shared_brain_block, compile_shared_brain, get_sim_learner_profile, load_shared_brain

WIB = timezone(timedelta(hours=7))

INITIAL_AMAN_IDR = 150_000.0
INITIAL_NEKAT_IDR = 150_000.0
FEE_ROUND_TRIP_PCT = 0.20  # 0.1% entry + 0.1% exit on notional

# Stop-hunt window (06:00-07:30 WIB)
def _is_stophunt_window(dt: datetime) -> bool:
    mins = dt.hour * 60 + dt.minute
    return 360 <= mins <= 450


def now_wib() -> datetime:
    return datetime.now(WIB)


def init_real_mode_tables() -> None:
    init_db()
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS real_mode_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bucket TEXT NOT NULL,            -- 'AMAN' or 'NEKAT'
                setup_name TEXT NOT NULL,
                created_at_wib TEXT NOT NULL,
                entry_time_ms INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                direction TEXT NOT NULL,         -- 'BUY' or 'SELL'
                leverage REAL NOT NULL DEFAULT 1.0,
                margin_idr REAL NOT NULL,
                entry_price REAL NOT NULL,
                tp_price REAL NOT NULL,
                sl_price REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'OPEN',  -- OPEN, WIN, TRAIL_WIN, COT_WIN, COT_LOSS, LOSS
                exit_price REAL,
                exit_time_wib TEXT,
                roi_pct REAL DEFAULT 0.0,
                pnl_idr REAL DEFAULT 0.0,
                balance_after_idr REAL,
                reason TEXT,
                exit_note TEXT
            );

            CREATE TABLE IF NOT EXISTS real_mode_daily_equity (
                date_wib TEXT PRIMARY KEY,
                updated_at_wib TEXT NOT NULL,
                aman_idr REAL NOT NULL,
                nekat_idr REAL NOT NULL,
                total_idr REAL NOT NULL,
                total_pnl_idr REAL NOT NULL,
                total_pnl_pct REAL NOT NULL,
                trades_closed_total INTEGER DEFAULT 0,
                wins_total INTEGER DEFAULT 0,
                losses_total INTEGER DEFAULT 0,
                open_aman INTEGER DEFAULT 0,
                open_nekat INTEGER DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_rm_bucket_status ON real_mode_trades(bucket, status);
            CREATE INDEX IF NOT EXISTS idx_rm_created ON real_mode_trades(created_at_wib);
            """
        )


def get_bucket_balances() -> Tuple[float, float]:
    """Return current compounded (aman_idr, nekat_idr) from closed trades."""
    with get_conn() as conn:
        row_a = conn.execute(
            "SELECT COALESCE(SUM(pnl_idr), 0) AS pnl FROM real_mode_trades WHERE bucket='AMAN' AND status!='OPEN'"
        ).fetchone()
        row_n = conn.execute(
            "SELECT COALESCE(SUM(pnl_idr), 0) AS pnl FROM real_mode_trades WHERE bucket='NEKAT' AND status!='OPEN'"
        ).fetchone()
    aman = max(0.0, INITIAL_AMAN_IDR + float(row_a["pnl"]))
    nekat = max(0.0, INITIAL_NEKAT_IDR + float(row_n["pnl"]))
    return round(aman, 2), round(nekat, 2)


def _today_stats(bucket: str, today_str: str) -> Dict[str, Any]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT status, pnl_idr FROM real_mode_trades
            WHERE bucket=? AND created_at_wib LIKE ?
            """,
            (bucket, f"{today_str}%"),
        ).fetchall()
    return {
        "count": len(rows),
        "losses": sum(1 for r in rows if r["status"] in ("LOSS", "COT_LOSS")),
        "pnl_today": sum(float(r["pnl_idr"] or 0.0) for r in rows if r["status"] != "OPEN"),
    }


def _momentum_still_alive(closes: List[float], direction: str) -> bool:
    """Check 15m chart structure (EMA9, EMA21, RSI14) to decide if trend still has fuel to continue."""
    if len(closes) < 22:
        return False
    ema9 = calc_ema(closes, 9)[-1]
    ema21 = calc_ema(closes, 21)[-1]
    rsi = calc_rsi(closes, 14)
    last_c = closes[-1]
    if direction == "BUY":
        return last_c > ema21 and ema9 > ema21 and rsi >= 48.0
    return last_c < ema21 and ema9 < ema21 and rsi <= 52.0


def _progressive_trail_params(peak_roi: float) -> Tuple[float, float, float]:
    """
    Progressive Tightening Trailing Stop (User Rule):
      - peak >= 200%: max giveback 1%  -> keep 99% of peak (hard floor 98%)
      - peak >= 150%: max giveback 5%  -> keep 95% of peak (hard floor 92%)
      - peak >= 100%: max giveback 10% -> keep 90% of peak (hard floor 85%)
      - peak >=  70%: max giveback 20% -> keep 80% of peak (hard floor 72%)
      - peak <   70%: max giveback 50% -> keep 50% of peak (hard floor 35% if EMA/RSI still alive)
    Returns (giveback_pct, soft_keep_ratio, hard_floor_ratio).
    """
    if peak_roi >= 200.0:
        return 1.0, 0.99, 0.98
    if peak_roi >= 150.0:
        return 5.0, 0.95, 0.92
    if peak_roi >= 100.0:
        return 10.0, 0.90, 0.85
    if peak_roi >= 70.0:
        return 20.0, 0.80, 0.72
    return 50.0, 0.50, 0.35


def _evaluate_open_real_trades(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    endpoints = cfg["binance_endpoints"]
    now_ms = int(now_wib().timestamp() * 1000)
    closed_events: List[Dict[str, Any]] = []

    with get_conn() as conn:
        open_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM real_mode_trades WHERE status='OPEN' ORDER BY id ASC"
            ).fetchall()
        ]

    for tr in open_rows:
        sym = tr["symbol"]
        direction = tr["direction"]
        lev = float(tr["leverage"])
        margin = float(tr["margin_idr"])
        entry = float(tr["entry_price"])
        tp = float(tr["tp_price"])
        sl = float(tr["sl_price"])
        bucket = tr["bucket"]
        entry_ms = int(tr["entry_time_ms"])

        # Fetch 30 warmup candles before entry so EMA9/EMA21/RSI14 are accurate for live continuation checks
        warmup_start_ms = entry_ms - 30 * 15 * 60 * 1000
        try:
            all_candles = fetch_klines(sym, "15m", endpoints, limit=550, start_time_ms=warmup_start_ms)
        except Exception:
            continue
        warmup_closes = [c["close"] for c in all_candles if c["open_time"] <= entry_ms]
        closed = [c for c in all_candles if c["open_time"] > entry_ms and c["close_time"] <= now_ms]
        if not closed:
            continue

        # Dynamic 50% Profit-Retention Trailing + Momentum Check + COT parameters
        active_sl = sl
        peak_roi = 0.0
        outcome: Optional[str] = None
        exit_price: Optional[float] = None
        exit_time: Optional[str] = None
        exit_note = ""
        closes_so_far = list(warmup_closes)

        for idx, c in enumerate(closed):
            closes_so_far.append(c["close"])
            age_hours = (c["close_time"] - entry_ms) / (3600.0 * 1000.0)
            if direction == "BUY":
                best_move_pct = ((c["high"] - entry) / entry) * 100.0 * lev
                worst_hit_sl = c["low"] <= active_sl
                hit_tp = c["high"] >= tp
                cur_roi = ((c["close"] - entry) / entry) * 100.0 * lev
            else:
                best_move_pct = ((entry - c["low"]) / entry) * 100.0 * lev
                worst_hit_sl = c["high"] >= active_sl
                hit_tp = c["low"] <= tp
                cur_roi = ((entry - c["close"]) / entry) * 100.0 * lev

            # 1. Conservative Hard SL / Emergency Floor check first
            if worst_hit_sl:
                exit_price = active_sl
                exit_time = ms_to_wib_iso(c["close_time"])
                if active_sl != sl:
                    outcome = "TRAIL_WIN"
                    exit_note = f"Dynamic Trail Floor aktif setelah puncak +{peak_roi:.1f}%"
                else:
                    outcome = "LOSS"
                    exit_note = f"Kena SL disiplin ({active_sl:.6g})"
                break

            # 2. Full TP check
            if hit_tp:
                outcome = "WIN"
                exit_price = tp
                exit_time = ms_to_wib_iso(c["close_time"])
                exit_note = f"Tembus Target TP ({tp:.6g}) dalam {age_hours:.1f} jam"
                break

            # 3. Update peak ROI
            if best_move_pct > peak_roi:
                peak_roi = best_move_pct

            # 4. Progressive Tightening Trailing + Live Chart Continuation Analysis
            #    - AMAN activates Early Profit-Lock at +1.2% (hard +0.4%, soft +0.7%) & full trail at +1.8%
            #    - NEKAT activates Early Profit-Lock at +12%/+16% & full trail at +20.0%
            #    - Giveback tightens as profit climbs: <70% -> 50% | >=70% -> 20% | >=100% -> 10% | >=150% -> 5% | >=200% -> 1%
            trail_trigger = 1.8 if bucket == "AMAN" else 20.0
            if bucket == "AMAN" and 1.2 <= peak_roi < 1.8:
                emergency_roi = 0.40
                soft_floor_roi = 0.70
                shield_label = "Early Profit-Lock AMAN +1.2%"
                emerg_move = (emergency_roi / lev) / 100.0
                emerg_p = entry * (1.0 + emerg_move) if direction == "BUY" else entry * (1.0 - emerg_move)
                if (direction == "BUY" and emerg_p > active_sl) or (direction == "SELL" and emerg_p < active_sl):
                    active_sl = emerg_p

                if cur_roi <= soft_floor_roi and not _momentum_still_alive(closes_so_far, direction):
                    outcome = "TRAIL_WIN"
                    exit_price = c["close"]
                    exit_time = ms_to_wib_iso(c["close_time"])
                    exit_note = (
                        f"{shield_label} Cut (momentum melemah): puncak +{peak_roi:.2f}% -> "
                        f"kunci +{cur_roi:.2f}% (batas +{soft_floor_roi:.2f}%)"
                    )
                    break
            elif bucket == "NEKAT" and 12.0 <= peak_roi < 20.0:
                if peak_roi >= 16.0:
                    emergency_roi = 8.0
                    soft_floor_roi = 10.0
                    shield_label = "Early Profit-Lock +16%"
                else:
                    emergency_roi = 3.0
                    soft_floor_roi = 6.0
                    shield_label = "Early Profit-Lock +12%"

                emerg_move = (emergency_roi / lev) / 100.0
                emerg_p = entry * (1.0 + emerg_move) if direction == "BUY" else entry * (1.0 - emerg_move)
                if (direction == "BUY" and emerg_p > active_sl) or (direction == "SELL" and emerg_p < active_sl):
                    active_sl = emerg_p

                if cur_roi <= soft_floor_roi and not _momentum_still_alive(closes_so_far, direction):
                    outcome = "TRAIL_WIN"
                    exit_price = c["close"]
                    exit_time = ms_to_wib_iso(c["close_time"])
                    exit_note = (
                        f"{shield_label} Cut (momentum melemah): puncak +{peak_roi:.1f}% -> "
                        f"kunci +{cur_roi:.1f}% (batas +{soft_floor_roi:.0f}%)"
                    )
                    break
            elif peak_roi >= trail_trigger:
                giveback_pct, keep_ratio, hard_ratio = _progressive_trail_params(peak_roi)
                soft_floor_roi = peak_roi * keep_ratio
                emergency_roi = max(peak_roi * hard_ratio, 0.35 if bucket == "AMAN" else 5.0)
                emerg_move = (emergency_roi / lev) / 100.0
                emerg_p = entry * (1.0 + emerg_move) if direction == "BUY" else entry * (1.0 - emerg_move)
                if (direction == "BUY" and emerg_p > active_sl) or (direction == "SELL" and emerg_p < active_sl):
                    active_sl = emerg_p

                if cur_roi <= soft_floor_roi:
                    # For >= 200% (1% giveback), lock immediately; for lower tiers, check EMA/RSI momentum first
                    if peak_roi >= 200.0 or not _momentum_still_alive(closes_so_far, direction):
                        outcome = "TRAIL_WIN"
                        exit_price = c["close"]
                        exit_time = ms_to_wib_iso(c["close_time"])
                        exit_note = (
                            f"Progressive Trail Cut (risiko {giveback_pct:.0f}%): puncak +{peak_roi:.1f}% -> "
                            f"kunci +{cur_roi:.1f}% (batas +{soft_floor_roi:.1f}%)"
                        )
                        break

            # 5. Smart COT fallback
            if bucket == "AMAN":
                if age_hours >= 36.0 and cur_roi >= 1.2:
                    outcome = "COT_WIN"
                    exit_price = c["close"]
                    exit_time = ms_to_wib_iso(c["close_time"])
                    exit_note = f"COT 36j amankan profit (+{cur_roi:.2f}%)"
                    break
            else:
                if age_hours >= 6.0 and cur_roi >= 12.0 and not _momentum_still_alive(closes_so_far, direction):
                    outcome = "COT_WIN"
                    exit_price = c["close"]
                    exit_time = ms_to_wib_iso(c["close_time"])
                    exit_note = f"COT 6j amankan profit (+{cur_roi:.1f}%, momentum melemah)"
                    break
                if age_hours >= 12.0:
                    outcome = "COT_WIN" if cur_roi > 0 else "COT_LOSS"
                    exit_price = c["close"]
                    exit_time = ms_to_wib_iso(c["close_time"])
                    exit_note = f"COT 12j keluar posisi sideways ({cur_roi:+.1f}%)"
                    break

        if outcome is None or exit_price is None:
            continue

        raw_move_pct = ((exit_price - entry) / entry) * 100.0 if direction == "BUY" else ((entry - exit_price) / entry) * 100.0
        net_roi_pct = max(-100.0, (raw_move_pct - FEE_ROUND_TRIP_PCT) * lev)
        pnl_idr = round(margin * (net_roi_pct / 100.0), 2)

        aman_bal, nekat_bal = get_bucket_balances()
        new_bucket_bal = round((aman_bal if bucket == "AMAN" else nekat_bal) + pnl_idr, 2)

        with get_conn() as conn:
            conn.execute(
                """
                UPDATE real_mode_trades
                SET status=?, exit_price=?, exit_time_wib=?, roi_pct=?, pnl_idr=?, balance_after_idr=?, exit_note=?
                WHERE id=?
                """,
                (
                    outcome,
                    round(exit_price, 8),
                    exit_time,
                    round(net_roi_pct, 2),
                    pnl_idr,
                    max(0.0, new_bucket_bal),
                    exit_note,
                    tr["id"],
                ),
            )

        closed_events.append(
            {
                "id": tr["id"],
                "bucket": bucket,
                "symbol": sym,
                "status": outcome,
                "roi_pct": round(net_roi_pct, 2),
                "pnl_idr": pnl_idr,
                "exit_price": round(exit_price, 8),
            }
        )

    return closed_events


_STOCK_ETF_BASES = {
    "SOXS", "SOXL", "OPENAI", "NVDAB", "TSLAB", "AAPLB", "SPCXB", "ANTB",
    "METAB", "AMZNB", "GOOGLB", "MSFTB", "COINB", "MSTRB", "SOXLB", "SOXSB",
}


def _is_stock_etf_token(base: str) -> bool:
    if base in _STOCK_ETF_BASES:
        return True
    if len(base) >= 4 and base.endswith("B") and base[:-1] in {
        "NVDA", "TSLA", "AAPL", "SPCX", "ANT", "META", "AMZN", "GOOGL", "MSFT", "COIN", "MSTR", "SOXL", "SOXS", "QQQ", "SPY"
    }:
        return True
    return False


def _calc_confidence_margin(
    bucket_bal: float,
    high_conviction: bool,
    pnl_today: float,
    sl_loss_fraction_on_margin: float,
    bucket: str = "AMAN",
) -> Tuple[float, str]:
    """
    Confidence-Based Position Sizing (User Real-Mode Rule):
    - NEKAT 5x: capped at 25% (Standar) / 35% (Yakin A+) — no more ALL-IN 100% wipeouts!
    - AMAN 1x: 100% on high conviction, 50% on moderate.
    - If already profitable today (pnl_today > 0), optionally cap risk to <= 80% of today's profit.
    """
    if bucket == "NEKAT":
        base_frac = 0.35 if high_conviction else 0.25
        tag = "CAP 35% (Yakin A+)" if high_conviction else "CAP 25% (Standar)"
        min_lock_frac = 0.15
    else:
        base_frac = 1.0 if high_conviction else 0.50
        tag = "ALL-IN 100% (Yakin A+)" if high_conviction else "HALF 50% (Ragu/Standar)"
        min_lock_frac = 0.25
    margin = bucket_bal * base_frac

    if pnl_today > 0:
        max_loss_idr = pnl_today * 0.80
        profit_lock_margin = max_loss_idr / max(sl_loss_fraction_on_margin, 0.005)
        if profit_lock_margin >= bucket_bal * min_lock_frac and profit_lock_margin < margin:
            margin = profit_lock_margin
            tag += f" + ProfitLock80% (pnlToday=+Rp{pnl_today:,.0f})"

    return round(max(margin, 0.0), 2), tag


def _try_open_aman(cfg: Dict[str, Any], aman_bal: float, active_symbols: set) -> Optional[Dict[str, Any]]:
    """Bucket 1 AMAN (Spot 1x): ALL-IN 100% on high conviction, HALF 50% on moderate, Second-Chance A+ after 1 SL, Hard Stop at 2 SL/day."""
    if aman_bal < 20_000:
        return None
    dt_now = now_wib()
    if _is_stophunt_window(dt_now):
        return None

    today_str = dt_now.strftime("%Y-%m-%d")
    t_stats = _today_stats("AMAN", today_str)
    # Hard Stop after 2 SL today; after 1 SL allow only 1 ultra-strict A+ Second-Chance at HALF 50%
    if t_stats["losses"] >= 2:
        return None
    second_chance = t_stats["losses"] == 1
    aman_prof = get_sim_learner_profile("REAL_MODE_AMAN")
    aman_min_vol = float(aman_prof.get("aman_min_vol_ratio", 1.30))
    aman_size_mult = float(aman_prof.get("size_multiplier", 1.0))
    aman_buy_adj = int(aman_prof.get("buy_score_adj", 0))
    aman_sell_adj = int(aman_prof.get("sell_score_adj", 0))

    endpoints = cfg["binance_endpoints"]
    best_cand = None

    # Scan watchlist pairs (prioritize Low Risk + non-parabolic High Risk)
    for pair in cfg.get("pairs", []):
        sym = pair["symbol"]
        if sym in active_symbols:
            continue
        chg24 = float(pair.get("change_24h_pct", 0.0))
        if chg24 > 50.0:
            continue  # anti-parabolic

        try:
            c4h = fetch_klines(sym, "4h", endpoints, limit=210)
            c1h = fetch_klines(sym, "1h", endpoints, limit=90)
            c15 = fetch_klines(sym, "15m", endpoints, limit=80)
            if len(c4h) < 60 or len(c1h) < 60 or len(c15) < 60:
                continue
            m4h = analyze_candles(c4h)
            m1h = analyze_candles(c1h)
            m15 = analyze_candles(c15)
        except Exception:
            continue

        macro = m4h["macro_trend"]
        t1h = m1h["trend"]
        t15 = m15["trend"]
        rsi_1h = m1h["rsi"]
        rsi_15 = m15["rsi"]
        vol_1h = m1h["vol_ratio"]
        atr_1h = m1h["atr"]
        close_1h = m1h["candle"]["close"]
        atr_pct = (atr_1h / max(close_1h, 1e-9)) * 100.0
        dist_ema21_1h = (close_1h - m1h["ema21"]) / max(atr_1h, 1e-9)

        if atr_pct > 4.5 or atr_pct < 0.35:
            continue

        # Anti-Parabolic BUY cap: never chase BUY if 24h gain > +35%
        in_buy_pullback = -0.4 <= dist_ema21_1h <= 0.9 and close_1h > m1h["ema50"] and m1h["ema9"] >= m1h["ema21"]
        in_sell_pullback = -0.9 <= dist_ema21_1h <= 0.4 and close_1h < m1h["ema50"] and m1h["ema9"] <= m1h["ema21"]

        direction = None
        score = 0.0
        reason = ""

        # Strict A+ BUY: 4h=1h BULL + healthy EMA21 pullback + 15m aligned + RSI 38-58 + vol >= 1.30x + green 15m
        if (
            macro == "BULLISH"
            and t1h == "BULLISH"
            and t15 == "BULLISH"
            and chg24 <= 35.0
            and in_buy_pullback
            and 38.0 <= rsi_1h <= 58.0
            and 38.0 <= rsi_15 <= 64.0
            and vol_1h >= aman_min_vol
            and m15["candle"]["close"] > m15["candle"]["open"]
        ):
            direction = "BUY"
            score = 80.0 + min(vol_1h * 5.0, 15.0) + (5.0 if pair["risk_tier"] == "LOW_RISK" else 0.0) - aman_buy_adj
            reason = f"A+ AMAN Spot BUY | 4h=1h=15m BULL | EMA21 {dist_ema21_1h:+.2f}ATR | RSI1h={rsi_1h:.1f} | Vol={vol_1h:.2f}x"
        # Strict A+ SELL: 4h=1h BEAR + healthy EMA21 pullback + 15m aligned + RSI 42-60 + vol >= aman_min_vol + red 15m
        elif (
            macro == "BEARISH"
            and t1h == "BEARISH"
            and t15 == "BEARISH"
            and in_sell_pullback
            and 42.0 <= rsi_1h <= 60.0
            and 36.0 <= rsi_15 <= 62.0
            and vol_1h >= aman_min_vol
            and m15["candle"]["close"] < m15["candle"]["open"]
        ):
            direction = "SELL"
            score = 78.0 + min(vol_1h * 5.0, 15.0) + (5.0 if pair["risk_tier"] == "LOW_RISK" else 0.0) - aman_sell_adj
            reason = f"A+ AMAN 1x Trend SELL | 4h=1h=15m BEAR | EMA21 {dist_ema21_1h:+.2f}ATR | RSI1h={rsi_1h:.1f} | Vol={vol_1h:.2f}x"

        if direction:
            if check_shared_brain_block(sym, direction) is not None:
                continue
            entry = m15["candle"]["close"]
            atr = atr_1h
            if direction == "BUY":
                tp = entry + atr * 2.6
                sl = entry - atr * 1.5
            else:
                tp = entry - atr * 2.6
                sl = entry + atr * 1.5

            if best_cand is None or score > best_cand["score"]:
                best_cand = {
                    "score": score,
                    "symbol": sym,
                    "direction": direction,
                    "entry": entry,
                    "tp": tp,
                    "sl": sl,
                    "entry_ms": m15["candle"]["open_time"],
                    "reason": reason,
                }

    if not best_cand:
        return None
    if second_chance and best_cand["score"] < 90.0:
        return None

    # Confidence-based sizing: ALL-IN 100% if score >= 88 (except Second-Chance capped at HALF 50%)
    sl_dist_frac = abs(best_cand["entry"] - best_cand["sl"]) / max(best_cand["entry"], 1e-9)
    sl_loss_frac = sl_dist_frac + (FEE_ROUND_TRIP_PCT / 100.0)
    high_conv = False if second_chance else (best_cand["score"] >= 88.0)
    margin, size_tag = _calc_confidence_margin(aman_bal * aman_size_mult, high_conv, t_stats["pnl_today"], sl_loss_frac)
    if margin < 5_000:
        return None
    if second_chance:
        size_tag = f"SecondChanceA+ ({size_tag})"
    best_cand["reason"] += f" | {size_tag}"
    ts_wib = dt_now.isoformat(timespec="seconds")
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO real_mode_trades (
                bucket, setup_name, created_at_wib, entry_time_ms, symbol, timeframe,
                direction, leverage, margin_idr, entry_price, tp_price, sl_price, status, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
            """,
            (
                "AMAN",
                "AMAN_SPOT_1X_APLUS",
                ts_wib,
                best_cand["entry_ms"],
                best_cand["symbol"],
                "1h",
                best_cand["direction"],
                1.0,
                margin,
                round(best_cand["entry"], 8),
                round(best_cand["tp"], 8),
                round(best_cand["sl"], 8),
                best_cand["reason"],
            ),
        )
        tid = cur.lastrowid

    return {
        "id": tid,
        "bucket": "AMAN",
        "symbol": best_cand["symbol"],
        "direction": best_cand["direction"],
        "margin_idr": margin,
        "entry": round(best_cand["entry"], 8),
        "tp": round(best_cand["tp"], 8),
        "sl": round(best_cand["sl"], 8),
    }


def _get_recent_symbol_locks(cooldown_hours: float = 6.0, post_n1_hours: float = 48.0) -> Tuple[set, set]:
    """Return (cooldown_syms closed within 6h, recent_n1_syms shorted via N1 within 48h)."""
    now_dt = now_wib()
    cooldown_syms = set()
    recent_n1_syms = set()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT symbol, setup_name, created_at_wib, exit_time_wib FROM real_mode_trades"
        ).fetchall()
    for r in rows:
        sym = r["symbol"]
        if r["exit_time_wib"]:
            try:
                ex_dt = datetime.fromisoformat(r["exit_time_wib"])
                if (now_dt - ex_dt).total_seconds() <= cooldown_hours * 3600.0:
                    cooldown_syms.add(sym)
            except Exception:
                pass
        if r["setup_name"] and "N1_SHORT" in r["setup_name"] and r["created_at_wib"]:
            try:
                cr_dt = datetime.fromisoformat(r["created_at_wib"])
                if (now_dt - cr_dt).total_seconds() <= post_n1_hours * 3600.0:
                    recent_n1_syms.add(sym)
            except Exception:
                pass
    return cooldown_syms, recent_n1_syms


def _try_open_nekat(cfg: Dict[str, Any], nekat_bal: float, active_symbols: set) -> Optional[Dict[str, Any]]:
    """Bucket 2 NEKAT (Lev 5x Sniper): Unlimited wins/day, Second-Chance A+ Only after 1 SL (HALF 50%), Hard Stop at 2 SL/day."""
    if nekat_bal < 20_000:
        return None
    dt_now = now_wib()
    if _is_stophunt_window(dt_now):
        return None

    today_str = dt_now.strftime("%Y-%m-%d")
    t_stats = _today_stats("NEKAT", today_str)
    # Pure Daily Kill-Switch: 1x LOSS on NEKAT = STOP for the rest of the day (no SecondChanceA+)
    if t_stats["losses"] >= 1:
        return None
    second_chance = False
    nekat_prof = get_sim_learner_profile("REAL_MODE_NEKAT")
    n1_min_pump = float(nekat_prof.get("n1_min_pump_pct", 35.0))
    n2_min_vol = float(nekat_prof.get("n2_min_vol_ratio", 1.50))
    nekat_size_mult = float(nekat_prof.get("size_multiplier", 1.0))

    endpoints = cfg["binance_endpoints"]
    tickers = fetch_24h_tickers()
    cooldown_syms, recent_n1_syms = _get_recent_symbol_locks(cooldown_hours=6.0, post_n1_hours=48.0)
    short_cands = []
    breakout_cands = []

    for t in tickers:
        sym = t.get("symbol", "")
        if not sym.endswith("USDT") or sym in active_symbols or sym in cooldown_syms:
            continue
        base = sym[:-4]
        if base in EXCLUDED_BASES or base in LOW_RISK_UNIVERSE or _is_stock_etf_token(base) or base.endswith(("UP", "DOWN", "BULL", "BEAR")):
            continue
        try:
            last_p = float(t["lastPrice"])
            high_p = float(t["highPrice"])
            low_p = float(t["lowPrice"])
            qvol = float(t["quoteVolume"])
            chg = float(t["priceChangePercent"])
        except Exception:
            continue
        if last_p <= 0 or low_p <= 0 or high_p <= low_p or qvol < 10_000_000:
            continue
        pos = (last_p - low_p) / (high_p - low_p)
        range_pct = ((high_p - low_p) / low_p) * 100.0

        # N1: Short Over-Pump Sniper (threshold read from REAL_MODE_NEKAT learner profile in trading_log.db)
        if chg >= n1_min_pump and pos <= 0.85 and check_shared_brain_block(sym, "SELL") is None:
            short_cands.append({"symbol": sym, "chg": chg, "pos": pos, "qvol": qvol, "score": chg + (1.0 - pos) * 20.0})
        # N2: Pre-Breakout Early Momentum Sniper (+3% to +16%, pressing high >= 72%, skip post-dump wild range > 35% & 48h post-N1)
        elif 3.0 <= chg <= 16.0 and pos >= 0.72 and range_pct <= 35.0 and sym not in recent_n1_syms and check_shared_brain_block(sym, "BUY") is None:
            breakout_cands.append({"symbol": sym, "chg": chg, "pos": pos, "qvol": qvol, "score": pos * 40.0 + chg})

    short_cands.sort(key=lambda x: x["score"], reverse=True)
    breakout_cands.sort(key=lambda x: x["score"], reverse=True)

    chosen = None
    # Priority 1: Check N1 Short Over-Pump Sniper first (highest historical winrate; require 50 <= RSI15m <= 70)
    for c in short_cands[:6]:
        try:
            c15 = fetch_klines(c["symbol"], "15m", endpoints, limit=65)
            if len(c15) < 55:
                continue
            m15 = analyze_candles(c15)
            # Confirm red 15m candle & 50 <= RSI <= 70 (exhaustion confirmed, never short oversold dump bottom)
            if m15["candle"]["close"] < m15["candle"]["open"] and 50.0 <= m15["rsi"] <= 70.0 and m15["vol_ratio"] >= 1.1:
                if second_chance and not (c["chg"] >= 45.0 and c["pos"] <= 0.75 and m15["vol_ratio"] >= 1.5):
                    continue
                entry = m15["candle"]["close"]
                high_conv = False if second_chance else (c["chg"] >= 45.0 and m15["vol_ratio"] >= 1.3)
                sl_mult = 1.065 if c["chg"] >= 45.0 else 1.05
                chosen = {
                    "setup": "NEKAT_N1_SHORT_OVERPUMP_5X",
                    "symbol": c["symbol"],
                    "direction": "SELL",
                    "leverage": 5.0,
                    "high_conv": high_conv,
                    "entry": entry,
                    "tp": entry * 0.50,   # -50% spot = +250% ROI ceiling (let progressive trail ride 70/100/150/200%+!)
                    "sl": entry * sl_mult,   # +5% (+6.5% for >=+45% wild pumps to survive stop-hunt wicks)
                    "entry_ms": m15["candle"]["open_time"],
                    "reason": f"N1 Short Over-Pump 5x | Chg24h {c['chg']:+.1f}% | Pos {c['pos']*100:.0f}% | RSI15m={m15['rsi']:.1f} | Red candle confirmed",
                }
                break
        except Exception:
            continue

    # Priority 2: Check N2 Pre-Breakout Sniper
    if chosen is None:
        for c in breakout_cands[:6]:
            try:
                c15 = fetch_klines(c["symbol"], "15m", endpoints, limit=65)
                if len(c15) < 55:
                    continue
                m15 = analyze_candles(c15)
                # Confirm green 15m candle + volume surge >= n2_min_vol (from REAL_MODE_NEKAT DB profile) + RSI not overheated (50-72)
                if m15["candle"]["close"] > m15["candle"]["open"] and 50.0 <= m15["rsi"] <= 72.0 and m15["vol_ratio"] >= n2_min_vol:
                    # Mandatory 1h BULLISH trend check on ALL N2 entries (stops buying 15m spikes into 1h downtrends)
                    c1h = fetch_klines(c["symbol"], "1h", endpoints, limit=70)
                    if len(c1h) < 55 or analyze_candles(c1h)["trend"] != "BULLISH":
                        continue
                    entry = m15["candle"]["close"]
                    high_conv = m15["vol_ratio"] >= 2.2 and c["pos"] >= 0.80
                    chosen = {
                        "setup": "NEKAT_N2_PREBREAKOUT_5X",
                        "symbol": c["symbol"],
                        "direction": "BUY",
                        "leverage": 5.0,
                        "high_conv": high_conv,
                        "entry": entry,
                        "tp": entry * 1.50,   # +50% spot = +250% ROI ceiling (let progressive trail ride 70/100/150/200%+!)
                        "sl": entry * 0.95,   # -5% spot = -25% ROI margin
                        "entry_ms": m15["candle"]["open_time"],
                        "reason": f"N2 Pre-Breakout 5x | 1h=BULL | Chg24h {c['chg']:+.1f}% | Pos {c['pos']*100:.0f}% | Vol15m={m15['vol_ratio']:.2f}x | RSI15m={m15['rsi']:.1f}",
                    }
                    break
            except Exception:
                continue

    if not chosen:
        return None

    # Confidence-based sizing: ALL-IN 100% on high-conviction A+ setups, HALF 50% when moderate/uncertain
    sl_dist_frac = abs(chosen["entry"] - chosen["sl"]) / max(chosen["entry"], 1e-9)
    sl_loss_frac = (sl_dist_frac + (FEE_ROUND_TRIP_PCT / 100.0)) * chosen["leverage"]
    margin, size_tag = _calc_confidence_margin(nekat_bal * nekat_size_mult, chosen["high_conv"], t_stats["pnl_today"], sl_loss_frac, bucket="NEKAT")
    if margin < 5_000:
        return None
    if second_chance:
        size_tag = f"SecondChanceA+ ({size_tag})"
    chosen["reason"] += f" | {size_tag}"
    ts_wib = dt_now.isoformat(timespec="seconds")
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO real_mode_trades (
                bucket, setup_name, created_at_wib, entry_time_ms, symbol, timeframe,
                direction, leverage, margin_idr, entry_price, tp_price, sl_price, status, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
            """,
            (
                "NEKAT",
                chosen["setup"],
                ts_wib,
                chosen["entry_ms"],
                chosen["symbol"],
                "15m",
                chosen["direction"],
                chosen["leverage"],
                margin,
                round(chosen["entry"], 8),
                round(chosen["tp"], 8),
                round(chosen["sl"], 8),
                chosen["reason"],
            ),
        )
        tid = cur.lastrowid

    return {
        "id": tid,
        "bucket": "NEKAT",
        "setup": chosen["setup"],
        "symbol": chosen["symbol"],
        "direction": chosen["direction"],
        "leverage": chosen["leverage"],
        "margin_idr": margin,
        "entry": round(chosen["entry"], 8),
        "tp": round(chosen["tp"], 8),
        "sl": round(chosen["sl"], 8),
    }


def _record_daily_equity() -> Dict[str, Any]:
    aman_bal, nekat_bal = get_bucket_balances()
    total_bal = round(aman_bal + nekat_bal, 2)
    total_pnl = round(total_bal - (INITIAL_AMAN_IDR + INITIAL_NEKAT_IDR), 2)
    total_pnl_pct = round((total_pnl / (INITIAL_AMAN_IDR + INITIAL_NEKAT_IDR)) * 100.0, 2)

    dt_now = now_wib()
    today_str = dt_now.strftime("%Y-%m-%d")
    ts_wib = dt_now.isoformat(timespec="seconds")

    with get_conn() as conn:
        closed_cnt = conn.execute("SELECT COUNT(*) FROM real_mode_trades WHERE status!='OPEN'").fetchone()[0]
        wins_cnt = conn.execute(
            "SELECT COUNT(*) FROM real_mode_trades WHERE status IN ('WIN','TRAIL_WIN','COT_WIN')"
        ).fetchone()[0]
        losses_cnt = conn.execute(
            "SELECT COUNT(*) FROM real_mode_trades WHERE status IN ('LOSS','COT_LOSS')"
        ).fetchone()[0]
        open_aman = conn.execute("SELECT COUNT(*) FROM real_mode_trades WHERE bucket='AMAN' AND status='OPEN'").fetchone()[0]
        open_nekat = conn.execute("SELECT COUNT(*) FROM real_mode_trades WHERE bucket='NEKAT' AND status='OPEN'").fetchone()[0]

        conn.execute(
            """
            INSERT OR REPLACE INTO real_mode_daily_equity (
                date_wib, updated_at_wib, aman_idr, nekat_idr, total_idr,
                total_pnl_idr, total_pnl_pct, trades_closed_total, wins_total,
                losses_total, open_aman, open_nekat
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                today_str,
                ts_wib,
                aman_bal,
                nekat_bal,
                total_bal,
                total_pnl,
                total_pnl_pct,
                closed_cnt,
                wins_cnt,
                losses_cnt,
                open_aman,
                open_nekat,
            ),
        )

    return {
        "date_wib": today_str,
        "aman_idr": aman_bal,
        "nekat_idr": nekat_bal,
        "total_idr": total_bal,
        "total_pnl_idr": total_pnl,
        "total_pnl_pct": total_pnl_pct,
        "closed_trades": closed_cnt,
        "wins": wins_cnt,
        "losses": losses_cnt,
        "open_aman": open_aman,
        "open_nekat": open_nekat,
    }


def run_real_mode_cycle() -> Dict[str, Any]:
    init_real_mode_tables()
    cfg = load_config()

    closed_events = _evaluate_open_real_trades(cfg)
    aman_bal, nekat_bal = get_bucket_balances()

    with get_conn() as conn:
        open_rows = [
            dict(r) for r in conn.execute("SELECT bucket, symbol FROM real_mode_trades WHERE status='OPEN'").fetchall()
        ]
    open_buckets = {r["bucket"] for r in open_rows}
    active_symbols = {r["symbol"] for r in open_rows}

    opened = []
    if "AMAN" not in open_buckets:
        res_a = _try_open_aman(cfg, aman_bal, active_symbols)
        if res_a:
            opened.append(res_a)
            active_symbols.add(res_a["symbol"])

    if "NEKAT" not in open_buckets:
        res_n = _try_open_nekat(cfg, nekat_bal, active_symbols)
        if res_n:
            opened.append(res_n)
            active_symbols.add(res_n["symbol"])

    equity = _record_daily_equity()
    compile_shared_brain()
    return {
        "timestamp_wib": now_wib().isoformat(timespec="seconds"),
        "closed": closed_events,
        "opened": opened,
        "equity": equity,
    }


if __name__ == "__main__":
    print(json.dumps(run_real_mode_cycle(), indent=2, ensure_ascii=False))
