from datetime import datetime
from zoneinfo import ZoneInfo
import logging

from .config import ScheduleConfig

log = logging.getLogger("Scheduler")


class TradingScheduler:
    """
    Controls when the system is allowed to open new trades.

    Rules:
    - Monday to Friday → Trading allowed
    - Saturday & Sunday → Only allowed if strong order flow / high volume
      or high-impact news is detected
    """

    def __init__(self, config: ScheduleConfig, timezone: str = "Asia/Kolkata"):
        self.config = config
        self.tz = ZoneInfo(timezone)

    def now(self) -> datetime:
        return datetime.now(self.tz)

    def is_weekday(self) -> bool:
        # Monday = 0 ... Sunday = 6
        return self.now().weekday() < 5

    def is_weekend(self) -> bool:
        return self.now().weekday() >= 5

    def can_trade_now(
        self,
        has_strong_order_flow: bool = False,
        has_high_volume: bool = False,
        has_high_impact_news: bool = False
    ) -> tuple[bool, str]:
        """
        Returns (allowed: bool, reason: str)
        Restricts new entries to the New York session (13:30-20:00 UTC / 19:00-01:30 IST)
        for peak liquidity.
        """
        now_ist = datetime.now(ZoneInfo("Asia/Kolkata"))
        if now_ist.weekday() >= 5:
            return False, "Paused – Weekend (Saturday & Sunday: no trading)"

        now_utc = datetime.now(ZoneInfo("UTC"))
        ny_minutes = now_utc.hour * 60 + now_utc.minute
        in_ny_session = (13 * 60 + 30) <= ny_minutes <= (20 * 60)

        if not in_ny_session:
            return False, "Paused – Waiting for New York session (13:30–20:00 UTC / 19:00–01:30 IST)"

        return True, "New York Session Active – High-liquidity trading window"

    def get_status(self) -> dict:
        now = self.now()
        return {
            "current_time": now.strftime("%Y-%m-%d %H:%M:%S %Z"),
            "weekday": now.strftime("%A"),
            "is_weekday": self.is_weekday(),
            "is_weekend": self.is_weekend(),
        }
