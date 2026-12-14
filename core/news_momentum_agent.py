"""
Standalone 24/7 News-Driven Momentum Agent.
Runs independently of the 6-agent committee and across ALL sessions (Asia, London, New York).
Triggers when real market news coincides with >= 1% price move.
"""

import logging
import time
from typing import Any, Dict, List

import httpx

log = logging.getLogger("NewsMomentumAgent")

NEWS_API_URL = "https://www.coindesk.com/arc/outboundfeeds/rss/"


class NewsMomentumAgent:
    def __init__(self, move_threshold_pct: float = 1.0, max_news_positions: int = 2):
        self.move_threshold_pct = move_threshold_pct
        self.max_news_positions = max_news_positions
        self.active_news_trades: Dict[str, Dict[str, Any]] = {}
        self._last_news_fetch = 0.0
        self._cached_headlines: List[str] = []
        self._cooldown_until: Dict[str, float] = {}

    async def _fetch_recent_news(self) -> List[str]:
        now = time.time()
        if self._cached_headlines and (now - self._last_news_fetch) < 120.0:
            return self._cached_headlines
        try:
            import xml.etree.ElementTree as ET
            async with httpx.AsyncClient(timeout=6.0) as client:
                resp = await client.get(NEWS_API_URL)
                if resp.status_code == 200:
                    root = ET.fromstring(resp.text)
                    headlines = [
                        (item.findtext("title") or "").lower()
                        for item in root.findall(".//item")[:25]
                    ]
                    self._cached_headlines = [h for h in headlines if h]
                    self._last_news_fetch = now
                    return self._cached_headlines
        except Exception as e:
            log.warning("NewsMomentumAgent news fetch error: %s", e)
        return self._cached_headlines

    def _has_news_catalyst(self, symbol: str, headlines: List[str]) -> bool:
        if not headlines:
            return False
        base = (
            symbol.replace("USDT", "")
            .replace("USD", "")
            .replace("-PERP-INTX", "")
            .replace("-PERP", "")
            .lower()
        )
        macro_terms = ("bitcoin", "btc", "crypto", "market", "sec", "fed", "hack", "quantum", "etf", "crash", "surge")
        for h in headlines:
            if base in h or any(m in h for m in macro_terms):
                return True
        return False

    async def run_24_7_cycle(self, adapters: Dict[str, Any]):
        """
        Runs 24/7 across Asia, London, and New York sessions (Mon-Fri),
        completely separate from the 6-agent committee.
        """
        from datetime import datetime, timezone, timedelta
        now_ist = datetime.now(timezone(timedelta(hours=5, minutes=30)))
        if now_ist.weekday() >= 5:
            return
        headlines = await self._fetch_recent_news()
        if not headlines:
            return

        if len(self.active_news_trades) >= self.max_news_positions:
            return

        now = time.time()
        # Check Binance 24h/recent movers as fast market-wide signal
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                resp = await client.get("https://fapi.binance.com/fapi/v1/ticker/24hr")
                if resp.status_code != 200:
                    return
                tickers = resp.json()
        except Exception as e:
            log.warning("NewsMomentumAgent ticker fetch error: %s", e)
            return

        hl_coins = set()
        hl = adapters.get("hyperliquid")
        if hl:
            try:
                meta = await hl._post_info({"type": "meta"})
                hl_coins = {str(u.get("name", "")).upper() for u in (meta.get("universe", []) or []) if u.get("name")}
            except Exception:
                pass

        candidates = []
        for t in tickers:
            sym = t.get("symbol", "")
            if not (sym.endswith("USDT") or sym.endswith("USDC")):
                continue
            chg = float(t.get("priceChangePercent", 0) or 0)
            vol = float(t.get("quoteVolume", 0) or 0)
            price = float(t.get("lastPrice", 0) or 0)
            if price > 0 and vol >= 10_000_000 and abs(chg) >= self.move_threshold_pct:
                if self._has_news_catalyst(sym, headlines):
                    base_coin = sym[:-4].upper()
                    on_hl = 1 if (not hl_coins or base_coin in hl_coins) else 0
                    candidates.append((on_hl, abs(chg), sym, chg, price))

        candidates.sort(reverse=True)
        for _, _, sym, chg, price in candidates[:3]:
            if len(self.active_news_trades) >= self.max_news_positions:
                break
            if sym in self.active_news_trades or self._cooldown_until.get(sym, 0) > now:
                continue

            side = "buy" if chg > 0 else "sell"
            placed_any = False

            # Place independent news trade on Binance
            bn = adapters.get("binance")
            if bn:
                try:
                    eq = await bn.get_equity()
                    if eq >= 5.0:
                        notional = max(6.0, eq * 0.25)
                        size = notional / price
                        await bn.place_order(sym, side, size)
                        placed_any = True
                        log.info("NEWS AGENT TRADE (Binance) | %s %s @ %.4f (24h: %.2f%%)", side.upper(), sym, price, chg)
                except Exception as oe:
                    log.warning("NewsMomentumAgent Binance order error (%s): %s", sym, oe)

            # Place independent news trade on Hyperliquid (does not depend on Binance)
            hl = adapters.get("hyperliquid")
            if hl:
                try:
                    hl_eq = await hl.get_equity()
                    if hl_eq >= 5.0:
                        hl_size = 10.5 / price
                        await hl.place_order(sym, side, hl_size, price=price)
                        placed_any = True
                        log.info("NEWS AGENT TRADE (Hyperliquid) | %s %s @ %.4f (24h: %.2f%%)", side.upper(), sym, price, chg)
                except Exception as hle:
                    log.warning("NewsMomentumAgent Hyperliquid order error (%s): %s", sym, hle)

            if placed_any:
                self.active_news_trades[sym] = {
                    "symbol": sym,
                    "side": side,
                    "entry": price,
                    "chg_pct": chg,
                    "opened_at": now,
                }
                self._cooldown_until[sym] = now + 3600.0
