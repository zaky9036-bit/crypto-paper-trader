import json
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

WIB = timezone(timedelta(hours=7))

BULLISH_WORDS = {
    "surge", "soar", "rally", "bull", "bullish", "breakout", "inflow", "inflows",
    "record", "ath", "high", "buy", "buying", "accumulate", "accumulation",
    "adoption", "approve", "approved", "approval", "etf", "launch", "partnership",
    "upgrade", "institutional", "whale", "rebound", "gain", "gains", "pump", "boost",
    "growth", "invest", "investment", "billion", "ipo", "listing", "listed",
}

BEARISH_WORDS = {
    "crash", "plunge", "drop", "bear", "bearish", "dump", "outflow", "outflows",
    "hack", "hacked", "exploit", "lawsuit", "sec", "ban", "banned", "regulation",
    "crackdown", "selloff", "sell-off", "liquidation", "liquidated", "slump",
    "fear", "panic", "scam", "fraud", "bankrupt", "bankruptcy", "collapse", "warning",
    "delay", "delayed", "reject", "rejected", "tariff", "recession", "inflation",
}

CRYPTO_NEWS_FEEDS = [
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("CoinTelegraph", "https://cointelegraph.com/rss"),
    ("GoogleNews-Crypto", "https://news.google.com/rss/search?q=bitcoin+OR+ethereum+OR+solana+OR+dogecoin+OR+crypto+market&hl=en-US&gl=US&ceid=US:en"),
]

SMART_MONEY_FEEDS = [
    ("SmartMoney-Billionaires", "https://news.google.com/rss/search?q=(%22Warren+Buffett%22+OR+%22BlackRock%22+OR+%22Michael+Saylor%22+OR+%22Cathie+Wood%22+OR+%22Elon+Musk%22+OR+%22billionaire+investor%22)+(buys+OR+invests+OR+stake+OR+portfolio+OR+bitcoin+OR+crypto+OR+13F)&hl=en-US&gl=US&ceid=US:en"),
    ("Crypto-Whales-ETF", "https://news.google.com/rss/search?q=(%22crypto+whale%22+OR+%22Bitcoin+ETF+inflows%22+OR+%22institutional+crypto%22+OR+%22whale+buys%22)&hl=en-US&gl=US&ceid=US:en"),
]

IPO_FEEDS = [
    ("Upcoming-IPOs", "https://news.google.com/rss/search?q=(%22upcoming+IPO%22+OR+%22files+for+IPO%22+OR+%22S-1+filing%22+OR+%22plans+IPO%22+OR+%22IPO+debut%22)&hl=en-US&gl=US&ceid=US:en"),
    ("Potential-Tech-Crypto-IPOs", "https://news.google.com/rss/search?q=(%22potential+IPO%22+OR+%22IPO+pipeline%22+OR+%22crypto+IPO%22+OR+%22AI+IPO%22+OR+%22going+public%22)&hl=en-US&gl=US&ceid=US:en"),
]


def _http_get(url: str, timeout: int = 12) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; crypto-paper-trader/2.0)",
            "Accept": "application/xml, application/rss+xml, application/json, text/xml, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_fear_greed() -> Dict[str, Any]:
    try:
        raw = json.loads(_http_get("https://api.alternative.me/fng/?limit=2").decode("utf-8"))
        items = raw.get("data", [])
        if items:
            cur = items[0]
            prev = items[1] if len(items) > 1 else cur
            return {
                "value": int(cur["value"]),
                "classification": cur["value_classification"],
                "prev_value": int(prev["value"]),
                "delta": int(cur["value"]) - int(prev["value"]),
            }
    except Exception:
        pass
    return {"value": 50, "classification": "Neutral", "prev_value": 50, "delta": 0}


def _score_text(text: str) -> int:
    tokens = set(re.findall(r"[a-z0-9\-]+", text.lower()))
    pos = len(tokens & BULLISH_WORDS)
    neg = len(tokens & BEARISH_WORDS)
    return pos - neg


def _parse_rss(source_name: str, url: str, limit: int = 12) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    try:
        data = _http_get(url)
        root = ET.fromstring(data)
        for item in root.findall(".//item")[:limit]:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            if not title:
                continue
            score = _score_text(title)
            items.append(
                {
                    "source": source_name,
                    "title": title,
                    "link": link,
                    "pub_date": pub_date,
                    "sentiment_score": score,
                }
            )
    except Exception:
        pass
    return items


def _dedupe_items(items: List[Dict[str, Any]], max_items: int = 15) -> List[Dict[str, Any]]:
    seen = set()
    out = []
    for it in items:
        key = re.sub(r"\W+", "", it["title"].lower())[:60]
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
        if len(out) >= max_items:
            break
    return out


def collect_market_intel(pairs: List[Dict[str, Any]]) -> Dict[str, Any]:
    now_iso = datetime.now(WIB).isoformat(timespec="seconds")
    fng = fetch_fear_greed()

    crypto_news: List[Dict[str, Any]] = []
    for name, url in CRYPTO_NEWS_FEEDS:
        crypto_news.extend(_parse_rss(name, url, limit=12))
    crypto_news = _dedupe_items(crypto_news, max_items=30)

    smart_money: List[Dict[str, Any]] = []
    for name, url in SMART_MONEY_FEEDS:
        smart_money.extend(_parse_rss(name, url, limit=10))
    smart_money = _dedupe_items(smart_money, max_items=12)

    ipo_radar: List[Dict[str, Any]] = []
    for name, url in IPO_FEEDS:
        ipo_radar.extend(_parse_rss(name, url, limit=10))
    ipo_radar = _dedupe_items(ipo_radar, max_items=12)

    # Macro news sentiment (-100 to +100)
    all_crypto_scores = [it["sentiment_score"] for it in crypto_news]
    macro_raw = sum(all_crypto_scores)
    macro_news_score = max(-100, min(100, macro_raw * 6))

    # Per-coin news sentiment
    coin_sentiment: Dict[str, Dict[str, Any]] = {}
    for p in pairs:
        sym = p["symbol"]
        kws = [k.lower() for k in p.get("keywords", [sym.replace("USDT", "").lower()])]
        matched = []
        for it in crypto_news + smart_money:
            t_low = it["title"].lower()
            if any(re.search(rf"\b{re.escape(kw)}\b", t_low) for kw in kws):
                matched.append(it)
        raw_s = sum(m["sentiment_score"] for m in matched)
        # Blend coin-specific score with 30% macro score
        blended = max(-100, min(100, int(raw_s * 20 + macro_news_score * 0.3)))
        coin_sentiment[sym] = {
            "score": blended,
            "mentions": len(matched),
            "top_headline": matched[0]["title"] if matched else None,
        }

    # Overall bias label
    fng_val = fng["value"]
    if macro_news_score >= 15 and fng_val >= 45:
        macro_bias = "BULLISH"
    elif macro_news_score <= -15 and fng_val <= 45:
        macro_bias = "BEARISH"
    else:
        macro_bias = "NEUTRAL"

    return {
        "recorded_at": now_iso,
        "fear_greed": fng,
        "macro_news_score": macro_news_score,
        "macro_bias": macro_bias,
        "coin_sentiment": coin_sentiment,
        "top_crypto_news": crypto_news[:8],
        "smart_money_moves": smart_money[:8],
        "ipo_radar": ipo_radar[:8],
    }


if __name__ == "__main__":
    import pathlib

    cfg_path = pathlib.Path(__file__).resolve().parent / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    intel = collect_market_intel(cfg["pairs"])
    print(json.dumps(intel, indent=2, ensure_ascii=False))
