import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

from db import get_latest_watchlist, init_db, query_predictions_since

BASE_DIR = Path(__file__).resolve().parent
WIB = timezone(timedelta(hours=7))

# Clean v2.1 epoch so legacy v2.0 stacked trades don't pollute Rp 300,000 simulations
SIM_START_ISO = "2026-12-07T21:30:00+07:00"
CAPITAL_IDR = 300_000.0
USD_IDR = 16_200.0


def _sim_wallet_trades(
    trades: List[Dict[str, Any]],
    initial_idr: float,
    alloc_fraction: float,
    leverage: float = 1.0,
    daily_tp_pct: float = 999.0,
    daily_sl_pct: float = -999.0,
    max_trades_per_day: int = 2,
    extra_lev_fee_pct: float = 0.0,
) -> Dict[str, Any]:
    balance = initial_idr
    peak = initial_idr
    max_dd_pct = 0.0
    liquidated = False
    wins = 0
    losses = 0
    executed = 0

    by_day_pnl_pct: Dict[str, float] = defaultdict(float)
    by_day_count: Dict[str, int] = defaultdict(int)
    daily_target_hits = 0
    days_hit_set = set()

    for t in trades:
        if liquidated or balance <= 10_000:
            liquidated = True
            balance = 0.0
            break

        day = (t.get("exit_time") or t["created_at"])[:10]
        if by_day_count[day] >= max_trades_per_day:
            continue
        if by_day_pnl_pct[day] >= daily_tp_pct or by_day_pnl_pct[day] <= daily_sl_pct:
            continue

        pnl_net_1x = float(t.get("pnl_net_pct") or 0.0)
        # Apply leverage & futures funding/slippage overhead
        eff_pnl_pct = (pnl_net_1x * leverage) - extra_lev_fee_pct

        # Liquidation check on allocated margin (isolated margin model)
        margin = balance * alloc_fraction
        if eff_pnl_pct <= -90.0:
            # Isolated margin wiped out
            pnl_idr = -margin
            eff_pnl_pct = -100.0
        else:
            pnl_idr = margin * (eff_pnl_pct / 100.0)

        balance += pnl_idr
        executed += 1
        by_day_count[day] += 1

        day_pct_on_bal = (pnl_idr / initial_idr) * 100.0
        by_day_pnl_pct[day] += day_pct_on_bal
        if by_day_pnl_pct[day] >= daily_tp_pct and day not in days_hit_set:
            days_hit_set.add(day)
            daily_target_hits += 1

        if pnl_idr > 0:
            wins += 1
        else:
            losses += 1

        if balance <= 10_000:
            balance = 0.0
            liquidated = True
            max_dd_pct = 100.0
            break

        if balance > peak:
            peak = balance
        dd = ((peak - balance) / peak) * 100.0 if peak > 0 else 0.0
        if dd > max_dd_pct:
            max_dd_pct = dd

    total_ret_pct = ((balance - initial_idr) / initial_idr) * 100.0
    wr = (wins / (wins + losses) * 100.0) if (wins + losses) > 0 else 0.0

    return {
        "initial_idr": int(initial_idr),
        "balance_idr": int(round(balance)),
        "pnl_idr": int(round(balance - initial_idr)),
        "pnl_pct": round(total_ret_pct, 2),
        "trades": executed,
        "win": wins,
        "loss": losses,
        "winrate_pct": round(wr, 1),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "daily_target_hits": daily_target_hits,
        "liquidated": liquidated,
    }


def run_simulations(since_iso: str = SIM_START_ISO) -> Dict[str, Any]:
    init_db()
    rows = query_predictions_since(since_iso)
    closed = [
        r
        for r in rows
        if r["signal"] in ("BUY", "SELL") and r["status"] in ("WIN", "LOSS", "EXPIRED")
    ]
    # Sort chronologically by exit time
    closed.sort(key=lambda r: r.get("exit_time") or r["created_at"])

    wl = get_latest_watchlist() or {}
    low_syms = [x["symbol"] for x in wl.get("low_risk", [])]
    high_syms = [x["symbol"] for x in wl.get("high_risk", [])]

    # Fallback if watchlist is empty
    if not low_syms:
        low_syms = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "NEARUSDT"]
    if not high_syms:
        high_syms = ["PEPEUSDT", "DOGEUSDT", "ESPUSDT", "CKBUSDT", "STRKUSDT"]

    # ------------------------------------------------------------------
    # GROUP A: 5 Split Pairs (Rp 150k Low Risk + Rp 150k High Risk)
    # ------------------------------------------------------------------
    group_a = []
    for i in range(min(len(low_syms), len(high_syms), 5)):
        l_sym = low_syms[i]
        h_sym = high_syms[i]
        pair_trades = [t for t in closed if t["symbol"] in (l_sym, h_sym)]
        res = _sim_wallet_trades(
            pair_trades,
            initial_idr=CAPITAL_IDR,
            alloc_fraction=0.5,  # Rp 150.000 per coin
            leverage=1.0,
            max_trades_per_day=2,
        )
        group_a.append(
            {
                "name": f"Pair {i+1}: {l_sym[:-4]} + {h_sym[:-4]}",
                "low_coin": l_sym,
                "high_coin": h_sym,
                **res,
            }
        )

    # ------------------------------------------------------------------
    # GROUP B: 10 Single-Coin All-In Wallets (Rp 300k per coin)
    # ------------------------------------------------------------------
    group_b = []
    for tier, syms in [("LOW_RISK", low_syms[:5]), ("HIGH_RISK", high_syms[:5])]:
        for sym in syms:
            c_trades = [t for t in closed if t["symbol"] == sym]
            res = _sim_wallet_trades(
                c_trades,
                initial_idr=CAPITAL_IDR,
                alloc_fraction=1.0,  # All-in Rp 300.000 on 1 coin
                leverage=1.0,
                max_trades_per_day=2,
            )
            group_b.append({"symbol": sym, "risk_tier": tier, **res})

    # ------------------------------------------------------------------
    # GROUP C: Target & Leverage Profiles (Corporate Worker 1-2 trades/day)
    # Uses top-confidence trades across active pairs (best 1 Low + 1 High)
    # ------------------------------------------------------------------
    target_3_5_usd_pct = (4.0 * USD_IDR / CAPITAL_IDR) * 100.0  # ~$4/day = +21.6%/day

    profiles_spec = [
        (
            "C1_REALISTIS_SPOT",
            "Spot 1x · Target 0.5–1.5%/hari (Split 150k/150k, Stop Rugi -2%/hari)",
            dict(alloc_fraction=0.5, leverage=1.0, daily_tp_pct=1.5, daily_sl_pct=-2.0, max_trades_per_day=2, extra_lev_fee_pct=0.0),
        ),
        (
            "C2_KEJAR_4USD_SPOT",
            "Spot 1x · Kejar $3–$5/hari (+21.6%/hari, All-In 300k tanpa leverage)",
            dict(alloc_fraction=1.0, leverage=1.0, daily_tp_pct=target_3_5_usd_pct, daily_sl_pct=-99.0, max_trades_per_day=6, extra_lev_fee_pct=0.0),
        ),
        (
            "C3_MODERAT_LEV5X",
            "Leverage 5x · Target 3%/hari (Split 150k/150k, Stop Rugi -5%/hari)",
            dict(alloc_fraction=0.5, leverage=5.0, daily_tp_pct=3.0, daily_sl_pct=-5.0, max_trades_per_day=2, extra_lev_fee_pct=0.15),
        ),
        (
            "C4_KEJAR_4USD_LEV15X",
            "Leverage 15x · Kejar $3–$5/hari (+21.6%/hari, All-In 300k, Rawan Likuidasi)",
            dict(alloc_fraction=1.0, leverage=15.0, daily_tp_pct=target_3_5_usd_pct, daily_sl_pct=-99.0, max_trades_per_day=4, extra_lev_fee_pct=0.3),
        ),
    ]

    group_c = []
    for code, desc, kwargs in profiles_spec:
        res = _sim_wallet_trades(closed, initial_idr=CAPITAL_IDR, **kwargs)
        group_c.append({"code": code, "description": desc, **res})

    return {
        "sim_start_wib": since_iso,
        "capital_idr": int(CAPITAL_IDR),
        "closed_v21_trades": len(closed),
        "group_a_split_pairs": group_a,
        "group_b_single_allin": group_b,
        "group_c_target_leverage": group_c,
    }


if __name__ == "__main__":
    print(json.dumps(run_simulations(), indent=2, ensure_ascii=False))
