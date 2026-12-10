import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

DB_PATH = Path(__file__).resolve().parent / "trading_log.db"


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS predictions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                candle_open_time_ms INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                risk_tier TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                signal TEXT NOT NULL,
                entry_price REAL NOT NULL,
                tp_price REAL,
                sl_price REAL,
                atr REAL,
                rsi REAL,
                ema_fast REAL,
                ema_slow REAL,
                ema_trend REAL,
                trend_1h TEXT,
                volume_ratio REAL,
                confidence INTEGER,
                reason TEXT,
                status TEXT NOT NULL DEFAULT 'OPEN',
                exit_price REAL,
                exit_time TEXT,
                pnl_gross_pct REAL DEFAULT 0.0,
                pnl_net_pct REAL DEFAULT 0.0,
                loss_category TEXT,
                loss_analysis TEXT,
                evaluated_at TEXT,
                UNIQUE(symbol, timeframe, candle_open_time_ms)
            );

            CREATE TABLE IF NOT EXISTS market_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at TEXT NOT NULL,
                candle_open_time_ms INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                open_price REAL NOT NULL,
                high_price REAL NOT NULL,
                low_price REAL NOT NULL,
                close_price REAL NOT NULL,
                volume REAL NOT NULL,
                rsi REAL,
                ema_fast REAL,
                ema_slow REAL,
                atr REAL,
                UNIQUE(symbol, timeframe, candle_open_time_ms)
            );

            CREATE TABLE IF NOT EXISTS intel_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at TEXT NOT NULL,
                fear_greed_value INTEGER,
                fear_greed_label TEXT,
                macro_news_score INTEGER,
                macro_bias TEXT,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS daily_watchlists (
                date_wib TEXT PRIMARY KEY,
                selected_at_wib TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS daily_lessons (
                date_wib TEXT PRIMARY KEY,
                updated_at_wib TEXT NOT NULL,
                trades_closed INTEGER DEFAULT 0,
                wins INTEGER DEFAULT 0,
                losses INTEGER DEFAULT 0,
                winrate_pct REAL DEFAULT 0.0,
                net_pnl_pct REAL DEFAULT 0.0,
                win_drivers TEXT,
                loss_drivers TEXT,
                strategy_adjustments TEXT,
                summary_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS special_market_dates (
                date_wib TEXT NOT NULL,
                event_tag TEXT NOT NULL,
                severity TEXT NOT NULL,
                btc_price REAL,
                btc_change_24h_pct REAL,
                eth_change_24h_pct REAL,
                fear_greed_value INTEGER,
                macro_bias TEXT,
                top_mover_symbol TEXT,
                top_mover_pct REAL,
                trigger_headlines TEXT,
                market_impact_note TEXT,
                recorded_at_wib TEXT NOT NULL,
                PRIMARY KEY (date_wib, event_tag)
            );

            CREATE INDEX IF NOT EXISTS idx_pred_status ON predictions(status);
            CREATE INDEX IF NOT EXISTS idx_pred_created ON predictions(created_at);
            CREATE INDEX IF NOT EXISTS idx_pred_symbol_tf ON predictions(symbol, timeframe);
            CREATE INDEX IF NOT EXISTS idx_intel_recorded ON intel_snapshots(recorded_at);
            CREATE INDEX IF NOT EXISTS idx_special_dates ON special_market_dates(date_wib);
            """
        )
        # Safe schema migration for win_analysis column
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(predictions)").fetchall()]
        if "win_analysis" not in cols:
            conn.execute("ALTER TABLE predictions ADD COLUMN win_analysis TEXT")


def save_daily_watchlist(meta: Dict[str, Any]) -> None:
    import json

    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO daily_watchlists (date_wib, selected_at_wib, payload_json)
            VALUES (?, ?, ?)
            """,
            (meta["date_wib"], meta["selected_at_wib"], json.dumps(meta, ensure_ascii=False)),
        )


def get_latest_watchlist() -> Optional[Dict[str, Any]]:
    import json

    with get_conn() as conn:
        row = conn.execute(
            "SELECT payload_json FROM daily_watchlists ORDER BY date_wib DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        return json.loads(row["payload_json"])


def save_intel_snapshot(intel: Dict[str, Any]) -> int:
    import json

    fng = intel.get("fear_greed", {})
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO intel_snapshots (
                recorded_at, fear_greed_value, fear_greed_label,
                macro_news_score, macro_bias, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                intel["recorded_at"],
                fng.get("value", 50),
                fng.get("classification", "Neutral"),
                intel.get("macro_news_score", 0),
                intel.get("macro_bias", "NEUTRAL"),
                json.dumps(intel, ensure_ascii=False),
            ),
        )
        return int(cur.lastrowid)


def get_latest_intel() -> Optional[Dict[str, Any]]:
    import json

    with get_conn() as conn:
        row = conn.execute(
            "SELECT payload_json FROM intel_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        return json.loads(row["payload_json"])


def save_snapshot(row: Dict[str, Any]) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO market_snapshots (
                recorded_at, candle_open_time_ms, symbol, timeframe,
                open_price, high_price, low_price, close_price, volume,
                rsi, ema_fast, ema_slow, atr
            ) VALUES (
                :recorded_at, :candle_open_time_ms, :symbol, :timeframe,
                :open_price, :high_price, :low_price, :close_price, :volume,
                :rsi, :ema_fast, :ema_slow, :atr
            )
            """,
            row,
        )


def save_prediction(row: Dict[str, Any]) -> Optional[int]:
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO predictions (
                created_at, candle_open_time_ms, symbol, risk_tier, timeframe,
                signal, entry_price, tp_price, sl_price, atr, rsi,
                ema_fast, ema_slow, ema_trend, trend_1h, volume_ratio,
                confidence, reason, status
            ) VALUES (
                :created_at, :candle_open_time_ms, :symbol, :risk_tier, :timeframe,
                :signal, :entry_price, :tp_price, :sl_price, :atr, :rsi,
                :ema_fast, :ema_slow, :ema_trend, :trend_1h, :volume_ratio,
                :confidence, :reason, :status
            )
            """,
            row,
        )
        return cur.lastrowid if cur.rowcount > 0 else None


def get_open_predictions() -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM predictions WHERE status = 'OPEN' ORDER BY candle_open_time_ms ASC"
        ).fetchall()
        return [dict(r) for r in rows]


def has_open_position(symbol: str, timeframe: str) -> bool:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM predictions WHERE symbol = ? AND timeframe = ? AND status = 'OPEN' LIMIT 1",
            (symbol, timeframe),
        ).fetchone()
        return row is not None


def update_prediction_result(
    pred_id: int,
    status: str,
    exit_price: float,
    exit_time: str,
    pnl_gross_pct: float,
    pnl_net_pct: float,
    loss_category: Optional[str],
    loss_analysis: Optional[str],
    evaluated_at: str,
    win_analysis: Optional[str] = None,
) -> None:
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE predictions
            SET status = ?,
                exit_price = ?,
                exit_time = ?,
                pnl_gross_pct = ?,
                pnl_net_pct = ?,
                loss_category = ?,
                loss_analysis = ?,
                win_analysis = ?,
                evaluated_at = ?
            WHERE id = ?
            """,
            (
                status,
                exit_price,
                exit_time,
                pnl_gross_pct,
                pnl_net_pct,
                loss_category,
                loss_analysis,
                win_analysis,
                evaluated_at,
                pred_id,
            ),
        )


def query_predictions_since(since_iso: str) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT * FROM predictions
            WHERE created_at >= ?
            ORDER BY created_at ASC
            """,
            (since_iso,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_all_predictions(limit: int = 500) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM predictions ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_recent_lessons(limit: int = 7) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM daily_lessons ORDER BY date_wib DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_special_market_dates(limit: int = 15) -> List[Dict[str, Any]]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM special_market_dates ORDER BY date_wib DESC, severity ASC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
