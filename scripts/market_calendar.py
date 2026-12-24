"""台股交易日推算（離線、決定性）。

過去的交易日以 FMTQIK 實際資料為準（update_dashboard.fetch_recent_trading_days）；
這裡只用來推算**未來**：距離處置期滿還有幾個交易日、哪一天恢復交易。

CLOSED 是證交所公布的平日休市日。以 2026-08-10 新制後的 270 段處置期驗證過：
每段恰為 5 或 7 個交易日，例外只有跨過 2026-10-23 颱風臨時休市的 15 段。
臨時休市無法事先得知；發生後把日期補進 CLOSED 即可。
每年底需補次年日期——接近涵蓋終點時更新流程會印出警告。
"""
from datetime import date, timedelta

COVERAGE_END = date(2027, 12, 31)

CLOSED = frozenset(date.fromisoformat(d) for d in (
    "2026-09-25", "2026-09-28", "2026-10-09", "2026-10-23", "2026-10-26", "2026-12-25",
    "2027-01-01", "2027-02-02", "2027-02-03", "2027-02-04", "2027-02-05", "2027-02-08",
    "2027-02-09", "2027-02-10", "2027-03-01", "2027-04-05", "2027-04-06", "2027-04-30",
    "2027-06-09", "2027-09-15", "2027-09-28", "2027-10-11", "2027-10-25", "2027-12-24",
    "2027-12-31",
))


def is_session(d):
    """平日且非已知休市日。超出 COVERAGE_END 時只能跳過週末。"""
    return d.weekday() < 5 and d not in CLOSED


def next_session(d):
    """d 之後（不含 d）的第一個交易日。"""
    d += timedelta(days=1)
    while not is_session(d):
        d += timedelta(days=1)
    return d


def sessions_left(today, end):
    """today 之後到 end（含）還有幾個交易日；end 不晚於 today 時為 0。"""
    n, d = 0, today + timedelta(days=1)
    while d <= end:
        n += is_session(d)
        d += timedelta(days=1)
    return n


def needs_extension(today, margin_days=45):
    """日曆是否快用完，需要人工補次年休市日。"""
    return today + timedelta(days=margin_days) > COVERAGE_END
