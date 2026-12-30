import logging
import time
from datetime import date, datetime, timedelta
from typing import TypeVar
from zoneinfo import ZoneInfo

import aiohttp
from pydantic import BaseModel, ValidationError

from .auth import Auth
from .costs import (
    contract_year_start,
    month_start,
    month_starts,
    next_month,
    period_day,
    summarise_gas,
    usable_day_periods,
)
from .model import (
    Account,
    ConsumptionPeriod,
    Consumptions,
    EndedSupply,
    MeterReadings,
    Preferences,
    Profile,
    RateAmount,
    Rates,
    Reading,
    SensorUpdate,
)

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://mijn.greenchoice.nl"

# Rates change on Dutch calendar days, so "today" must be local to the
# supplier: between midnight and 01:00/02:00 CET/CEST, UTC is still yesterday
# and would return the previous day's rate on a tariff-change date. Meter
# readings are requested per calendar year, with the same boundary.
SUPPLIER_TZ = ZoneInfo("Europe/Amsterdam")

T = TypeVar("T", bound=BaseModel)

# A Day-interval month is cached this long while it can still change (the
# current month and the one before, where late data and corrections land).
_RECENT_MONTH_TTL = 600.0


def _all_in_rate(rate: RateAmount | None) -> float | None:
    """The all-in (delivery + energy tax + VAT) price the sensors report."""
    return rate.all_in_rate_including_vat if rate else None


def _unit_end(interval: str, start: date) -> date:
    """End of the calendar unit a Day/Month window should cover.

    The API honours ``end`` (verified live): a Day request ending the next day
    returns that one day, not the month. Day windows therefore run to the first
    of the next month, Month windows to the first of the next year.
    """
    if interval == "Month":
        return date(start.year + 1, 1, 1)
    if interval == "Day":
        return next_month(start)
    return start + timedelta(days=1)


class ApiError(Exception):
    def __init__(self, message: str):
        _LOGGER.error(message)
        super().__init__(message)


class NotFoundError(Exception):
    """A 404 the caller asked to see.

    By default a 404 reads as "nothing here" and gives an empty response, but
    for rate-details a 404 is the answer: no agreement covers the requested
    date. For consumptions, empty days are a 200, so a 404 is worth seeing.
    Collapsing either would make the case indistinguishable from a retired
    endpoint. For meter readings, a 404 means trying the previous year.
    """


class GreenchoiceApi:
    def __init__(
        self,
        username: str,
        password: str,
        customer_number: int | None = None,
        agreement_id: int | None = None,
    ):
        self.customer_number: int | None = customer_number
        self.agreement_id: int | None = agreement_id
        self.result: SensorUpdate = SensorUpdate()
        self._day_cache: dict[date, tuple[float, list[ConsumptionPeriod]]] = {}
        self._billing_month: int | None = None
        self._billing_month_known = False
        self._auth = Auth(BASE_URL, username, password)

    async def __aenter__(self):
        """Async context manager entry."""
        await self._auth.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        await self._auth.__aexit__(exc_type, exc_val, exc_tb)

    async def _authenticated_request(
        self,
        method: str,
        endpoint: str,
        data=None,
        json=None,
        _retry_count=2,
        raise_not_found: bool = False,
    ) -> dict:
        """Async authenticated request."""
        _LOGGER.debug(
            f"Async Request: {method} {endpoint} {data if data is not None else json}"
        )

        session = self._auth.session

        try:
            async with session.request(
                method,
                endpoint,
                data=data,
                json=json,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                # Check if session expired
                if response.status in (401, 403):
                    # Refresh session synchronously (Auth class is sync)
                    await self._auth.refresh_session()

                    async with session.request(
                        method,
                        endpoint,
                        data=data,
                        json=json,
                        timeout=aiohttp.ClientTimeout(total=30),
                    ) as retry_response:
                        if retry_response.status == 404:
                            return self._on_404(endpoint, raise_not_found)
                        retry_response.raise_for_status()
                        return await retry_response.json()

                if response.status == 404:
                    return self._on_404(endpoint, raise_not_found)

                response.raise_for_status()
                return await response.json()

        except (TimeoutError, aiohttp.ClientError) as e:
            _LOGGER.error("HTTP Error: %s", e)
            if _retry_count == 0:
                raise ApiError(f"HTTP Error: {e}")

            _LOGGER.debug("Retrying async request")
            return await self._authenticated_request(
                method,
                endpoint,
                data,
                json,
                _retry_count - 1,
                raise_not_found=raise_not_found,
            )

    @staticmethod
    def _on_404(endpoint: str, raise_not_found: bool) -> dict:
        """A 404 reads as "nothing here", unless the caller asks to see it."""
        if raise_not_found:
            raise NotFoundError(endpoint)
        return {}

    async def request(
        self, endpoint: str, data=None, raise_not_found: bool = False
    ) -> dict | list:
        """Async request method."""
        target_url = BASE_URL + endpoint
        return await self._authenticated_request(
            "GET", target_url, json=data, raise_not_found=raise_not_found
        )

    # ASYNC METHODS (Core implementation)
    async def get_account(self) -> Account:
        account_json = await self.request(Account.Request().build_url())
        return Account.model_validate(account_json)

    async def get_preferences(self) -> Preferences | None:
        """The account's preferred customer/agreement, if it has picked one."""
        account = await self.get_account()
        return account.preferences

    async def get_profiles(self) -> list[Profile]:
        return (await self.get_account()).profiles

    async def _ensure_credentials(self) -> None:
        """Fetch and cache customer_number / agreement_id if not already set."""
        if self.customer_number and self.agreement_id:
            return

        account = await self.get_account()
        # Mirror the portal: use the preferred agreement, else the first address.
        preferences = account.preferences
        if not preferences:
            profiles = account.profiles
            if not profiles:
                raise ApiError("Account has no agreement to read data for")
            preferences = Preferences(
                customer_number=profiles[0].customer_number,
                agreement_id=profiles[0].agreement_id,
            )

        self.customer_number = preferences.customer_number
        self.agreement_id = preferences.agreement_id

    async def get_meter_readings(self) -> MeterReadings:
        """This year's meter readings, or last year's while this year has none.

        Readings arrive a day or two late, so every new year starts empty.
        """
        if not self.customer_number or not self.agreement_id:
            raise ApiError("Can not find customer_number or agreement_id for request")

        this_year = datetime.now(SUPPLIER_TZ).year
        readings: MeterReadings | None = None
        for year in (this_year, this_year - 1):
            try:
                meter_json = await self.request(
                    MeterReadings.Request(
                        customer_number=self.customer_number,
                        agreement_id=self.agreement_id,
                        year=year,
                    ).build_url(),
                    raise_not_found=True,
                )
            except NotFoundError:
                continue
            readings = MeterReadings.model_validate(meter_json)
            if readings.last_electricity_reading or readings.last_gas_reading:
                return readings

        if readings is None:
            raise ApiError(f"No meter readings for {this_year - 1} or {this_year}")
        return readings

    async def get_rates(self) -> Rates:
        """Rates in effect today.

        Raises ``NotFoundError`` when no agreement covers today: Greenchoice
        serves this endpoint per contract period, not per publication date.
        """
        if not self.customer_number or not self.agreement_id:
            raise ApiError("Can not find customer_number or agreement_id for request")

        # A range starting today returns the rates in effect today, so a
        # contract that renews later in the range doesn't shadow them.
        today = datetime.now(SUPPLIER_TZ).date()
        pricing_details = await self.request(
            Rates.Request(
                customer_number=self.customer_number,
                agreement_id=self.agreement_id,
                start=today,
                end=today + timedelta(days=1),
            ).build_url(),
            raise_not_found=True,
        )
        return Rates.model_validate(pricing_details)

    async def get_consumptions(self, *, interval: str, start: date) -> Consumptions:
        """Fetch consumptions for a given interval and date range.

        Days without data come back as 200 with empty products. A 404 raises
        ``NotFoundError`` so a retired endpoint can't pass for an empty day.
        """
        await self._ensure_credentials()
        if not self.customer_number or not self.agreement_id:
            raise ApiError("Can not find customer_number or agreement_id for request")

        # API only supports 1-day intervals, so end is always start + 1 day
        end = start + timedelta(days=1)

        consumptions_json = await self.request(
            Consumptions.Request(
                customer_number=self.customer_number,
                agreement_id=self.agreement_id,
                interval=interval,
                start=start,
                end=end,
            ).build_url(),
            raise_not_found=True,
        )

        return Consumptions.model_validate(consumptions_json)

    async def get_window(
        self, *, interval: str, start: date
    ) -> list[ConsumptionPeriod]:
        """Raw periods of the calendar unit (Day: month, Month: year) containing ``start``.

        The API clamps the window to that unit and pads it with empty periods,
        so callers must filter with ``has_data``. A 404 reads as "no data".
        """
        await self._ensure_credentials()
        if not self.customer_number or not self.agreement_id:
            raise ApiError("Can not find customer_number or agreement_id for request")
        try:
            payload = await self.request(
                Consumptions.Request(
                    customer_number=self.customer_number,
                    agreement_id=self.agreement_id,
                    interval=interval,
                    start=start,
                    end=_unit_end(interval, start),
                ).build_url(),
                raise_not_found=True,
            )
        except NotFoundError:
            _LOGGER.debug("No %s data for %s (404)", interval, start)
            return []
        return Consumptions.model_validate(payload).periods

    async def get_day_periods(
        self, month: date, *, refresh: bool = False
    ) -> list[ConsumptionPeriod]:
        """Usable Day periods of ``month``, oldest first (one API call).

        Months that ended long ago are cached for the process lifetime; the
        current and previous month for a few minutes. ``refresh`` bypasses the
        cache (manual reimports).
        """
        month = month_start(month)
        today = datetime.now(SUPPLIER_TZ).date()
        settled = next_month(next_month(month)) <= month_start(today)
        cached = self._day_cache.get(month)
        if cached and not refresh:
            fetched, periods = cached
            if settled or time.monotonic() - fetched < _RECENT_MONTH_TTL:
                return periods
        periods = usable_day_periods(
            await self.get_window(interval="Day", start=month), month
        )
        self._day_cache[month] = (time.monotonic(), periods)
        return periods

    async def _get_billing_month(self) -> int | None:
        """The contract-year start month from the account, cached."""
        if not self._billing_month_known:
            try:
                account = await self.get_account()
                if self.customer_number and self.agreement_id:
                    self._billing_month = account.billing_month(
                        Preferences(
                            customer_number=self.customer_number,
                            agreement_id=self.agreement_id,
                        )
                    )
                self._billing_month_known = True
            except ApiError, ValidationError:
                _LOGGER.debug("Could not read billingMonth; using the default")
        return self._billing_month

    async def update_cost_values(self, result: SensorUpdate) -> None:
        """Actual billed gas costs: this month, yesterday, contract year."""
        today = datetime.now(SUPPLIER_TZ).date()
        yesterday = today - timedelta(days=1)
        year_start = contract_year_start(today, await self._get_billing_month())

        # One cached Day call per month from the contract-year start on.
        periods: list[ConsumptionPeriod] = []
        for month in month_starts(year_start, today):
            periods += await self.get_day_periods(month)

        result.gas_cost_contract_year = summarise_gas(periods, since=year_start)

        yesterday_periods = [p for p in periods if period_day(p) == yesterday]
        if summary := summarise_gas(yesterday_periods, since=yesterday):
            result.gas_cost_yesterday = summary

        # The billed month total comes from the Month interval (billing-grade),
        # the same figure the portal shows; the Day data supplies last_data_day.
        this_month = month_start(today)
        month_periods = [
            p
            for p in await self.get_window(interval="Month", start=this_month)
            if p.has_data and month_start(period_day(p)) == this_month
        ]
        if summary := summarise_gas(month_periods, since=this_month):
            day_periods = [
                p for p in periods if month_start(period_day(p)) == this_month
            ]
            if day_data := summarise_gas(day_periods):
                summary.last_data_day = day_data.last_data_day
            result.gas_cost_month = summary

    async def update(self) -> SensorUpdate:
        """Async update method."""
        result = SensorUpdate()
        try:
            await self._ensure_credentials()
        except ApiError:
            _LOGGER.error("Cant get preferences")
            return result

        try:
            await self.update_usage_values(result)
        except ApiError:
            _LOGGER.error("Cant update usage values")

        try:
            await self.update_contract_values(result)
        except ApiError:
            _LOGGER.error("Cant update contract values")

        try:
            await self.update_cost_values(result)
        except (ApiError, ValidationError) as err:
            _LOGGER.warning("Cant update actual cost values: %s", err)

        return result

    async def update_usage_values(self, result: SensorUpdate) -> None:
        """Async usage values update."""
        _LOGGER.debug("Retrieving meter values async")
        meter_readings = await self.get_meter_readings()

        electricity_reading: Reading | None = meter_readings.last_electricity_reading
        gas_reading: Reading | None = meter_readings.last_gas_reading

        if electricity_reading:
            result.electricity_consumption_off_peak = (
                electricity_reading.off_peak_consumption
            )
            result.electricity_consumption_normal = (
                electricity_reading.normal_consumption
            )
            result.electricity_consumption_total = (
                electricity_reading.off_peak_consumption or 0
            ) + (electricity_reading.normal_consumption or 0)
            result.electricity_feed_in_off_peak = electricity_reading.off_peak_feed_in
            result.electricity_feed_in_normal = electricity_reading.normal_feed_in
            result.electricity_feed_in_total = (
                electricity_reading.off_peak_feed_in or 0
            ) + (electricity_reading.normal_feed_in or 0)
            result.electricity_reading_date = electricity_reading.reading_date

        if gas_reading:
            result.gas_consumption = gas_reading.gas
            result.gas_reading_date = gas_reading.reading_date

    async def update_contract_values(self, result: SensorUpdate) -> None:
        """Async contract values update."""
        _LOGGER.debug("Retrieving contract values async")
        try:
            pricing_details = await self.get_rates()
        except NotFoundError:
            await self._report_missing_rates()
            return
        except ValidationError:
            _LOGGER.warning("Could not parse the rate details response")
            return

        # Electricity and gas field names are both verified against live
        # responses; see StandardVariableElectricityRates.
        if electricity_rates := pricing_details.electricity:
            result.electricity_price_single = _all_in_rate(
                electricity_rates.delivery_single
            )
            result.electricity_price_off_peak = _all_in_rate(
                electricity_rates.delivery_low
            )
            result.electricity_price_normal = _all_in_rate(
                electricity_rates.delivery_normal
            )
            result.electricity_feed_in_compensation = (
                electricity_rates.feed_in_compensation
            )
            if electricity_rates.feed_in_costs:
                result.electricity_feed_in_cost = (
                    electricity_rates.feed_in_costs.rate_including_vat
                )

        if gas_rates := pricing_details.gas:
            result.gas_price = _all_in_rate(gas_rates.delivery)

        if fixed := pricing_details.gas_fixed:
            today = datetime.now(SUPPLIER_TZ).date()
            vastrecht = fixed.fixed_charge_per_day
            netbeheer = fixed.grid_operator_on(today)
            if vastrecht and vastrecht.rate_including_vat is not None:
                result.gas_vastrecht_per_day = vastrecht.rate_including_vat
            if netbeheer and netbeheer.rate_including_vat is not None:
                result.gas_netbeheer_per_day = netbeheer.rate_including_vat
            # Only a complete pair is a fixed cost; one half would understate it.
            if (
                result.gas_vastrecht_per_day is not None
                and result.gas_netbeheer_per_day is not None
            ):
                result.gas_fixed_cost_per_day = round(
                    result.gas_vastrecht_per_day + result.gas_netbeheer_per_day, 5
                )

        if not pricing_details.electricity and not pricing_details.gas:
            # Don't let a shape change leave the price sensors silently unknown.
            _LOGGER.warning(
                "Rate details for %s..%s contain no gas and no electricity rates",
                pricing_details.start,
                pricing_details.end,
            )

    async def _report_missing_rates(self) -> None:
        """Explain a rate-details 404, which has three very different causes.

        An ended agreement genuinely has no rates for today, and is reported
        at INFO. A 404 for an agreement the account still supplies is an API
        problem. So is a 404 we cannot explain because the account itself is
        unreadable — but the message must not claim the supply is active when
        nothing established that.
        """
        today = datetime.now(SUPPLIER_TZ).date()
        ended: EndedSupply | None = None
        known = False
        if self.customer_number and self.agreement_id:
            preferences = Preferences(
                customer_number=self.customer_number,
                agreement_id=self.agreement_id,
            )
            try:
                account = await self.get_account()
            except ApiError, ValidationError:
                _LOGGER.debug("Could not read the supply status behind a rates 404")
            else:
                known = True
                ended = account.ended_supply(preferences, today)

        if not known:
            _LOGGER.warning(
                "No rate details for agreement %s on %s, and its supply status is unknown",
                self.agreement_id,
                today,
            )
            return

        if ended is None:
            _LOGGER.warning(
                "No rate details for agreement %s on %s, but its energy supply is active",
                self.agreement_id,
                today,
            )
        elif ended.on:
            _LOGGER.info(
                "No rates for agreement %s: its energy supply ended on %s",
                self.agreement_id,
                ended.on,
            )
        else:
            _LOGGER.info(
                "No rates for agreement %s: the account reports its energy supply as ended",
                self.agreement_id,
            )

    @staticmethod
    def validate_list(
        model: type[T], data: dict | list, ignore_invalid: bool = False
    ) -> list[T]:
        """Validate a list of items against a Pydantic model, optionally ignoring invalid items."""
        valid_items = []
        for item in data:
            try:
                valid_items.append(model.model_validate(item))
            except ValidationError:
                if not ignore_invalid:
                    raise
                _LOGGER.warning("Ignoring invalid item: %s", item)
        return valid_items
