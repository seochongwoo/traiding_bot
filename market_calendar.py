"""
KRX 거래일과 개장/폐장 시각을 거래소 달력(exchange_calendars)으로 확인합니다.

야후 시세는 약 20분 늦게 들어오므로 '당일 봉이 있는지'로는 개장 직후 휴장 여부를 알 수 없습니다.
달력은 연말 휴장(12/31)과 새해 첫 거래일 10시 개장도 알고 있습니다.
"""
from datetime import date, datetime, timedelta
from functools import lru_cache
from typing import NamedTuple, Optional

import config as C
from strategy import KST


class KrxDay(NamedTuple):
    is_trading_day: bool
    open_dt: Optional[datetime]
    close_dt: Optional[datetime]
    from_calendar: bool  # False면 달력을 못 써서 '평일 09:00~15:30'으로 가정한 값


@lru_cache(maxsize=1)
def _load_calendar():
    import exchange_calendars as xc
    return xc.get_calendar("XKRX")


def _weekday_guess(day: date) -> KrxDay:
    if day.weekday() >= 5:
        return KrxDay(False, None, None, False)
    open_dt = datetime(day.year, day.month, day.day, *C.MARKET_OPEN_HHMM, tzinfo=KST)
    close_dt = datetime(day.year, day.month, day.day, *C.MARKET_CLOSE_HHMM, tzinfo=KST)
    return KrxDay(True, open_dt, close_dt, False)


@lru_cache(maxsize=64)
def get_krx_day(day: date) -> KrxDay:
    """해당 날짜의 거래일 여부와 개장/폐장 시각(KST)을 반환합니다."""
    try:
        cal = _load_calendar()
        key = day.isoformat()
        if not cal.is_session(key):
            return KrxDay(False, None, None, True)
        return KrxDay(
            True,
            cal.session_open(key).to_pydatetime().astimezone(KST),
            cal.session_close(key).to_pydatetime().astimezone(KST),
            True,
        )
    except Exception as e:
        print(f"Warning: KRX calendar lookup failed for {day}: {e}. Falling back to weekday hours.")
        return _weekday_guess(day)


def in_entry_session(now: datetime, day: KrxDay) -> bool:
    """개장부터 폐장 10분 전까지(보통 09:00~15:20) True."""
    if not day.is_trading_day:
        return False
    return day.open_dt <= now <= day.close_dt - timedelta(minutes=C.ENTRY_CUTOFF_BEFORE_CLOSE_MIN)


def is_unlisted_closure(now: datetime, day: KrxDay, has_today_bar: bool) -> bool:
    """
    달력에는 거래일인데 개장 후 한참 지나도 당일 시세가 없으면 True.
    달력에 아직 반영되지 않은 임시 휴장이나 시세 장애로 보고 매매를 멈춥니다.
    """
    if has_today_bar or not day.is_trading_day:
        return False
    return now >= day.open_dt + timedelta(minutes=C.NO_DATA_CLOSURE_MIN)
