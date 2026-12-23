import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

from db import get_conn, init_db
from engine import analyze_candles, fetch_klines, load_config, ms_to_wib_iso
from screener import EXCLUDED_BASES, fetch_24h_tickers
from shared_brain import check_shared_brain_block, compile_shared_brain, get_sim_learner_profile, load_shared_brain

WIB = timezone(timedelta(hours=7))
CAPITAL_IDR = 300_000.0

EXPERIMENTS = [
    {
        "code": "M1_MOONSHOT_SPOT_3X",
        "title": "Spot 1x Moonshot (Target +200% / SL -35%)",
        "direction": "BUY",
        "leverage": 1.0,
        "spot_tp_pct": 200.0,
        "spot_sl_pct": 35.0,
        "target_roi_pct": 200.0,
        "picker": "EXPLOSIVE_UP",
    },
    {
        "code": "M2_JACKPOT_LEV10X_1000PCT",
        "title": "Leverage 10x Jackpot (Target +1000% / Liq -9%)",
        "direction": "BUY",
        "leverage": 10.0,
        "spot_tp_pct": 100.0,
        "spot_sl_pct": 9.0,
        "target_roi_pct": 1000.0,
        "picker": "EXPLOSIVE_UP",
    },
    {
        "code": "M3_DEGEN_LEV20X_BREAKOUT",
        "title": "Leverage 20x Pre-Breakout (Target +500% / Liq -4.5%)",
        "direction": "BUY",
        "leverage": 20.0,
        "spot_tp_pct": 25.0,
        "spot_sl_pct": 4.5,
        "target_roi_pct": 500.0,
        "picker": "PRE_BREAKOUT",
    },
    {
        "code": "M4_CRASH_SHORT_LEV10X",
        "title": "Short Leverage 10x Over-Pump (Target +300% / Liq +9%)",
        "direction": "SELL",
        "leverage": 10.0,
        "spot_tp_pct": 30.0,
        "spot_sl_pct": 9.0,
        "target_roi_pct": 300.0,
        "picker": "OVERPUMP_SHORT",
    },
    {
        "code": "M5_ALLIN_LOTTERY_50X",
        "title": "Leverage 50x Lotre Ekstrem (Target +1000% / Liq -1.8%)",
        "direction": "BUY",
        "leverage": 50.0,
        "spot_tp_pct": 20.0,
        "spot_sl_pct": 1.8,
        "target_roi_pct": 1000.0,
        "picker": "PRE_BREAKOUT",
    },
    {
        "code": "M6_CONTRARIAN_ANTI_RULES",
        "title": "Uji Kebalikan Aturan 10x (Kejar >+35% / Tangkap Pisau Jatuh / RSI>72)",
        "direction": "BUY",
        "leverage": 10.0,
        "spot_tp_pct": 30.0,
        "spot_sl_pct": 9.0,
        "target_roi_pct": 300.0,
        "picker": "CONTRARIAN_ANTI_RULE",
    },
]


def now_wib() -> datetime:
    return datetime.now(WIB)


def init_moonshot_table() -> None:
    init_db()
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS moonshot_experiments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                exp_code TEXT NOT NULL,
                exp_title TEXT NOT NULL,
                attempt_no INTEGER NOT NULL DEFAULT 1,
                created_at_wib TEXT NOT NULL,
                entry_time_ms INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                direction TEXT NOT NULL,
                leverage REAL NOT NULL,
                entry_price REAL NOT NULL,
                tp_price REAL NOT NULL,
                sl_liq_price REAL NOT NULL,
                target_roi_pct REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'OPEN',
                exit_price REAL,
                exit_time_wib TEXT,
                roi_pct REAL DEFAULT 0.0,
                pnl_idr INTEGER DEFAULT 0,
                note TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_moon_code_status ON moonshot_experiments(exp_code, status);
            """
        )


def _pick_candidates() -> Dict[str, List[Dict[str, Any]]]:
    ms_prof = get_sim_learner_profile("MOONSHOT_LAB")
    m4_min_pump = float(ms_prof.get("n1_min_pump_pct", 35.0))
    tickers = fetch_24h_tickers()
    explosive = []
    prebreak = []
    overpump = []
    contrarian = []

    for t in tickers:
        sym = t.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        base = sym[:-4]
        if base in EXCLUDED_BASES or base in ("BTC", "ETH", "BNB") or base.endswith(("UP", "DOWN", "BULL", "BEAR")):
            continue
        try:
            last_p = float(t["lastPrice"])
            high_p = float(t["highPrice"])
            low_p = float(t["lowPrice"])
            qvol = float(t["quoteVolume"])
            chg = float(t["priceChangePercent"])
        except Exception:
            continue
        if last_p <= 0 or high_p <= low_p or qvol < 8_000_000:
            continue

        pos = (last_p - low_p) / (high_p - low_p)
        rng = (high_p - low_p) / low_p * 100.0

        # Pre-breakout: +2% to +20%, pressing near 24h high >= 72%, skip wild >35% post-dump ranges (Shared Lesson #13)
        if 2.0 <= chg <= 20.0 and pos >= 0.72 and rng <= 35.0:
            prebreak.append({"symbol": sym, "price": last_p, "chg": chg, "vol_m": qvol / 1e6, "score": pos * 50 + chg * 2})

        # Early momentum (FIX #1: cap at +22% max & rng <= 35% so M1/M2 stop buying post-dump tops!)
        if 5.0 <= chg <= 22.0 and qvol >= 10_000_000 and pos >= 0.65 and rng <= 35.0:
            explosive.append({"symbol": sym, "price": last_p, "chg": chg, "vol_m": qvol / 1e6, "score": chg * 2 + rng + pos * 30})

        # Over-pump short (threshold read from MOONSHOT_LAB learner profile in trading_log.db, >= +35%)
        if chg >= m4_min_pump and pos <= 0.85:
            overpump.append({"symbol": sym, "price": last_p, "chg": chg, "vol_m": qvol / 1e6, "score": chg * 2 + (1 - pos) * 50})

        # M6 Contrarian Anti-Rules: deliberately break our main rules to stress-test if hidden profit edge exists!
        # Mode A: Chase Parabolic BUY (> +35% 24h gain — breaks v3.3 Anti-Parabolic rule)
        if chg >= 35.0 and pos >= 0.70 and qvol >= 10_000_000:
            contrarian.append({
                "symbol": sym, "price": last_p, "chg": chg, "vol_m": qvol / 1e6,
                "score": chg * 2.5 + pos * 40,
                "rule_broken": "ANTI_PARABOLIC_BUY (>+35%)",
            })
        # Mode B: Catch Falling Knife BUY (<= -12% 24h crash — breaks 4h/1h trend alignment rule)
        elif chg <= -12.0 and pos <= 0.30 and qvol >= 10_000_000:
            contrarian.append({
                "symbol": sym, "price": last_p, "chg": chg, "vol_m": qvol / 1e6,
                "score": abs(chg) * 2.2 + (1.0 - pos) * 35,
                "rule_broken": "FALLING_KNIFE_BUY (<-12%)",
            })
        # Mode C: Chase Overbought High (+18%..+34% near 24h top >= 88% — breaks Pullback EMA21 rule)
        elif 18.0 <= chg < 35.0 and pos >= 0.88 and qvol >= 10_000_000:
            contrarian.append({
                "symbol": sym, "price": last_p, "chg": chg, "vol_m": qvol / 1e6,
                "score": chg * 1.8 + pos * 30,
                "rule_broken": "OVERBOUGHT_TOP_CHASE (>=88% high)",
            })

    explosive.sort(key=lambda x: x["score"], reverse=True)
    prebreak.sort(key=lambda x: x["score"], reverse=True)
    overpump.sort(key=lambda x: x["score"], reverse=True)
    contrarian.sort(key=lambda x: x["score"], reverse=True)

    # Fallback if a BUY bucket is empty (NEVER fallback OVERPUMP_SHORT to normal +5% coins — wait for real >=+35% overpump!)
    if not prebreak and explosive:
        prebreak = explosive[:]
    if not explosive and prebreak:
        explosive = prebreak[:]

    return {
        "EXPLOSIVE_UP": explosive,
        "PRE_BREAKOUT": prebreak,
        "OVERPUMP_SHORT": overpump,
        "CONTRARIAN_ANTI_RULE": contrarian,
    }


def _cot_rules(leverage: float) -> Dict[str, Any]:
    """Smart Cut-Off Time (COT) rules by leverage tier (in 15m candles)."""
    if leverage >= 20.0:
        return {"profit_cot_candles": 24, "profit_cot_min_roi": 25.0, "stagnant_cot_candles": 48}   # 6h profit COT, 12h stagnant COT
    if leverage >= 10.0:
        return {"profit_cot_candles": 48, "profit_cot_min_roi": 40.0, "stagnant_cot_candles": 96}   # 12h profit COT, 24h stagnant COT
    return {"profit_cot_candles": 96, "profit_cot_min_roi": 25.0, "stagnant_cot_candles": 288}      # 24h profit COT, 72h stagnant COT


def evaluate_moonshots() -> List[Dict[str, Any]]:
    cfg = load_config()
    eps = cfg["binance_endpoints"]
    now_ms = int(now_wib().timestamp() * 1000)
    closed_events = []

    with get_conn() as conn:
        opens = [dict(r) for r in conn.execute("SELECT * FROM moonshot_experiments WHERE status = 'OPEN'").fetchall()]

    for m in opens:
        sym = m["symbol"]
        start_ms = m["entry_time_ms"] + 15 * 60 * 1000
        candles = fetch_klines(sym, "15m", eps, limit=500, start_time_ms=start_ms)
        closed_c = [c for c in candles if c["close_time"] <= now_ms]
        if not closed_c:
            continue

        sig = m["direction"]
        entry = m["entry_price"]
        tp = m["tp_price"]
        sl = m["sl_liq_price"]
        lev = m["leverage"]
        cot = _cot_rules(lev)

        outcome = None
        exit_p = None
        exit_ts = None
        exit_note = ""
        peak_roi = 0.0

        for idx, c in enumerate(closed_c):
            if sig == "BUY":
                hit_sl = c["low"] <= sl
                hit_tp = c["high"] >= tp
                best_raw = (c["high"] - entry) / entry * 100.0
                close_raw = (c["close"] - entry) / entry * 100.0
            else:
                hit_sl = c["high"] >= sl
                hit_tp = c["low"] <= tp
                best_raw = (entry - c["low"]) / entry * 100.0
                close_raw = (entry - c["close"]) / entry * 100.0

            best_roi = best_raw * lev
            close_roi = close_raw * lev
            if best_roi > peak_roi:
                peak_roi = best_roi

            # 1. Hard SL / Liquidation check
            if hit_sl:
                outcome = "LIQUIDATED" if lev > 1.0 else "LOSS"
                exit_p = sl
                exit_ts = ms_to_wib_iso(c["close_time"])
                exit_note = " | Kena SL/Likuidasi"
                break

            # 2. Hard Jackpot TP check
            if hit_tp:
                outcome = "JACKPOT_WIN"
                exit_p = tp
                exit_ts = ms_to_wib_iso(c["close_time"])
                exit_note = " | Kena Target TP Penuh"
                break

            # 3. Trailing Profit Lock (never let a +100% or +200% winner go back to Rp 0!)
            if peak_roi >= 200.0 and close_roi <= 130.0:
                outcome = "JACKPOT_WIN"
                exit_p = c["close"]
                exit_ts = ms_to_wib_iso(c["close_time"])
                exit_note = f" | Trailing Lock (+200% peak -> kunci +{close_roi:.0f}%)"
                break
            if peak_roi >= 100.0 and close_roi <= 50.0:
                outcome = "JACKPOT_WIN"
                exit_p = c["close"]
                exit_ts = ms_to_wib_iso(c["close_time"])
                exit_note = f" | Trailing Lock (+100% peak -> kunci +{close_roi:.0f}%)"
                break

            # 4. Smart Cut-Off Time (COT): lock profit or exit stagnant sideways
            candles_held = idx + 1
            if candles_held >= cot["profit_cot_candles"] and close_roi >= cot["profit_cot_min_roi"]:
                outcome = "JACKPOT_WIN"
                exit_p = c["close"]
                exit_ts = ms_to_wib_iso(c["close_time"])
                exit_note = f" | COT Profit Lock ({candles_held*15//60}j, +{close_roi:.0f}%)"
                break
            if candles_held >= cot["stagnant_cot_candles"]:
                outcome = "JACKPOT_WIN" if close_roi > (0.2 * lev) else "LOSS"
                exit_p = c["close"]
                exit_ts = ms_to_wib_iso(c["close_time"])
                exit_note = f" | COT Stagnan ({candles_held*15//60}j, rotasi koin baru)"
                break

        if outcome is None:
            continue

        if outcome == "LIQUIDATED":
            roi_pct = -100.0
            pnl_idr = -int(CAPITAL_IDR)
        else:
            raw_exit = ((exit_p - entry) / entry * 100.0) if sig == "BUY" else ((entry - exit_p) / entry * 100.0)
            roi_pct = round((raw_exit * lev) - (0.2 * lev), 2)
            pnl_idr = int(round(CAPITAL_IDR * roi_pct / 100.0))

        with get_conn() as conn:
            conn.execute(
                """
                UPDATE moonshot_experiments
                SET status = ?, exit_price = ?, exit_time_wib = ?, roi_pct = ?, pnl_idr = ?,
                    note = COALESCE(note, '') || ?
                WHERE id = ?
                """,
                (outcome, round(exit_p, 8), exit_ts, roi_pct, pnl_idr, exit_note, m["id"]),
            )
        closed_events.append({"code": m["exp_code"], "symbol": sym, "status": outcome, "roi_pct": roi_pct, "pnl_idr": pnl_idr, "reason": exit_note.strip(" |")})

    return closed_events


def _confirm_15m_candle(symbol: str, direction: str, endpoints: List[str], min_buy_vol: float = 1.0) -> bool:
    """FIX #3: Require 15m directional candle, RSI, and MOONSHOT_LAB DB min_vol confirmation before opening."""
    try:
        candles = fetch_klines(symbol, "15m", endpoints, limit=60)
        m = analyze_candles(candles)
        c = m["candle"]
        rsi = m["rsi"]
        if direction == "BUY":
            return c["close"] > c["open"] and c["close"] >= m["ema9"] and rsi < 68.0 and m["vol_ratio"] >= min_buy_vol
        else:
            # Shared Lesson #14: require red rejection candle & 50 <= RSI <= 72 (don't short dumped bottoms or mid-rocket)
            return c["close"] < c["open"] and 50.0 <= rsi <= 72.0
    except Exception:
        return False


def launch_missing_moonshots() -> List[Dict[str, Any]]:
    cfg = load_config()
    eps = cfg["binance_endpoints"]
    cands = _pick_candidates()
    launched = []

    with get_conn() as conn:
        # FIX #2: Strictly forbid duplicate symbols across ALL open M1-M5 slots!
        used_syms = {
            r[0]
            for r in conn.execute("SELECT symbol FROM moonshot_experiments WHERE status = 'OPEN'").fetchall()
        }

        for exp in EXPERIMENTS:
            open_row = conn.execute(
                "SELECT id FROM moonshot_experiments WHERE exp_code = ? AND status = 'OPEN' LIMIT 1",
                (exp["code"],),
            ).fetchone()
            if open_row:
                continue

            pool = cands.get(exp["picker"], [])
            pick = None
            is_contrarian = exp["picker"] == "CONTRARIAN_ANTI_RULE"
            shared_brain = load_shared_brain()
            ms_prof = get_sim_learner_profile("MOONSHOT_LAB")
            ms_buy_vol = float(ms_prof.get("n2_min_vol_ratio", 1.30))
            for p in pool[:10]:
                if p["symbol"] in used_syms:
                    continue
                # M1-M5 read Shared Brain (never repeat another sim's SL/post-pump mistake); M6 intentionally tests anti-rules!
                if not is_contrarian and check_shared_brain_block(p["symbol"], exp["direction"], brain=shared_brain) is not None:
                    continue
                if is_contrarian or _confirm_15m_candle(p["symbol"], exp["direction"], eps, min_buy_vol=ms_buy_vol):
                    pick = p
                    break
            # If no unique confirmed candidate exists right now, WAIT instead of duplicating!
            if not pick:
                continue

            used_syms.add(pick["symbol"])
            entry = pick["price"]
            if exp["direction"] == "BUY":
                tp = entry * (1.0 + exp["spot_tp_pct"] / 100.0)
                sl = entry * (1.0 - exp["spot_sl_pct"] / 100.0)
            else:
                tp = entry * (1.0 - exp["spot_tp_pct"] / 100.0)
                sl = entry * (1.0 + exp["spot_sl_pct"] / 100.0)

            prev_cnt = conn.execute(
                "SELECT COUNT(*) FROM moonshot_experiments WHERE exp_code = ?",
                (exp["code"],),
            ).fetchone()[0]

            now = now_wib()
            if is_contrarian:
                rb = pick.get("rule_broken", "ANTI_RULE")
                note = f"[ANTI-RULE: {rb}] Uji kebalikan aturan: Chg 24j {pick['chg']:+.1f}%, Vol ${pick['vol_m']:.1f}M"
            else:
                note = f"Dipilih otomatis ({exp['picker']}): Chg 24j {pick['chg']:+.1f}%, Vol ${pick['vol_m']:.1f}M"
            conn.execute(
                """
                INSERT INTO moonshot_experiments (
                    exp_code, exp_title, attempt_no, created_at_wib, entry_time_ms,
                    symbol, direction, leverage, entry_price, tp_price, sl_liq_price,
                    target_roi_pct, status, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                """,
                (
                    exp["code"],
                    exp["title"],
                    int(prev_cnt) + 1,
                    now.isoformat(timespec="seconds"),
                    int(now.timestamp() * 1000),
                    pick["symbol"],
                    exp["direction"],
                    exp["leverage"],
                    round(entry, 8),
                    round(tp, 8),
                    round(sl, 8),
                    exp["target_roi_pct"],
                    note,
                ),
            )
            launched.append(
                {
                    "code": exp["code"],
                    "attempt": int(prev_cnt) + 1,
                    "symbol": pick["symbol"],
                    "direction": exp["direction"],
                    "leverage": exp["leverage"],
                    "entry": round(entry, 8),
                    "tp": round(tp, 8),
                    "sl_liq": round(sl, 8),
                    "target_roi_pct": exp["target_roi_pct"],
                    "note": note,
                }
            )
    return launched


def get_moonshot_summary() -> Dict[str, Any]:
    init_moonshot_table()
    with get_conn() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM moonshot_experiments ORDER BY id DESC").fetchall()]

    by_code: Dict[str, Dict[str, Any]] = {}
    for exp in EXPERIMENTS:
        code = exp["code"]
        erows = [r for r in rows if r["exp_code"] == code]
        wins = sum(1 for r in erows if r["status"] == "JACKPOT_WIN")
        liqs = sum(1 for r in erows if r["status"] in ("LIQUIDATED", "LOSS"))
        net_idr = sum(int(r.get("pnl_idr") or 0) for r in erows if r["status"] != "OPEN")
        active = next((r for r in erows if r["status"] == "OPEN"), None)
        by_code[code] = {
            "title": exp["title"],
            "attempts": len(erows),
            "jackpot_wins": wins,
            "liquidated_or_loss": liqs,
            "net_pnl_idr": net_idr,
            "active": active,
        }
    return {"experiments": by_code, "total_records": len(rows)}


def main() -> None:
    init_moonshot_table()
    closed = evaluate_moonshots()
    compile_shared_brain()
    launched = launch_missing_moonshots()
    compile_shared_brain()
    summary = get_moonshot_summary()
    print(json.dumps({"closed": closed, "launched": launched, "summary": summary}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
