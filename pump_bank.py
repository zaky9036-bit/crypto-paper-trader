import concurrent.futures
import html
import json
import math
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

from db import get_conn, init_db
from engine import calc_ema, calc_rsi, fetch_klines, load_config
from screener import EXCLUDED_BASES, fetch_24h_tickers

BASE_DIR = Path(__file__).resolve().parent
REPORTS_DIR = BASE_DIR / "reports"
WIB = timezone(timedelta(hours=7))


def init_pump_bank_table() -> None:
    init_db()
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS pump_bank_1y (
                symbol TEXT NOT NULL,
                pump_date TEXT NOT NULL,
                open_price REAL NOT NULL,
                high_price REAL NOT NULL,
                close_price REAL NOT NULL,
                pump_high_pct REAL NOT NULL,
                pump_close_pct REAL NOT NULL,
                pump_vol_x REAL NOT NULL,
                pre_rsi REAL,
                pre_bb_width_pct REAL,
                pre_vol_x REAL,
                pre_7d_chg_pct REAL,
                pre_above_ema21 INTEGER,
                pre_above_ema50 INTEGER,
                next_1d_high_pct REAL,
                next_3d_close_pct REAL,
                next_7d_close_pct REAL,
                pattern_type TEXT NOT NULL,
                PRIMARY KEY (symbol, pump_date)
            );
            CREATE INDEX IF NOT EXISTS idx_pump_date ON pump_bank_1y(pump_date);
            CREATE INDEX IF NOT EXISTS idx_pump_pattern ON pump_bank_1y(pattern_type);
            """
        )


def _bb_width(closes: List[float], period: int = 20) -> float:
    if len(closes) < period:
        return 0.0
    sub = closes[-period:]
    mean = sum(sub) / period
    var = sum((x - mean) ** 2 for x in sub) / period
    return (4.0 * math.sqrt(var) / mean) * 100.0 if mean > 0 else 0.0


def _scan_one_coin(sym: str, endpoints: List[str]) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    try:
        ks = fetch_klines(sym, "1d", endpoints, limit=370)
        if len(ks) < 40:
            return events
        closes = [k["close"] for k in ks]
        vols = [k["volume"] for k in ks]
        e21 = calc_ema(closes, 21)
        e50 = calc_ema(closes, 50)

        for i in range(25, len(ks) - 1):
            c = ks[i]
            if c["open"] <= 0:
                continue
            high_pct = (c["high"] - c["open"]) / c["open"] * 100.0
            close_pct = (c["close"] - c["open"]) / c["open"] * 100.0
            if high_pct < 28.0 and close_pct < 22.0:
                continue

            # Pre-pump T-1 fingerprint
            avg_v20 = sum(vols[i - 21 : i - 1]) / 20.0 if i >= 21 else 1.0
            pre_vol_x = vols[i - 1] / avg_v20 if avg_v20 > 0 else 1.0
            pump_vol_x = vols[i] / avg_v20 if avg_v20 > 0 else 1.0
            pre_rsi = calc_rsi(closes[:i], 14)
            pre_bbw = _bb_width(closes[:i], 20)
            pre_7d = ((closes[i - 1] - closes[i - 8]) / closes[i - 8] * 100.0) if i >= 8 and closes[i - 8] > 0 else 0.0
            above_e21 = 1 if closes[i - 1] > e21[i - 1] else 0
            above_e50 = 1 if closes[i - 1] > e50[i - 1] else 0

            # Post-pump outcomes (relative to pump day close)
            p_close = c["close"]
            n1_high = ((ks[i + 1]["high"] - p_close) / p_close * 100.0) if i + 1 < len(ks) and p_close > 0 else None
            n3_close = ((ks[i + 3]["close"] - p_close) / p_close * 100.0) if i + 3 < len(ks) and p_close > 0 else None
            n7_close = ((ks[i + 7]["close"] - p_close) / p_close * 100.0) if i + 7 < len(ks) and p_close > 0 else None

            if pre_bbw > 0 and pre_bbw <= 18.0:
                ptype = "SQUEEZE_EXPLOSION"
            elif pre_rsi <= 38.0:
                ptype = "OVERSOLD_REVERSAL"
            elif above_e21 and above_e50:
                ptype = "TREND_CONTINUATION"
            else:
                ptype = "SUDDEN_NEWS_SPIKE"

            dt = datetime.fromtimestamp(c["open_time"] / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
            events.append(
                {
                    "symbol": sym,
                    "pump_date": dt,
                    "open_price": round(c["open"], 8),
                    "high_price": round(c["high"], 8),
                    "close_price": round(c["close"], 8),
                    "pump_high_pct": round(high_pct, 2),
                    "pump_close_pct": round(close_pct, 2),
                    "pump_vol_x": round(pump_vol_x, 2),
                    "pre_rsi": round(pre_rsi, 1),
                    "pre_bb_width_pct": round(pre_bbw, 2),
                    "pre_vol_x": round(pre_vol_x, 2),
                    "pre_7d_chg_pct": round(pre_7d, 2),
                    "pre_above_ema21": above_e21,
                    "pre_above_ema50": above_e50,
                    "next_1d_high_pct": round(n1_high, 2) if n1_high is not None else None,
                    "next_3d_close_pct": round(n3_close, 2) if n3_close is not None else None,
                    "next_7d_close_pct": round(n7_close, 2) if n7_close is not None else None,
                    "pattern_type": ptype,
                }
            )
    except Exception:
        pass
    return events


def build_pump_bank(max_coins: int = 120) -> Dict[str, Any]:
    init_pump_bank_table()
    cfg = load_config()
    eps = cfg["binance_endpoints"]

    tickers = fetch_24h_tickers()
    cands = []
    for t in tickers:
        sym = t.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        base = sym[:-4]
        if base in EXCLUDED_BASES or base.endswith(("UP", "DOWN", "BULL", "BEAR")):
            continue
        try:
            qvol = float(t["quoteVolume"])
        except Exception:
            continue
        if qvol >= 1_500_000:
            cands.append((sym, qvol))

    cands.sort(key=lambda x: x[1], reverse=True)
    target_syms = [s for s, _ in cands[:max_coins]]

    all_events: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
        futs = [ex.submit(_scan_one_coin, sym, eps) for sym in target_syms]
        for f in concurrent.futures.as_completed(futs):
            all_events.extend(f.result())

    with get_conn() as conn:
        conn.executemany(
            """
            INSERT OR REPLACE INTO pump_bank_1y (
                symbol, pump_date, open_price, high_price, close_price,
                pump_high_pct, pump_close_pct, pump_vol_x,
                pre_rsi, pre_bb_width_pct, pre_vol_x, pre_7d_chg_pct,
                pre_above_ema21, pre_above_ema50,
                next_1d_high_pct, next_3d_close_pct, next_7d_close_pct, pattern_type
            ) VALUES (
                :symbol, :pump_date, :open_price, :high_price, :close_price,
                :pump_high_pct, :pump_close_pct, :pump_vol_x,
                :pre_rsi, :pre_bb_width_pct, :pre_vol_x, :pre_7d_chg_pct,
                :pre_above_ema21, :pre_above_ema50,
                :next_1d_high_pct, :next_3d_close_pct, :next_7d_close_pct, :pattern_type
            )
            """,
            all_events,
        )

    total = len(all_events)
    if total == 0:
        return {"coins_scanned": len(target_syms), "total_pumps": 0}

    pat_counts = Counter(e["pattern_type"] for e in all_events)
    below_e21_pct = round(sum(1 for e in all_events if e["pre_above_ema21"] == 0) / total * 100.0, 1)
    below_e50_pct = round(sum(1 for e in all_events if e["pre_above_ema50"] == 0) / total * 100.0, 1)
    avg_pre_rsi = round(sum(e["pre_rsi"] for e in all_events) / total, 1)
    avg_pre_vol = round(sum(e["pre_vol_x"] for e in all_events) / total, 2)
    avg_pump_vol = round(sum(e["pump_vol_x"] for e in all_events) / total, 2)

    n1 = [e["next_1d_high_pct"] for e in all_events if e["next_1d_high_pct"] is not None]
    n3 = [e["next_3d_close_pct"] for e in all_events if e["next_3d_close_pct"] is not None]
    n7 = [e["next_7d_close_pct"] for e in all_events if e["next_7d_close_pct"] is not None]

    n1_up_10 = round(sum(1 for x in n1 if x >= 10.0) / len(n1) * 100.0, 1) if n1 else 0.0
    n3_red = round(sum(1 for x in n3 if x < 0.0) / len(n3) * 100.0, 1) if n3 else 0.0
    n7_red = round(sum(1 for x in n7 if x < 0.0) / len(n7) * 100.0, 1) if n7 else 0.0
    avg_n3 = round(sum(n3) / len(n3), 2) if n3 else 0.0
    avg_n7 = round(sum(n7) / len(n7), 2) if n7 else 0.0

    top_coins = Counter(e["symbol"] for e in all_events).most_common(10)
    biggest = sorted(all_events, key=lambda x: x["pump_high_pct"], reverse=True)[:15]

    summary = {
        "generated_at_wib": datetime.now(WIB).isoformat(timespec="seconds"),
        "coins_scanned": len(target_syms),
        "total_surges_1y": total,
        "pattern_breakdown": dict(pat_counts.most_common()),
        "pre_pump_stats": {
            "started_below_ema21_pct": below_e21_pct,
            "started_below_ema50_pct": below_e50_pct,
            "avg_pre_rsi": avg_pre_rsi,
            "avg_pre_vol_x": avg_pre_vol,
            "avg_pump_day_vol_x": avg_pump_vol,
        },
        "post_pump_stats": {
            "pct_pumping_10pct_more_next_day": n1_up_10,
            "pct_red_after_3_days": n3_red,
            "avg_3d_return_pct": avg_n3,
            "pct_red_after_7_days": n7_red,
            "avg_7d_return_pct": avg_n7,
        },
        "most_frequent_pumpers": top_coins,
        "top_15_biggest_1d_surges": [
            {
                "symbol": e["symbol"],
                "date": e["pump_date"],
                "high_pct": e["pump_high_pct"],
                "close_pct": e["pump_close_pct"],
                "pre_rsi": e["pre_rsi"],
                "pre_bbw": e["pre_bb_width_pct"],
                "next_3d_pct": e["next_3d_close_pct"],
                "next_7d_pct": e["next_7d_close_pct"],
                "pattern": e["pattern_type"],
            }
            for e in biggest
        ],
    }

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out_html = REPORTS_DIR / "pump_bank_1y.html"
    rows_html = "".join(
        f"<tr><td><b>{html.escape(e['symbol'])}</b></td><td><code>{e['date']}</code></td>"
        f"<td style='color:#22c55e'>+{e['high_pct']:.1f}%</td><td>{e['close_pct']:+.1f}%</td>"
        f"<td>{e['pre_rsi']}</td><td>{e['pre_bbw']}%</td><td><code>{e['pattern']}</code></td>"
        f"<td style='color:{'#22c55e' if (e['next_3d_pct'] or 0)>=0 else '#ef4444'}'>{e['next_3d_pct'] if e['next_3d_pct'] is not None else '-'}%</td>"
        f"<td style='color:{'#22c55e' if (e['next_7d_pct'] or 0)>=0 else '#ef4444'}'>{e['next_7d_pct'] if e['next_7d_pct'] is not None else '-'}%</td></tr>"
        for e in summary["top_15_biggest_1d_surges"]
    )
    out_html.write_text(
        f"""<!DOCTYPE html><html lang="id"><head><meta charset="utf-8"/><title>Bank Data 1 Tahun Lonjakan Koin</title>
<style>body{{font-family:system-ui,sans-serif;background:#020617;color:#e2e8f0;padding:24px}}.wrap{{max-width:1020px;margin:0 auto}}.box{{background:#0f172a;border:1px solid #1e293b;border-radius:10px;padding:16px;margin-bottom:16px}}table{{width:100%;border-collapse:collapse;font-size:13px}}th,td{{padding:8px;border-bottom:1px solid #1e293b;text-align:left}}th{{color:#94a3b8}}code{{background:#1e293b;padding:2px 6px;border-radius:4px}}</style></head>
<body><div class="wrap">
<h1>Bank Data 1 Tahun Lonjakan Mendadak ({total} Kejadian dari {len(target_syms)} Koin)</h1>
<div class="box"><p>Mulai di bawah EMA21: <b>{below_e21_pct}%</b> | Di bawah EMA50: <b>{below_e50_pct}%</b> | Rata-rata Pre-RSI: <b>{avg_pre_rsi}</b> | Lanjut naik &ge;10% H+1: <b>{n1_up_10}%</b> | Rontok merah H+3: <b>{n3_red}%</b> (rata2 {avg_n3:+.2f}%) | Rontok merah H+7: <b>{n7_red}%</b> (rata2 {avg_n7:+.2f}%)</p></div>
<div class="box"><h2>Top 15 Lonjakan 1 Hari Terbesar (1 Tahun Terakhir)</h2>
<table><thead><tr><th>Koin</th><th>Tanggal</th><th>High %</th><th>Close %</th><th>Pre-RSI</th><th>Pre-BBW</th><th>Pola</th><th>H+3</th><th>H+7</th></tr></thead><tbody>{rows_html}</tbody></table></div>
</div></body></html>""",
        encoding="utf-8",
    )
    summary["html_report_path"] = str(out_html)
    return summary


if __name__ == "__main__":
    print(json.dumps(build_pump_bank(max_coins=120), indent=2, ensure_ascii=False))
