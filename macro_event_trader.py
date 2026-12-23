import json
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from db import get_conn, init_db
from engine import analyze_candles, fetch_klines, load_config
from real_mode_sim import (
    FEE_ROUND_TRIP_PCT,
    _calc_confidence_margin,
    _record_daily_equity,
    _today_stats,
    get_bucket_balances,
    init_real_mode_tables,
)

WIB = timezone(timedelta(hours=7))
CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
MACRO_RSS_URLS = [
    "https://news.google.com/rss/search?q=US+CPI+OR+FOMC+OR+PCE+OR+Fed+OR+NFP+bitcoin+crypto&hl=en-US&gl=US&ceid=US:en",
    "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "https://cointelegraph.com/rss",
]

HIGH_IMPACT_KEYWORDS = (
    "cpi", "pce", "fomc", "federal funds", "non-farm", "payroll", "unemployment",
    "gdp", "ppi", "powell", "retail sales", "consumer confidence", "ism ", "jolts",
)

BULLISH_MACRO_WORDS = (
    "rate cut", "cuts", "dovish", "cools", "cooled", "lower than expected",
    "slows", "soft landing", "inflow", "surge", "rally", "stimulus", "easing",
)
BEARISH_MACRO_WORDS = (
    "rate hike", "hawkish", "hotter than expected", "sticky inflation", "recession",
    "crash", "sell-off", "outflow", "higher for longer", "tariff", "default", "fear",
)


def _score_macro_headline(title: str) -> int:
    low = title.lower()
    pos = sum(4 for w in BULLISH_MACRO_WORDS if w in low)
    neg = sum(4 for w in BEARISH_MACRO_WORDS if w in low)
    return pos - neg


def now_wib() -> datetime:
    return datetime.now(WIB)


def fetch_usd_calendar() -> List[Dict[str, Any]]:
    req = urllib.request.Request(CALENDAR_URL, headers={"User-Agent": "crypto-paper-trader-macro/1.0"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = json.loads(resp.read().decode("utf-8"))

    events = []
    for e in raw:
        if e.get("country") != "USD":
            continue
        impact = str(e.get("impact", ""))
        title = str(e.get("title", ""))
        if impact not in ("High", "Medium"):
            continue
        try:
            dt_wib = datetime.fromisoformat(e["date"]).astimezone(WIB)
        except Exception:
            continue
        events.append(
            {
                "title": title,
                "impact": impact,
                "dt_wib": dt_wib,
                "time_wib": dt_wib.isoformat(timespec="seconds"),
                "forecast": str(e.get("forecast") or ""),
                "previous": str(e.get("previous") or ""),
                "actual": str(e.get("actual") or ""),
            }
        )
    events.sort(key=lambda x: x["dt_wib"])
    return events


def fetch_live_macro_headlines(limit: int = 15) -> Dict[str, Any]:
    headlines: List[Dict[str, Any]] = []
    total_score = 0
    for url in MACRO_RSS_URLS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "crypto-paper-trader-macro/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                xml_data = resp.read()
            root = ET.fromstring(xml_data)
            for item in root.findall(".//item")[:8]:
                title_el = item.find("title")
                pub_el = item.find("pubDate")
                if title_el is None or not title_el.text:
                    continue
                t = title_el.text.strip()
                sc = _score_macro_headline(t)
                total_score += sc
                headlines.append(
                    {
                        "title": t,
                        "pub": pub_el.text.strip() if pub_el is not None and pub_el.text else "",
                        "score": sc,
                    }
                )
        except Exception:
            continue

    bias = "BULLISH" if total_score >= 12 else ("BEARISH" if total_score <= -12 else "NEUTRAL")
    return {
        "macro_score": total_score,
        "news_bias": bias,
        "headlines": headlines[:limit],
    }


def _find_active_window(events: List[Dict[str, Any]], dt_now: datetime) -> Optional[Dict[str, Any]]:
    """Return an active High/Medium USD macro event within [0, +35 min] of release, or Wall Street ETF Open (21:30-21:55 WIB Mon-Fri)."""
    for e in events:
        diff_sec = (dt_now - e["dt_wib"]).total_seconds()
        if 0 <= diff_sec <= 35 * 60:
            is_key = e["impact"] == "High" or any(k in e["title"].lower() for k in HIGH_IMPACT_KEYWORDS)
            if is_key:
                return {"kind": "US_ECONOMIC_RELEASE", "event": e, "minutes_after": round(diff_sec / 60.0, 1)}

    # Wall Street / Spot BTC ETF Open window: Mon-Fri 21:30 - 21:55 WIB
    if dt_now.weekday() < 5:
        mins = dt_now.hour * 60 + dt_now.minute
        if 21 * 60 + 30 <= mins <= 21 * 60 + 55:
            return {
                "kind": "WALL_STREET_ETF_OPEN",
                "event": {
                    "title": "US Wall Street & Spot ETF Open (21:30 WIB)",
                    "impact": "Medium",
                    "time_wib": dt_now.replace(hour=21, minute=30, second=0, microsecond=0).isoformat(timespec="seconds"),
                    "forecast": "",
                    "previous": "",
                    "actual": "",
                },
                "minutes_after": mins - (21 * 60 + 30),
            }
    return None


def _log_macro_special_date(ev: Dict[str, Any], btc_price: float, btc_move_pct: float, news_bias: str, headlines: List[Dict[str, Any]]) -> None:
    date_wib = now_wib().strftime("%Y-%m-%d")
    tag = "US_MACRO_" + "".join(ch if ch.isalnum() else "_" for ch in ev["title"].upper())[:32].strip("_")
    hl_text = " | ".join(h["title"][:90] for h in headlines[:3])
    note = f"{ev['title']} ({ev['impact']}) | Forecast={ev.get('forecast')} Prev={ev.get('previous')} | BTC 15m={btc_move_pct:+.2f}% | Bias={news_bias}"
    with get_conn() as conn:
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
                tag,
                "HIGH" if ev["impact"] == "High" else "MEDIUM",
                round(btc_price, 2),
                round(btc_move_pct, 2),
                0.0,
                0,
                news_bias,
                "BTCUSDT",
                round(btc_move_pct, 2),
                hl_text,
                note,
                now_wib().isoformat(timespec="seconds"),
            ),
        )


def _analyze_live_btc_eth(cfg: Dict[str, Any]) -> Dict[str, Any]:
    eps = cfg["binance_endpoints"]
    btc_15 = fetch_klines("BTCUSDT", "15m", eps, limit=70)
    eth_15 = fetch_klines("ETHUSDT", "15m", eps, limit=70)
    sol_15 = fetch_klines("SOLUSDT", "15m", eps, limit=70)

    mb = analyze_candles(btc_15)
    me = analyze_candles(eth_15)
    ms = analyze_candles(sol_15)

    # Also check the currently forming live 15m candle for immediate T+15m reaction
    live_b = btc_15[-1]
    live_e = eth_15[-1]
    closed_b = mb["candle"]
    closed_e = me["candle"]

    # Pick whichever has stronger confirmed volume/move: just-closed 15m candle or live forming candle
    b_closed_chg = (closed_b["close"] - closed_b["open"]) / closed_b["open"] * 100.0
    b_live_chg = (live_b["close"] - live_b["open"]) / live_b["open"] * 100.0
    e_closed_chg = (closed_e["close"] - closed_e["open"]) / closed_e["open"] * 100.0
    e_live_chg = (live_e["close"] - live_e["open"]) / live_e["open"] * 100.0

    use_closed = abs(b_closed_chg) >= abs(b_live_chg)
    btc_chg = b_closed_chg if use_closed else b_live_chg
    eth_chg = e_closed_chg if use_closed else e_live_chg
    btc_vol = mb["vol_ratio"] if use_closed else max(mb["vol_ratio"], 1.0)

    return {
        "btc_price": live_b["close"],
        "btc_chg_15m": round(btc_chg, 3),
        "eth_chg_15m": round(eth_chg, 3),
        "btc_vol_ratio": round(btc_vol, 2),
        "sol_price": live_b["close"] if not sol_15 else sol_15[-1]["close"],
        "sol_atr": ms["atr"],
        "sol_entry_ms": ms["candle"]["open_time"],
        "btc_atr": mb["atr"],
        "btc_entry_ms": mb["candle"]["open_time"],
    }


def run_macro_trigger() -> Dict[str, Any]:
    init_db()
    init_real_mode_tables()
    cfg = load_config()
    dt_now = now_wib()

    events = fetch_usd_calendar()
    upcoming = [
        {
            "title": e["title"],
            "impact": e["impact"],
            "time_wib": e["time_wib"],
            "forecast": e["forecast"],
            "previous": e["previous"],
        }
        for e in events
        if e["dt_wib"] >= dt_now - timedelta(hours=1)
    ][:8]

    active = _find_active_window(events, dt_now)
    if not active:
        return {
            "timestamp_wib": dt_now.isoformat(timespec="seconds"),
            "active_window": None,
            "action": "WAIT_NO_US_MACRO_EVENT_NOW",
            "upcoming_usd_events_this_week": upcoming,
        }

    ev = active["event"]
    news = fetch_live_macro_headlines()
    mkt = _analyze_live_btc_eth(cfg)
    _log_macro_special_date(ev, mkt["btc_price"], mkt["btc_chg_15m"], news["news_bias"], news["headlines"])

    # Determine confirmed direction: BTC & ETH must move in same direction with strong impulse
    direction = None
    if mkt["btc_chg_15m"] >= 0.35 and mkt["eth_chg_15m"] >= 0.35 and mkt["btc_vol_ratio"] >= 1.50:
        if news["news_bias"] != "BEARISH":
            direction = "BUY"
    elif mkt["btc_chg_15m"] <= -0.35 and mkt["eth_chg_15m"] <= -0.35 and mkt["btc_vol_ratio"] >= 1.50:
        if news["news_bias"] != "BULLISH":
            direction = "SELL"

    # For Wall Street ETF Open (not scheduled High-Impact release), require stronger >= 0.60% BTC move & >= 1.8x vol
    if active["kind"] == "WALL_STREET_ETF_OPEN" and direction is not None:
        if abs(mkt["btc_chg_15m"]) < 0.60 or mkt["btc_vol_ratio"] < 1.80:
            direction = None

    opened_trade = None
    skip_reason = None

    if direction is None:
        skip_reason = f"Belum ada breakout searah BTC+ETH yang kuat (BTC {mkt['btc_chg_15m']:+.2f}%, ETH {mkt['eth_chg_15m']:+.2f}%, Vol {mkt['btc_vol_ratio']:.2f}x, News={news['news_bias']})"
    else:
        with get_conn() as conn:
            open_nekat = conn.execute("SELECT COUNT(*) FROM real_mode_trades WHERE bucket='NEKAT' AND status='OPEN'").fetchone()[0]
            already_macro = conn.execute(
                "SELECT COUNT(*) FROM real_mode_trades WHERE setup_name='NEKAT_MACRO_EVENT_5X' AND created_at_wib LIKE ?",
                (f"{dt_now.strftime('%Y-%m-%d')}%",),
            ).fetchone()[0]

        today_str = dt_now.strftime("%Y-%m-%d")
        t_stats = _today_stats("NEKAT", today_str)
        if open_nekat > 0:
            skip_reason = "Bucket NEKAT sudah punya posisi OPEN"
        elif already_macro > 0:
            skip_reason = "Sudah ambil 1 Macro Event trade hari ini"
        elif t_stats["losses"] >= 2:
            skip_reason = "Hard Stop 2 SL/hari aktif"
        else:
            _, nekat_bal = get_bucket_balances()
            if nekat_bal >= 20_000:
                # Trade SOLUSDT (high-beta macro follower) with 5x, -3% spot SL (-15% margin), +30% spot TP ceiling (+150% ROI) + Progressive Trail
                entry = mkt["sol_price"]
                tp = entry * 1.30 if direction == "BUY" else entry * 0.70
                sl = entry * 0.97 if direction == "BUY" else entry * 1.03
                sl_loss_frac = (0.03 + FEE_ROUND_TRIP_PCT / 100.0) * 5.0
                high_conv = (
                    t_stats["losses"] == 0
                    and active["kind"] == "US_ECONOMIC_RELEASE"
                    and mkt["btc_vol_ratio"] >= 2.2
                    and news["news_bias"] == ("BULLISH" if direction == "BUY" else "BEARISH")
                )
                margin, size_tag = _calc_confidence_margin(nekat_bal, high_conv, t_stats["pnl_today"], sl_loss_frac)
                reason = (
                    f"MACRO REACTION 5x ({ev['title']}) | BTC {mkt['btc_chg_15m']:+.2f}% ETH {mkt['eth_chg_15m']:+.2f}% "
                    f"Vol {mkt['btc_vol_ratio']:.2f}x | News={news['news_bias']} ({news['macro_score']:+d}) | {size_tag}"
                )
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
                            "NEKAT_MACRO_EVENT_5X",
                            ts_wib,
                            mkt["sol_entry_ms"],
                            "SOLUSDT",
                            "15m",
                            direction,
                            5.0,
                            margin,
                            round(entry, 8),
                            round(tp, 8),
                            round(sl, 8),
                            reason,
                        ),
                    )
                    tid = cur.lastrowid
                _record_daily_equity()
                opened_trade = {
                    "id": tid,
                    "symbol": "SOLUSDT",
                    "direction": direction,
                    "leverage": 5.0,
                    "margin_idr": margin,
                    "entry": round(entry, 8),
                    "tp": round(tp, 8),
                    "sl": round(sl, 8),
                    "event": ev["title"],
                }

    return {
        "timestamp_wib": dt_now.isoformat(timespec="seconds"),
        "active_window": active,
        "news": {"bias": news["news_bias"], "score": news["macro_score"], "top_3": news["headlines"][:3]},
        "market_reaction": mkt,
        "opened_trade": opened_trade,
        "skip_reason": skip_reason,
        "upcoming_usd_events_this_week": upcoming,
    }


if __name__ == "__main__":
    print(json.dumps(run_macro_trigger(), indent=2, ensure_ascii=False, default=str))
