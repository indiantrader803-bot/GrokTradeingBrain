import os
import json
import logging
from typing import Dict, Any, Optional
import httpx
from dotenv import load_dotenv

load_dotenv()

log = logging.getLogger("GroqAnalystAgent")


class GroqAnalystAI:
    """
    Groq Ultra-Fast AI Reasoning Agent for Grok Bot
    ===============================================
    Uses high-speed LLM inference (e.g. openai/gpt-oss-120b or qwen/qwen3.8-27b)
    to perform multi-factor qualitative validation of survivor trade setups:
      - Evaluates Volume vs Price momentum divergence
      - Detects liquidity traps, blow-off tops, and exhaustion wicks
      - Validates Risk:Reward suitability for small capital compounding
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        base_url: Optional[str] = None
    ):
        self.api_key = api_key or os.getenv("GROQ_API_KEY", "").strip()
        self.model = model or os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()
        self.base_url = (base_url or os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1")).strip().rstrip("/")
        self.free_fallback_models = [
            "openai/gpt-oss-20b",
            "qwen/qwen3.8-27b",
        ]
        self.client = httpx.AsyncClient(timeout=10.0)

    async def evaluate_trade_candidate(
        self,
        symbol: str,
        price: float,
        direction: str,
        stop_loss: float,
        take_profit: float,
        vwap: float,
        structure: str,
        change_24h: float,
        volume_usd: float,
        account_equity: float = 1.60
    ) -> Dict[str, Any]:
        """
        Sends trade context to Groq AI for second-layer risk & consensus verification.
        """
        if not self.api_key:
            return {"approved": True, "ai_confidence": 0.85, "reasoning": "AI validation bypassed (no key)"}

        prompt = (
            f"You are the Grok Bot Institutional Risk & Consensus AI. "
            f"Evaluate this proposed trade for execution:\n"
            f"- Symbol: {symbol}\n"
            f"- Proposed Direction: {direction}\n"
            f"- Entry Price: {price}\n"
            f"- Stop Loss (-6%): {stop_loss}\n"
            f"- Take Profit (+12%): {take_profit}\n"
            f"- 24h Change: {change_24h:+.2f}%\n"
            f"- 24h Volume USD: ${volume_usd:,.0f}\n"
            f"- Current VWAP: {vwap}\n"
            f"- Market Structure: {structure}\n\n"
            f"Criteria:\n"
            f"1. Is the trade entering in the direction of market momentum?\n"
            f"2. Does the volume support the move without extreme anomaly?\n"
            f"3. Note: Capital sizing and margin are handled separately by the risk engine, so evaluate purely based on technical setup quality.\n\n"
            f"Respond STRICTLY in JSON format with exact keys:\n"
            f'{{"approved": true/false, "ai_confidence": 0.0 to 1.0, "decision": "BUY"|"SELL"|"WAIT", "reasoning": "1 short sentence"}}'
        )

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
        }

        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": "You are a professional quant trader and risk manager. Respond strictly in valid JSON."},
                {"role": "user", "content": prompt}
            ],
            "temperature": 0.1,
            "response_format": {"type": "json_object"}
        }

        nim_endpoints = []
        nim_nemotron = os.getenv("NVIDIA_NIM_NEMOTRON_KEY", "").strip()
        nim_glm = os.getenv("NVIDIA_NIM_GLM_KEY", "").strip()
        if nim_nemotron:
            nim_endpoints.append(("https://integrate.api.nvidia.com/v1", nim_nemotron, "nvidia/nemotron-3.5-lightning-30b-a3b"))
        if nim_glm:
            nim_endpoints.append(("https://integrate.api.nvidia.com/v1", nim_glm, "z-ai/glm-5.3"))

        groq_endpoints = []
        if self.api_key:
            for m in [self.model] + [fm for fm in self.free_fallback_models if fm != self.model]:
                groq_endpoints.append((self.base_url, self.api_key, m))

        freellm_url = os.getenv("FREELLMAPI_URL", "http://172.17.0.1:3001/v1").strip().rstrip("/")
        freellm_endpoints = [(freellm_url, "freellmapi", "auto")] if freellm_url else []

        endpoints_to_try = nim_endpoints + groq_endpoints + freellm_endpoints

        for idx, (ep_url, ep_key, candidate_model) in enumerate(endpoints_to_try):
            try:
                ep_headers = {
                    "Authorization": f"Bearer {ep_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
                }
                ep_body = {
                    "model": candidate_model,
                    "messages": body["messages"],
                    "temperature": 0.1,
                }
                if "groq.com" in ep_url:
                    ep_body["response_format"] = {"type": "json_object"}
                res = await self.client.post(
                    f"{ep_url}/chat/completions",
                    headers=ep_headers,
                    json=ep_body
                )
                if res.status_code == 200:
                    data = res.json()
                    content = data["choices"][0]["message"]["content"]
                    # Strip markdown code fences if a non-JSON-mode model wraps output
                    clean = content.strip()
                    if clean.startswith("```"):
                        clean = clean.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
                    parsed = json.loads(clean)
                    conf = float(parsed.get("ai_confidence", 0) or 0)
                    dec = str(parsed.get("decision", "WAIT")).upper()
                    if conf < 0.72 or dec == "WAIT":
                        parsed["approved"] = False
                    log.info("AI Evaluation [%s] (%s): %s (Score: %.2f, Approved: %s) -> %s", symbol, candidate_model, dec, conf, parsed.get("approved"), parsed.get("reasoning"))
                    return parsed
                log.warning("Model %s returned HTTP %s; switching to next model...", candidate_model, res.status_code)
            except Exception as ep_err:
                log.warning("Model %s connection/eval error for %s: %s", candidate_model, symbol, ep_err)
                continue

        # Fallback: if all AI endpoints are rate-limited/unreachable, allow strong technical signals (>= 0.72)
        if score >= 0.72:
            log.info("AI endpoints unavailable for %s; approving strong technical setup (score=%.2f)", symbol, score)
            return {"approved": True, "ai_confidence": score, "decision": "BUY" if rsi < 60 else "SELL", "reasoning": f"Technical fallback (score={score:.2f})"}
        return {"approved": False, "ai_confidence": 0.0, "decision": "WAIT", "reasoning": "AI unavailable and technical score < 0.72"}
