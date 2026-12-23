import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from db import get_conn, init_db

BASE_DIR = Path(__file__).resolve().parent
SHARED_BRAIN_PATH = BASE_DIR / "shared_brain.json"
LEARNED_PATH = BASE_DIR / "learned_params.json"
LIVE_TRADER_DIR = BASE_DIR.parent / "crypto-live-trader"
LIVE_DB_PATH = LIVE_TRADER_DIR / "live_trades.db"
LIVE_SHARED_COPY_PATH = LIVE_TRADER_DIR / "shared_brain.json"

WIB = timezone(timedelta(hours=7))

PROVEN_LESSONS_CATALOG = [
    {"id": 1, "code": "ANTI_STACKING", "rule": "Maks 1 posisi OPEN per (symbol, timeframe/bucket); dilarang tumpuk order."},
    {"id": 2, "code": "EMA21_PULLBACK_ONLY", "rule": "Dilarang kejar RSI >= 65 di tren biasa; wajib pullback dekat EMA21."},
    {"id": 3, "code": "STOPHUNT_ROLLOVER_BLOCK", "rule": "Blokir semua entry baru jam 06:00-07:30 WIB (rawan jarum daily rollover)."},
    {"id": 4, "code": "STRICT_HTF_ALIGNMENT", "rule": "Wajib 4h == 1h searah & Anti-Short di dasar Extreme Fear (F&G <= 12 butuh Vol >= 1.6x)."},
    {"id": 5, "code": "MANDATORY_TRAILING_AND_COT", "rule": "Leverage wajib pakai Progressive Trailing Lock + Smart COT agar profit puncak tidak balik jadi likuidasi."},
    {"id": 6, "code": "ANTI_PARABOLIC_15M_AND_NODUP", "rule": "Blokir 15m ATR > 5.5% & cegah duplikasi koin antar slot Moonshot M1-M5."},
    {"id": 7, "code": "ANTI_PARABOLIC_BUY_35PCT", "rule": "Blokir semua BUY di 15m/1h jika kenaikan 24 jam > +35% (75.5%-80.4% berakhir merah)."},
    {"id": 8, "code": "ANTI_FALLING_KNIFE_CONFIRMED", "rule": "M6 membuktikan tangkap pisau jatuh <= -12% berujung likuidasi beruntun."},
    {"id": 9, "code": "NO_50X_LOTTERY_REAL_MONEY", "rule": "50x kena likuidasi 65.2%; modal nyata maksimal 5x Isolated (Short Over-Pump & Pre-Breakout)."},
    {"id": 10, "code": "DAILY_KILL_SWITCH_2SL", "rule": "Second-Chance hanya A+ (HALF 50%) setelah 1 SL; Hard Stop total setelah 2 SL di hari yang sama."},
    {"id": 11, "code": "AMAN_MTF_15M_AND_ATR_15", "rule": "Kantong AMAN wajib 4h=1h=15m searah + pullback EMA21 + SL 1.5x ATR / TP 2.6x ATR."},
    {"id": 12, "code": "OVERPUMP_SHORT_MIN_35PCT", "rule": "Short Over-Pump (N1 & M4) wajib kenaikan 24j >= +35% (di bawah +35% winrate turun < 50%)."},
    {"id": 13, "code": "ANTI_POST_DUMP_BUY_48H", "rule": "Koin bekas over-pump / habis di-Short N1/M4 atau range 24j > 35% DILARANG di-BUY selama 48 jam."},
    {"id": 14, "code": "SHORT_RSI_FLOOR_AND_6H_COOLDOWN", "rule": "Short Over-Pump wajib 50 <= RSI15m <= 70 (jangan short dasar pantulan) + Cooldown 6 jam setelah tutup."},
    {"id": 15, "code": "SINGLE_INSTANCE_BUCKET_LOCK", "rule": "Kunci anti-dobel per bucket di database sebelum eksekusi order live."},
    {"id": 16, "code": "STOPHUNT_CYCLE_SCHEMA_SAFE", "rule": "Pastikan siklus skip 06:00-07:30 WIB tetap mengembalikan metrik posisi & budget lengkap."},
    {"id": 17, "code": "STOCK_TOKEN_COT_GUARD", "rule": "Token saham (*BUSDT/OPENAIUSDT) tetap dipertahankan karena WR positif, dijaga COT 12j saat luar jam AS."},
    {"id": 18, "code": "CROSS_SIM_TOXIC_COIN_BAN", "rule": "Jika >= 2 simulasi kalah di koin+arah yang sama dalam 24j (atau M6 konfirmasi jebakan), blokir lintas semua simulasi 24j."},
]


def now_wib() -> datetime:
    return datetime.now(WIB)


def _parse_dt(ts_str: Optional[str]) -> Optional[datetime]:
    if not ts_str:
        return None
    try:
        dt = datetime.fromisoformat(str(ts_str))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=WIB)
        return dt.astimezone(WIB)
    except Exception:
        return None


def init_shared_brain_table() -> None:
    init_db()
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS shared_brain_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                compiled_at_wib TEXT NOT NULL,
                symbol TEXT NOT NULL,
                blocked_direction TEXT NOT NULL,
                rule_code TEXT NOT NULL,
                source_sims TEXT NOT NULL,
                starts_at_wib TEXT NOT NULL,
                expires_at_wib TEXT NOT NULL,
                reason TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_sbe_sym_exp ON shared_brain_events(symbol, expires_at_wib);
            """
        )


def _collect_all_sim_events(lookback_hours: float = 72.0) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Read trades & outcomes across Real-Mode, v3.3, Moonshot M1-M6, and Live $10k Bot (if available)."""
    now_dt = now_wib()
    cutoff_dt = now_dt - timedelta(hours=lookback_hours)
    cutoff_iso = cutoff_dt.isoformat(timespec="seconds")

    events: List[Dict[str, Any]] = []
    scoreboard: Dict[str, Any] = {}

    with get_conn() as conn:
        # 1. Real-Mode Hybrid Rp 300k
        rm_rows = [dict(r) for r in conn.execute("SELECT * FROM real_mode_trades ORDER BY id ASC").fetchall()]
        rm_closed = [r for r in rm_rows if r["status"] != "OPEN"]
        rm_w = sum(1 for r in rm_closed if r["status"] in ("WIN", "TRAIL_WIN", "COT_WIN"))
        scoreboard["REAL_MODE_300K"] = {
            "closed": len(rm_closed),
            "wins": rm_w,
            "losses": len(rm_closed) - rm_w,
            "winrate_pct": round(rm_w / max(len(rm_closed), 1) * 100.0, 1) if rm_closed else 0.0,
            "net_pnl_idr": round(sum(float(r["pnl_idr"] or 0.0) for r in rm_closed), 2),
        }
        for r in rm_rows:
            cr_dt = _parse_dt(r.get("created_at_wib"))
            ex_dt = _parse_dt(r.get("exit_time_wib"))
            setup = str(r.get("setup_name") or "")
            if cr_dt and cr_dt >= cutoff_dt and "N1_SHORT" in setup:
                events.append({
                    "kind": "OVERPUMP_SHORT_TRIGGER",
                    "sim": f"REAL_MODE_{r['bucket']}",
                    "symbol": r["symbol"],
                    "direction": "SELL",
                    "event_dt": cr_dt,
                    "detail": f"Real-Mode N1 Short Over-Pump pada {r['symbol']}",
                })
            if r["status"] in ("LOSS", "COT_LOSS") and ex_dt and ex_dt >= cutoff_dt:
                roi = float(r.get("roi_pct") or 0.0)
                if r["status"] == "LOSS" or roi <= -8.0:
                    events.append({
                        "kind": "SIM_LOSS",
                        "sim": f"REAL_MODE_{r['bucket']}",
                        "symbol": r["symbol"],
                        "direction": r["direction"],
                        "event_dt": ex_dt,
                        "detail": f"Real-Mode {r['bucket']} {r['status']} ({roi:+.1f}%) di {r['symbol']}",
                    })

        # 2. Main v3.3 Predictions
        p_closed = [
            dict(r)
            for r in conn.execute(
                "SELECT symbol, timeframe, signal, status, pnl_net_pct, loss_category, created_at, exit_time "
                "FROM predictions WHERE status IN ('WIN','LOSS')"
            ).fetchall()
        ]
        pw = sum(1 for r in p_closed if r["status"] == "WIN")
        scoreboard["MAIN_V33"] = {
            "closed": len(p_closed),
            "wins": pw,
            "losses": len(p_closed) - pw,
            "winrate_pct": round(pw / max(len(p_closed), 1) * 100.0, 1) if p_closed else 0.0,
            "net_pnl_pct": round(sum(float(r["pnl_net_pct"] or 0.0) for r in p_closed), 2),
        }
        for r in p_closed:
            if r["status"] != "LOSS":
                continue
            ex_dt = _parse_dt(r.get("exit_time") or r.get("created_at"))
            if ex_dt and ex_dt >= cutoff_dt:
                events.append({
                    "kind": "SIM_LOSS",
                    "sim": f"V33_{r['timeframe']}",
                    "symbol": r["symbol"],
                    "direction": r["signal"],
                    "event_dt": ex_dt,
                    "detail": f"v3.3 {r['timeframe']} LOSS ({float(r['pnl_net_pct'] or 0):+.1f}%, {r.get('loss_category') or 'SL'})",
                })

        # 3. Moonshot Lab M1-M6
        tbl_check = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='moonshot_experiments'"
        ).fetchone()
        if tbl_check:
            ms_rows = [dict(r) for r in conn.execute("SELECT * FROM moonshot_experiments ORDER BY id ASC").fetchall()]
            for code in sorted({r["exp_code"] for r in ms_rows}):
                sub = [r for r in ms_rows if r["exp_code"] == code and r["status"] != "OPEN"]
                mw = sum(1 for r in sub if r["status"] == "JACKPOT_WIN")
                scoreboard[code] = {
                    "closed": len(sub),
                    "wins": mw,
                    "losses": len(sub) - mw,
                    "winrate_pct": round(mw / max(len(sub), 1) * 100.0, 1) if sub else 0.0,
                    "net_pnl_idr": round(sum(float(r["pnl_idr"] or 0.0) for r in sub), 2),
                }
            for r in ms_rows:
                code = r["exp_code"]
                cr_dt = _parse_dt(r.get("created_at_wib"))
                ex_dt = _parse_dt(r.get("exit_time_wib"))
                note = str(r.get("note") or "")

                # M4 Over-Pump Short -> warns other bots not to BUY post-dump bounce for 48h (only genuine >=+35% pumps!)
                if code == "M4_CRASH_SHORT_LEV10X" and cr_dt and cr_dt >= cutoff_dt:
                    is_real_overpump = True
                    if "Chg 24j " in note:
                        try:
                            chg_part = note.split("Chg 24j ", 1)[1].split("%", 1)[0]
                            is_real_overpump = float(chg_part) >= 35.0
                        except Exception:
                            pass
                    if is_real_overpump:
                        events.append({
                            "kind": "OVERPUMP_SHORT_TRIGGER",
                            "sim": "MOONSHOT_M4",
                            "symbol": r["symbol"],
                            "direction": "SELL",
                            "event_dt": cr_dt,
                            "detail": f"M4 Over-Pump Short mendeteksi lonjakan ekstrem {r['symbol']}",
                        })

                # M1-M4 Losses/Liquidations -> share 6h cooldown & multi-sim toxic detection (skip M5 50x noise!)
                if code in ("M1_MOONSHOT_SPOT_3X", "M2_JACKPOT_LEV10X_1000PCT", "M3_DEGEN_LEV20X_BREAKOUT", "M4_CRASH_SHORT_LEV10X"):
                    if r["status"] in ("LOSS", "LIQUIDATED") and ex_dt and ex_dt >= cutoff_dt:
                        events.append({
                            "kind": "SIM_LOSS",
                            "sim": code[:2],
                            "symbol": r["symbol"],
                            "direction": r["direction"],
                            "event_dt": ex_dt,
                            "detail": f"{code[:2]} {r['status']} ({float(r.get('roi_pct') or 0):+.1f}%) di {r['symbol']}",
                        })

                # M6 Contrarian Anti-Rules -> turn M6 LIQUIDATIONS into CONFIRMED TRAP WARNINGS for real bots!
                if code == "M6_CONTRARIAN_ANTI_RULES" and r["status"] in ("LOSS", "LIQUIDATED") and ex_dt and ex_dt >= cutoff_dt:
                    if "ANTI_PARABOLIC_BUY" in note or "OVERBOUGHT_TOP_CHASE" in note:
                        events.append({
                            "kind": "M6_PARABOLIC_TRAP_CONFIRMED",
                            "sim": "MOONSHOT_M6_TRAP_RADAR",
                            "symbol": r["symbol"],
                            "direction": "BUY",
                            "event_dt": ex_dt,
                            "detail": f"M6 membuktikan BUY pucuk {r['symbol']} kena {r['status']} (-100%)",
                        })
                    elif "FALLING_KNIFE_BUY" in note:
                        events.append({
                            "kind": "M6_FALLING_KNIFE_CONFIRMED",
                            "sim": "MOONSHOT_M6_TRAP_RADAR",
                            "symbol": r["symbol"],
                            "direction": "BUY",
                            "event_dt": ex_dt,
                            "detail": f"M6 membuktikan pisau jatuh {r['symbol']} kena {r['status']}",
                        })

    # 4. Live $10k Real-Time Bot (if running on same host)
    if LIVE_DB_PATH.exists():
        try:
            cl = sqlite3.connect(LIVE_DB_PATH, timeout=10)
            cl.row_factory = sqlite3.Row
            lt_rows = [dict(r) for r in cl.execute("SELECT * FROM bot_trades ORDER BY id ASC").fetchall()]
            cl.close()
            lt_closed = [r for r in lt_rows if r["status"] != "OPEN"]
            lw = sum(1 for r in lt_closed if r["status"] in ("WIN", "TRAIL_WIN", "COT_WIN"))
            scoreboard["LIVE_10K_REALTIME"] = {
                "closed": len(lt_closed),
                "wins": lw,
                "losses": len(lt_closed) - lw,
                "winrate_pct": round(lw / max(len(lt_closed), 1) * 100.0, 1) if lt_closed else 0.0,
                "net_pnl_usdt": round(sum(float(r["pnl_usdt"] or 0.0) for r in lt_closed), 2),
            }
            for r in lt_rows:
                cr_dt = _parse_dt(r.get("created_at_wib"))
                ex_dt = _parse_dt(r.get("exit_time_wib"))
                setup = str(r.get("setup_name") or "")
                if cr_dt and cr_dt >= cutoff_dt and "N1_SHORT" in setup:
                    events.append({
                        "kind": "OVERPUMP_SHORT_TRIGGER",
                        "sim": f"LIVE10K_{r['bucket']}",
                        "symbol": r["symbol"],
                        "direction": "SELL",
                        "event_dt": cr_dt,
                        "detail": f"Live $10k N1 Short Over-Pump pada {r['symbol']}",
                    })
                if r["status"] in ("LOSS", "COT_LOSS") and ex_dt and ex_dt >= cutoff_dt:
                    roi = float(r.get("roi_pct") or 0.0)
                    if r["status"] == "LOSS" or roi <= -8.0:
                        events.append({
                            "kind": "SIM_LOSS",
                            "sim": f"LIVE10K_{r['bucket']}",
                            "symbol": r["symbol"],
                            "direction": r["direction"],
                            "event_dt": ex_dt,
                            "detail": f"Live $10k {r['bucket']} {r['status']} ({roi:+.1f}%) di {r['symbol']}",
                        })
        except Exception:
            pass

    return events, scoreboard


def compile_shared_brain() -> Dict[str, Any]:
    """Compile lessons, cooldowns, and hazard bans across ALL simulations into shared_brain.json."""
    init_shared_brain_table()
    now_dt = now_wib()
    events, scoreboard = _collect_all_sim_events(lookback_hours=72.0)

    learned = {"min_volume_ratio": 1.30, "buy_threshold_adj": 0, "sell_threshold_adj": 0}
    if LEARNED_PATH.exists():
        try:
            learned.update(json.loads(LEARNED_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass

    # Build directional ban windows: key = (symbol, direction)
    # Keep strongest/latest expiry + merged reasons across simulations
    ban_map: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def _register_ban(
        sym: str,
        direction: str,
        start_dt: datetime,
        duration_hours: float,
        rule_code: str,
        sim_name: str,
        reason: str,
    ) -> None:
        exp_dt = start_dt + timedelta(hours=duration_hours)
        key = (sym, direction)
        cur = ban_map.get(key)
        if cur is None:
            ban_map[key] = {
                "symbol": sym,
                "direction": direction,
                "rule_code": rule_code,
                "sources": {sim_name},
                "starts_at_dt": start_dt,
                "expires_at_dt": exp_dt,
                "reasons": [reason],
            }
        else:
            cur["sources"].add(sim_name)
            if start_dt < cur["starts_at_dt"]:
                cur["starts_at_dt"] = start_dt
            if exp_dt > cur["expires_at_dt"]:
                cur["expires_at_dt"] = exp_dt
                cur["rule_code"] = rule_code
            if reason not in cur["reasons"]:
                cur["reasons"].append(reason)

    # Group losses per (symbol, direction) within rolling 24h to detect multi-sim toxic coins
    losses_by_sym_dir: Dict[Tuple[str, str], List[Dict[str, Any]]] = defaultdict(list)

    for ev in sorted(events, key=lambda x: x["event_dt"]):
        kind = ev["kind"]
        sym = ev["symbol"]
        dt = ev["event_dt"]
        sim = ev["sim"]

        if kind in ("OVERPUMP_SHORT_TRIGGER", "M6_PARABOLIC_TRAP_CONFIRMED"):
            # Lesson #13: Block BUY for 48h on any over-pumped/post-dump coin across ALL real simulations!
            _register_ban(
                sym=sym,
                direction="BUY",
                start_dt=dt,
                duration_hours=48.0,
                rule_code="POST_OVERPUMP_NO_BUY_48H",
                sim_name=sim,
                reason=ev["detail"],
            )
        elif kind == "M6_FALLING_KNIFE_CONFIRMED":
            # Lesson #8: M6 proved catching falling knife liquidated -> block BUY for 12h
            _register_ban(
                sym=sym,
                direction="BUY",
                start_dt=dt,
                duration_hours=12.0,
                rule_code="FALLING_KNIFE_TRAP_12H",
                sim_name=sim,
                reason=ev["detail"],
            )
        elif kind == "SIM_LOSS":
            # Lesson #14: Immediate 6h cooldown on same symbol & direction across ALL simulations
            _register_ban(
                sym=sym,
                direction=ev["direction"],
                start_dt=dt,
                duration_hours=6.0,
                rule_code="CROSS_SIM_SL_COOLDOWN_6H",
                sim_name=sim,
                reason=ev["detail"],
            )
            losses_by_sym_dir[(sym, ev["direction"])].append(ev)

    # Lesson #18: If >= 2 losses occurred on same (symbol, direction) within 24h -> escalate to 24h cross-sim ban!
    for (sym, direction), l_evs in losses_by_sym_dir.items():
        recent_24h = [e for e in l_evs if (now_dt - e["event_dt"]).total_seconds() <= 24 * 3600.0]
        distinct_sims = {e["sim"] for e in recent_24h}
        if len(recent_24h) >= 2:
            latest_dt = max(e["event_dt"] for e in recent_24h)
            sims_label = "+".join(sorted(distinct_sims))
            _register_ban(
                sym=sym,
                direction=direction,
                start_dt=latest_dt,
                duration_hours=24.0,
                rule_code="MULTI_SIM_TOXIC_24H",
                sim_name=sims_label,
                reason=f"{len(recent_24h)}x LOSS lintas simulasi ({sims_label}) pada {sym} {direction} dalam 24j",
            )

    active_bans: List[Dict[str, Any]] = []
    recent_ban_windows: List[Dict[str, Any]] = []

    for (_, _), b in sorted(ban_map.items(), key=lambda x: x[1]["expires_at_dt"], reverse=True):
        item = {
            "symbol": b["symbol"],
            "blocked_direction": b["direction"],
            "rule_code": b["rule_code"],
            "source_sims": sorted(b["sources"]),
            "starts_at_wib": b["starts_at_dt"].isoformat(timespec="seconds"),
            "expires_at_wib": b["expires_at_dt"].isoformat(timespec="seconds"),
            "reason": " | ".join(b["reasons"][-3:]),
        }
        recent_ban_windows.append(item)
        if b["expires_at_dt"] > now_dt:
            active_bans.append(item)

    # Read all independent per-simulation learner profiles stored in trading_log.db
    learner_profiles: Dict[str, Any] = {}
    with get_conn() as conn:
        tbl_lp = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='sim_learner_profiles'"
        ).fetchone()
        if tbl_lp:
            for row in conn.execute("SELECT * FROM sim_learner_profiles ORDER BY sim_id ASC").fetchall():
                d = dict(row)
                learner_profiles[d["sim_id"]] = d

    payload = {
        "version": "1.1-unified-brain",
        "compiled_at_wib": now_dt.isoformat(timespec="seconds"),
        "shared_parameters": {
            "min_volume_ratio": float(learned.get("min_volume_ratio", 1.30)),
            "buy_threshold_adj": int(learned.get("buy_threshold_adj", 0)),
            "sell_threshold_adj": int(learned.get("sell_threshold_adj", 0)),
            "parabolic_buy_cap_24h_pct": 35.0,
            "n1_overpump_min_24h_pct": 35.0,
            "n1_short_rsi_min": 50.0,
            "n1_short_rsi_max": 70.0,
            "n2_max_24h_range_pct": 35.0,
            "reentry_cooldown_hours": 6.0,
            "post_overpump_no_buy_hours": 48.0,
            "multi_sim_toxic_ban_hours": 24.0,
            "stophunt_window_wib": "06:00-07:30",
        },
        "sim_learner_profiles": learner_profiles,
        "active_coin_bans": active_bans,
        "recent_ban_windows_72h": recent_ban_windows[:60],
        "sim_scoreboard": scoreboard,
        "proven_lessons_catalog": PROVEN_LESSONS_CATALOG,
    }

    encoded = json.dumps(payload, indent=2, ensure_ascii=False)
    SHARED_BRAIN_PATH.write_text(encoded, encoding="utf-8")

    # Mirror directly to crypto-live-trader if folder exists on same machine
    if LIVE_TRADER_DIR.exists():
        try:
            LIVE_SHARED_COPY_PATH.write_text(encoded, encoding="utf-8")
        except Exception:
            pass

    # Persist active bans snapshot in SQLite for audit trail
    with get_conn() as conn:
        conn.execute("DELETE FROM shared_brain_events")
        for ab in active_bans:
            conn.execute(
                """
                INSERT INTO shared_brain_events (
                    compiled_at_wib, symbol, blocked_direction, rule_code,
                    source_sims, starts_at_wib, expires_at_wib, reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payload["compiled_at_wib"],
                    ab["symbol"],
                    ab["blocked_direction"],
                    ab["rule_code"],
                    ",".join(ab["source_sims"]),
                    ab["starts_at_wib"],
                    ab["expires_at_wib"],
                    ab["reason"],
                ),
            )

    return payload


def load_shared_brain() -> Dict[str, Any]:
    if SHARED_BRAIN_PATH.exists():
        try:
            return json.loads(SHARED_BRAIN_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return compile_shared_brain()


def get_sim_learner_profile(sim_id: str) -> Dict[str, Any]:
    """Read a simulation's own independent learner profile directly from trading_log.db before entry."""
    defaults: Dict[str, Any] = {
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
        with get_conn() as conn:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='sim_learner_profiles'"
            ).fetchone()
            if tbl:
                row = conn.execute(
                    "SELECT * FROM sim_learner_profiles WHERE sim_id = ?", (sim_id,)
                ).fetchone()
                if row:
                    defaults.update(dict(row))
    except Exception:
        pass
    return defaults


def check_shared_brain_block(
    symbol: str,
    direction: str,
    ref_time_wib: Optional[str] = None,
    brain: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """
    Check if (symbol, direction) is currently blocked by cross-simulation memory.
    Returns human-readable block reason if blocked, else None.
    """
    data = brain if brain is not None else load_shared_brain()
    ref_dt = _parse_dt(ref_time_wib) or now_wib()

    windows = data.get("recent_ban_windows_72h") or data.get("active_coin_bans") or []
    for w in windows:
        if w.get("symbol") != symbol:
            continue
        b_dir = w.get("blocked_direction")
        if b_dir not in (direction, "BOTH"):
            continue
        st_dt = _parse_dt(w.get("starts_at_wib"))
        ex_dt = _parse_dt(w.get("expires_at_wib"))
        if st_dt and ex_dt and st_dt <= ref_dt <= ex_dt:
            sims = ",".join(w.get("source_sims") or [])
            return f"SharedBrain [{w.get('rule_code')} dari {sims} s/d {w['expires_at_wib'][5:16]}]: {w.get('reason')}"
    return None


if __name__ == "__main__":
    res = compile_shared_brain()
    print(
        json.dumps(
            {
                "compiled_at_wib": res["compiled_at_wib"],
                "active_coin_bans_count": len(res["active_coin_bans"]),
                "active_coin_bans": res["active_coin_bans"],
                "proven_rules_count": len(res["proven_lessons_catalog"]),
                "sim_scoreboard": res["sim_scoreboard"],
            },
            indent=2,
            ensure_ascii=False,
        )
    )
