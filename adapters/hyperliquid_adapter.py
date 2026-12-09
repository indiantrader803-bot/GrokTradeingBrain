"""
Hyperliquid Perpetuals Adapter
Uses official hyperliquid-python-sdk for order execution and /info REST API for market/account data.
"""

import logging
import time
from typing import Any, Dict, List, Optional

import httpx
from .base import ExchangeAdapter

log = logging.getLogger("HyperliquidAdapter")

HL_INFO_URL = "https://api.hyperliquid.xyz/info"


class HyperliquidAdapter(ExchangeAdapter):
    name = "hyperliquid"

    def __init__(self, account_address: str = "", private_key: str = ""):
        self.account_address = (account_address or "").strip()
        self.private_key = (private_key or "").strip()
        self._last_equity = 0.0
        self.exchange = None
        self.info = None

        if self.private_key:
            try:
                from eth_account import Account
                from hyperliquid.exchange import Exchange
                from hyperliquid.info import Info
                from hyperliquid.utils import constants

                wallet = Account.from_key(self.private_key)
                if not self.account_address:
                    self.account_address = wallet.address
                self.info = Info(constants.MAINNET_API_URL, skip_ws=True)
                self.exchange = Exchange(wallet, constants.MAINNET_API_URL, account_address=self.account_address)
                log.info("Hyperliquid Exchange client initialized for %s", self.account_address)
            except Exception as e:
                log.warning("Hyperliquid SDK init error: %s", e)

    async def _post_info(self, payload: Dict[str, Any]) -> Any:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.post(HL_INFO_URL, json=payload)
            resp.raise_for_status()
            return resp.json()

    async def get_equity(self) -> float:
        if not self.account_address:
            return self._last_equity
        try:
            data = await self._post_info({"type": "clearinghouseState", "user": self.account_address})
            margin = data.get("marginSummary", {}) or {}
            perp_eq = float(margin.get("accountValue", 0) or 0)
            spot_eq = 0.0
            try:
                spot = await self._post_info({"type": "spotClearinghouseState", "user": self.account_address})
                for b in spot.get("balances", []) or []:
                    if str(b.get("coin", "")).upper() == "USDC":
                        spot_eq += float(b.get("total", 0) or 0)
            except Exception:
                pass
            eq = max(perp_eq, spot_eq)
            if eq > 0:
                self._last_equity = round(eq, 4)
            return eq
        except Exception as e:
            log.warning("Hyperliquid get_equity error: %s", e)
            return self._last_equity

    async def get_price(self, symbol: str) -> float:
        coin = symbol.replace("-PERP", "").replace("-USD", "").replace("USDT", "").upper()
        try:
            mids = await self._post_info({"type": "allMids"})
            return float(mids.get(coin, 0) or 0)
        except Exception as e:
            log.warning("Hyperliquid get_price(%s) error: %s", symbol, e)
            return 0.0

    async def get_candles(self, symbol: str, interval: str = "5m", limit: int = 48) -> List[Dict[str, Any]]:
        coin = symbol.replace("-PERP", "").replace("-USD", "").replace("USDT", "").upper()
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - (limit * 5 * 60 * 1000)
        try:
            raw = await self._post_info({
                "type": "candleSnapshot",
                "req": {"coin": coin, "interval": interval, "startTime": start_ms, "endTime": now_ms},
            })
            candles = []
            for c in raw or []:
                candles.append({
                    "timestamp": c.get("t"),
                    "open": float(c.get("o", 0) or 0),
                    "high": float(c.get("h", 0) or 0),
                    "low": float(c.get("l", 0) or 0),
                    "close": float(c.get("c", 0) or 0),
                    "volume": float(c.get("v", 0) or 0),
                })
            return candles[-limit:]
        except Exception as e:
            log.warning("Hyperliquid get_candles(%s) error: %s", symbol, e)
            return []

    async def _get_sz_decimals(self, coin: str) -> int:
        cache = getattr(self, "_sz_decimals_cache", None)
        if cache is None:
            cache = {}
            try:
                meta = await self._post_info({"type": "meta"})
                for u in meta.get("universe", []) or []:
                    name = str(u.get("name", "")).upper()
                    if name:
                        cache[name] = int(u.get("szDecimals", 2))
                self._sz_decimals_cache = cache
            except Exception as e:
                log.warning("Hyperliquid meta fetch error: %s", e)
        return cache.get(coin.upper(), 2)

    async def place_order(
        self,
        symbol: str,
        side: str,
        size: float,
        order_type: str = "market",
        price: Optional[float] = None,
        reduce_only: bool = False,
        stop_loss: Optional[float] = None,
        take_profit: Optional[float] = None,
    ) -> Dict[str, Any]:
        if not self.exchange:
            raise RuntimeError("Hyperliquid private key not configured")
        coin = symbol.replace("-PERP", "").replace("-USD", "").replace("USDT", "").upper()
        is_buy = side.lower() == "buy"
        sz_dec = await self._get_sz_decimals(coin)
        px = float(price) if price and float(price) > 0 else await self.get_price(coin)
        sz = float(size)
        if px > 0 and (sz * px) < 10.5:
            sz = 10.5 / px
        sz = round(sz, sz_dec)
        if sz <= 0:
            sz = 10 ** (-sz_dec) if sz_dec > 0 else 1
        if order_type.lower() == "limit" and price:
            res = self.exchange.order(coin, is_buy, sz, float(price), {"limit": {"tif": "Gtc"}}, reduce_only=reduce_only)
        else:
            res = self.exchange.market_open(coin, is_buy, sz) if not reduce_only else self.exchange.market_close(coin, sz=sz)

        # Place exchange-side TP and SL trigger orders for new entries
        if not reduce_only and px > 0:
            tp_px = float(take_profit) if take_profit and float(take_profit) > 0 else (px * (1.03 if is_buy else 0.97))
            sl_px = float(stop_loss) if stop_loss and float(stop_loss) > 0 else (px * (0.985 if is_buy else 1.015))
            try:
                self.exchange.order(
                    coin, not is_buy, sz, round(tp_px, 4),
                    {"trigger": {"triggerPx": round(tp_px, 4), "isMarket": True, "tpsl": "tp"}},
                    reduce_only=True,
                )
            except Exception as tpe:
                log.warning("Hyperliquid TP order error (%s): %s", coin, tpe)
            try:
                self.exchange.order(
                    coin, not is_buy, sz, round(sl_px, 4),
                    {"trigger": {"triggerPx": round(sl_px, 4), "isMarket": True, "tpsl": "sl"}},
                    reduce_only=True,
                )
            except Exception as sle:
                log.warning("Hyperliquid SL order error (%s): %s", coin, sle)

        return res

    async def close_position(self, symbol: str, side: str, size: float) -> float:
        if not self.exchange:
            return 0.0
        coin = symbol.replace("-PERP", "").replace("-USD", "").replace("USDT", "").upper()
        try:
            res = self.exchange.market_close(coin)
            log.info("Hyperliquid market_close(%s) result: %s", coin, res)
            return 0.0
        except Exception as e:
            log.error("Hyperliquid close_position(%s) error: %s", symbol, e)
            return 0.0

    async def get_open_positions(self) -> List[Dict]:
        if not self.account_address:
            return []
        try:
            data = await self._post_info({"type": "clearinghouseState", "user": self.account_address})
            out: List[Dict] = []
            for item in data.get("assetPositions", []) or []:
                pos = item.get("position", {}) or {}
                szi = float(pos.get("szi", 0) or 0)
                if szi == 0:
                    continue
                out.append({
                    "symbol": pos.get("coin", "UNKNOWN"),
                    "side": "BUY" if szi > 0 else "SELL",
                    "size": abs(szi),
                    "entry_price": float(pos.get("entryPx", 0) or 0),
                    "mark_price": float(pos.get("positionValue", 0) or 0) / abs(szi) if abs(szi) > 0 else 0.0,
                    "margin": float(pos.get("marginUsed", 0) or 0),
                    "unrealized_pnl": float(pos.get("unrealizedPnl", 0) or 0),
                })
            return out
        except Exception as e:
            log.warning("Hyperliquid get_open_positions error: %s", e)
            return []

    async def health_check(self) -> bool:
        try:
            await self._post_info({"type": "allMids"})
            return True
        except Exception:
            return False
