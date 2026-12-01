import json
import os
import threading
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

IST = timezone(timedelta(hours=5, minutes=30))

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
PNL_HISTORY_FILE = DATA_DIR / "daily_pnl_history.json"
JOURNAL_FILE = DATA_DIR / "admin_journal.json"

_lock = threading.Lock()


def _now_ist() -> datetime:
    return datetime.now(IST)


def _today_ist() -> str:
    return _now_ist().strftime("%Y-%m-%d")


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _save_json(path: Path, data: Any) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, path)


def record_daily_pnl_snapshot(
    exchange: str,
    live_equity: float,
    unrealized_pnl: float = 0.0,
    available_cash: float = 0.0,
) -> Dict[str, Any]:
    """
    Persist and return today's (IST) Daily PnL record for the given exchange.
    Uses live_equity - start_equity so both realized and unrealized PnL are tracked 24/7.
    """
    ex = (exchange or "binance").lower()
    today = _today_ist()
    now_str = _now_ist().strftime("%Y-%m-%d %H:%M:%S IST")

    with _lock:
        history: Dict[str, Dict[str, Any]] = _load_json(PNL_HISTORY_FILE, {})
        day_bucket = history.setdefault(today, {})
        rec = day_bucket.get(ex)

        if rec is None:
            start_eq = live_equity if live_equity > 0 else 0.0
            rec = {
                "date": today,
                "exchange": ex,
                "start_equity": round(start_eq, 4),
                "current_equity": round(live_equity, 4),
                "high_equity": round(live_equity, 4),
                "low_equity": round(live_equity, 4),
                "available_cash": round(available_cash, 4),
                "unrealized_pnl": round(unrealized_pnl, 4),
                "realized_pnl": 0.0,
                "daily_pnl": 0.0,
                "daily_pnl_pct": 0.0,
                "created_at": now_str,
                "updated_at": now_str,
            }
        else:
            start_eq = float(rec.get("start_equity", 0.0) or 0.0)
            if start_eq <= 0 and live_equity > 0:
                start_eq = live_equity
                rec["start_equity"] = round(start_eq, 4)

            if live_equity > 0:
                rec["current_equity"] = round(live_equity, 4)
                rec["high_equity"] = round(max(float(rec.get("high_equity", live_equity)), live_equity), 4)
                prev_low = float(rec.get("low_equity", live_equity) or live_equity)
                rec["low_equity"] = round(min(prev_low, live_equity) if prev_low > 0 else live_equity, 4)

            rec["available_cash"] = round(available_cash, 4)
            rec["unrealized_pnl"] = round(unrealized_pnl, 4)

            if start_eq > 0 and live_equity > 0:
                daily_pnl = live_equity - start_eq
                daily_pnl_pct = (daily_pnl / start_eq) * 100.0
            else:
                daily_pnl = unrealized_pnl
                daily_pnl_pct = 0.0

            rec["daily_pnl"] = round(daily_pnl, 4)
            rec["daily_pnl_pct"] = round(daily_pnl_pct, 2)
            rec["realized_pnl"] = round(daily_pnl - unrealized_pnl, 4)
            rec["updated_at"] = now_str

        day_bucket[ex] = rec
        _save_json(PNL_HISTORY_FILE, history)
        return rec


def get_today_daily_pnl(exchange: str = "binance") -> Optional[Dict[str, Any]]:
    ex = (exchange or "binance").lower()
    today = _today_ist()
    with _lock:
        history = _load_json(PNL_HISTORY_FILE, {})
        return history.get(today, {}).get(ex)


def get_all_daily_pnl_history(exchange: Optional[str] = None) -> List[Dict[str, Any]]:
    ex_filter = exchange.lower() if exchange else None
    with _lock:
        history = _load_json(PNL_HISTORY_FILE, {})
    rows: List[Dict[str, Any]] = []
    for date_key in sorted(history.keys(), reverse=True):
        day_bucket = history[date_key]
        for ex_key, rec in day_bucket.items():
            if ex_filter and ex_key != ex_filter:
                continue
            rows.append(rec)
    return rows


def list_journal_entries() -> List[Dict[str, Any]]:
    with _lock:
        entries = _load_json(JOURNAL_FILE, [])
    return sorted(entries, key=lambda x: x.get("created_at", ""), reverse=True)


def create_journal_entry(
    date: str,
    exchange: str,
    title: str,
    notes: str,
    tags: str = "",
    daily_pnl: Optional[float] = None,
    daily_pnl_pct: Optional[float] = None,
) -> Dict[str, Any]:
    now_str = _now_ist().strftime("%Y-%m-%d %H:%M:%S IST")
    ex = (exchange or "binance").lower()

    # Auto-attach stored PnL if not explicitly provided
    if daily_pnl is None or daily_pnl_pct is None:
        with _lock:
            history = _load_json(PNL_HISTORY_FILE, {})
            rec = history.get(date, {}).get(ex)
            if rec:
                if daily_pnl is None:
                    daily_pnl = rec.get("daily_pnl", 0.0)
                if daily_pnl_pct is None:
                    daily_pnl_pct = rec.get("daily_pnl_pct", 0.0)

    entry = {
        "id": str(uuid.uuid4())[:8],
        "date": date or _today_ist(),
        "exchange": ex,
        "daily_pnl": round(float(daily_pnl or 0.0), 4),
        "daily_pnl_pct": round(float(daily_pnl_pct or 0.0), 2),
        "title": (title or "").strip(),
        "notes": (notes or "").strip(),
        "tags": (tags or "").strip(),
        "created_at": now_str,
    }

    with _lock:
        entries = _load_json(JOURNAL_FILE, [])
        entries.append(entry)
        _save_json(JOURNAL_FILE, entries)

    return entry


def delete_journal_entry(entry_id: str) -> bool:
    with _lock:
        entries = _load_json(JOURNAL_FILE, [])
        new_entries = [e for e in entries if e.get("id") != entry_id]
        if len(new_entries) == len(entries):
            return False
        _save_json(JOURNAL_FILE, new_entries)
        return True
