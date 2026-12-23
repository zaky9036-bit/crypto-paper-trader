import json
import re
import sqlite3
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from db import get_conn, get_latest_intel, init_db
from screener import fetch_24h_tickers
from shared_brain import LIVE_DB_PATH, compile_shared_brain

BASE_DIR = Path(__file__).resolve().parent
LEARNED_PATH = BASE_DIR / "learned_params.json"
WIB = timezone(timedelta(hours=7))

# High-impact news catalyst tags for marking special market dates automatically
EVENT_PATTERNS = [
    ("FED_FOMC_RATES", r"\b(fed|fomc|powell|interest rate|rate cut|rate hike|cpi|inflation)\b", "HIGH"),
    ("ETF_INSTITUTIONAL_FLOW", r"\b(etf|blackrock|ibit|fidelity|inflow|outflow|microstrategy|saylor)\b", "HIGH"),
    ("QUANTUM_AI_SECURITY", r"\b(quantum|encryption|hack|hacked|exploit|nsa|cisa|vulnerability)\b", "HIGH"),
    ("REGULATION_SEC_TARIFF", r"\b(sec|tariff|regulation|clarity act|lawsuit|ban|trump|congress)\b", "MEDIUM"),
    ("MAJOR_IPO_SMART_MONEY", r"\b(ipo|s-1|anthropic|spacex|buffett|cathie wood|ark invest|elon musk)\b", "MEDIUM"),
]


def now_wib() -> datetime:
    return datetime.now(WIB)


def analyze_daily_win_loss(date_wib: str) -> Dict[str, Any]:
    """Learn automatically from every WIN and LOSS closed on date_wib (and rolling 14-day window)."""
    with get_conn() as conn:
        today_closed = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM predictions
                WHERE signal IN ('BUY','SELL')
                  AND status IN ('WIN','LOSS')
                  AND COALESCE(exit_time, created_at) LIKE ?
                """,
                (f"{date_wib}%",),
            ).fetchall()
        ]
        # Rolling recent v3+ trades (last 50 closed) for adaptive learning
        recent_closed = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM predictions
                WHERE signal IN ('BUY','SELL')
                  AND status IN ('WIN','LOSS')
                  AND created_at >= '2026-12-08T21:55:00+07:00'
                ORDER BY id DESC LIMIT 50
                """
            ).fetchall()
        ]

    wins = [r for r in today_closed if r["status"] == "WIN"]
    losses = [r for r in today_closed if r["status"] == "LOSS"]
    total = len(today_closed)
    wr = round(len(wins) / total * 100.0, 1) if total > 0 else 0.0
    net_pnl = round(sum(float(r.get("pnl_net_pct") or 0.0) for r in today_closed), 3)

    # 1. Learn WHY winners won
    win_notes = []
    if wins:
        avg_w_vol = sum(float(r.get("volume_ratio") or 1.0) for r in wins) / len(wins)
        avg_w_rsi = sum(float(r.get("rsi") or 50.0) for r in wins) / len(wins)
        w_sigs = Counter(r["signal"] for r in wins).most_common(1)[0]
        w_tfs = Counter(r["timeframe"] for r in wins).most_common(1)[0]
        w_syms = ", ".join(f"{r['symbol']} ({r['pnl_net_pct']:+.1f}%)" for r in wins[:4])
        win_notes.append(
            f"{len(wins)} WIN dipimpin {w_sigs[0]} ({w_sigs[1]}x) di TF {w_tfs[0]} · rata-rata Vol {avg_w_vol:.2f}x, RSI {avg_w_rsi:.1f} · Pemenang: {w_syms}"
        )
    else:
        win_notes.append("Belum ada trade WIN yang tutup hari ini.")

    # 2. Learn WHY losers lost
    loss_notes = []
    loss_cats = Counter(r.get("loss_category") or "LAINNYA" for r in losses)
    if losses:
        avg_l_vol = sum(float(r.get("volume_ratio") or 1.0) for r in losses) / len(losses)
        l_sigs = Counter(r["signal"] for r in losses).most_common(1)[0]
        top_cats = ", ".join(f"{k} ({v}x)" for k, v in loss_cats.most_common(3))
        loss_notes.append(
            f"{len(losses)} LOSS terbanyak di {l_sigs[0]} ({l_sigs[1]}x) · rata-rata Vol {avg_l_vol:.2f}x · Penyebab utama: {top_cats}"
        )
    else:
        loss_notes.append("Tidak ada trade LOSS hari ini.")

    # 3. Adaptive self-tuning based on rolling v3+ performance (conservative safe bounds!)
    r_wins = [r for r in recent_closed if r["status"] == "WIN"]
    r_losses = [r for r in recent_closed if r["status"] == "LOSS"]
    buy_w = sum(1 for r in r_wins if r["signal"] == "BUY")
    buy_l = sum(1 for r in r_losses if r["signal"] == "BUY")
    sell_w = sum(1 for r in r_wins if r["signal"] == "SELL")
    sell_l = sum(1 for r in r_losses if r["signal"] == "SELL")

    # Base safe parameters (v3.1)
    min_vol = 1.30
    buy_bonus_adj = 0
    sell_bonus_adj = 0
    adjustments = []

    if (sell_w + sell_l) >= 5 and sell_w / (sell_w + sell_l) < 0.25:
        sell_bonus_adj = 8  # Require +8 higher score for SELL when SELL winrate < 25%
        adjustments.append(f"Auto-Adapt: Winrate SELL rendah ({sell_w}W/{sell_l}L) -> perketat threshold SELL +8 poin.")
    if (buy_w + buy_l) >= 5 and buy_w / (buy_w + buy_l) < 0.25:
        buy_bonus_adj = 8
        adjustments.append(f"Auto-Adapt: Winrate BUY rendah ({buy_w}W/{buy_l}L) -> perketat threshold BUY +8 poin.")
    if r_wins and r_losses:
        avg_win_vol_all = sum(float(r.get("volume_ratio") or 1.3) for r in r_wins) / len(r_wins)
        avg_loss_vol_all = sum(float(r.get("volume_ratio") or 1.3) for r in r_losses) / len(r_losses)
        if avg_win_vol_all > avg_loss_vol_all + 0.15:
            min_vol = round(min(1.50, max(1.30, (avg_win_vol_all + avg_loss_vol_all) / 2.0)), 2)
            adjustments.append(f"Auto-Adapt: WIN punya volume lebih tinggi ({avg_win_vol_all:.2f}x vs {avg_loss_vol_all:.2f}x) -> min_vol diset {min_vol}x.")

    if not adjustments:
        adjustments.append("Parameter v3.1 stabil; terus kumpulkan sampel untuk adaptasi berikutnya.")

    learned_params = {
        "updated_at_wib": now_wib().isoformat(timespec="seconds"),
        "rolling_v3_trades": len(recent_closed),
        "rolling_buy_wl": f"{buy_w}W/{buy_l}L",
        "rolling_sell_wl": f"{sell_w}W/{sell_l}L",
        "min_volume_ratio": min_vol,
        "buy_threshold_adj": buy_bonus_adj,
        "sell_threshold_adj": sell_bonus_adj,
        "notes": adjustments,
    }
    LEARNED_PATH.write_text(json.dumps(learned_params, indent=2, ensure_ascii=False), encoding="utf-8")

    summary = {
        "date_wib": date_wib,
        "trades_closed": total,
        "wins": len(wins),
        "losses": len(losses),
        "winrate_pct": wr,
        "net_pnl_pct": net_pnl,
        "win_drivers": " | ".join(win_notes),
        "loss_drivers": " | ".join(loss_notes),
        "strategy_adjustments": " | ".join(adjustments),
        "learned_params": learned_params,
    }

    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO daily_lessons (
                date_wib, updated_at_wib, trades_closed, wins, losses,
                winrate_pct, net_pnl_pct, win_drivers, loss_drivers,
                strategy_adjustments, summary_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                date_wib,
                now_wib().isoformat(timespec="seconds"),
                total,
                len(wins),
                len(losses),
                wr,
                net_pnl,
                summary["win_drivers"],
                summary["loss_drivers"],
                summary["strategy_adjustments"],
                json.dumps(summary, ensure_ascii=False),
            ),
        )
    return summary


def tag_special_market_dates(date_wib: str) -> List[Dict[str, Any]]:
    """Detect and permanently tag special market-moving dates (extreme moves, F&G shocks, major news)."""
    intel = get_latest_intel() or {}
    fng = intel.get("fear_greed") or {}
    fng_val = int(fng.get("value", 50))
    fng_delta = int(fng.get("delta", 0))
    macro_bias = str(intel.get("macro_bias", "NEUTRAL"))

    btc_p, btc_chg, eth_chg = 0.0, 0.0, 0.0
    top_sym, top_pct = "-", 0.0
    try:
        tickers = fetch_24h_tickers()
        for t in tickers:
            sym = t.get("symbol", "")
            if sym == "BTCUSDT":
                btc_p = float(t["lastPrice"])
                btc_chg = float(t["priceChangePercent"])
            elif sym == "ETHUSDT":
                eth_chg = float(t["priceChangePercent"])
            if sym.endswith("USDT") and float(t.get("quoteVolume", 0)) >= 15_000_000:
                chg = float(t["priceChangePercent"])
                if abs(chg) > abs(top_pct):
                    top_pct = chg
                    top_sym = sym
    except Exception:
        pass

    all_news = (
        (intel.get("top_crypto_news") or [])
        + (intel.get("smart_money_moves") or [])
        + (intel.get("ipo_radar") or [])
    )

    tagged: List[Dict[str, Any]] = []
    ts_now = now_wib().isoformat(timespec="seconds")

    # 1. Price / Sentiment Shock Tags
    if abs(btc_chg) >= 4.0:
        tag = "BTC_BIG_PUMP" if btc_chg > 0 else "BTC_BIG_DROP"
        tagged.append(
            {
                "event_tag": tag,
                "severity": "HIGH",
                "headlines": "; ".join(n["title"] for n in all_news[:3]),
                "impact": f"BTC bergerak tajam {btc_chg:+.2f}% (ETH {eth_chg:+.2f}%) · Top mover: {top_sym} ({top_pct:+.1f}%).",
            }
        )

    if fng_val <= 12 or fng_val >= 80 or abs(fng_delta) >= 8:
        tag = "EXTREME_FEAR_ZONE" if fng_val <= 12 else ("EXTREME_GREED_ZONE" if fng_val >= 80 else "SENTIMENT_SHOCK")
        tagged.append(
            {
                "event_tag": tag,
                "severity": "HIGH",
                "headlines": "; ".join(n["title"] for n in all_news[:3]),
                "impact": f"Fear & Greed di {fng_val} ({fng.get('classification','-')}, delta {fng_delta:+d}) · Macro bias: {macro_bias}.",
            }
        )

    if abs(top_pct) >= 30.0:
        tagged.append(
            {
                "event_tag": f"ALTCOIN_EXPLOSION_{top_sym}",
                "severity": "MEDIUM",
                "headlines": f"{top_sym} melonjak {top_pct:+.1f}% dalam 24 jam (vol >= $15M).",
                "impact": f"Rotasi modal spekulatif tinggi ke {top_sym} ({top_pct:+.1f}%) di tengah BTC {btc_chg:+.2f}%.",
            }
        )

    # 2. News Catalyst Tags
    for tag_name, pattern, sev in EVENT_PATTERNS:
        matched = [n["title"] for n in all_news if re.search(pattern, n["title"], re.IGNORECASE)]
        if matched:
            tagged.append(
                {
                    "event_tag": tag_name,
                    "severity": sev,
                    "headlines": " | ".join(matched[:3]),
                    "impact": f"Terdeteksi {len(matched)} berita katalis {tag_name} · BTC ${btc_p:,.1f} ({btc_chg:+.2f}%), F&G={fng_val}.",
                }
            )

    with get_conn() as conn:
        for item in tagged:
            conn.execute(
                """
                INSERT OR REPLACE INTO special_market_dates (
                    date_wib, event_tag, severity, btc_price, btc_change_24h_pct,
                    eth_change_24h_pct, fear_greed_value, macro_bias,
                    top_mover_symbol, top_mover_pct, trigger_headlines,
                    market_impact_note, recorded_at_wib
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    date_wib,
                    item["event_tag"],
                    item["severity"],
                    round(btc_p, 2),
                    round(btc_chg, 2),
                    round(eth_chg, 2),
                    fng_val,
                    macro_bias,
                    top_sym,
                    round(top_pct, 2),
                    item["headlines"],
                    item["impact"],
                    ts_now,
                ),
            )
    return tagged


def init_sim_learner_table() -> None:
    init_db()
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sim_learner_profiles (
                sim_id TEXT PRIMARY KEY,
                updated_at_wib TEXT NOT NULL,
                sample_trades INTEGER NOT NULL DEFAULT 0,
                wins INTEGER NOT NULL DEFAULT 0,
                losses INTEGER NOT NULL DEFAULT 0,
                winrate_pct REAL NOT NULL DEFAULT 0.0,
                min_vol_ratio REAL NOT NULL DEFAULT 1.30,
                buy_score_adj INTEGER NOT NULL DEFAULT 0,
                sell_score_adj INTEGER NOT NULL DEFAULT 0,
                n1_min_pump_pct REAL NOT NULL DEFAULT 35.0,
                n2_min_vol_ratio REAL NOT NULL DEFAULT 1.50,
                aman_min_vol_ratio REAL NOT NULL DEFAULT 1.30,
                size_multiplier REAL NOT NULL DEFAULT 1.0,
                direction_bias TEXT NOT NULL DEFAULT 'BOTH',
                notes TEXT NOT NULL DEFAULT ''
            );
            """
        )


def _upsert_learner_profile(p: Dict[str, Any]) -> Dict[str, Any]:
    init_sim_learner_table()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO sim_learner_profiles (
                sim_id, updated_at_wib, sample_trades, wins, losses, winrate_pct,
                min_vol_ratio, buy_score_adj, sell_score_adj,
                n1_min_pump_pct, n2_min_vol_ratio, aman_min_vol_ratio,
                size_multiplier, direction_bias, notes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                p["sim_id"],
                p["updated_at_wib"],
                int(p["sample_trades"]),
                int(p["wins"]),
                int(p["losses"]),
                float(p["winrate_pct"]),
                float(p["min_vol_ratio"]),
                int(p["buy_score_adj"]),
                int(p["sell_score_adj"]),
                float(p["n1_min_pump_pct"]),
                float(p["n2_min_vol_ratio"]),
                float(p["aman_min_vol_ratio"]),
                float(p["size_multiplier"]),
                str(p["direction_bias"]),
                str(p["notes"]),
            ),
        )
    return p


def get_sim_learner_profile(sim_id: str) -> Dict[str, Any]:
    """Read a simulation's own independent learner profile directly from trading_log.db."""
    defaults = {
        "sim_id": sim_id,
        "updated_at_wib": "",
        "sample_trades": 0,
        "wins": 0,
        "losses": 0,
        "winrate_pct": 0.0,
        "min_vol_ratio": 1.30,
        "buy_score_adj": 0,
        "sell_score_adj": 0,
        "n1_min_pump_pct": 35.0,
        "n2_min_vol_ratio": 1.50,
        "aman_min_vol_ratio": 1.30,
        "size_multiplier": 1.0,
        "direction_bias": "BOTH",
        "notes": "Default baseline",
    }
    try:
        init_sim_learner_table()
        with get_conn() as conn:
            row = conn.execute(
                "SELECT * FROM sim_learner_profiles WHERE sim_id = ?", (sim_id,)
            ).fetchone()
        if row:
            defaults.update(dict(row))
    except Exception:
        pass
    return defaults


def run_all_independent_learners(v33_learned_params: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """
    Run SEPARATE, independent auto-learners for each simulation (never mixing stats across sims)
    and store all profiles in one central table `sim_learner_profiles` in trading_log.db.
    """
    init_sim_learner_table()
    ts_now = now_wib().isoformat(timespec="seconds")
    profiles: Dict[str, Dict[str, Any]] = {}

    with get_conn() as conn:
        # 1. MAIN_V33 (strictly from predictions table)
        p_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT signal, status FROM predictions WHERE signal IN ('BUY','SELL') AND status IN ('WIN','LOSS') ORDER BY id DESC LIMIT 50"
            ).fetchall()
        ]
        pw = sum(1 for r in p_rows if r["status"] == "WIN")
        pl = len(p_rows) - pw
        profiles["MAIN_V33"] = _upsert_learner_profile(
            {
                "sim_id": "MAIN_V33",
                "updated_at_wib": ts_now,
                "sample_trades": len(p_rows),
                "wins": pw,
                "losses": pl,
                "winrate_pct": round(pw / max(len(p_rows), 1) * 100.0, 1) if p_rows else 0.0,
                "min_vol_ratio": float(v33_learned_params.get("min_volume_ratio", 1.30)),
                "buy_score_adj": int(v33_learned_params.get("buy_threshold_adj", 0)),
                "sell_score_adj": int(v33_learned_params.get("sell_threshold_adj", 0)),
                "n1_min_pump_pct": 35.0,
                "n2_min_vol_ratio": 1.50,
                "aman_min_vol_ratio": float(v33_learned_params.get("min_volume_ratio", 1.30)),
                "size_multiplier": 1.0,
                "direction_bias": "BOTH",
                "notes": " | ".join(v33_learned_params.get("notes") or ["Stabil"]),
            }
        )

        # 2. REAL_MODE_AMAN (strictly from real_mode_trades WHERE bucket='AMAN')
        rm_a = [
            dict(r)
            for r in conn.execute(
                "SELECT direction, status FROM real_mode_trades WHERE bucket='AMAN' AND status!='OPEN' ORDER BY id DESC LIMIT 30"
            ).fetchall()
        ]
        aw = sum(1 for r in rm_a if r["status"] in ("WIN", "TRAIL_WIN", "COT_WIN"))
        al = len(rm_a) - aw
        awr = round(aw / max(len(rm_a), 1) * 100.0, 1) if rm_a else 0.0
        a_vol, a_buy_adj, a_sell_adj, a_size = 1.30, 0, 0, 1.0
        a_notes = []
        if len(rm_a) >= 5 and awr < 35.0:
            a_vol = 1.45
            a_buy_adj = 4
            a_sell_adj = 4
            a_size = 0.75
            a_notes.append(f"AMAN WR rendah ({aw}W/{al}L={awr}%) -> perketat Vol>=1.45x, skor +4, modal 0.75x.")
        else:
            a_notes.append(f"AMAN stabil ({aw}W/{al}L={awr}%).")
        profiles["REAL_MODE_AMAN"] = _upsert_learner_profile(
            {
                "sim_id": "REAL_MODE_AMAN",
                "updated_at_wib": ts_now,
                "sample_trades": len(rm_a),
                "wins": aw,
                "losses": al,
                "winrate_pct": awr,
                "min_vol_ratio": a_vol,
                "buy_score_adj": a_buy_adj,
                "sell_score_adj": a_sell_adj,
                "n1_min_pump_pct": 35.0,
                "n2_min_vol_ratio": 1.50,
                "aman_min_vol_ratio": a_vol,
                "size_multiplier": a_size,
                "direction_bias": "BOTH",
                "notes": " ".join(a_notes),
            }
        )

        # 3. REAL_MODE_NEKAT (strictly from real_mode_trades WHERE bucket='NEKAT')
        rm_n = [
            dict(r)
            for r in conn.execute(
                "SELECT setup_name, direction, status FROM real_mode_trades WHERE bucket='NEKAT' AND status!='OPEN' ORDER BY id DESC LIMIT 30"
            ).fetchall()
        ]
        nw = sum(1 for r in rm_n if r["status"] in ("WIN", "TRAIL_WIN", "COT_WIN"))
        nl = len(rm_n) - nw
        nwr = round(nw / max(len(rm_n), 1) * 100.0, 1) if rm_n else 0.0
        n1_rows = [r for r in rm_n if "N1_SHORT" in str(r["setup_name"] or "")]
        n2_rows = [r for r in rm_n if "N2_PREBREAKOUT" in str(r["setup_name"] or "")]
        n1_wr = (sum(1 for r in n1_rows if r["status"] in ("WIN", "TRAIL_WIN", "COT_WIN")) / len(n1_rows) * 100.0) if n1_rows else 100.0
        n2_wr = (sum(1 for r in n2_rows if r["status"] in ("WIN", "TRAIL_WIN", "COT_WIN")) / len(n2_rows) * 100.0) if n2_rows else 100.0
        n1_pump = 40.0 if (len(n1_rows) >= 5 and n1_wr < 50.0) else 35.0
        n2_vol = 1.80 if (len(n2_rows) >= 5 and n2_wr < 50.0) else 1.50
        recent3_loss = len(rm_n) >= 3 and all(r["status"] not in ("WIN", "TRAIL_WIN", "COT_WIN") for r in rm_n[:3])
        n_size = 0.75 if recent3_loss else 1.0
        n_note = f"NEKAT ({nw}W/{nl}L={nwr}%, N1={n1_wr:.0f}%, N2={n2_wr:.0f}%) -> N1>={n1_pump:.0f}%, N2 Vol>={n2_vol:.2f}x, size={n_size}x."
        profiles["REAL_MODE_NEKAT"] = _upsert_learner_profile(
            {
                "sim_id": "REAL_MODE_NEKAT",
                "updated_at_wib": ts_now,
                "sample_trades": len(rm_n),
                "wins": nw,
                "losses": nl,
                "winrate_pct": nwr,
                "min_vol_ratio": n2_vol,
                "buy_score_adj": 0,
                "sell_score_adj": 0,
                "n1_min_pump_pct": n1_pump,
                "n2_min_vol_ratio": n2_vol,
                "aman_min_vol_ratio": 1.30,
                "size_multiplier": n_size,
                "direction_bias": "BOTH",
                "notes": n_note,
            }
        )

        # 4. MOONSHOT_LAB (strictly from moonshot_experiments M1-M4, excluding M5 50x & M6 anti-rule)
        tbl_m = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='moonshot_experiments'").fetchone()
        ms_rows = (
            [
                dict(r)
                for r in conn.execute(
                    "SELECT exp_code, direction, status FROM moonshot_experiments "
                    "WHERE exp_code IN ('M1_MOONSHOT_SPOT_3X','M2_JACKPOT_LEV10X_1000PCT','M3_DEGEN_LEV20X_BREAKOUT','M4_CRASH_SHORT_LEV10X') "
                    "AND status!='OPEN' ORDER BY id DESC LIMIT 40"
                ).fetchall()
            ]
            if tbl_m
            else []
        )
        mw = sum(1 for r in ms_rows if r["status"] == "JACKPOT_WIN")
        ml = len(ms_rows) - mw
        mwr = round(mw / max(len(ms_rows), 1) * 100.0, 1) if ms_rows else 0.0
        m4_rows = [r for r in ms_rows if r["exp_code"] == "M4_CRASH_SHORT_LEV10X"]
        m4_wr = (sum(1 for r in m4_rows if r["status"] == "JACKPOT_WIN") / len(m4_rows) * 100.0) if m4_rows else 100.0
        m_buy_rows = [r for r in ms_rows if r["direction"] == "BUY"]
        m_buy_wr = (sum(1 for r in m_buy_rows if r["status"] == "JACKPOT_WIN") / len(m_buy_rows) * 100.0) if m_buy_rows else 50.0
        m_n1_pump = 40.0 if (len(m4_rows) >= 6 and m4_wr < 50.0) else 35.0
        m_vol = 1.60 if (len(m_buy_rows) >= 8 and m_buy_wr < 42.0) else 1.30
        m_bias = "PREFER_SELL" if (len(m4_rows) >= 5 and m4_wr >= 60.0 and m_buy_wr < 45.0) else "BOTH"
        profiles["MOONSHOT_LAB"] = _upsert_learner_profile(
            {
                "sim_id": "MOONSHOT_LAB",
                "updated_at_wib": ts_now,
                "sample_trades": len(ms_rows),
                "wins": mw,
                "losses": ml,
                "winrate_pct": mwr,
                "min_vol_ratio": m_vol,
                "buy_score_adj": 0,
                "sell_score_adj": 0,
                "n1_min_pump_pct": m_n1_pump,
                "n2_min_vol_ratio": m_vol,
                "aman_min_vol_ratio": 1.30,
                "size_multiplier": 1.0,
                "direction_bias": m_bias,
                "notes": f"Moonshot M1-M4 ({mw}W/{ml}L={mwr}%, M4={m4_wr:.0f}%, BUY={m_buy_wr:.0f}%) -> M4>={m_n1_pump:.0f}%, BUY Vol>={m_vol:.2f}x, bias={m_bias}.",
            }
        )

    # 5. LIVE_10K_REALTIME (strictly from crypto-live-trader/live_trades.db if present on host)
    if LIVE_DB_PATH.exists():
        try:
            cl = sqlite3.connect(LIVE_DB_PATH, timeout=10)
            cl.row_factory = sqlite3.Row
            lt = [dict(r) for r in cl.execute("SELECT bucket, setup_name, direction, status FROM bot_trades WHERE status!='OPEN' ORDER BY id DESC LIMIT 30").fetchall()]
            cl.close()
            lw = sum(1 for r in lt if r["status"] in ("WIN", "TRAIL_WIN", "COT_WIN"))
            ll = len(lt) - lw
            lwr = round(lw / max(len(lt), 1) * 100.0, 1) if lt else 0.0
            # Conservative adaptation: only tighten when >= 5 trades show cold streak
            l_recent3_loss = len(lt) >= 3 and all(r["status"] not in ("WIN", "TRAIL_WIN", "COT_WIN") for r in lt[:3])
            l_aman_vol = 1.45 if (len(lt) >= 5 and lwr < 35.0) else 1.30
            l_n2_vol = 1.80 if (len(lt) >= 5 and lwr < 35.0) else 1.50
            l_size = 0.75 if l_recent3_loss else 1.0
            profiles["LIVE_10K_REALTIME"] = _upsert_learner_profile(
                {
                    "sim_id": "LIVE_10K_REALTIME",
                    "updated_at_wib": ts_now,
                    "sample_trades": len(lt),
                    "wins": lw,
                    "losses": ll,
                    "winrate_pct": lwr,
                    "min_vol_ratio": l_aman_vol,
                    "buy_score_adj": 4 if (len(lt) >= 5 and lwr < 35.0) else 0,
                    "sell_score_adj": 4 if (len(lt) >= 5 and lwr < 35.0) else 0,
                    "n1_min_pump_pct": 35.0,
                    "n2_min_vol_ratio": l_n2_vol,
                    "aman_min_vol_ratio": l_aman_vol,
                    "size_multiplier": l_size,
                    "direction_bias": "BOTH",
                    "notes": f"Live $10k ({lw}W/{ll}L={lwr}%) -> AMAN Vol>={l_aman_vol:.2f}x, N2 Vol>={l_n2_vol:.2f}x, size={l_size}x (cold-streak guard={'ON' if l_recent3_loss else 'OFF'}).",
                }
            )
        except Exception:
            pass

    return profiles


def main() -> None:
    init_db()
    today_wib = now_wib().strftime("%Y-%m-%d")
    lesson = analyze_daily_win_loss(today_wib)
    special = tag_special_market_dates(today_wib)
    sim_profiles = run_all_independent_learners(lesson.get("learned_params") or {})
    brain = compile_shared_brain()
    print(
        json.dumps(
            {
                "date_wib": today_wib,
                "daily_lesson": lesson,
                "special_dates_tagged": len(special),
                "special_tags": [s["event_tag"] for s in special],
                "independent_learners_updated": list(sim_profiles.keys()),
                "shared_brain_active_bans": len(brain.get("active_coin_bans", [])),
            },
            indent=2,
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
