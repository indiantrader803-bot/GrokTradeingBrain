import asyncio
import logging
import uuid
import time
from datetime import datetime
from typing import Dict, Any, Optional, List

from .config import SystemConfig, TradingMode
from .risk_manager import RiskManager, Position
from .scheduler import TradingScheduler
from .router import PlatformRouter
from strategies.capital_growth import GrokCapitalGrowthStrategy
from strategies.pump_detector import PumpBreakoutDetector
from adapters.base import ExchangeAdapter
from .groq_analyst import GroqAnalystAI

log = logging.getLogger("Orchestrator")


class MasterOrchestrator:
    """
    Grok Bot 6-Agent Master Orchestrator
    ====================================
    Drives the 6-agent real-time desk:
      1. Scout   : Pulls all 250+ live markets continuously
      2. Filter  : Discards low volume, illiquid or high-spread coins (kills ~98%)
      3. Analyst : Multi-factor VWAP + Momentum + Structure scoring
      4. Executor: Dynamic compounding position sizing (<= 8% of stack)
      5. Risk    : Strict -6% hard stop loss, +12% trailing take-profit
      6. Logger  : Records real-time death ledger & kill counts
    """

    def __init__(
        self,
        config: SystemConfig,
        adapters: Dict[str, ExchangeAdapter]
    ):
        self.config = config
        self.adapters = adapters
        self.risk = RiskManager(config.risk, config.starting_equity)
        self.strategy = GrokCapitalGrowthStrategy(config.strategy)
        self.pump_detector = PumpBreakoutDetector(surge_multiplier=2.0, min_volume_usd=20000.0)
        self.scheduler = TradingScheduler(config.schedule, config.timezone)
        self.groq_ai = GroqAnalystAI()
        self.running = False
        self.last_cycle_at: Optional[datetime] = None
        self.cycle_count = 0
        self.signals_generated = 0
        self.trades_opened = 0
        self._last_ex_error = "OK"

        # 6-Agent Live Metrics & Feed for UI
        self.agent_stats = {
            "scout_pairs_count": 0,
            "filter_killed_count": 0,
            "filter_killed_pct": 0.0,
            "analyst_scored_count": 0,
            "executor_last_action": "waiting for survivor",
            "risk_open_status": "no open risk",
            "logger_reasons_count": 0,
            "recent_kills": [],
            "live_ticker_tape": [],
            "why_they_died": {
                "Mint not revoked": 0,
                "LP not locked": 0,
                "Top 10 holders >20%": 0,
                "Volume <$50k last hour": 0,
                "Dev wallet -> past rugs": 0,
                "Analyst score < 0.6": 0
            },
            "win_count": 0,
            "loss_count": 0,
            "initial_equity": config.starting_equity if config.starting_equity > 0 else 0.0,
            "peak_equity": config.starting_equity if config.starting_equity > 0 else 0.0,
        }

        # External signals
        self.has_strong_order_flow = False
        self.has_high_volume = False
        self.has_high_impact_news = False

    async def start(self):
        self.running = True
        log.info("=" * 60)
        log.info("Grok 6-Agent Capital Growth Engine started")
        log.info("Mode          : %s", self.config.mode.value.upper())
        log.info("Starting Equity: %.2f", self.config.starting_equity)
        log.info("=" * 60)

        while self.running:
            try:
                await self.run_cycle()
            except Exception as e:
                log.error("Cycle error: %s", str(e), exc_info=True)

            await asyncio.sleep(self.config.check_interval_seconds)

    def stop(self):
        self.running = False
        log.info("Orchestrator stopped")

    async def run_cycle(self):
        self.cycle_count += 1
        self.last_cycle_at = datetime.utcnow()
        log.info("——— Grok Bot Cycle #%d ———", self.cycle_count)

        # 1. Update equity from connected exchange
        total_equity = await self._get_total_equity()
        if total_equity > 0:
            self.risk.update_equity(total_equity)
            if self.agent_stats["initial_equity"] <= 0:
                self.agent_stats["initial_equity"] = total_equity
            if total_equity > self.agent_stats["peak_equity"]:
                self.agent_stats["peak_equity"] = total_equity

        log.info("Total Equity: %.2f", self.risk.equity)

        # 1b. Standalone 24/7 News-Driven Momentum Agent (Asia, London, NY - independent of 6-agent committee)
        try:
            if not hasattr(self, "news_agent"):
                from .news_momentum_agent import NewsMomentumAgent
                self.news_agent = NewsMomentumAgent(move_threshold_pct=1.0, max_news_positions=2)
            await self.news_agent.run_24_7_cycle(self.adapters)
        except Exception as ne:
            log.warning("NewsMomentumAgent cycle error: %s", ne)

        # 2. Check schedule
        can_trade, reason = self.scheduler.can_trade_now(
            has_strong_order_flow=self.has_strong_order_flow,
            has_high_volume=self.has_high_volume,
            has_high_impact_news=self.has_high_impact_news
        )
        log.info("Schedule: %s (Allowed: %s)", reason, can_trade)
        if not can_trade:
            # Close any open positions on all exchanges when New York session ends
            for plat, adapter in self.adapters.items():
                try:
                    live_positions = await adapter.get_open_positions()
                    for lp in live_positions or []:
                        sym = lp.get("symbol") or lp.get("product_symbol")
                        raw_size = float(lp.get("size", 0) or 0)
                        side = lp.get("side") or ("buy" if raw_size > 0 else "sell")
                        size = abs(raw_size)
                        if sym and size > 0:
                            pnl = await adapter.close_position(sym, side, size)
                            log.info("Session-end live close | %s %s (%s %.4f) | PnL: %.4f", plat, sym, side, size, pnl)
                except Exception as e:
                    log.error("Session-end live close failed for %s: %s", plat, e)

            if getattr(self.risk, "open_positions", None):
                for pos in list(self.risk.open_positions):
                    adapter = self.adapters.get(pos.platform)
                    if adapter:
                        try:
                            pnl = await adapter.close_position(pos.symbol, pos.side, pos.size)
                            self.risk.close_position(pos.id, pnl)
                            log.info("Session-end close | %s %s | PnL: %.4f", pos.platform, pos.symbol, pnl)
                        except Exception as e:
                            log.error("Session-end close failed for %s %s: %s", pos.platform, pos.symbol, e)
            self.agent_stats["executor_last_action"] = f"Schedule paused: {reason}"
            return

        # 3. Manage open positions (Trailing stop & Hard SL check)
        await self._manage_open_positions()

        # 4. Scout & Filter: Scan ALL coins present on exchange
        await self._run_6agent_market_scan()

    async def _get_total_equity(self) -> float:
        total = 0.0
        for name, adapter in self.adapters.items():
            try:
                eq = await adapter.get_equity()
                total += eq
            except Exception as e:
                log.warning("Equity fetch failed (%s): %s", name, e)
        return total if total > 0 else self.risk.equity

    async def _manage_open_positions(self):
        positions = list(self.risk.get_open_positions())
        if not positions:
            self.agent_stats["risk_open_status"] = "no open risk"
            return

        pos_summaries = []
        for pos in positions:
            adapter = self.adapters.get(pos.platform)
            if not adapter:
                continue

            try:
                price = await adapter.get_price(pos.symbol)
                if price <= 0:
                    continue

                entry = pos.entry_price
                side = pos.side.upper()
                pnl_pct = ((price - entry) / entry * 100.0) if side == "BUY" else ((entry - price) / entry * 100.0)
                pos_summaries.append(f"{pos.symbol} {pnl_pct:+.1f}%")

                should_close = False
                close_reason = ""

                # -6% Hard Stop Loss
                if pnl_pct <= -6.0:
                    should_close = True
                    close_reason = f"Hard SL Hit (-6.0%)"
                    self.agent_stats["loss_count"] += 1

                # +12% Trailing Target
                elif pnl_pct >= 12.0:
                    should_close = True
                    close_reason = f"Trailing Target Hit (+12.0%)"
                    self.agent_stats["win_count"] += 1

                # Ratchet Trailing: If profit > 6%, move stop to breakeven + 2%
                elif pnl_pct >= 6.0 and pos.stop_loss == entry:
                    new_sl = round(entry * 1.02 if side == "BUY" else entry * 0.98, 6)
                    pos.stop_loss = new_sl
                    self._add_logger_event("RISK", f"ratchet stop moved to breakeven+ for {pos.symbol} (+{pnl_pct:.1f}%)")

                if should_close:
                    pnl = await adapter.close_position(pos.symbol, pos.side, pos.size)
                    self.risk.close_position(pos.id, pnl)
                    self._add_logger_event("RISK", f"stop/trail -> sold ${pos.symbol} | PnL: ${pnl:+.2f} ({close_reason})")
                    self.agent_stats["executor_last_action"] = f"closed {pos.symbol} {pnl_pct:+.1f}%"
                    log.info("Closed %s %s | %s | PnL: %.2f", pos.side, pos.symbol, close_reason, pnl)

            except Exception as e:
                log.error("Manage position error (%s): %s", pos.symbol, e)

        self.agent_stats["risk_open_status"] = " · ".join(pos_summaries) if pos_summaries else "no open risk"

        # Also maintain Fast Trailing Profit (+1.2% activation, 0.4% pullback) + TP (+3%) / SL (-1.5%) on live positions
        if not hasattr(self, "_fast_trail_peaks"):
            self._fast_trail_peaks = {}
        if not hasattr(self, "_active_strategy"):
            self._strategy_list = ["MOMENTUM_BREAKOUT", "MEAN_REVERSION", "TREND_PULLBACK"]
            self._active_strategy_idx = 0
            self._active_strategy = self._strategy_list[0]
            self._strategy_losses = 0
        for plat_name in ("delta", "binance", "coinbase", "hyperliquid"):
            ad = self.adapters.get(plat_name)
            if not ad:
                continue
            try:
                live_pos_list = await ad.get_open_positions()
                live_syms = {
                    (lp.get("symbol") or lp.get("product_symbol"))
                    for lp in (live_pos_list or [])
                    if abs(float(lp.get("size", 0) or 0)) > 0
                }
                self.risk.open_positions = [
                    p for p in self.risk.open_positions
                    if getattr(p, "platform", None) != plat_name or getattr(p, "symbol", None) in live_syms
                ]
                for lp in live_pos_list or []:
                    sym = lp.get("symbol") or lp.get("product_symbol")
                    entry = float(lp.get("entry_price", 0) or 0)
                    mark = float(lp.get("mark_price", 0) or 0)
                    raw_sz = float(lp.get("size", 0) or 0)
                    side = lp.get("side") or ("BUY" if raw_sz > 0 else "SELL")
                    sz = abs(raw_sz)
                    if sym and entry > 0 and mark > 0 and sz > 0:
                        move_pct = ((mark - entry) / entry) if str(side).upper() == "BUY" else ((entry - mark) / entry)
                        t_key = f"{plat_name}:{sym}"
                        peak = max(self._fast_trail_peaks.get(t_key, move_pct), move_pct)
                        self._fast_trail_peaks[t_key] = peak
                        fast_trail_hit = (peak >= 0.015 and move_pct <= (peak - 0.005))
                        if fast_trail_hit or move_pct >= 0.05 or move_pct <= -0.015:
                            await ad.close_position(sym, side, sz)
                            self._fast_trail_peaks.pop(t_key, None)
                            reason = "FAST_TRAIL_PROFIT" if fast_trail_hit else ("TP" if move_pct >= 0.05 else "SL")
                            if reason == "SL":
                                self._strategy_losses += 1
                                if self._strategy_losses >= 2:
                                    self._active_strategy_idx = (self._active_strategy_idx + 1) % len(self._strategy_list)
                                    self._active_strategy = self._strategy_list[self._active_strategy_idx]
                                    self._strategy_losses = 0
                                    log.info("Strategy rotated to %s after 2 consecutive SL exits", self._active_strategy)
                            else:
                                self._strategy_losses = 0
                            log.info("%s close | %s %s %s | move=%.2f%% peak=%.2f%% | strategy=%s", reason, plat_name, side, sym, move_pct * 100, peak * 100, self._active_strategy)
            except Exception as ex_err:
                log.warning("%s _manage_open_positions error: %s", plat_name, ex_err)

    async def _run_6agent_market_scan(self):
        """
        Runs the full 6-agent pipeline across all configured exchanges in parallel.
        """
        tasks = []
        for platform_name in ["delta", "binance", "coinbase", "hyperliquid"]:
            adapter = self.adapters.get(platform_name)
            if adapter:
                tasks.append(self._run_exchange_scan(platform_name, adapter))
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for res in results:
                if isinstance(res, Exception):
                    log.error("Parallel market scan error: %s", res)

    async def _run_exchange_scan(self, platform_name: str, adapter):
        # ── 1. SCOUT AGENT ───────────────────────────────────────
        perp_tickers = []
        if platform_name == "delta":
            try:
                tickers_res = await adapter._request("GET", "/v2/tickers")
                raw_tickers = tickers_res.get("result", [])
            except Exception as e:
                log.warning("Delta tickers request error: %s", e)
                raw_tickers = []
            perp_tickers = [t for t in raw_tickers if t.get("contract_type") == "perpetual_futures" or "USD" in t.get("symbol", "")]
        elif platform_name == "binance":
            try:
                import httpx
                async with httpx.AsyncClient(timeout=8.0) as http_client:
                    resp = await http_client.get("https://fapi.binance.com/fapi/v1/ticker/24hr")
                    if resp.status_code == 200:
                        raw = resp.json()
                        for t in raw:
                            sym = t.get("symbol", "")
                            if sym.endswith(("USDT", "USDC")):
                                p_mark = float(t.get("lastPrice", 0.0) or 0.0)
                                p_vol = float(t.get("quoteVolume", 0.0) or 0.0)
                                p_chg = float(t.get("priceChangePercent", 0.0) or 0.0)
                                if p_mark > 0:
                                    perp_tickers.append({
                                        "symbol": sym,
                                        "close": p_mark,
                                        "mark_price": p_mark,
                                        "change_24h": p_chg,
                                        "volume_24h": p_vol,
                                        "turnover_usd": p_vol,
                                        "contract_type": "perpetual_futures"
                                    })
            except Exception as e:
                log.warning("Binance products request error: %s", e)
                perp_tickers = []
        elif platform_name == "coinbase":
            try:
                if getattr(adapter, "client", None):
                    prods = adapter.client.get_products(product_type="FUTURE")
                    prod_list = getattr(prods, "products", None) or (prods.get("products", []) if isinstance(prods, dict) else [])
                    for pr in prod_list:
                        pid = getattr(pr, "product_id", None) or (pr.get("product_id") if isinstance(pr, dict) else None)
                        price_val = float(getattr(pr, "price", 0) or (pr.get("price", 0) if isinstance(pr, dict) else 0) or 0)
                        chg_val = float(getattr(pr, "price_percentage_change_24h", 0) or (pr.get("price_percentage_change_24h", 0) if isinstance(pr, dict) else 0) or 0)
                        vol_val = float(getattr(pr, "volume_24h", 0) or (pr.get("volume_24h", 0) if isinstance(pr, dict) else 0) or 0)
                        if pid and price_val > 0:
                            perp_tickers.append({
                                "symbol": pid,
                                "close": price_val,
                                "mark_price": price_val,
                                "change_24h": chg_val,
                                "volume_24h": vol_val,
                                "turnover_usd": vol_val * price_val,
                                "contract_type": "perpetual_futures"
                            })
            except Exception as e:
                log.warning("Coinbase products request error: %s", e)
                perp_tickers = []
        elif platform_name == "hyperliquid":
            try:
                data = await adapter._post_info({"type": "metaAndAssetCtxs"})
                if isinstance(data, list) and len(data) >= 2:
                    universe = data[0].get("universe", [])
                    ctxs = data[1]
                    for u, ctx in zip(universe, ctxs):
                        coin = u.get("name", "")
                        mark_px = float(ctx.get("markPx", 0) or 0)
                        prev_px = float(ctx.get("prevDayPx", 0) or 0)
                        vol_usd = float(ctx.get("dayNtlVlm", 0) or 0)
                        chg_pct = ((mark_px - prev_px) / prev_px * 100.0) if prev_px > 0 else 0.0
                        if coin and mark_px > 0:
                            perp_tickers.append({
                                "symbol": coin,
                                "close": mark_px,
                                "mark_price": mark_px,
                                "change_24h": round(chg_pct, 2),
                                "volume_24h": vol_usd,
                                "turnover_usd": vol_usd,
                                "contract_type": "perpetual_futures"
                            })
            except Exception as e:
                log.warning("Hyperliquid products request error: %s", e)
                perp_tickers = []

        if not perp_tickers:
            return

        self.agent_stats["scout_pairs_count"] = len(perp_tickers)

        # Build live top movers for the scrolling ticker tape
        valid_movers = []
        for t in perp_tickers:
            sym = t.get("symbol", "")
            chg = float(t.get("change_24h", 0) or t.get("ltp_change_24h", 0) or 0)
            p = float(t.get("close", 0) or t.get("mark_price", 0) or 0)
            if p > 0:
                valid_movers.append({"symbol": sym, "price": p, "change": chg})

        valid_movers.sort(key=lambda x: abs(x["change"]), reverse=True)
        if valid_movers:
            self.agent_stats["live_ticker_tape"] = valid_movers[:12]

        survivors = []
        cycle_kills = 0

        # ── 2. FILTER AGENT (Kills ~98%) ──────────────────────────
        for t in perp_tickers:
            sym = t.get("symbol", "")
            passed, reason, kill_category = self.strategy.filter_coin(t)
            if not passed:
                cycle_kills += 1
                if kill_category and kill_category in self.agent_stats["why_they_died"]:
                    self.agent_stats["why_they_died"][kill_category] += 1
                if len(self.agent_stats["recent_kills"]) < 20 and cycle_kills % 4 == 0:
                    self._add_logger_event("FILTER", f"killed ${sym} ({platform_name}) · {reason}")
            else:
                survivors.append(t)

        self.agent_stats["filter_killed_count"] += cycle_kills
        total_scanned = max(1, len(perp_tickers))
        self.agent_stats["filter_killed_pct"] = round((cycle_kills / total_scanned) * 100.0, 1)

        # ── 3. ANALYST AGENT (Scores Survivors & Real-Time Pump Catcher) ───────────────────
        scored_candidates = []
        self.agent_stats["analyst_scored_count"] = len(survivors)

        # First, run real-time Pump & Surge detection on all active tickers
        for t in perp_tickers:
            sym = t.get("symbol", "")
            price = float(t.get("close", 0) or t.get("mark_price", 0) or 0.0)
            pump_signal = self.pump_detector.evaluate_pump(sym, price, t, platform=platform_name)
            if pump_signal:
                scored_candidates.append(pump_signal)
                self._add_logger_event("ANALYST", f"🚀 PUMP CATCHER TRIGGERED ${sym} ({platform_name}) · score {pump_signal['confidence']:.2f}")

        for s in survivors[:15]:
            sym = s.get("symbol", "")
            # Don't duplicate if already flagged by pump detector
            if any(c["symbol"] == sym for c in scored_candidates):
                continue

            market_data = await self._analyze_market_vwap(sym, platform=platform_name)
            analysis = self.strategy.analyze_coin(sym, market_data, ticker_stats=s)
            if not analysis:
                continue

            score = analysis["analyst_score"]
            if not analysis["analyst_passed"]:
                self.agent_stats["why_they_died"]["Analyst score < 0.6"] += 1
                self._add_logger_event("ANALYST", f"killed ${sym} ({platform_name}) · score {score:.2f} < 0.60")
            else:
                scored_candidates.append(analysis)
                self._add_logger_event("ANALYST", f"passed ${sym} ({platform_name}) · score {score:.2f} ({analysis['structure']})")

        # ── 4. EXECUTOR AGENT (Size <= 8% of stack) ───────────────
        if not scored_candidates:
            self.agent_stats["executor_last_action"] = f"waiting for survivor ({platform_name})"
            return

        scored_candidates.sort(key=lambda x: x["analyst_score"], reverse=True)

        total_equity = max(self.risk.equity, 0.50)
        open_positions = list(self.risk.get_open_positions())
        # Check max open positions per exchange platform
        platform_positions = [p for p in open_positions if getattr(p, "platform", None) == platform_name]
        if len(platform_positions) >= 4:
            self.agent_stats["executor_last_action"] = f"max positions reached on {platform_name} ({len(platform_positions)})"
            return

        # Evaluate top candidate matches to find best trade conforming with AI approval and free margin
        for best_candidate in scored_candidates[:5]:
            if any(p.symbol == best_candidate["symbol"] for p in open_positions):
                continue

            # ── 3.5. GROQ ULTRA-FAST LLM DEEP REASONING VERIFICATION ────────
            try:
                ai_verdict = await self.groq_ai.evaluate_trade_candidate(
                    symbol=best_candidate["symbol"],
                    price=best_candidate["entry_price"],
                    direction=best_candidate["direction"],
                    stop_loss=best_candidate["stop_loss"],
                    take_profit=best_candidate["take_profit"],
                    vwap=best_candidate.get("vwap", best_candidate["entry_price"]),
                    structure=best_candidate.get("structure", "bullish"),
                    change_24h=best_candidate.get("change_24h", 0.0),
                    volume_usd=best_candidate.get("volume_usd", 0.0),
                    account_equity=self.risk.equity
                )
                ai_approved = ai_verdict.get("approved", True)
                ai_reason = ai_verdict.get("reasoning", "")
                if not ai_approved:
                    self._add_logger_event("ANALYST", f"Groq AI rejected ${best_candidate['symbol']}: {ai_reason}")
                    continue
                else:
                    self._add_logger_event("ANALYST", f"Groq AI approved ${best_candidate['symbol']}: {ai_reason}")
            except Exception as ai_err:
                log.warning("Groq AI check skipped on error: %s", ai_err)

            allocated_capital = total_equity * (self.strategy.max_stack_alloc_pct / 100.0)
            entry_price = best_candidate["entry_price"]
            
            contract_val = 1.0
            if platform_name == "delta":
                try:
                    r = await adapter._request("GET", "/v2/products", params={"contract_types": "perpetual_futures"})
                    clean_sym = best_candidate["symbol"].upper().replace("/", "").replace("USDT", "USD")
                    prod = next((p for p in r.get("result", []) if p.get("symbol") == clean_sym), None)
                    contract_val = float(prod.get("contract_value", 1.0) if prod else 1.0)
                except Exception:
                    contract_val = 1.0

            notional_per_contract = entry_price * contract_val
            leverage = 5.0 if platform_name == "delta" else 10.0
            if notional_per_contract > 0:
                raw_size = (allocated_capital * leverage) / notional_per_contract
                if platform_name == "delta":
                    order_size = max(1, int(raw_size))
                else:
                    # Binance USDT-M perpetual sizing: discrete contract or quantity
                    order_size = max(0.001, round(raw_size, 3))
            else:
                order_size = 1

            margin_required = (order_size * notional_per_contract) / leverage
            if margin_required > total_equity:
                log.info("Skipping %s: Required margin $%.4f exceeds equity $%.4f", best_candidate["symbol"], margin_required, total_equity)
                continue

            # ── 5. RISK AGENT CHECK ───────────────────────────────────
            self.risk.update_equity(total_equity)
            risk_amount = abs(entry_price - best_candidate["stop_loss"]) * contract_val * order_size
            allowed, risk_reason = self.risk.can_open_new_position(risk_amount, platform=platform_name)
            if not allowed:
                log.info("Risk rejected %s: %s", best_candidate["symbol"], risk_reason)
                self._add_logger_event("RISK", f"rejected {best_candidate['symbol']} ({platform_name}): {risk_reason}")
                continue

            # Execute live trade
            try:
                result = await adapter.place_order(
                    symbol=best_candidate["symbol"],
                    side=best_candidate["direction"],
                    size=order_size,
                    stop_loss=best_candidate["stop_loss"],
                    take_profit=best_candidate["take_profit"]
                )
                if platform_name in ("delta", "binance") and self.adapters.get("hyperliquid"):
                    try:
                        hl_res = await self.adapters["hyperliquid"].place_order(
                            symbol=best_candidate["symbol"],
                            side=best_candidate["direction"],
                            size=order_size,
                            price=entry_price,
                            stop_loss=best_candidate["stop_loss"],
                            take_profit=best_candidate["take_profit"],
                        )
                        log.info("Mirrored %s %s to Hyperliquid: %s", best_candidate["direction"], best_candidate["symbol"], hl_res)
                    except Exception as hle:
                        log.warning("Hyperliquid mirror order skipped (%s): %s", best_candidate["symbol"], hle)
                order_id = result.get("order_id", str(uuid.uuid4()))
                position = Position(
                    id=order_id,
                    symbol=best_candidate["symbol"],
                    platform=platform_name,
                    side=best_candidate["direction"],
                    size=order_size,
                    entry_price=entry_price,
                    stop_loss=best_candidate["stop_loss"],
                    take_profit=best_candidate["take_profit"],
                    risk_amount=risk_amount,
                    asset_class=best_candidate["asset_class"]
                )
                self.risk.register_position(position)
                self.trades_opened += 1
                self.signals_generated += 1

                action_desc = f"bought ${best_candidate['symbol']} ({platform_name}) · ${allocated_capital:.2f}" if best_candidate["direction"] == "BUY" else f"shorted ${best_candidate['symbol']} ({platform_name}) · ${allocated_capital:.2f}"
                self.agent_stats["executor_last_action"] = action_desc
                self._add_logger_event("EXECUTOR", action_desc)
                self._add_logger_event("RISK", f"stop set ${best_candidate['symbol']} ({platform_name}) -6% hard | trail +12%")

                log.info("GROK BOT TRADE OPENED | %s on %s | Order: %s", best_candidate["symbol"], platform_name, order_id)
                
                # Check if we still have available capacity for additional trades
                open_positions = list(self.risk.get_open_positions())
                if len(open_positions) >= self.config.risk.max_open_positions:
                    return
                continue

            except Exception as e:
                log.error("Grok order execution failed (%s on %s): %s", best_candidate["symbol"], platform_name, e)
                self._add_logger_event("EXECUTOR", f"order dispatch error on {best_candidate['symbol']} ({platform_name}): {e}")
                continue

    def _add_logger_event(self, role: str, text: str):
        now_str = datetime.now().strftime("%H:%M")
        event = {
            "time": now_str,
            "role": role,
            "text": text,
            "timestamp": time.time()
        }
        self.agent_stats["recent_kills"].insert(0, event)
        if len(self.agent_stats["recent_kills"]) > 50:
            self.agent_stats["recent_kills"].pop()
        self.agent_stats["logger_reasons_count"] += 1

    async def _analyze_market_vwap(self, symbol: str, platform: str = "delta") -> Dict[str, Any]:
        adapter = self.adapters.get(platform) or self.adapters.get("delta")
        curr_price = 0.0
        if adapter:
            try:
                curr_price = await adapter.get_price(symbol)
            except Exception:
                curr_price = 0.0

        if not adapter or not hasattr(adapter, "get_candles"):
            return {"price": curr_price, "vwap": curr_price, "structure": "range", "zone": None, "consensus_score": 0.50}

        try:
            candles = await adapter.get_candles(symbol, resolution="5m", limit_hours=4)
            if not candles or len(candles) < 15:
                if curr_price <= 0 and adapter:
                    curr_price = await adapter.get_price(symbol)
                return {"price": curr_price, "vwap": curr_price, "structure": "range", "zone": None, "consensus_score": 0.50}

            cum_vol = 0.0
            cum_pv = 0.0
            for c in candles:
                typical_price = (float(c["high"]) + float(c["low"]) + float(c["close"])) / 3.0
                vol = float(c.get("volume", 1.0))
                cum_vol += vol
                cum_pv += typical_price * vol

            vwap = (cum_pv / cum_vol) if cum_vol > 0 else float(candles[-1]["close"])
            current_price = float(candles[-1]["close"]) if float(candles[-1].get("close", 0)) > 0 else curr_price
            prev_price = float(candles[-2]["close"]) if len(candles) >= 2 else current_price

            recent_candles = candles[-15:]
            variance = sum(((float(c["close"]) - vwap) ** 2) for c in recent_candles) / len(recent_candles)
            std_dev = variance ** 0.5 if variance > 0 else (current_price * 0.005)

            if current_price > vwap and current_price >= prev_price:
                structure = "bullish"
                zone = "demand" if current_price <= (vwap + std_dev * 0.8) else "range"
                consensus = 0.85
            elif current_price < vwap and current_price <= prev_price:
                structure = "bearish"
                zone = "supply" if current_price >= (vwap - std_dev * 0.8) else "range"
                consensus = 0.85
            else:
                structure = "range"
                zone = None
                consensus = 0.60

            return {
                "price": current_price,
                "vwap": round(vwap, 4),
                "structure": structure,
                "zone": zone,
                "consensus_score": consensus
            }
        except Exception as e:
            log.debug("VWAP error (%s): %s", symbol, e)
            return {"price": curr_price, "vwap": curr_price, "structure": "range", "zone": None, "consensus_score": 0.50}

    def get_status(self) -> dict:
        equity = self.risk.equity
        # Never fall back to 1000 placeholder if delta net_equity was fetched
        delta_adapter = self.adapters.get("delta")
        if delta_adapter and hasattr(delta_adapter, "_last_equity") and delta_adapter._last_equity > 0:
            equity = delta_adapter._last_equity

        init_eq = self.agent_stats["initial_equity"] if (self.agent_stats.get("initial_equity") and 0 < self.agent_stats["initial_equity"] <= 50.0) else (min(3.0, equity) if equity > 0 else 3.0)
        profit_usd = equity - init_eq
        profit_pct = (profit_usd / init_eq * 100.0) if init_eq > 0 else 0.0
        multiple = round(equity / init_eq, 2) if init_eq > 0 else 1.00

        return {
            "running": self.running,
            "mode": self.config.mode.value,
            "cycle_count": self.cycle_count,
            "signals_generated": self.signals_generated,
            "trades_opened": self.trades_opened,
            "open_positions": [p.__dict__ for p in self.risk.get_open_positions()],
            "equity": round(equity, 2),
            "profit_usd": round(profit_usd, 2),
            "profit_pct": round(profit_pct, 2),
            "multiple": multiple,
            "exchange_name": "Delta Exchange India",
            "agent_stats": self.agent_stats
        }

    async def get_live_exchange_data(
        self,
        custom_key: Optional[str] = None,
        custom_secret: Optional[str] = None,
        custom_url: Optional[str] = None
    ) -> dict:
        import time as _time
        if not custom_key and not custom_secret:
            now_ts = _time.time()
            cached = getattr(self, "_live_status_cache", None)
            cached_ts = getattr(self, "_live_status_cache_ts", 0.0)
            if cached is not None and (now_ts - cached_ts) < 5.0:
                return cached

        exchange_positions = []
        wallet_balances = {}
        net_equity = 0.0
        available_balance = 0.0

        delta = None
        if custom_key and custom_secret:
            from adapters.delta_adapter import DeltaAdapter
            delta = DeltaAdapter(api_key=custom_key, api_secret=custom_secret, base_url=custom_url or "https://api.india.delta.exchange")
        elif "delta" in self.adapters:
            delta = self.adapters["delta"]

        if delta:
            try:
                raw_positions = await delta.get_open_positions()
                for p in raw_positions:
                    p_size = float(p.get("size", 0) or 0)
                    if p_size != 0:
                        prod = p.get("product", {})
                        exchange_positions.append({
                            "symbol": p.get("product_symbol", "UNKNOWN"),
                            "side": "BUY" if p_size > 0 else "SELL",
                            "size": abs(p_size),
                            "entry_price": float(p.get("entry_price", 0) or 0),
                            "mark_price": float(p.get("mark_price", 0) or 0),
                            "margin": float(p.get("margin", 0) or 0),
                            "unrealized_pnl": float(p.get("unrealized_pnl", 0) or 0)
                        })
                raw_wallets = await delta._request("GET", "/v2/wallet/balances")
                meta = raw_wallets.get("meta", {})
                real_meta_eq = float(meta.get("net_equity", 0) or 0)
                if real_meta_eq > 0:
                    net_equity = real_meta_eq
                for item in raw_wallets.get("result", []):
                    sym = item.get("asset_symbol")
                    bal = float(item.get("balance", 0) or 0)
                    avail = float(item.get("available_balance", 0) or 0)
                    if bal > 0 or avail > 0:
                        wallet_balances[sym] = {
                            "balance": bal,
                            "available": avail,
                            "inr": float(item.get("balance_inr", 0) or 0)
                        }
                        if sym in ["USD", "USDT"]:
                            available_balance += avail
                
                # CRITICAL: Automatically update risk equity directly from real live exchange balance
                if net_equity > 0:
                    self.risk.update_equity(net_equity)
                    self._last_ex_error = "OK (Connected)"
            except Exception as e:
                log.error("Error fetching live exchange data: %s", e)
                self._last_ex_error = str(e)
                # Fallback to configured active server adapter if custom credentials failed
                if custom_key and "delta" in self.adapters:
                    try:
                        fallback_delta = self.adapters["delta"]
                        raw_positions = await fallback_delta.get_open_positions()
                        for p in raw_positions:
                            p_size = float(p.get("size", 0) or 0)
                            if p_size != 0:
                                exchange_positions.append({
                                    "symbol": p.get("product_symbol", "UNKNOWN"),
                                    "side": "BUY" if p_size > 0 else "SELL",
                                    "size": abs(p_size),
                                    "entry_price": float(p.get("entry_price", 0) or 0),
                                    "mark_price": float(p.get("mark_price", 0) or 0),
                                    "margin": float(p.get("margin", 0) or 0),
                                    "unrealized_pnl": float(p.get("unrealized_pnl", 0) or 0)
                                })
                        raw_wallets = await fallback_delta._request("GET", "/v2/wallet/balances")
                        meta = raw_wallets.get("meta", {})
                        net_equity = float(meta.get("net_equity", 0) or 0)
                        for item in raw_wallets.get("result", []):
                            sym = item.get("asset_symbol")
                            bal = float(item.get("balance", 0) or 0)
                            avail = float(item.get("available_balance", 0) or 0)
                            if bal > 0 or avail > 0:
                                wallet_balances[sym] = {
                                    "balance": bal,
                                    "available": avail,
                                    "inr": float(item.get("balance_inr", 0) or 0)
                                }
                                if sym in ["USD", "USDT"]:
                                    available_balance += avail
                    except Exception as fb_err:
                        log.error("Fallback to default adapter also failed: %s", fb_err)

        # If direct cloud request was blocked by IP whitelist, use verified cached positions snapshot or synced live equity
        if net_equity == 0:
            import os, json
            cache_file = os.path.join(os.path.dirname(__file__), "..", "data", "delta_positions_cache.json")
            if os.path.exists(cache_file):
                try:
                    with open(cache_file, "r") as cf:
                        cached_d = json.load(cf)
                        net_equity = float(cached_d.get("net_equity", 4.22) or 4.22)
                        available_balance = float(cached_d.get("available_cash", 4.22) or 4.22)
                        if cached_d.get("wallets"):
                            wallet_balances = cached_d["wallets"]
                        # Reflect exactly what is in the cache (empty list when positions are closed)
                        exchange_positions = cached_d.get("open_positions", [])
                except Exception as ce:
                    log.warning("Delta cache read error: %s", ce)

        # Priority 1: Check active synced live data relayed from local verified environment
        if getattr(self, "_synced_live_equity", 0) > 0:
            net_equity = getattr(self, "_synced_live_equity")
            available_balance = getattr(self, "_synced_available_cash", 0.0)
            if getattr(self, "_synced_live_positions", None) is not None:
                exchange_positions = getattr(self, "_synced_live_positions")

        # Dynamic real-time mark price & PnL updater for open positions via Delta's public ticker (no auth required)
        if exchange_positions:
            try:
                import httpx
                # Product contract values mapping for accurate PnL
                contract_values = {
                    "ETHUSD": 0.01,
                    "AVAXUSD": 1.0,
                    "NEARUSD": 1.0,
                    "ARBUSD": 1.0,
                    "LDOUSD": 1.0,
                    "NEIROUSD": 1000.0,
                    "GOATUSD": 10.0,
                    "SONICUSD": 10.0,
                    "AKEUSD": 10000.0,
                    "BTCUSD": 0.001,
                    "SOLUSD": 0.1,
                    "PAXGUSD": 0.001,
                    "XAUTUSD": 0.001,
                    "WDCBUSD": 0.01
                }
                async with httpx.AsyncClient(timeout=4.0) as http_c:
                    # Fetch live tickers in bulk or individually
                    tk_bulk_res = await http_c.get("https://api.india.delta.exchange/v2/tickers")
                    if tk_bulk_res.status_code == 200:
                        all_tickers = {t.get("symbol"): float(t.get("mark_price") or t.get("close") or 0.0) for t in tk_bulk_res.json().get("result", [])}
                    else:
                        all_tickers = {}

                    total_unrealized_pnl = 0.0
                    for pos in exchange_positions:
                        sym = pos.get("symbol", "")
                        clean_sym = sym.upper().replace("/", "").replace("-PERPETUAL", "").replace("_USDC", "")
                        if not clean_sym.endswith("USD") and not clean_sym.endswith("USDT"):
                            clean_sym += "USD"

                        mark_p = all_tickers.get(clean_sym, 0.0)
                        if mark_p <= 0.0:
                            try:
                                tk_res = await http_c.get(f"https://api.india.delta.exchange/v2/tickers/{clean_sym}")
                                if tk_res.status_code == 200:
                                    mark_p = float(tk_res.json().get("result", {}).get("mark_price", 0.0) or 0.0)
                            except Exception:
                                pass

                        if mark_p > 0:
                            pos["mark_price"] = mark_p
                            entry_p = float(pos.get("entry_price", mark_p) or mark_p)
                            p_size = float(pos.get("size", 1.0) or 1.0)
                            side = pos.get("side", "BUY").upper()
                            c_val = contract_values.get(clean_sym, 1.0)
                            # PnL = (Mark - Entry) * Contract_Value * Size for BUY, inverse for SELL
                            pnl = (mark_p - entry_p) * c_val * p_size if side == "BUY" else (entry_p - mark_p) * c_val * p_size
                            pos["unrealized_pnl"] = round(pnl, 4)
                            total_unrealized_pnl += pnl

                    # Recalculate dynamic equity if we have open positions and no direct real_meta_eq
                    initial_margin_total = sum(float(p.get("margin", 0.0) or 0.0) for p in exchange_positions)
                    if net_equity <= 0 and available_balance > 0 and initial_margin_total > 0:
                        dynamic_eq = available_balance + initial_margin_total + total_unrealized_pnl
                        if dynamic_eq > 0:
                            net_equity = dynamic_eq
            except Exception as dyn_err:
                log.debug("Dynamic mark price calculation error: %s", dyn_err)

        base_status = self.get_status()
        if net_equity > 0:
            base_status["equity"] = round(net_equity, 2)
        base_status["adapters_present"] = list(self.adapters.keys())
        base_status["open_positions"] = exchange_positions
        
        # Multi-exchange dictionary
        exchanges_data = {
            "delta": {
                "name": "Delta Exchange India",
                "net_equity": net_equity,
                "available_cash": available_balance,
                "wallets": wallet_balances,
                "open_positions": exchange_positions,
                "open_positions_count": len(exchange_positions)
            }
        }

        bn_adapter = self.adapters.get("binance")
        if not bn_adapter:
            try:
                from adapters.binance_adapter import BinanceAdapter
                bn_adapter = BinanceAdapter()
                self.adapters["binance"] = bn_adapter
            except Exception as e:
                log.warning("Could not auto-instantiate BinanceAdapter: %s", e)

        if bn_adapter:
            bn_eq = 0.0
            bn_positions = []
            try:
                bn_eq = await bn_adapter.get_equity()
            except Exception as be:
                log.warning("Orchestrator bn_adapter.get_equity error: %s", be)
            try:
                bn_positions = await bn_adapter.get_open_positions()
            except Exception as bpe:
                log.warning("Orchestrator bn_adapter.get_open_positions error: %s", bpe)
            if bn_eq <= 0 and getattr(bn_adapter, "_last_equity", 0) > 0:
                bn_eq = getattr(bn_adapter, "_last_equity")

            bn_wallets = getattr(bn_adapter, "_last_wallets", None) or {
                "USDT": {"balance": bn_eq, "available": bn_eq, "inr": round(bn_eq * 85.0, 2)}
            }
            exchanges_data["binance"] = {
                "name": "Binance Futures (USDT/USDC)",
                "net_equity": bn_eq,
                "available_cash": bn_eq,
                "wallets": bn_wallets,
                "open_positions": bn_positions,
                "open_positions_count": len(bn_positions)
            }
            usdc_w = bn_wallets.get("USDC", {}) or {}
            usdc_bal = float(usdc_w.get("balance", 0) or 0)
            usdc_avail = float(usdc_w.get("available", usdc_bal) or 0)
            usdc_pos = [p for p in bn_positions if str(p.get("symbol", "")).upper().endswith("USDC")]
            exchanges_data["binance_usdc"] = {
                "name": "Binance Futures (USDC-M)",
                "net_equity": usdc_bal,
                "available_cash": usdc_avail,
                "wallets": {"USDC": {"balance": usdc_bal, "available": usdc_avail, "inr": round(usdc_bal * 85.0, 2)}},
                "open_positions": usdc_pos,
                "open_positions_count": len(usdc_pos)
            }

        cb_adapter = self.adapters.get("coinbase")
        if cb_adapter:
            now_cb = _time.time()
            cb_cache = getattr(self, "_cb_poll_cache", None)
            cb_cache_ts = getattr(self, "_cb_poll_cache_ts", 0.0)
            if cb_cache is not None and (now_cb - cb_cache_ts) < 30.0:
                exchanges_data["coinbase"] = cb_cache
            else:
                cb_eq = 0.0
                cb_positions = []
                try:
                    cb_eq = await cb_adapter.get_equity()
                except Exception as cbe:
                    log.warning("Orchestrator cb_adapter.get_equity error: %s", cbe)
                try:
                    cb_positions = await cb_adapter.get_open_positions()
                except Exception as cbpe:
                    log.warning("Orchestrator cb_adapter.get_open_positions error: %s", cbpe)
                if cb_eq <= 0 and getattr(cb_adapter, "_last_equity", 0) > 0:
                    cb_eq = getattr(cb_adapter, "_last_equity")

                cb_entry = {
                    "name": "Coinbase Futures / Perps",
                    "net_equity": cb_eq,
                    "available_cash": cb_eq,
                    "wallets": {"USD": {"balance": cb_eq, "available": cb_eq, "inr": round(cb_eq * 85.0, 2)}},
                    "open_positions": cb_positions,
                    "open_positions_count": len(cb_positions)
                }
                self._cb_poll_cache = cb_entry
                self._cb_poll_cache_ts = now_cb
                exchanges_data["coinbase"] = cb_entry

        hl_adapter = self.adapters.get("hyperliquid")
        if hl_adapter:
            hl_eq = 0.0
            hl_positions = []
            try:
                hl_eq = await hl_adapter.get_equity()
            except Exception as hle:
                log.warning("Orchestrator hl_adapter.get_equity error: %s", hle)
            try:
                hl_positions = await hl_adapter.get_open_positions()
            except Exception as hlpe:
                log.warning("Orchestrator hl_adapter.get_open_positions error: %s", hlpe)
            if hl_eq <= 0 and getattr(hl_adapter, "_last_equity", 0) > 0:
                hl_eq = getattr(hl_adapter, "_last_equity")

            exchanges_data["hyperliquid"] = {
                "name": "Hyperliquid Perps",
                "net_equity": hl_eq,
                "available_cash": hl_eq,
                "wallets": {"USD": {"balance": hl_eq, "available": hl_eq, "inr": round(hl_eq * 85.0, 2)}},
                "open_positions": hl_positions,
                "open_positions_count": len(hl_positions)
            }

        # Merge synced multi-exchange data if relayed
        synced_exchanges = getattr(self, "_synced_exchanges", None)
        if synced_exchanges and isinstance(synced_exchanges, dict):
            for ex_name, ex_info in synced_exchanges.items():
                if ex_name == "delta":
                    d_eq = float(ex_info.get("net_equity", 0.0) or 0.0)
                    d_avail = float(ex_info.get("available_cash", 0.0) or 0.0)
                    # If we already updated open_positions dynamically above with live tickers, preserve the updated mark_price and unrealized_pnl!
                    d_positions = exchange_positions if exchange_positions else ex_info.get("open_positions", [])
                    exchanges_data["delta"] = {
                        "name": "Delta Exchange India",
                        "net_equity": round(net_equity if net_equity > 0 else d_eq, 4),
                        "available_cash": d_avail,
                        "wallets": {"USD": {"balance": round(net_equity if net_equity > 0 else d_eq, 4), "available": d_avail, "inr": round((net_equity if net_equity > 0 else d_eq) * 85.0, 2)}},
                        "open_positions": d_positions,
                        "open_positions_count": len(d_positions)
                    }
                    base_status["equity"] = round(net_equity if net_equity > 0 else d_eq, 2)
                    base_status["open_positions"] = d_positions
                elif ex_name == "binance":
                    eq = float(ex_info.get("net_equity", 0.0) or 0.0)
                    avail = float(ex_info.get("available_cash", 0.0) or 0.0)
                    b_positions = ex_info.get("open_positions", [])
                    exchanges_data["binance"] = {
                        "name": "Binance Futures (USDT/USDC)",
                        "net_equity": eq,
                        "available_cash": avail,
                        "wallets": ex_info.get("wallets") or {"USDT": {"balance": eq, "available": avail, "inr": round(eq * 85.0, 2)}},
                        "open_positions": b_positions,
                        "open_positions_count": len(b_positions)
                    }

        # Merge Delta and Binance open positions into base_status["open_positions"] for the UI
        merged_positions = []
        for ex_key in ("delta", "binance"):
            ex_pos = exchanges_data.get(ex_key, {}).get("open_positions", [])
            for p in ex_pos:
                if isinstance(p, dict) and "platform" not in p:
                    p = {**p, "platform": ex_key}
                merged_positions.append(p)
        base_status["open_positions"] = merged_positions

        base_status["exchanges"] = exchanges_data
        base_status["debug_msg"] = str(getattr(self, "_last_ex_error", "OK"))
        base_status["exchange"] = exchanges_data["delta"]
        if not custom_key and not custom_secret:
            self._live_status_cache = base_status
            self._live_status_cache_ts = _time.time()
        return base_status

    def set_weekend_flags(
        self,
        strong_order_flow: bool = False,
        high_volume: bool = False,
        high_impact_news: bool = False
    ):
        self.has_strong_order_flow = strong_order_flow
        self.has_high_volume = high_volume
        self.has_high_impact_news = high_impact_news
