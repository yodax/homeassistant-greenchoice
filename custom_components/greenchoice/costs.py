"""Pure helpers for the actual-cost (Day/Month interval) data.

Everything here is side-effect free so the window-clamp, empty-period and
contract-year rules can be unit-tested without Home Assistant.

Data rules (verified against live responses):

* The API clamps the window to the calendar unit containing ``start`` (Day ->
  that month, Month -> that year) and pads it with empty periods
  (``products: []``, ``totalCost: null``). An empty period means "no data
  yet", never "zero cost".
* Day/Month quantities and costs are billing-grade; hourly ones are not.
"""

from __future__ import annotations

import calendar
from datetime import date, datetime, time

from homeassistant.util import dt as dt_util

from .model import ConsumptionPeriod, ConsumptionProduct, CostSummary

# Contract years run 21 Aug -> 21 Aug. The month comes from the account's
# ``billingMonth`` when available; the day is not exposed by the API.
DEFAULT_CONTRACT_YEAR_MONTH = 8
DEFAULT_CONTRACT_YEAR_DAY = 21

# Earliest month the Day/Month endpoints have data for this agreement.
EARLIEST_DATA_DAY = date(2019, 9, 1)


def period_day(period: ConsumptionPeriod) -> date:
    """The calendar day (supplier-local, as the API reports it) of a period."""
    return period.consumed_on.date()


def month_start(day: date) -> date:
    return day.replace(day=1)


def next_month(day: date) -> date:
    return date(day.year + (day.month == 12), day.month % 12 + 1, 1)


def month_starts(start: date, end: date) -> list[date]:
    """First-of-month dates covering ``start`` .. ``end`` inclusive."""
    months = []
    current = month_start(start)
    while current <= end:
        months.append(current)
        current = next_month(current)
    return months


def usable_day_periods(
    periods: list[ConsumptionPeriod], month: date
) -> list[ConsumptionPeriod]:
    """Day periods that carry data and fall inside ``month``, oldest first.

    Drops the empty padding and anything outside the calendar month the
    request was for (a clamped window may be padded either side).
    """
    inside = [
        p
        for p in periods
        if p.has_data and month_start(period_day(p)) == month_start(month)
    ]
    return sorted(inside, key=lambda p: p.consumed_on)


def gas_product(period: ConsumptionPeriod) -> ConsumptionProduct | None:
    """The period's gas product, only if it actually has a cost."""
    gas = period.gas
    if gas is not None and gas.totals.total_cost is not None:
        return gas
    return None


def contract_year_start(
    today: date, month: int | None = None, day: int | None = None
) -> date:
    """The most recent contract-year start on or before ``today``."""
    month = month or DEFAULT_CONTRACT_YEAR_MONTH
    day = day or DEFAULT_CONTRACT_YEAR_DAY

    def _on(year: int) -> date:
        return date(year, month, min(day, calendar.monthrange(year, month)[1]))

    candidate = _on(today.year)
    return candidate if candidate <= today else _on(today.year - 1)


def local_midnight(day: date) -> datetime:
    return datetime.combine(day, time.min).replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)


def summarise_gas(
    periods: list[ConsumptionPeriod], *, since: date | None = None
) -> CostSummary | None:
    """Sum the gas costs of ``periods`` on or after ``since``.

    Returns ``None`` when no period has gas data — an empty span is unknown,
    not zero.
    """
    total = consumption = fixed = m3 = 0.0
    last: date | None = None
    for period in periods:
        day = period_day(period)
        if since is not None and day < since:
            continue
        gas = gas_product(period)
        if gas is None:
            continue
        totals = gas.totals
        total += totals.total_cost or 0.0
        consumption += totals.consumption_cost or 0.0
        fixed += totals.fixed_cost or 0.0
        m3 += totals.consumption_quantity or 0.0
        if last is None or day > last:
            last = day
    if last is None:
        return None
    return CostSummary(
        value=round(total, 5),
        consumption_cost=round(consumption, 5),
        fixed_cost=round(fixed, 5),
        m3=round(m3, 3),
        last_data_day=last,
        reset_at=local_midnight(since) if since else None,
    )
