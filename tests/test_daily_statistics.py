"""Actual-cost (Day/Month interval) statistics, sensors and helpers."""

from __future__ import annotations

import calendar
from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import pytest
from aioresponses import CallbackResult
from freezegun import freeze_time

from custom_components.greenchoice import daily_statistics as daily_mod
from custom_components.greenchoice.api import GreenchoiceApi
from custom_components.greenchoice.costs import (
    contract_year_start,
    month_starts,
    summarise_gas,
    usable_day_periods,
)
from custom_components.greenchoice.daily_statistics import make_daily_statistics
from custom_components.greenchoice.ha_external_statistics import (
    external_statistic as _ext_stat_mod,
)
from custom_components.greenchoice.ha_external_statistics import (
    recorder as _recorder_mod,
)
from custom_components.greenchoice.model import ConsumptionPeriod, SensorUpdate
from custom_components.greenchoice.sensor import (
    GreenchoiceCostSensor,
    GreenchoiceDataUpdateCoordinator,
)

AMS = ZoneInfo("Europe/Amsterdam")


# ── Payload builders ─────────────────────────────────────────────────────────


def _gas_product(m3, cons, fixed):
    return {
        "type": "Gas",
        "unit": "M3",
        "costs": [],
        "totals": {
            "consumptionQuantity": m3,
            "consumptionCost": cons,
            "feedInQuantity": None,
            "feedInCompensation": None,
            "fixedCost": fixed,
            "variableCost": None,
            "totalCost": round(cons + fixed, 5),
        },
    }


def _elec_products(kwh, cost, wind_cost):
    return [
        {
            "type": "Electricity",
            "unit": "Kwh",
            "totals": {"consumptionQuantity": kwh, "totalCost": cost},
        },
        {"type": "WindVanger", "unit": None, "totals": {"totalCost": wind_cost}},
    ]


def _period(day: date, products):
    midnight = datetime(day.year, day.month, day.day, tzinfo=AMS)
    total = (
        sum(p["totals"].get("totalCost") or 0 for p in products) if products else None
    )
    return {
        "consumedOn": midnight.isoformat(),
        "products": products,
        "totalCost": total,
    }


def day_window(month: date, data: dict[int, list] | None = None) -> dict:
    """A Day response as the API sends it: the whole month, padded with empties."""
    data = data or {}
    last = calendar.monthrange(month.year, month.month)[1]
    return {
        "interval": "Day",
        "start": month.isoformat(),
        "end": (month.replace(day=last) + timedelta(days=1)).isoformat(),
        "periods": [
            _period(month.replace(day=d), data.get(d, [])) for d in range(1, last + 1)
        ],
    }


def month_window(year: int, data: dict[int, list] | None = None) -> dict:
    data = data or {}
    return {
        "interval": "Month",
        "start": f"{year}-01-01",
        "end": f"{year + 1}-01-01",
        "periods": [_period(date(year, m, 1), data.get(m, [])) for m in range(1, 13)],
    }


GAS = _gas_product  # shorthand


def periods_of(payload: dict) -> list[ConsumptionPeriod]:
    return [ConsumptionPeriod.model_validate(p) for p in payload["periods"]]


# ── Pure helpers ─────────────────────────────────────────────────────────────


def test_window_clamp_keeps_only_the_requested_month_with_data():
    payload = day_window(
        date(2026, 10, 1), {1: [GAS(1.0, 1.4, 1.0)], 2: [GAS(2.0, 2.8, 1.0)]}
    )
    # A clamped window may also carry days of the neighbouring month.
    payload["periods"].append(_period(date(2026, 11, 1), [GAS(9.0, 9.0, 1.0)]))
    payload["periods"].insert(0, _period(date(2026, 9, 30), [GAS(9.0, 9.0, 1.0)]))

    usable = usable_day_periods(periods_of(payload), date(2026, 10, 1))

    assert [p.consumed_on.day for p in usable] == [1, 2]


def test_empty_period_is_missing_not_zero():
    periods = periods_of(day_window(date(2026, 11, 1), {1: [GAS(1.0, 1.4, 1.0)]}))

    assert len(usable_day_periods(periods, date(2026, 11, 1))) == 1
    assert summarise_gas(periods_of(day_window(date(2026, 11, 1)))) is None


def test_period_without_gas_cost_is_skipped():
    no_cost = {"type": "Gas", "unit": "M3", "totals": {"consumptionQuantity": 1.0}}
    periods = periods_of(
        {
            "periods": [
                _period(date(2026, 11, 1), [no_cost]),
                _period(date(2026, 11, 2), [GAS(1.0, 1.0, 0.5)]),
            ]
        }
    )

    summary = summarise_gas(periods)

    assert summary is not None
    assert summary.value == pytest.approx(1.5)
    assert summary.last_data_day == date(2026, 11, 2)


def test_contract_year_start_is_most_recent_21_aug():
    assert contract_year_start(date(2026, 11, 7), 8, 21) == date(2026, 8, 21)
    assert contract_year_start(date(2026, 8, 21), 8, 21) == date(2026, 8, 21)
    assert contract_year_start(date(2026, 8, 20), 8, 21) == date(2025, 8, 21)
    assert contract_year_start(date(2027, 1, 5)) == date(2026, 8, 21)


def test_contract_year_summing_starts_on_the_boundary_day():
    aug = periods_of(
        day_window(date(2026, 8, 1), {d: [GAS(1.0, 1.0, 0.5)] for d in (20, 21, 22)})
    )
    nov = periods_of(day_window(date(2026, 11, 1), {1: [GAS(2.0, 3.0, 1.0)]}))
    periods = usable_day_periods(aug, date(2026, 8, 1)) + usable_day_periods(
        nov, date(2026, 11, 1)
    )

    summary = summarise_gas(periods, since=date(2026, 8, 21))

    # 20 Aug belongs to the previous contract year: 21, 22 Aug + 1 Nov.
    assert summary is not None
    assert summary.reset_at is not None
    assert summary.value == pytest.approx(2 * 1.5 + 4.0)
    assert summary.consumption_cost == pytest.approx(2 * 1.0 + 3.0)
    assert summary.fixed_cost == pytest.approx(2 * 0.5 + 1.0)
    assert summary.m3 == pytest.approx(4.0)
    assert summary.last_data_day == date(2026, 11, 1)
    assert summary.reset_at.date() == date(2026, 8, 21)


def test_month_starts_spans_year_boundary():
    assert month_starts(date(2026, 11, 15), date(2027, 1, 3)) == [
        date(2026, 11, 1),
        date(2026, 12, 1),
        date(2027, 1, 1),
    ]


# ── DST placement ────────────────────────────────────────────────────────────


def _row_starts(days: list[date]):
    entry = Mock(title="Greenchoice")
    stats = {
        d.stat.statistic_id: d.stat for d in make_daily_statistics(entry, "My Home")
    }
    stat = stats["greenchoice:my_home_gas_cost_daily"]
    items = periods_of({"periods": [_period(d, [GAS(1.0, 1.0, 1.0)]) for d in days]})
    data, _ = stat.build_stat_data(items, days[0])
    return [p["start"] for p in data]


def test_dst_fall_back_rows_sit_on_local_midnight():
    # 2025-10-26 is the 25-hour day: midnight is +02:00, the next one +01:00.
    starts = _row_starts([date(2025, 10, 25), date(2025, 10, 26), date(2025, 10, 27)])

    assert starts == [
        datetime(2025, 10, 24, 22, 0, tzinfo=UTC),
        datetime(2025, 10, 25, 22, 0, tzinfo=UTC),
        datetime(2025, 10, 26, 23, 0, tzinfo=UTC),
    ]


def test_dst_spring_forward_rows_sit_on_local_midnight():
    # 2026-03-29 is the 23-hour day: midnight +01:00, the next +02:00.
    starts = _row_starts([date(2026, 3, 28), date(2026, 3, 29), date(2026, 3, 30)])

    assert starts == [
        datetime(2026, 3, 27, 23, 0, tzinfo=UTC),
        datetime(2026, 3, 28, 23, 0, tzinfo=UTC),
        datetime(2026, 3, 29, 22, 0, tzinfo=UTC),
    ]


def test_statistic_ids_and_values():
    entry = Mock(title="Greenchoice")
    stats = {d.stat.statistic_id: d for d in make_daily_statistics(entry, "My Home")}

    assert set(stats) == {
        "greenchoice:my_home_gas_cost_daily",
        "greenchoice:my_home_gas_variable_cost_daily",
        "greenchoice:my_home_gas_fixed_cost_daily",
        "greenchoice:my_home_gas_consumption_daily",
        "greenchoice:my_home_electricity_cost_daily",
        "greenchoice:my_home_electricity_consumption_daily",
    }
    gas = periods_of(
        {"periods": [_period(date(2026, 10, 1), [GAS(1.0, 1.40655, 0.99896)])]}
    )[0]
    values = {k: v.stat.value_fn(gas) for k, v in stats.items() if "gas" in k}
    assert values["greenchoice:my_home_gas_cost_daily"] == pytest.approx(2.40551)
    assert values["greenchoice:my_home_gas_variable_cost_daily"] == pytest.approx(
        1.40655
    )
    assert values["greenchoice:my_home_gas_fixed_cost_daily"] == pytest.approx(0.99896)
    assert values["greenchoice:my_home_gas_consumption_daily"] == pytest.approx(1.0)
    # A gas-only day yields no electricity row.
    assert not stats["greenchoice:my_home_electricity_cost_daily"].has_value(gas)

    elec = periods_of(
        {"periods": [_period(date(2019, 10, 1), _elec_products(9.5, 0.88, -0.78))]}
    )[0]
    assert stats["greenchoice:my_home_electricity_cost_daily"].has_value(elec)
    assert stats["greenchoice:my_home_electricity_cost_daily"].stat.value_fn(
        elec
    ) == pytest.approx(0.10)
    assert (
        stats["greenchoice:my_home_electricity_consumption_daily"].stat.value_fn(elec)
        == 9.5
    )


# ── Import through the real coordinator entry points ─────────────────────────


class FakeRecorder:
    """In-memory external-statistics store: written rows can be read back."""

    def __init__(self):
        self.rows: dict[str, dict[datetime, dict]] = {}

    def add(self, _hass, metadata, stat_data):
        sid = metadata["statistic_id"]
        for point in stat_data:
            self.rows.setdefault(sid, {})[point["start"]] = dict(point)

    def statistic_during_period(self, _hass, _start, end, statistic_id, _types, _units):
        """With no start, HA's change is the latest sum strictly before *end*."""
        sums = [
            r["sum"]
            for s, r in sorted(self.rows.get(statistic_id, {}).items())
            if s < end
        ]
        return {"change": sums[-1] if sums else None}

    def sums(self, sid):
        return [r["sum"] for _, r in sorted(self.rows.get(sid, {}).items())]

    def starts(self, sid):
        return sorted(self.rows.get(sid, {}))


@pytest.fixture
def fake_recorder():
    store = FakeRecorder()
    instance = Mock()

    async def _run(func, *args, **kwargs):
        return func(*args, **kwargs)

    instance.async_add_executor_job = _run
    with (
        patch(f"{_ext_stat_mod.__name__}.async_add_external_statistics", new=store.add),
        patch(f"{_recorder_mod.__name__}.get_instance", return_value=instance),
        patch(
            f"{_recorder_mod.__name__}.statistic_during_period",
            new=store.statistic_during_period,
        ),
        patch.object(daily_mod, "MONTH_CALL_DELAY", 0),
    ):
        yield store


class Calls(list):
    """(interval, start) of each consumptions request, plus the `end` params."""

    def __init__(self):
        super().__init__()
        self.ends: list[str] = []


@pytest.fixture
def day_api(mock_api):
    """Factory: mock_api plus a clamping Day/Month consumptions endpoint."""

    def _make(months: dict[date, dict[int, list]], month_totals=None):
        calls = Calls()
        ends = calls.ends

        def _cb(url, **kwargs):
            params = parse_qs(urlparse(str(url)).query)
            interval = params["interval"][0]
            start = date.fromisoformat(params["start"][0])
            end = date.fromisoformat(params["end"][0])
            calls.append((interval, start.isoformat()))
            ends.append(end.isoformat())
            if interval == "Day":
                # The API honours `end`: only days in [start, end) carry data.
                window = day_window(
                    start.replace(day=1), months.get(start.replace(day=1))
                )
                for p in window["periods"]:
                    if not (start <= date.fromisoformat(p["consumedOn"][:10]) < end):
                        p["products"], p["totalCost"] = [], None
                return CallbackResult(payload=window)
            if interval == "Month":
                return CallbackResult(
                    payload=month_window(start.year, month_totals or {})
                )
            return CallbackResult(
                payload={
                    "interval": interval,
                    "start": str(start),
                    "end": str(start),
                    "periods": [],
                }
            )

        mock_api(consumptions_callback=_cb)
        return calls

    return _make


def _coordinator(hass, entry):
    return GreenchoiceDataUpdateCoordinator(hass, GreenchoiceApi("u", "p"), entry)


GAS_COST = "greenchoice:my_home_gas_cost_daily"


async def test_reimport_writes_one_row_per_day_with_running_sum(
    hass, day_api, fake_recorder, entry_factory, patch_today
):
    months = {
        date(2026, 9, 1): {29: [GAS(1.0, 1.0, 1.0)], 30: [GAS(1.0, 1.0, 0.5)]},
        date(2026, 10, 1): {1: [GAS(1.0, 2.0, 1.0)], 3: [GAS(2.0, 4.0, 1.0)]},
    }
    calls = day_api(months)
    entry = entry_factory("daily1")

    with patch_today(date(2026, 10, 5)):
        await _coordinator(hass, entry).async_force_reimport_daily(date(2026, 9, 1))

    # One Day call per month (Sep, Oct), nothing else on the consumptions endpoint.
    assert calls == [("Day", "2026-09-01"), ("Day", "2026-10-01")]
    assert fake_recorder.sums(GAS_COST) == pytest.approx([2.0, 3.5, 6.5, 11.5])
    # Empty days (Oct 2, 4, 5...) are skipped, never written as 0.
    assert len(fake_recorder.starts(GAS_COST)) == 4
    assert fake_recorder.sums(
        "greenchoice:my_home_gas_consumption_daily"
    ) == pytest.approx([1, 2, 3, 5])
    assert fake_recorder.sums(
        "greenchoice:my_home_gas_fixed_cost_daily"
    ) == pytest.approx([1, 1.5, 2.5, 3.5])


async def test_reimport_is_idempotent(
    hass, day_api, fake_recorder, entry_factory, patch_today
):
    months = {date(2026, 10, 1): {1: [GAS(1.0, 1.0, 1.0)], 2: [GAS(1.0, 1.0, 1.0)]}}
    day_api(months)
    entry = entry_factory("daily2")

    with patch_today(date(2026, 10, 5)):
        await _coordinator(hass, entry).async_force_reimport_daily(date(2026, 10, 1))
        first = {k: dict(v) for k, v in fake_recorder.rows[GAS_COST].items()}
        await _coordinator(hass, entry).async_force_reimport_daily(date(2026, 10, 1))

    assert fake_recorder.rows[GAS_COST] == first
    assert fake_recorder.sums(GAS_COST) == pytest.approx([2.0, 4.0])


async def test_incremental_reimport_continues_sum_across_gaps_and_months(
    hass, day_api, fake_recorder, entry_factory, patch_today
):
    """The 7-day incremental run seeds from the last row even many days back."""
    months = {
        date(2026, 9, 1): {10: [GAS(1.0, 1.0, 1.0)]},  # sum 2
        date(2026, 10, 1): {2: [GAS(1.0, 2.0, 1.0)]},  # sum 5
    }
    day_api(months)
    entry = entry_factory("daily3")

    # Full history first.
    with patch_today(date(2026, 10, 3)):
        await _coordinator(hass, entry).async_force_reimport_daily(date(2026, 9, 1))
    assert fake_recorder.sums(GAS_COST) == pytest.approx([2.0, 5.0])

    # A new day arrives; the incremental window (last 7 days) starts after the
    # Sep 10 row, 20+ days back, so the seed must reach over the gap.
    months[date(2026, 10, 1)][5] = [GAS(1.0, 1.0, 0.5)]
    api = GreenchoiceApi("u", "p")
    coordinator = GreenchoiceDataUpdateCoordinator(hass, api, entry)
    with patch_today(date(2026, 10, 6)):
        async with api:
            await coordinator.async_run_daily_statistics_update()

    assert fake_recorder.sums(GAS_COST) == pytest.approx([2.0, 5.0, 6.5])


async def test_late_correction_recalculates_following_sums(
    hass, day_api, fake_recorder, entry_factory, patch_today
):
    months = {date(2026, 10, 1): {1: [GAS(1.0, 1.0, 1.0)], 2: [GAS(1.0, 1.0, 1.0)]}}
    day_api(months)
    entry = entry_factory("daily4")

    with patch_today(date(2026, 10, 5)):
        await _coordinator(hass, entry).async_force_reimport_daily(date(2026, 10, 1))
        months[date(2026, 10, 1)][1] = [GAS(1.0, 1.0, 2.0)]  # corrected to 3.0
        await _coordinator(hass, entry).async_force_reimport_daily(date(2026, 10, 1))

    assert fake_recorder.sums(GAS_COST) == pytest.approx([3.0, 5.0])


async def test_dst_days_are_written_at_local_midnight(
    hass, day_api, fake_recorder, entry_factory, patch_today
):
    day_api(
        {
            date(2025, 10, 1): {
                25: [GAS(1, 1, 1)],
                26: [GAS(1, 1, 1)],
                27: [GAS(1, 1, 1)],
            }
        }
    )
    entry = entry_factory("daily5")

    with patch_today(date(2025, 10, 30)):
        await _coordinator(hass, entry).async_force_reimport_daily(date(2025, 10, 1))

    assert fake_recorder.starts(GAS_COST) == [
        datetime(2025, 10, 24, 22, 0, tzinfo=UTC),
        datetime(2025, 10, 25, 22, 0, tzinfo=UTC),
        datetime(2025, 10, 26, 23, 0, tzinfo=UTC),
    ]


async def test_failing_month_aborts_instead_of_leaving_a_hole(
    hass, day_api, fake_recorder, entry_factory, patch_today
):
    day_api(
        {date(2026, 9, 1): {1: [GAS(1, 1, 1)]}, date(2026, 10, 1): {1: [GAS(1, 1, 1)]}}
    )
    entry = entry_factory("daily6")
    coordinator = _coordinator(hass, entry)
    real = coordinator.api.get_day_periods

    async def flaky(month, **kw):
        if month == date(2026, 10, 1):
            raise RuntimeError("boom")
        return await real(month, **kw)

    with (
        patch_today(date(2026, 10, 5)),
        patch.object(coordinator.api, "get_day_periods", flaky),
        pytest.raises(RuntimeError),
    ):
        await coordinator.async_force_reimport_daily(date(2026, 9, 1))

    # September was written, October was not (so no later row can lack Sept's sum).
    assert len(fake_recorder.starts(GAS_COST)) == 1


async def test_hourly_statistics_untouched(
    hass, day_api, fake_recorder, entry_factory, patch_today
):
    day_api({date(2026, 10, 1): {1: [GAS(1, 1, 1)]}})
    entry = entry_factory("daily7")

    with patch_today(date(2026, 10, 5)):
        await _coordinator(hass, entry).async_force_reimport_daily(date(2026, 10, 1))

    assert all(sid.endswith("_daily") for sid in fake_recorder.rows)


# ── API + sensors ────────────────────────────────────────────────────────────


@freeze_time("2026-11-07 10:00:00+01:00")
async def test_update_reports_month_yesterday_and_contract_year(day_api):
    months = {
        date(2026, 8, 1): {20: [GAS(9, 9.0, 1.0)], 21: [GAS(1.0, 1.0, 1.0)]},
        date(2026, 10, 1): {31: [GAS(1.0, 2.0, 1.0)]},
        date(2026, 11, 1): {5: [GAS(1.0, 1.0, 1.0)], 6: [GAS(2.0, 3.0, 1.0)]},
    }
    calls = day_api(months, month_totals={11: [GAS(18.0, 50.0, 6.29)]})

    async with GreenchoiceApi("u", "p") as api:
        result = await api.update()

    assert result.gas_cost_yesterday.value == pytest.approx(4.0)
    assert result.gas_cost_yesterday.last_data_day == date(2026, 11, 6)
    assert result.gas_cost_contract_year.value == pytest.approx(2.0 + 3.0 + 2.0 + 4.0)
    assert result.gas_cost_contract_year.reset_at.date() == date(2026, 8, 21)
    month = result.gas_cost_month
    assert month.value == pytest.approx(56.29)  # Month interval, billing-grade
    assert month.consumption_cost == pytest.approx(50.0)
    assert month.fixed_cost == pytest.approx(6.29)
    assert month.m3 == 18.0
    assert month.last_data_day == date(2026, 11, 6)  # from the Day data
    # The window must span the whole unit: a one-day `end` returns only one day.
    assert set(calls.ends) == {
        "2026-09-01",
        "2026-10-01",
        "2026-11-01",
        "2026-12-01",
        "2027-01-01",
    }
    # Aug..Nov Day calls (4) + one Month call.
    assert sorted(set(calls)) == [
        ("Day", "2026-08-01"),
        ("Day", "2026-09-01"),
        ("Day", "2026-10-01"),
        ("Day", "2026-11-01"),
        ("Month", "2026-11-01"),
    ]
    # Fixed gas rates come from rate-details (test fixture values).
    assert result.gas_fixed_cost_per_day == pytest.approx(0.36)


@freeze_time("2026-11-01 10:00:00+01:00")
async def test_no_data_yet_leaves_costs_unknown_not_zero(day_api):
    day_api({})

    async with GreenchoiceApi("u", "p") as api:
        result = await api.update()

    assert result.gas_cost_month is None
    assert result.gas_cost_yesterday is None
    assert result.gas_cost_contract_year is None


@freeze_time("2026-11-07 10:00:00+01:00")
async def test_settled_months_are_cached_recent_months_are_not_forever(day_api):
    calls = day_api(
        {date(2026, 3, 1): {1: [GAS(1, 1, 1)]}, date(2026, 11, 1): {1: [GAS(1, 1, 1)]}}
    )

    async with GreenchoiceApi("u", "p") as api:
        await api.get_day_periods(date(2026, 3, 1))
        await api.get_day_periods(date(2026, 3, 1))
        await api.get_day_periods(date(2026, 3, 1), refresh=True)
        await api.get_day_periods(date(2026, 11, 1))
        await api.get_day_periods(date(2026, 11, 1))

    assert calls == [
        ("Day", "2026-03-01"),
        ("Day", "2026-03-01"),
        ("Day", "2026-11-01"),
    ]


def test_cost_sensor_state_attributes_and_last_reset():
    coordinator = Mock()
    coordinator.config_entry.data = {"name": "My Home"}
    since = datetime(2026, 8, 21, tzinfo=AMS)
    from custom_components.greenchoice.model import CostSummary

    coordinator.data = SensorUpdate(
        gas_cost_contract_year=CostSummary(
            value=123.45,
            consumption_cost=100.0,
            fixed_cost=23.45,
            m3=80.0,
            last_data_day=date(2026, 11, 6),
            reset_at=since,
        ),
        gas_fixed_cost_per_day=0.99896,
        gas_vastrecht_per_day=0.26921,
        gas_netbeheer_per_day=0.72975,
    )

    year = GreenchoiceCostSensor(coordinator, "gas_cost_contract_year")
    assert year.native_value == 123.45
    assert year.last_reset == since
    assert year.state_class == "total"
    assert year.device_class == "monetary"
    assert year.native_unit_of_measurement == "€"
    attrs = year.extra_state_attributes
    assert attrs is not None
    assert attrs["m3"] == 80.0
    assert attrs["last_data_day"] == date(2026, 11, 6)

    fixed = GreenchoiceCostSensor(coordinator, "gas_fixed_cost_per_day")
    assert fixed.native_value == 0.99896
    assert fixed.state_class is None
    assert fixed.extra_state_attributes == {"vastrecht": 0.26921, "netbeheer": 0.72975}

    month = GreenchoiceCostSensor(coordinator, "gas_cost_month")
    assert month.native_value is None
