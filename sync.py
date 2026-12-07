import json
import sys
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "trading_log.db"
RAW_DB_URL = "https://raw.githubusercontent.com/zaky9036-bit/crypto-paper-trader/main/trading_log.db"


def main() -> None:
    req = urllib.request.Request(
        RAW_DB_URL,
        headers={"User-Agent": "crypto-paper-trader-sync/1.0", "Cache-Control": "no-cache"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = resp.read()
    if len(data) < 1024 or not data.startswith(b"SQLite format 3"):
        raise RuntimeError("Downloaded file is not a valid SQLite database.")
    tmp = DB_PATH.with_suffix(".db.tmp")
    tmp.write_bytes(data)
    tmp.replace(DB_PATH)
    print(json.dumps({"synced": True, "bytes": len(data), "source": RAW_DB_URL}))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"synced": False, "error": str(exc)}), file=sys.stderr)
        sys.exit(1)
