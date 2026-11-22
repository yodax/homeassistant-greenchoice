"""Daily recorder statistics of the ACTUAL billed costs (Day interval).

The hourly statistics (``hourly_statistics.py``) are estimates; the Day
interval carries the billing-grade quantities and costs the Greenchoice app
shows (incl. VAT + energy tax), back to the start of the agreement. These
series are separate statistic ids (``..._daily``) and never touch the hourly
ones.

One row per supplier-local day, at that day's local midnight (the instant the
API reports in ``consumedOn``), cumulative ``sum``. Days without data are
skipped (never written as 0); the running sum carries over them.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME, CURRENCY_EURO, UnitOfEnergy, UnitOfVolume
from homeassistant.util import slugify

from custom_components.greenchoice.ha_external_statistics.external_statistic import (
    ExternalStatistic,
)
from custom_components.greenchoice.ha_external_statistics.recorder import (
    async_inject_day,
)

from .const import DOMAIN
from .costs import gas_product, month_starts, period_day
from .hourly_statistics import _as_utc_start
from .model import ConsumptionPeriod

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .api import GreenchoiceApi

_LOGGER = logging.getLogger(__name__)

# Incremental runs re-import this many days back from today each cycle.
RECENT_DAYS = 7

# Be polite to the API during a full backfill (~80 sequential month calls).
MONTH_CALL_DELAY = 0.25

_ELECTRICITY_TYPES = ("Electricity", "WindVanger")


@dataclass(frozen=True)
class DailyStat:
    """A statistic plus the predicate deciding which periods carry its value."""

    stat: ExternalStatistic[ConsumptionPeriod]
    has_value: Callable[[ConsumptionPeriod], bool]


def _electricity_products(period: ConsumptionPeriod):
    return [
        p
        for p in period.products
        if p.type in _ELECTRICITY_TYPES and p.totals.total_cost is not None
    ]


def make_daily_statistics(entry: ConfigEntry, config_name: str) -> list[DailyStat]:
    """The daily statistics for one config entry.

    Gas: total, variable (consumption) and fixed cost plus m3. Electricity:
    net cost (Electricity + WindVanger totals, i.e. after feed-in
    compensation) and kWh. Only periods where the product has a cost produce
    a row.
    """

    def _stat(suffix, name_suffix, unit, unit_class, value_fn, has_value):
        return DailyStat(
            ExternalStatistic(
                statistic_id=f"{DOMAIN}:{slugify(config_name)}_{suffix}",
                name=f"{entry.title} {name_suffix}",
                source=DOMAIN,
                unit_of_measurement=unit,
                unit_class=unit_class,
                period_start_fn=lambda item, _d: _as_utc_start(item.consumed_on),
                value_fn=value_fn,
            ),
            has_value,
        )

    def gas(field):
        def value(item):
            # Only called for items has_gas() accepted.
            product = gas_product(item)
            assert product is not None
            return float(getattr(product.totals, field) or 0.0)

        return value

    def has_gas(item):
        return gas_product(item) is not None

    def has_electricity(item):
        return bool(_electricity_products(item))

    return [
        _stat(
            "gas_cost_daily",
            "Gas cost (daily, actual)",
            CURRENCY_EURO,
            None,
            gas("total_cost"),
            has_gas,
        ),
        _stat(
            "gas_variable_cost_daily",
            "Gas variable cost (daily, actual)",
            CURRENCY_EURO,
            None,
            gas("consumption_cost"),
            has_gas,
        ),
        _stat(
            "gas_fixed_cost_daily",
            "Gas fixed cost (daily, actual)",
            CURRENCY_EURO,
            None,
            gas("fixed_cost"),
            has_gas,
        ),
        _stat(
            "gas_consumption_daily",
            "Gas consumption (daily, actual)",
            UnitOfVolume.CUBIC_METERS,
            "volume",
            gas("consumption_quantity"),
            has_gas,
        ),
        _stat(
            "electricity_cost_daily",
            "Electricity net cost (daily, actual)",
            CURRENCY_EURO,
            None,
            lambda item: float(
                sum(p.totals.total_cost for p in _electricity_products(item))
            ),
            has_electricity,
        ),
        _stat(
            "electricity_consumption_daily",
            "Electricity consumption (daily, actual)",
            UnitOfEnergy.KILO_WATT_HOUR,
            "energy",
            lambda item: float(
                (item.electricity.totals.consumption_quantity or 0.0)
                if item.electricity
                else 0.0
            ),
            lambda item: (
                item.electricity is not None
                and item.electricity.totals.total_cost is not None
            ),
        ),
    ]


class DailyStatisticsMixin:
    """Coordinator mixin: backfill + incremental import of the daily statistics.

    Needs ``self.api`` (GreenchoiceApi), ``self.hass``, ``self.config_entry``
    and ``self._today()`` (StatisticsLoopMixin). Call inside ``async with
    self.api:``.
    """

    if TYPE_CHECKING:
        api: GreenchoiceApi
        hass: HomeAssistant
        config_entry: ConfigEntry

        @staticmethod
        def _today() -> date: ...

    async def _async_import_daily_months(self, start: date, *, refresh: bool) -> int:
        """Import every Day row from ``start`` through the latest data.

        One API call per calendar month, oldest first, with the running sum
        chained in memory between months (seeded once from the recorder before
        the first row written). Idempotent: rows are keyed by start time, so a
        re-run overwrites them with identical sums.

        Aborts on the first failing month: continuing would write later rows
        with a sum that lacks the missing month, a hole only a rerun fixes.
        Returns the number of rows written for the first statistic.
        """
        config_name = (
            self.config_entry.data.get(CONF_NAME) or self.config_entry.title
        ) or DOMAIN
        stats = make_daily_statistics(self.config_entry, config_name)
        seeds: dict[str, float] | None = None
        rows = 0
        months = month_starts(start, self._today())
        for index, month in enumerate(months):
            if index and refresh:
                await asyncio.sleep(MONTH_CALL_DELAY)
            periods = [
                p
                for p in await self.api.get_day_periods(month, refresh=refresh)
                if period_day(p) >= start
            ]
            if not periods:
                continue
            entries = [
                (daily.stat, [p for p in periods if daily.has_value(p)])
                for daily in stats
            ]
            entries = [(stat, items) for stat, items in entries if items]
            if not entries:
                continue
            first_start = min(_as_utc_start(p.consumed_on) for p in periods)
            seeds = {
                **(seeds or {}),
                **await async_inject_day(
                    self.hass,
                    entries,
                    period_day(periods[0]),
                    first_start,
                    seeds,
                ),
            }
            rows += len(entries[0][1])
        return rows

    async def async_run_daily_statistics_update(self) -> None:
        """Incremental: re-import the last ``RECENT_DAYS`` days."""
        start = self._today() - timedelta(days=RECENT_DAYS)
        await self._async_import_daily_months(start, refresh=False)

    async def async_reimport_daily_statistics(self, start_date: date) -> None:
        """Full (re)import from ``start_date``; bypasses the API cache."""
        _LOGGER.info(
            "Reimporting daily statistics from %s (%d month calls).",
            start_date,
            len(month_starts(start_date, self._today())),
        )
        rows = await self._async_import_daily_months(start_date, refresh=True)
        _LOGGER.info("Daily statistics reimport complete (%d day rows).", rows)

    async def async_force_reimport_daily(self, start_date: date) -> None:
        async with self.api:
            await self.async_reimport_daily_statistics(start_date)
