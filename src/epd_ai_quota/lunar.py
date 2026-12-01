"""Pure Python 1900-2100 Chinese solar-to-lunar date converter."""

from __future__ import annotations

from datetime import date

# Bit layout per year (1900..2100, 201 entries):
# - Bits 0..3: leap month index (1..12, or 0 if no leap month)
# - Bit 16 (0x10000): leap month length (1 = 30 days, 0 = 29 days)
# - Bits 4..15: month m (1..12) has 30 days if (info & (0x10000 >> m)) != 0 else 29 days
_LUNAR_INFO: tuple[int, ...] = (
    0x04BD8, 0x04AE0, 0x0A570, 0x054D5, 0x0D260, 0x0D950, 0x16554, 0x056A0, 0x09AD0, 0x055D2,  # 1900-1909
    0x04AE0, 0x0A5B6, 0x0A4D0, 0x0D250, 0x1D255, 0x0B540, 0x0D6A0, 0x0ADA2, 0x095B0, 0x14977,  # 1910-1919
    0x04970, 0x0A4B0, 0x0B4B5, 0x06A50, 0x06D40, 0x1AB54, 0x02B60, 0x09570, 0x052F2, 0x04970,  # 1920-1929
    0x06566, 0x0D4A0, 0x0EA50, 0x06E95, 0x05AD0, 0x02B60, 0x186E3, 0x092E0, 0x1C8D7, 0x0C950,  # 1930-1939
    0x0D4A0, 0x1D8A6, 0x0B550, 0x056A0, 0x1A5B4, 0x025D0, 0x092D0, 0x0D2B2, 0x0A950, 0x0B557,  # 1940-1949
    0x06CA0, 0x0B550, 0x15355, 0x04DA0, 0x0A5B0, 0x14573, 0x052B0, 0x0A9A8, 0x0E950, 0x06AA0,  # 1950-1959
    0x0AEA6, 0x0AB50, 0x04B60, 0x0AAE4, 0x0A570, 0x05260, 0x0F263, 0x0D950, 0x05B57, 0x056A0,  # 1960-1969
    0x096D0, 0x04DD5, 0x04AD0, 0x0A4D0, 0x0D4D4, 0x0D250, 0x0D558, 0x0B540, 0x0B6A0, 0x195A6,  # 1970-1979
    0x095B0, 0x049B0, 0x0A974, 0x0A4B0, 0x0B27A, 0x06A50, 0x06D40, 0x0AF46, 0x0AB60, 0x09570,  # 1980-1989
    0x04AF5, 0x04970, 0x064B0, 0x074A3, 0x0EA50, 0x06B58, 0x055C0, 0x0AB60, 0x096D5, 0x092E0,  # 1990-1999
    0x0C960, 0x0D954, 0x0D4A0, 0x0DA50, 0x07552, 0x056A0, 0x0ABB7, 0x025D0, 0x092D0, 0x0CAB5,  # 2000-2009
    0x0A950, 0x0B4A0, 0x0BAA4, 0x0AD50, 0x055D9, 0x04BA0, 0x0A5B0, 0x15176, 0x052B0, 0x0A930,  # 2010-2019
    0x07954, 0x06AA0, 0x0AD50, 0x05B52, 0x04B60, 0x0A6E6, 0x0A4E0, 0x0D260, 0x0EA65, 0x0D530,  # 2020-2029
    0x05AA0, 0x076A3, 0x096D0, 0x04AFB, 0x04AD0, 0x0A4D0, 0x1D0B6, 0x0D250, 0x0D520, 0x0DD45,  # 2030-2039
    0x0B5A0, 0x056D0, 0x055B2, 0x049B0, 0x0A577, 0x0A4B0, 0x0AA50, 0x1B255, 0x06D20, 0x0ADA0,  # 2040-2049
    0x14B63, 0x09370, 0x049F8, 0x04970, 0x064B0, 0x168A6, 0x0EA50, 0x06B20, 0x1A6C4, 0x0AAE0,  # 2050-2059
    0x0A2E0, 0x0D2E3, 0x0C960, 0x0D557, 0x0D4A0, 0x0DA50, 0x05D55, 0x056A0, 0x0A6D0, 0x055D4,  # 2060-2069
    0x052D0, 0x0A9B8, 0x0A950, 0x0B4A0, 0x0B6A6, 0x0AD50, 0x055A0, 0x0ABA4, 0x0A5B0, 0x052B0,  # 2070-2079
    0x0B273, 0x06930, 0x07337, 0x06AA0, 0x0AD50, 0x14B55, 0x04B60, 0x0A570, 0x054E4, 0x0D160,  # 2080-2089
    0x0E968, 0x0D520, 0x0DAA0, 0x16AA6, 0x056D0, 0x04AE0, 0x0A9D4, 0x0A2D0, 0x0D150, 0x0F252,  # 2090-2099
    0x0D520,  # 2100
)

_LUNAR_BASE_DATE = date(1900, 1, 31)

_MONTH_NAMES: tuple[str, ...] = (
    "",
    "正月",
    "二月",
    "三月",
    "四月",
    "五月",
    "六月",
    "七月",
    "八月",
    "九月",
    "十月",
    "冬月",
    "腊月",
)

_DAY_NAMES: tuple[str, ...] = (
    "",
    "初一", "初二", "初三", "初四", "初五", "初六", "初七", "初八", "初九", "初十",
    "十一", "十二", "十三", "十四", "十五", "十六", "十七", "十八", "十九", "二十",
    "廿一", "廿二", "廿三", "廿四", "廿五", "廿六", "廿七", "廿八", "廿九", "三十",
)


def _leap_month(year: int) -> int:
    return _LUNAR_INFO[year - 1900] & 0xF


def _leap_days(year: int) -> int:
    if _leap_month(year) == 0:
        return 0
    return 30 if (_LUNAR_INFO[year - 1900] & 0x10000) else 29


def _month_days(year: int, month: int) -> int:
    return 30 if (_LUNAR_INFO[year - 1900] & (0x10000 >> month)) else 29


def _year_days(year: int) -> int:
    total = 348
    info = _LUNAR_INFO[year - 1900]
    bit = 0x8000
    while bit > 0x8:
        if info & bit:
            total += 1
        bit >>= 1
    return total + _leap_days(year)


def solar_to_lunar_parts(solar_date: date) -> tuple[int, int, int, bool]:
    """Convert a Gregorian date (1900-01-31..2100-12-31) to (lunar_year, month, day, is_leap)."""
    offset = (solar_date - _LUNAR_BASE_DATE).days
    if offset < 0:
        raise ValueError(f"Date {solar_date} is before 1900-01-31")

    lunar_year = 1900
    while lunar_year <= 2100:
        days_in_year = _year_days(lunar_year)
        if offset < days_in_year:
            break
        offset -= days_in_year
        lunar_year += 1

    if lunar_year > 2100:
        raise ValueError(f"Date {solar_date} is out of supported range (1900-2100)")

    leap = _leap_month(lunar_year)
    is_leap = False
    lunar_month = 1

    months_in_year: list[tuple[int, bool, int]] = []
    for month in range(1, 13):
        months_in_year.append((month, False, _month_days(lunar_year, month)))
        if leap == month:
            months_in_year.append((month, True, _leap_days(lunar_year)))

    for month, leap_flag, days_in_month in months_in_year:
        if offset < days_in_month:
            lunar_month = month
            is_leap = leap_flag
            break
        offset -= days_in_month

    lunar_day = offset + 1
    return lunar_year, lunar_month, lunar_day, is_leap


def format_lunar_date(solar_date: date) -> str:
    """Return Chinese lunar month + day string (e.g. '十月廿三') for a Gregorian date."""
    _, month, day, is_leap = solar_to_lunar_parts(solar_date)
    prefix = "闰" if is_leap else ""
    month_str = _MONTH_NAMES[month] if 1 <= month < len(_MONTH_NAMES) else f"{month}月"
    day_str = _DAY_NAMES[day] if 1 <= day < len(_DAY_NAMES) else str(day)
    return f"{prefix}{month_str}{day_str}"
