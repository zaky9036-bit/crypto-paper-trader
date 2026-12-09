import html
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

from db import DB_PATH, get_conn, init_db
from engine import fetch_klines, load_config

BASE_DIR = Path(__file__).resolve().parent
REPORTS_DIR = BASE_DIR / "reports"
WIB = timezone(timedelta(hours=7))

CORE_10_COINS = [
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
    "DOGEUSDT", "LINKUSDT", "NEARUSDT", "ADAUSDT", "AVAXUSDT",
]

# News-validated major 5-year crypto catalysts (2021-10 to 2026-12)
VALIDATED_EVENTS = [
    {
        "event_week": "2021-10-11",
        "direction": "RALLY",
        "category": "ETF_INSTITUTIONAL",
        "title": "Debut ETF Futures Bitcoin AS Pertama (ProShares BITO)",
        "cause": "Persetujuan & peluncuran Bitcoin Futures ETF pertama di NYSE memicu arus dana ritel & institusi mendorong BTC menuju ATH 2021 ($69k).",
        "lesson": "Berita persetujuan ETF memicu reli besar sebelum/saat peluncuran, tetapi rawan sell-the-news 3–4 minggu setelahnya.",
    },
    {
        "event_week": "2021-11-29",
        "direction": "CRASH",
        "category": "MACRO_FED",
        "title": "Pivot Hawkish The Fed & Varian Omicron",
        "cause": "Inflasi AS melonjak tinggi; Jerome Powell mencabut istilah 'transitory' dan memberi sinyal percepatan tapering & kenaikan suku bunga.",
        "lesson": "Ketika The Fed beralih dari dovish ke hawkish (suku bunga naik), tren makro crypto berubah bearish — hindari BUY agresif.",
    },
    {
        "event_week": "2022-01-17",
        "direction": "CRASH",
        "category": "MACRO_FED",
        "title": "Aksi Jual Aset Risiko Menjelang Kenaikan Suku Bunga The Fed",
        "cause": "Yield obligasi AS melonjak dan pasar saham teknologi (Nasdaq) jatuh akibat ekspektasi pengetatan moneter agresif 2022.",
        "lesson": "Crypto berkorelasi kuat dengan Nasdaq saat pengetatan likuiditas; altcoin jatuh 1.5x–2.5x lebih dalam dari BTC.",
    },
    {
        "event_week": "2022-06-13",
        "direction": "CRASH",
        "category": "EXCHANGE_COLLAPSE",
        "title": "Efek Domino Terra/LUNA, Celsius Freeze & 3AC Insolvent",
        "cause": "Setelah kolapsnya UST/LUNA (Mei 2022), platform lending Celsius membekukan penarikan dan hedge fund 3AC gagal bayar (margin call berantai).",
        "lesson": "Krisis solvabilitas / likuiditas industri memicu kapitulasi ekstrem; tunggu stabilisasi 4h/1d sebelum mencari posisi BUY.",
    },
    {
        "event_week": "2022-11-07",
        "direction": "CRASH",
        "category": "EXCHANGE_COLLAPSE",
        "title": "Keruntuhan Exchange FTX & Alameda Research",
        "cause": "Kebangkrutan FTX (exchange terbesar #2) memicu kepanikan penarikan dana massal; BTC menyentuh dasar siklus $15,476 dan SOL jatuh ke $8.",
        "lesson": "Black swan exchange menyebabkan crash -20% sampai -50% dalam seminggu; SL ketat & tanpa leverage 15x menyelamatkan modal.",
    },
    {
        "event_week": "2023-01-09",
        "direction": "RALLY",
        "category": "MACRO_FED",
        "title": "Inflasi CPI AS Melandai & Short Squeeze Awal Tahun",
        "cause": "Data inflasi AS mulai turun konsisten sehingga pasar memproyeksikan perlambatan kenaikan suku bunga The Fed.",
        "lesson": "Setelah fase kapitulasi panjang, perubahan arah inflasi CPI sering memicu awal pembalikan tren besar.",
    },
    {
        "event_week": "2023-03-13",
        "direction": "RALLY",
        "category": "MACRO_FED",
        "title": "Krisis Perbankan AS (SVB) & Program Likuiditas BTFP The Fed",
        "cause": "Kolapsnya Silicon Valley Bank & Signature Bank mendorong The Fed menyuntikkan likuiditas darurat (BTFP); BTC diburu sebagai aset non-bank (+27.2% seminggu).",
        "lesson": "Suntikan likuiditas bank sentral adalah bahan bakar paling kuat untuk reli BTC.",
    },
    {
        "event_week": "2023-06-19",
        "direction": "RALLY",
        "category": "ETF_INSTITUTIONAL",
        "title": "BlackRock Resmi Mengajukan Spot Bitcoin ETF ke SEC",
        "cause": "Manajer aset terbesar dunia (BlackRock) mendaftarkan Spot BTC ETF, diikuti Fidelity & institusi lain, membalik sentimen pasca gugatan SEC.",
        "lesson": "Katalis masuknya Smart Money institusional kelas berat (BlackRock) mampu membalik tren bearish dalam hitungan hari.",
    },
    {
        "event_week": "2023-10-23",
        "direction": "RALLY",
        "category": "ETF_INSTITUTIONAL",
        "title": "Spekulasi Persetujuan Spot BTC ETF (IBIT DTCC Listing)",
        "cause": "Kemunculan ticker iShares Bitcoin Trust (IBIT) di sistem DTCC memperkuat keyakinan pasar bahwa Spot BTC ETF segera disetujui SEC.",
        "lesson": "Akumulasi pra-katalis besar sering dimulai 2–3 bulan sebelum tanggal resmi event.",
    },
    {
        "event_week": "2024-02-26",
        "direction": "RALLY",
        "category": "ETF_INSTITUTIONAL",
        "title": "Ledakan Inflow Spot Bitcoin ETF & Pra-Halving April 2024",
        "cause": "Inflow harian miliaran dolar ke BlackRock IBIT & Fidelity FBTC menciptakan shock pasokan menjelang Bitcoin Halving 2024 (+22% seminggu).",
        "lesson": "Kombinasi inflow ETF positif + siklus Halving menghasilkan tren bullish paling bersih untuk strategi pullback BUY.",
    },
    {
        "event_week": "2024-07-29",
        "direction": "CRASH",
        "category": "CARRY_TRADE_LIQUIDITY",
        "title": "Unwind Yen Carry Trade (BoJ Naikkan Suku Bunga) & Distribusi Mt. Gox",
        "cause": "Bank of Japan menaikkan suku bunga sehingga memicu penutupan posisi global Yen Carry Trade, diperparah suplai distribusi Mt. Gox.",
        "lesson": "Guncangan likuiditas global (JPY/Obligasi) langsung memicu likuidasi berantai di crypto — selalu pantau makro.",
    },
    {
        "event_week": "2024-11-04",
        "direction": "RALLY",
        "category": "REGULATION_POLITICS",
        "title": "Pemilu AS 2024 & Ekspektasi Regulasi Pro-Crypto",
        "cause": "Hasil Pemilu AS memicu euforia regulasi ramah crypto & arus dana besar; BTC menembus $80k–$100k, DOGE ATH $0.48, SOL ATH $295 (Jan 2025).",
        "lesson": "Katalis regulasi positif memicu rotasi besar dari BTC ke altcoin (SOL, XRP) dan memecoin (DOGE).",
    },
    {
        "event_week": "2025-03-03",
        "direction": "CRASH",
        "category": "MACRO_FED",
        "title": "Ketegangan Tarif Dagang Global & Aksi Ambil Untung",
        "cause": "Pengumuman tarif dagang internasional memicu sentimen risk-off global dan koreksi tajam pasca reli awal 2025.",
        "lesson": "Berita tarif & perang dagang membuat aset berisiko tinggi (altcoin/memecoin) turun jauh lebih tajam dari BTC.",
    },
    {
        "event_week": "2025-10-06",
        "direction": "RALLY",
        "category": "ETF_INSTITUTIONAL",
        "title": "Puncak Siklus Institusi: BTC ATH $126,199 & BNB ATH $1,375",
        "cause": "Akumulasi masif Spot ETF & corporate treasury (Strategy/MSTR) membawa BTC ($126.2k), ETH ($4,956 Agu), XRP ($3.66 Jul), dan BNB ($1,375 Okt) ke puncak siklus.",
        "lesson": "Setelah reli parabolik multi-bulan dan euforia ekstrem, risiko distribusi institusi meningkat drastis.",
    },
    {
        "event_week": "2026-06-01",
        "direction": "CRASH",
        "category": "MACRO_FED",
        "title": "Inflasi Membandel & Penundaan Pemangkasan Suku Bunga The Fed",
        "cause": "Inflasi persisten dan kehati-hatian The Fed menunda penurunan suku bunga, menekan likuiditas aset risiko hingga BTC turun -14% dalam seminggu.",
        "lesson": "Selama tren 4h/1d sudah di bawah EMA200 dalam tekanan makro, strategi SELL lebih unggul dari BUY.",
    },
    {
        "event_week": "2026-08-17",
        "direction": "RALLY",
        "category": "REGULATION_POLITICS",
        "title": "Short Squeeze & Optimisme Legislasi Crypto AS (CLARITY Act)",
        "cause": "Kemajuan diskusi legislasi CLARITY Act & penyesuaian strategi Treasury memicu short squeeze tajam (+23.6% seminggu dari $62.9k ke $77.7k).",
        "lesson": "Reli besar di tengah bear market sering berupa short squeeze cepat; pastikan konfirmasi tren 4h sebelum menahan posisi BUY lama.",
    },
    {
        "event_week": "2026-11-09",
        "direction": "CRASH",
        "category": "ETF_INSTITUTIONAL",
        "title": "Rekor Outflow Spot Bitcoin ETF AS > $6 Miliar",
        "cause": "Modal institusional keluar secara agresif dari ETF Spot BTC (termasuk penarikan besar di BlackRock IBIT), menekan BTC turun -12.7%.",
        "lesson": "Arus keluar (outflow) ETF institusi adalah sinyal peringatan dini yang sangat akurat untuk menahan posisi BUY.",
    },
    {
        "event_week": "2026-11-30",
        "direction": "CRASH",
        "category": "TECH_QUANTUM_SECURITY",
        "title": "Crash Kepanikan Quantum & Enkripsi AI (NSA + OpenAI/Anthropic)",
        "cause": "Peringatan NSA/CISA untuk percepatan kriptografi pasca-kuantum bersamaan dengan pengungkapan riset enkripsi AI memicu likuidasi miliaran dolar; BTC jatuh -22.6% ($60k -> $46.4k, low ~$40.8k), DOGE/ADA/AVAX sentuh titik terendah 5 tahun.",
        "lesson": "Kejutan teknologi/keamanan di pasar yang sudah rapuh memicu Extreme Fear (F&G 5–7) dan likuidasi berantai — hanya Spot 1x + SL disiplin yang selamat.",
    },
]


def init_history_tables() -> None:
    init_db()
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS historical_candles_1w (
                symbol TEXT NOT NULL,
                week_start TEXT NOT NULL,
                open_time_ms INTEGER NOT NULL,
                open_price REAL NOT NULL,
                high_price REAL NOT NULL,
                low_price REAL NOT NULL,
                close_price REAL NOT NULL,
                volume REAL NOT NULL,
                change_pct REAL NOT NULL,
                PRIMARY KEY (symbol, week_start)
            );

            CREATE TABLE IF NOT EXISTS historical_events (
                event_week TEXT PRIMARY KEY,
                direction TEXT NOT NULL,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                cause TEXT NOT NULL,
                lesson TEXT NOT NULL,
                btc_pct REAL,
                eth_pct REAL,
                sol_pct REAL,
                bnb_pct REAL,
                xrp_pct REAL,
                doge_pct REAL,
                alt_avg_pct REAL
            );
            """
        )


def build_5y_database() -> Dict[str, Any]:
    init_history_tables()
    cfg = load_config()
    eps = cfg["binance_endpoints"]

    # Map: week_start -> {symbol: change_pct}
    week_map: Dict[str, Dict[str, float]] = {}
    coin_stats: Dict[str, Dict[str, Any]] = {}
    total_candles = 0

    with get_conn() as conn:
        for sym in CORE_10_COINS:
            ks = fetch_klines(sym, "1w", eps, limit=270)
            ath = max(k["high"] for k in ks)
            atl = min(k["low"] for k in ks)
            ath_dt = datetime.fromtimestamp([k["open_time"] for k in ks if k["high"] == ath][0] / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
            atl_dt = datetime.fromtimestamp([k["open_time"] for k in ks if k["low"] == atl][0] / 1000, tz=timezone.utc).strftime("%Y-%m-%d")

            rows_to_insert = []
            for k in ks:
                wk = datetime.fromtimestamp(k["open_time"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
                chg = ((k["close"] - k["open"]) / k["open"]) * 100.0 if k["open"] > 0 else 0.0
                week_map.setdefault(wk, {})[sym] = round(chg, 2)
                rows_to_insert.append(
                    (sym, wk, k["open_time"], k["open"], k["high"], k["low"], k["close"], k["volume"], round(chg, 3))
                )
            conn.executemany(
                """
                INSERT OR REPLACE INTO historical_candles_1w (
                    symbol, week_start, open_time_ms, open_price, high_price, low_price, close_price, volume, change_pct
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )
            total_candles += len(rows_to_insert)
            last_p = ks[-1]["close"]
            dd_from_ath = ((last_p - ath) / ath) * 100.0
            coin_stats[sym] = {
                "from": datetime.fromtimestamp(ks[0]["open_time"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d"),
                "to": datetime.fromtimestamp(ks[-1]["open_time"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d"),
                "ath": round(ath, 4),
                "ath_date": ath_dt,
                "atl": round(atl, 4),
                "atl_date": atl_dt,
                "last": round(last_p, 4),
                "from_ath_pct": round(dd_from_ath, 1),
            }

        # Populate validated events with exact Binance weekly % for each coin
        enriched_events = []
        for ev in VALIDATED_EVENTS:
            wk = ev["event_week"]
            m = week_map.get(wk, {})
            alts = [m[s] for s in CORE_10_COINS if s != "BTCUSDT" and s in m]
            alt_avg = round(sum(alts) / len(alts), 2) if alts else 0.0
            row = (
                wk,
                ev["direction"],
                ev["category"],
                ev["title"],
                ev["cause"],
                ev["lesson"],
                m.get("BTCUSDT", 0.0),
                m.get("ETHUSDT", 0.0),
                m.get("SOLUSDT", 0.0),
                m.get("BNBUSDT", 0.0),
                m.get("XRPUSDT", 0.0),
                m.get("DOGEUSDT", 0.0),
                alt_avg,
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO historical_events (
                    event_week, direction, category, title, cause, lesson,
                    btc_pct, eth_pct, sol_pct, bnb_pct, xrp_pct, doge_pct, alt_avg_pct
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                row,
            )
            enriched_events.append(
                {
                    **ev,
                    "btc_pct": m.get("BTCUSDT", 0.0),
                    "eth_pct": m.get("ETHUSDT", 0.0),
                    "sol_pct": m.get("SOLUSDT", 0.0),
                    "doge_pct": m.get("DOGEUSDT", 0.0),
                    "alt_avg_pct": alt_avg,
                }
            )

    # Compute Altcoin Beta relative to BTC on big BTC weeks (|BTC| >= 10%)
    beta_stats: Dict[str, Dict[str, float]] = {}
    big_up_weeks = [wk for wk, m in week_map.items() if m.get("BTCUSDT", 0) >= 10.0]
    big_dn_weeks = [wk for wk, m in week_map.items() if m.get("BTCUSDT", 0) <= -10.0]
    for sym in CORE_10_COINS:
        up_vals = [week_map[wk][sym] for wk in big_up_weeks if sym in week_map[wk]]
        dn_vals = [week_map[wk][sym] for wk in big_dn_weeks if sym in week_map[wk]]
        beta_stats[sym] = {
            "avg_when_btc_pumps_10pct": round(sum(up_vals) / len(up_vals), 2) if up_vals else 0.0,
            "avg_when_btc_dumps_10pct": round(sum(dn_vals) / len(dn_vals), 2) if dn_vals else 0.0,
        }

    # Category summary
    cat_counts: Dict[str, Dict[str, int]] = {}
    for ev in enriched_events:
        c = ev["category"]
        cat_counts.setdefault(c, {"RALLY": 0, "CRASH": 0})
        cat_counts[c][ev["direction"]] += 1

    result = {
        "generated_at_wib": datetime.now(WIB).isoformat(timespec="seconds"),
        "total_weekly_candles_saved": total_candles,
        "total_validated_events_saved": len(enriched_events),
        "coin_stats": coin_stats,
        "beta_vs_btc": beta_stats,
        "catalyst_breakdown": cat_counts,
        "events": enriched_events,
    }

    # Generate HTML report
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out_html = REPORTS_DIR / "history_5y_analysis.html"
    out_html.write_text(render_html(result), encoding="utf-8")
    result["html_report_path"] = str(out_html)
    return result


def render_html(data: Dict[str, Any]) -> str:
    ev_rows = ""
    for e in data["events"]:
        col = "#22c55e" if e["direction"] == "RALLY" else "#ef4444"
        ev_rows += (
            f"<tr><td><code>{html.escape(e['event_week'])}</code></td>"
            f"<td style='color:{col};font-weight:700'>{html.escape(e['direction'])}</td>"
            f"<td><code>{html.escape(e['category'])}</code></td>"
            f"<td><b>{html.escape(e['title'])}</b><div style='font-size:12px;color:#94a3b8;margin-top:3px'>{html.escape(e['cause'])}</div>"
            f"<div style='font-size:12px;color:#38bdf8;margin-top:2px'>Pelajaran: {html.escape(e['lesson'])}</div></td>"
            f"<td style='color:{col}'>{e['btc_pct']:+.1f}%</td>"
            f"<td>{e['alt_avg_pct']:+.1f}%</td></tr>"
        )

    beta_rows = ""
    for sym, b in data["beta_vs_btc"].items():
        cs = data["coin_stats"][sym]
        beta_rows += (
            f"<tr><td><b>{sym}</b></td><td>${cs['ath']} ({cs['ath_date']})</td>"
            f"<td>${cs['atl']} ({cs['atl_date']})</td><td>${cs['last']} ({cs['from_ath_pct']:+.1f}%)</td>"
            f"<td style='color:#22c55e'>{b['avg_when_btc_pumps_10pct']:+.1f}%</td>"
            f"<td style='color:#ef4444'>{b['avg_when_btc_dumps_10pct']:+.1f}%</td></tr>"
        )

    return f"""<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8"/>
<title>Analisa Sejarah 5 Tahun Crypto (2021–2026)</title>
<style>
  body {{ font-family: system-ui, sans-serif; background:#020617; color:#e2e8f0; margin:0; padding:24px; }}
  .wrap {{ max-width:1040px; margin:0 auto; }}
  .box {{ background:#0f172a; border:1px solid #1e293b; border-radius:10px; padding:16px; margin-bottom:18px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th,td {{ padding:8px 10px; border-bottom:1px solid #1e293b; text-align:left; vertical-align:top; }}
  th {{ color:#94a3b8; }}
  code {{ background:#1e293b; padding:2px 6px; border-radius:4px; font-size:12px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>Database Sejarah 5 Tahun Crypto (2021–2026) — 10 Koin Inti</h1>
  <p style="color:#94a3b8;font-size:13px">Total candle mingguan tersimpan: <b>{data['total_weekly_candles_saved']}</b> | Total peristiwa tervalidasi berita: <b>{data['total_validated_events_saved']}</b></p>

  <div class="box">
    <h2>Pola Beta &amp; Siklus 5 Tahun per Koin (Reaksi Saat BTC ±10%/Minggu)</h2>
    <table>
      <thead><tr><th>Koin</th><th>ATH 5 Thn</th><th>ATL 5 Thn</th><th>Harga Sekarang (vs ATH)</th><th>Rata-rata Saat BTC Pump &ge;10%</th><th>Rata-rata Saat BTC Dump &le;-10%</th></tr></thead>
      <tbody>{beta_rows}</tbody>
    </table>
  </div>

  <div class="box">
    <h2>Timeline 18 Peristiwa Besar Tervalidasi Berita (2021–2026)</h2>
    <table>
      <thead><tr><th>Minggu</th><th>Arah</th><th>Kategori</th><th>Peristiwa, Penyebab Tervalidasi &amp; Pelajaran</th><th>BTC</th><th>Rata2 Alt</th></tr></thead>
      <tbody>{ev_rows}</tbody>
    </table>
  </div>
</div>
</body>
</html>"""


if __name__ == "__main__":
    res = build_5y_database()
    print(json.dumps({
        "candles_saved": res["total_weekly_candles_saved"],
        "events_saved": res["total_validated_events_saved"],
        "catalyst_breakdown": res["catalyst_breakdown"],
        "beta_vs_btc": res["beta_vs_btc"],
        "html_report_path": res["html_report_path"],
    }, indent=2, ensure_ascii=False))
