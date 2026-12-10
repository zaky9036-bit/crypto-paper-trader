import argparse
import html
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

from db import (
    get_latest_intel,
    get_latest_watchlist,
    get_recent_lessons,
    get_special_market_dates,
    init_db,
    query_predictions_since,
)
from moonshot import get_moonshot_summary
from simulator import run_simulations

BASE_DIR = Path(__file__).resolve().parent
REPORTS_DIR = BASE_DIR / "reports"
WIB = timezone(timedelta(hours=7))


def now_wib() -> datetime:
    return datetime.now(WIB)


def summarize(rows: List[Dict[str, Any]], label: str, since_iso: str) -> Dict[str, Any]:
    total_scans = len(rows)
    wait_count = sum(1 for r in rows if r["signal"] == "WAIT")
    trades = [r for r in rows if r["signal"] in ("BUY", "SELL")]
    closed = [r for r in trades if r["status"] in ("WIN", "LOSS", "EXPIRED")]
    open_trades = [r for r in trades if r["status"] == "OPEN"]

    wins = [r for r in closed if r["status"] == "WIN"]
    losses = [r for r in closed if r["status"] == "LOSS"]
    expired = [r for r in closed if r["status"] == "EXPIRED"]

    decided = len(wins) + len(losses)
    winrate = round((len(wins) / decided) * 100.0, 2) if decided > 0 else 0.0
    net_pnl = round(sum(float(r.get("pnl_net_pct") or 0.0) for r in closed), 3)
    gross_pnl = round(sum(float(r.get("pnl_gross_pct") or 0.0) for r in closed), 3)

    # Breakdown by symbol and timeframe
    by_symbol: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"scans": 0, "trades": 0, "win": 0, "loss": 0, "expired": 0, "open": 0, "net_pnl_pct": 0.0}
    )
    by_tf: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"scans": 0, "trades": 0, "win": 0, "loss": 0, "expired": 0, "open": 0, "net_pnl_pct": 0.0}
    )

    for r in rows:
        sym = r["symbol"]
        tf = r["timeframe"]
        by_symbol[sym]["scans"] += 1
        by_tf[tf]["scans"] += 1
        if r["signal"] in ("BUY", "SELL"):
            by_symbol[sym]["trades"] += 1
            by_tf[tf]["trades"] += 1
            st = r["status"].lower()
            if st in ("win", "loss", "expired", "open"):
                by_symbol[sym][st] += 1
                by_tf[tf][st] += 1
            if r["status"] in ("WIN", "LOSS", "EXPIRED"):
                pnl = float(r.get("pnl_net_pct") or 0.0)
                by_symbol[sym]["net_pnl_pct"] = round(by_symbol[sym]["net_pnl_pct"] + pnl, 3)
                by_tf[tf]["net_pnl_pct"] = round(by_tf[tf]["net_pnl_pct"] + pnl, 3)

    # Equity curve (cumulative net PnL % over closed trades)
    equity_curve = []
    cum = 0.0
    for r in closed:
        cum = round(cum + float(r.get("pnl_net_pct") or 0.0), 3)
        equity_curve.append(
            {
                "time": (r.get("exit_time") or r["created_at"])[5:16],
                "symbol": r["symbol"],
                "tf": r["timeframe"],
                "status": r["status"],
                "pnl": round(float(r.get("pnl_net_pct") or 0.0), 3),
                "cum_pnl": cum,
            }
        )

    # Loss causes
    loss_counter = Counter()
    loss_details = []
    for r in closed:
        if r["status"] == "LOSS" or (r["status"] == "EXPIRED" and float(r.get("pnl_net_pct") or 0.0) < 0):
            cat = r.get("loss_category") or "LAINNYA"
            loss_counter[cat] += 1
            loss_details.append(
                {
                    "time": r["created_at"][:16],
                    "symbol": r["symbol"],
                    "timeframe": r["timeframe"],
                    "signal": r["signal"],
                    "pnl_net_pct": round(float(r.get("pnl_net_pct") or 0.0), 3),
                    "category": cat,
                    "analysis": r.get("loss_analysis") or "-",
                }
            )

    latest_intel = get_latest_intel() or {}
    latest_watchlist = get_latest_watchlist() or {}
    simulations = run_simulations()
    lessons = get_recent_lessons(limit=7)
    special_dates = get_special_market_dates(limit=15)
    moonshots = get_moonshot_summary()
    return {
        "report_type": label,
        "generated_at_wib": now_wib().isoformat(timespec="seconds"),
        "since_wib": since_iso,
        "active_watchlist": latest_watchlist,
        "simulations_300k": simulations,
        "moonshot_lab": moonshots,
        "daily_lessons": lessons,
        "special_market_dates": special_dates,
        "summary": {
            "total_scans": total_scans,
            "wait_count": wait_count,
            "total_trades": len(trades),
            "win": len(wins),
            "loss": len(losses),
            "expired": len(expired),
            "open": len(open_trades),
            "winrate_pct": winrate,
            "gross_pnl_pct": gross_pnl,
            "net_pnl_pct": net_pnl,
        },
        "by_symbol": dict(by_symbol),
        "by_timeframe": dict(by_tf),
        "equity_curve": equity_curve,
        "loss_causes": dict(loss_counter.most_common()),
        "loss_details": loss_details[-20:],
        "market_intel": {
            "recorded_at": latest_intel.get("recorded_at"),
            "fear_greed": latest_intel.get("fear_greed"),
            "macro_news_score": latest_intel.get("macro_news_score"),
            "macro_bias": latest_intel.get("macro_bias"),
            "top_crypto_news": (latest_intel.get("top_crypto_news") or [])[:6],
            "smart_money_moves": (latest_intel.get("smart_money_moves") or [])[:6],
            "ipo_radar": (latest_intel.get("ipo_radar") or [])[:6],
        },
        "recent_trades": [
            {
                "id": r["id"],
                "time": r["created_at"][:16],
                "symbol": r["symbol"],
                "risk_tier": r["risk_tier"],
                "tf": r["timeframe"],
                "signal": r["signal"],
                "entry": r["entry_price"],
                "tp": r["tp_price"],
                "sl": r["sl_price"],
                "status": r["status"],
                "pnl_net_pct": r["pnl_net_pct"],
                "reason": r["reason"],
            }
            for r in trades[-30:]
        ],
    }


def build_svg_equity_chart(curve: List[Dict[str, Any]]) -> str:
    w, h = 760, 220
    pad_l, pad_r, pad_t, pad_b = 55, 20, 20, 35
    if not curve:
        return (
            f'<svg viewBox="0 0 {w} {h}" width="100%" height="{h}" xmlns="http://www.w3.org/2000/svg">'
            f'<rect width="{w}" height="{h}" rx="10" fill="#0f172a"/>'
            f'<text x="{w/2}" y="{h/2}" fill="#94a3b8" font-size="14" text-anchor="middle">'
            f'Belum ada trade yang tutup (WIN/LOSS/EXPIRED) di periode ini.'
            f'</text></svg>'
        )

    vals = [0.0] + [p["cum_pnl"] for p in curve]
    min_v = min(vals)
    max_v = max(vals)
    if max_v == min_v:
        max_v += 1.0
        min_v -= 1.0
    span = max_v - min_v

    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b

    def x_pos(i: int) -> float:
        return pad_l + (plot_w * i / max(len(vals) - 1, 1))

    def y_pos(v: float) -> float:
        return pad_t + plot_h * (1.0 - (v - min_v) / span)

    pts = " ".join(f"{x_pos(i):.1f},{y_pos(v):.1f}" for i, v in enumerate(vals))
    zero_y = y_pos(0.0)
    line_color = "#22c55e" if vals[-1] >= 0 else "#ef4444"

    dots = []
    for i, p in enumerate(curve, start=1):
        c = "#22c55e" if p["pnl"] >= 0 else "#ef4444"
        dots.append(
            f'<circle cx="{x_pos(i):.1f}" cy="{y_pos(p["cum_pnl"]):.1f}" r="4" fill="{c}">'
            f'<title>{html.escape(p["time"])} {p["symbol"]} {p["tf"]} {p["status"]} ({p["pnl"]:+.2f}%) | Cum: {p["cum_pnl"]:+.2f}%</title>'
            f"</circle>"
        )

    return f"""<svg viewBox="0 0 {w} {h}" width="100%" height="{h}" xmlns="http://www.w3.org/2000/svg">
  <rect width="{w}" height="{h}" rx="10" fill="#0f172a"/>
  <line x1="{pad_l}" y1="{zero_y:.1f}" x2="{w - pad_r}" y2="{zero_y:.1f}" stroke="#475569" stroke-dasharray="4 4"/>
  <text x="{pad_l - 8}" y="{pad_t + 5}" fill="#94a3b8" font-size="11" text-anchor="end">{max_v:+.2f}%</text>
  <text x="{pad_l - 8}" y="{zero_y + 4:.1f}" fill="#cbd5e1" font-size="11" text-anchor="end">0.00%</text>
  <text x="{pad_l - 8}" y="{h - pad_b}" fill="#94a3b8" font-size="11" text-anchor="end">{min_v:+.2f}%</text>
  <polyline fill="none" stroke="{line_color}" stroke-width="2.5" points="{pts}"/>
  {''.join(dots)}
  <text x="{pad_l}" y="{h - 10}" fill="#94a3b8" font-size="11">Start</text>
  <text x="{w - pad_r}" y="{h - 10}" fill="#94a3b8" font-size="11" text-anchor="end">Latest ({vals[-1]:+.2f}%)</text>
</svg>"""


def render_html(data: Dict[str, Any]) -> str:
    s = data["summary"]
    svg = build_svg_equity_chart(data["equity_curve"])
    pnl_color = "#22c55e" if s["net_pnl_pct"] >= 0 else "#ef4444"

    sym_rows = ""
    for sym, m in data["by_symbol"].items():
        decided = m["win"] + m["loss"]
        wr = (m["win"] / decided * 100.0) if decided > 0 else 0.0
        sym_rows += (
            f"<tr><td><b>{html.escape(sym)}</b></td><td>{m['scans']}</td><td>{m['trades']}</td>"
            f"<td style='color:#22c55e'>{m['win']}</td><td style='color:#ef4444'>{m['loss']}</td>"
            f"<td>{m['expired']}</td><td>{m['open']}</td><td>{wr:.1f}%</td>"
            f"<td style='color:{'#22c55e' if m['net_pnl_pct']>=0 else '#ef4444'}'>{m['net_pnl_pct']:+.2f}%</td></tr>"
        )
    if not sym_rows:
        sym_rows = "<tr><td colspan='9' style='text-align:center;color:#94a3b8'>Belum ada data</td></tr>"

    tf_rows = ""
    for tf, m in data["by_timeframe"].items():
        decided = m["win"] + m["loss"]
        wr = (m["win"] / decided * 100.0) if decided > 0 else 0.0
        tf_rows += (
            f"<tr><td><b>{html.escape(tf)}</b></td><td>{m['scans']}</td><td>{m['trades']}</td>"
            f"<td style='color:#22c55e'>{m['win']}</td><td style='color:#ef4444'>{m['loss']}</td>"
            f"<td>{m['expired']}</td><td>{m['open']}</td><td>{wr:.1f}%</td>"
            f"<td style='color:{'#22c55e' if m['net_pnl_pct']>=0 else '#ef4444'}'>{m['net_pnl_pct']:+.2f}%</td></tr>"
        )

    loss_rows = ""
    for d in data["loss_details"]:
        loss_rows += (
            f"<tr><td>{html.escape(d['time'])}</td><td>{html.escape(d['symbol'])} ({html.escape(d['timeframe'])})</td>"
            f"<td>{html.escape(d['signal'])}</td><td style='color:#ef4444'>{d['pnl_net_pct']:+.2f}%</td>"
            f"<td><code>{html.escape(d['category'])}</code></td><td>{html.escape(d['analysis'])}</td></tr>"
        )
    if not loss_rows:
        loss_rows = "<tr><td colspan='6' style='text-align:center;color:#94a3b8'>Belum ada trade loss di periode ini.</td></tr>"

    intel = data.get("market_intel") or {}
    fng = intel.get("fear_greed") or {}
    fng_text = f"{fng.get('value', '-')} ({fng.get('classification', '-')})"

    def _news_list_html(items: List[Dict[str, Any]]) -> str:
        if not items:
            return "<li style='color:#94a3b8'>Belum ada data intelijen.</li>"
        out = []
        for it in items:
            t = html.escape(it.get("title", ""))
            src = html.escape(it.get("source", ""))
            lnk = html.escape(it.get("link", ""))
            sc = it.get("sentiment_score", 0)
            col = "#22c55e" if sc > 0 else ("#ef4444" if sc < 0 else "#94a3b8")
            if lnk:
                out.append(f"<li><a href='{lnk}' target='_blank' style='color:#93c5fd;text-decoration:none'>{t}</a> <span style='color:{col};font-size:12px'>[{src} {sc:+d}]</span></li>")
            else:
                out.append(f"<li>{t} <span style='color:{col};font-size:12px'>[{src} {sc:+d}]</span></li>")
        return "".join(out)

    crypto_news_html = _news_list_html(intel.get("top_crypto_news") or [])
    smart_money_html = _news_list_html(intel.get("smart_money_moves") or [])
    ipo_html = _news_list_html(intel.get("ipo_radar") or [])

    sim = data.get("simulations_300k") or {}

    def _idr(v: int) -> str:
        sign = "-" if v < 0 else ""
        return f"{sign}Rp {abs(v):,}".replace(",", ".")

    sim_c_rows = ""
    for p in sim.get("group_c_target_leverage") or []:
        col = "#22c55e" if p["pnl_idr"] >= 0 else "#ef4444"
        liq = " <span style='color:#ef4444;font-weight:700'>[LIQUIDATED]</span>" if p.get("liquidated") else ""
        sim_c_rows += (
            f"<tr><td><b>{html.escape(p['code'])}</b>{liq}<div style='font-size:11px;color:#94a3b8'>{html.escape(p['description'])}</div></td>"
            f"<td><b>{_idr(p['balance_idr'])}</b></td>"
            f"<td style='color:{col}'>{_idr(p['pnl_idr'])} ({p['pnl_pct']:+.2f}%)</td>"
            f"<td>{p['win']}W/{p['loss']}L ({p['winrate_pct']:.0f}%)</td>"
            f"<td>{p['max_drawdown_pct']:.1f}%</td>"
            f"<td>{p['daily_target_hits']}x</td></tr>"
        )

    sim_a_rows = ""
    for p in sim.get("group_a_split_pairs") or []:
        col = "#22c55e" if p["pnl_idr"] >= 0 else "#ef4444"
        sim_a_rows += (
            f"<tr><td><b>{html.escape(p['name'])}</b></td><td>{_idr(p['balance_idr'])}</td>"
            f"<td style='color:{col}'>{_idr(p['pnl_idr'])} ({p['pnl_pct']:+.2f}%)</td>"
            f"<td>{p['win']}W/{p['loss']}L</td><td>{p['max_drawdown_pct']:.1f}%</td></tr>"
        )

    sim_b_rows = ""
    for p in sim.get("group_b_single_allin") or []:
        col = "#22c55e" if p["pnl_idr"] >= 0 else "#ef4444"
        sim_b_rows += (
            f"<tr><td><b>{html.escape(p['symbol'])}</b> <span style='font-size:11px;color:#94a3b8'>({html.escape(p['risk_tier'])})</span></td>"
            f"<td>{_idr(p['balance_idr'])}</td>"
            f"<td style='color:{col}'>{_idr(p['pnl_idr'])} ({p['pnl_pct']:+.2f}%)</td>"
            f"<td>{p['win']}W/{p['loss']}L</td><td>{p['max_drawdown_pct']:.1f}%</td></tr>"
        )

    lesson_rows = ""
    for ls in data.get("daily_lessons") or []:
        lesson_rows += (
            f"<tr><td><code>{html.escape(ls['date_wib'])}</code></td>"
            f"<td>{ls['wins']}W / {ls['losses']}L ({ls['net_pnl_pct']:+.2f}%)</td>"
            f"<td style='color:#22c55e'>{html.escape(ls.get('win_drivers') or '-')}</td>"
            f"<td style='color:#f87171'>{html.escape(ls.get('loss_drivers') or '-')}</td>"
            f"<td style='color:#38bdf8'>{html.escape(ls.get('strategy_adjustments') or '-')}</td></tr>"
        )
    if not lesson_rows:
        lesson_rows = "<tr><td colspan='5' style='text-align:center;color:#94a3b8'>Belum ada catatan auto-learning.</td></tr>"

    sp_rows = ""
    for sp in data.get("special_market_dates") or []:
        sev_col = "#ef4444" if sp["severity"] == "HIGH" else "#fbbf24"
        sp_rows += (
            f"<tr><td><code>{html.escape(sp['date_wib'])}</code></td>"
            f"<td><span style='color:{sev_col};font-weight:700'>{html.escape(sp['event_tag'])}</span></td>"
            f"<td>BTC ${sp['btc_price']:,.0f} ({sp['btc_change_24h_pct']:+.1f}%) · F&amp;G {sp['fear_greed_value']}</td>"
            f"<td>{html.escape(sp.get('market_impact_note') or '-')}<div style='font-size:11px;color:#94a3b8;margin-top:2px'>{html.escape((sp.get('trigger_headlines') or '')[:180])}</div></td></tr>"
        )
    if not sp_rows:
        sp_rows = "<tr><td colspan='4' style='text-align:center;color:#94a3b8'>Belum ada tanggal khusus tercatat.</td></tr>"

    moon_rows = ""
    for code, m in ((data.get("moonshot_lab") or {}).get("experiments") or {}).items():
        act = m.get("active")
        act_txt = (
            f"{act['symbol']} {act['direction']} {act['leverage']:.0f}x @ {act['entry_price']} (TP {act['tp_price']} / Liq {act['sl_liq_price']})"
            if act else "Menunggu kandidat"
        )
        col = "#22c55e" if m["net_pnl_idr"] >= 0 else "#ef4444"
        moon_rows += (
            f"<tr><td><b>{html.escape(code)}</b><div style='font-size:11px;color:#94a3b8'>{html.escape(m['title'])}</div></td>"
            f"<td>{m['attempts']}</td>"
            f"<td style='color:#22c55e'>{m['jackpot_wins']}</td>"
            f"<td style='color:#ef4444'>{m['liquidated_or_loss']}</td>"
            f"<td style='color:{col}'>{_idr(m['net_pnl_idr'])}</td>"
            f"<td style='font-size:12px'>{html.escape(act_txt)}</td></tr>"
        )

    return f"""<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8"/>
<title>Crypto Paper-Trader Recap ({html.escape(data['report_type'])})</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background:#020617; color:#e2e8f0; margin:0; padding:24px; }}
  .wrap {{ max-width:920px; margin:0 auto; }}
  h1,h2 {{ margin:0 0 12px 0; }}
  .sub {{ color:#94a3b8; font-size:13px; margin-bottom:20px; }}
  .cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(140px,1fr)); gap:12px; margin-bottom:20px; }}
  .card {{ background:#0f172a; border:1px solid #1e293b; border-radius:10px; padding:14px; }}
  .card .k {{ font-size:12px; color:#94a3b8; }}
  .card .v {{ font-size:22px; font-weight:700; margin-top:4px; }}
  .box {{ background:#0f172a; border:1px solid #1e293b; border-radius:10px; padding:16px; margin-bottom:18px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th,td {{ padding:8px 10px; border-bottom:1px solid #1e293b; text-align:left; }}
  th {{ color:#94a3b8; font-weight:600; }}
  code {{ background:#1e293b; padding:2px 6px; border-radius:4px; font-size:12px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>Rekap Paper Trading — {html.escape(data['report_type'].upper())}</h1>
  <div class="sub">Dibuat: {html.escape(data['generated_at_wib'])} | Periode sejak: {html.escape(data['since_wib'])}</div>

  <div class="cards">
    <div class="card"><div class="k">Total Scan</div><div class="v">{s['total_scans']}</div></div>
    <div class="card"><div class="k">Total Entry</div><div class="v">{s['total_trades']}</div></div>
    <div class="card"><div class="k">WIN / LOSS</div><div class="v"><span style="color:#22c55e">{s['win']}</span> / <span style="color:#ef4444">{s['loss']}</span></div></div>
    <div class="card"><div class="k">Winrate</div><div class="v">{s['winrate_pct']:.1f}%</div></div>
    <div class="card"><div class="k">Net PnL (after fee)</div><div class="v" style="color:{pnl_color}">{s['net_pnl_pct']:+.2f}%</div></div>
    <div class="card"><div class="k">Masih OPEN</div><div class="v">{s['open']}</div></div>
  </div>

  <div class="box">
    <h2>Grafik Cumulative Net PnL (%)</h2>
    {svg}
  </div>

  <div class="box">
    <h2>Performa per Koin (Low Risk vs High Risk)</h2>
    <table>
      <thead><tr><th>Pair</th><th>Scan</th><th>Entry</th><th>WIN</th><th>LOSS</th><th>EXP</th><th>OPEN</th><th>Winrate</th><th>Net PnL</th></tr></thead>
      <tbody>{sym_rows}</tbody>
    </table>
  </div>

  <div class="box">
    <h2>Performa per Timeframe (15m vs 1h)</h2>
    <table>
      <thead><tr><th>TF</th><th>Scan</th><th>Entry</th><th>WIN</th><th>LOSS</th><th>EXP</th><th>OPEN</th><th>Winrate</th><th>Net PnL</th></tr></thead>
      <tbody>{tf_rows}</tbody>
    </table>
  </div>

  <div class="box">
    <h2>Simulasi Modal Rp 300.000 (Era Bersih v2.1 · Sejak {html.escape(str(sim.get('sim_start_wib', '-')))})</h2>
    <div style="font-size:12px;color:#94a3b8;margin-bottom:10px">Trade v2.1 tertutup: <b>{sim.get('closed_v21_trades', 0)}</b> · Perbandingan Split 150k/150k vs All-In 300k vs Target &amp; Leverage</div>
    <h3 style="margin:10px 0 6px;font-size:14px;color:#38bdf8">Grup C — Perbandingan Target (0.5–1.5%/hari vs $3–$5/hari) &amp; Leverage (1x vs 5x vs 15x)</h3>
    <table>
      <thead><tr><th>Profil Simulasi</th><th>Saldo Akhir</th><th>Net PnL</th><th>W/L</th><th>Max DD</th><th>Hit Target</th></tr></thead>
      <tbody>{sim_c_rows}</tbody>
    </table>
    <h3 style="margin:14px 0 6px;font-size:14px;color:#a78bfa">Grup A — Split 50/50 (Rp 150.000 Low Risk + Rp 150.000 High Risk)</h3>
    <table>
      <thead><tr><th>Pasangan Koin</th><th>Saldo Akhir</th><th>Net PnL</th><th>W/L</th><th>Max DD</th></tr></thead>
      <tbody>{sim_a_rows}</tbody>
    </table>
    <h3 style="margin:14px 0 6px;font-size:14px;color:#f472b6">Grup B — All-In 1 Koin (Rp 300.000 per Koin)</h3>
    <table>
      <thead><tr><th>Koin</th><th>Saldo Akhir</th><th>Net PnL</th><th>W/L</th><th>Max DD</th></tr></thead>
      <tbody>{sim_b_rows}</tbody>
    </table>
  </div>

  <div class="box">
    <h2>Market Sentiment, Smart Money &amp; Radar IPO</h2>
    <div style="margin-bottom:12px;font-size:13px;color:#cbd5e1">
      Fear &amp; Greed: <b>{html.escape(fng_text)}</b> |
      Macro News Score: <b>{intel.get('macro_news_score', 0)}</b> |
      Bias: <b>{html.escape(str(intel.get('macro_bias', 'NEUTRAL')))}</b>
    </div>
    <h3 style="margin:10px 0 6px;font-size:14px;color:#93c5fd">Top Wealth / Smart Money &amp; Arus Institusi</h3>
    <ul style="margin:0 0 12px 18px;padding:0;line-height:1.6;font-size:13px">{smart_money_html}</ul>
    <h3 style="margin:10px 0 6px;font-size:14px;color:#fbbf24">Radar Perusahaan IPO &amp; Potensial IPO</h3>
    <ul style="margin:0 0 12px 18px;padding:0;line-height:1.6;font-size:13px">{ipo_html}</ul>
    <h3 style="margin:10px 0 6px;font-size:14px;color:#cbd5e1">Berita Crypto Terbaru</h3>
    <ul style="margin:0 0 6px 18px;padding:0;line-height:1.6;font-size:13px">{crypto_news_html}</ul>
  </div>

  <div class="box">
    <h2>Lab 5 Percobaan Nekat (Moonshot / Target 200%–1000% · Modal Rp 300k/Percobaan)</h2>
    <table>
      <thead><tr><th>Eksperimen</th><th>Total Uji</th><th>Jackpot WIN</th><th>Liquidated/Loss</th><th>Net PnL (Rp)</th><th>Posisi Aktif Sekarang</th></tr></thead>
      <tbody>{moon_rows}</tbody>
    </table>
  </div>

  <div class="box">
    <h2>Auto-Learning Harian (Belajar dari WIN &amp; LOSS Otomatis)</h2>
    <table>
      <thead><tr><th>Tanggal</th><th>Hasil</th><th>Kenapa Menang</th><th>Kenapa Kalah</th><th>Penyesuaian Otomatis</th></tr></thead>
      <tbody>{lesson_rows}</tbody>
    </table>
  </div>

  <div class="box">
    <h2>Kalender Tanggal Khusus &amp; Data Penggerak Pasar</h2>
    <table>
      <thead><tr><th>Tanggal</th><th>Tag Peristiwa</th><th>Kondisi Pasar</th><th>Dampak &amp; Berita Pemicu</th></tr></thead>
      <tbody>{sp_rows}</tbody>
    </table>
  </div>

  <div class="box">
    <h2>Analisa Penyebab Kekalahan (LOSS)</h2>
    <table>
      <thead><tr><th>Waktu</th><th>Pair</th><th>Signal</th><th>Net PnL</th><th>Kategori</th><th>Penyebab</th></tr></thead>
      <tbody>{loss_rows}</tbody>
    </table>
  </div>
</div>
</body>
</html>"""


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate daily/weekly paper-trading recap")
    parser.add_argument("--mode", choices=["daily", "weekly", "all"], default="daily")
    args = parser.parse_args()

    init_db()
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    now = now_wib()

    if args.mode == "daily":
        since = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elif args.mode == "weekly":
        since = (now - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        since = datetime(2020, 1, 1, tzinfo=WIB)

    since_iso = since.isoformat(timespec="seconds")
    rows = query_predictions_since(since_iso)
    data = summarize(rows, args.mode, since_iso)

    date_tag = now.strftime("%Y-%m-%d")
    out_html = REPORTS_DIR / f"{args.mode}_{date_tag}.html"
    latest_html = REPORTS_DIR / f"latest_{args.mode}.html"
    html_content = render_html(data)
    out_html.write_text(html_content, encoding="utf-8")
    latest_html.write_text(html_content, encoding="utf-8")

    data["html_report_path"] = str(out_html)
    print(json.dumps(data, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
