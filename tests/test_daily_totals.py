"""Cached daily totals (DailyLogEntries) on writes.

The app does not sum FoodLogEntries live — it displays the cached
FoodCalories on the day's DailyLogEntries record, recomputed only when
an entry is saved in the app. So a CLI write bundle that changes a
day's entries must carry that day's DailyLogEntry in the same bundle,
with the post-write counted total and every other field carried
verbatim from the server row (diagnosed live 2026-12-17: after CLI
edits the app kept displaying the pre-edit cached total).
"""
from datetime import timedelta

import pytest

from loseit.client import mobile
from loseit.client.api import LoseItAPI
from tests.mobile_fakes import EGG_ID, MILK_ID, SYRUP_ID, FakeGateway, build_fixture_db

FIXTURE_DB = "server.sqlite"
SEED_LAST_UPDATED = 1765000000000


@pytest.fixture
def backend(tmp_path):
    ctx = build_fixture_db(tmp_path / FIXTURE_DB)
    gateway = FakeGateway(tmp_path / FIXTURE_DB)
    return LoseItAPI(client=gateway), gateway, ctx


@pytest.fixture
def api(backend):
    return backend[0]


def _daily_updates(gateway):
    """The dailyLogEntries of the last bundle sent, by day number."""
    tx = gateway.bundles[-1].transactions[0]
    assert len(tx.deleteByIds) == 0
    return {d.date: d for d in tx.dailyLogEntries}


def _server_daily(api, day_number):
    return api._diary(refresh=True).daily_log(day_number)


def test_log_carries_daily_total(api, backend):
    _, gateway, ctx = backend
    api.log_food(EGG_ID, amount=1, unit="each", meal_type="lunch",
                 target_date=ctx["today"], pending=False)
    updates = _daily_updates(gateway)
    assert set(updates) == {ctx["day0"]}
    daily = updates[ctx["day0"]]
    assert daily.foodCalories == 500.0          # 430 seeded + 70 egg
    # Every other field carried verbatim from the server row
    assert daily.goalsState.budgetCalories == 1672.28
    assert daily.goalsState.burnMetrics.weight == 216.6
    assert daily.goalsState.burnMetrics.eer == 2422.28
    assert daily.goalsState.burnMetrics.activityLevel == 1
    assert daily.exerciseCalories == 799.0
    assert daily.lastUpdated > SEED_LAST_UPDATED


def test_daily_total_lands_on_the_server(api, backend):
    _, _, ctx = backend
    api.log_food(EGG_ID, amount=1, unit="each", meal_type="lunch",
                 target_date=ctx["today"], pending=False)
    row = _server_daily(api, ctx["day0"])
    assert row["FoodCalories"] == 500.0
    assert row["BudgetCalories"] == 1672.28
    assert row["ExerciseCalories"] == 799.0
    assert row["CurrentWeight"] == 216.6
    assert row["LastUpdated"] > SEED_LAST_UPDATED


def test_edit_updates_daily_total(api, backend):
    _, gateway, ctx = backend
    milk_id = ctx["ids"]["milk"].hex()
    api.edit_entry(milk_id, ctx["today"], amount=7, unit="fl oz")   # 140 -> 70
    updates = _daily_updates(gateway)
    assert updates[ctx["day0"]].foodCalories == 360.0
    assert _server_daily(api, ctx["day0"])["FoodCalories"] == 360.0


def test_delete_updates_daily_total(api, backend):
    _, gateway, ctx = backend
    syrup_id = ctx["ids"]["syrup"].hex()
    api.delete_entries(ctx["today"], [syrup_id])                    # -80
    updates = _daily_updates(gateway)
    assert updates[ctx["day0"]].foodCalories == 350.0
    assert _server_daily(api, ctx["day0"])["FoodCalories"] == 350.0


def test_move_updates_both_days(api, backend):
    _, gateway, ctx = backend
    bagel_id = ctx["ids"]["bagel"].hex()
    yesterday = ctx["today"] - timedelta(days=1)
    api.edit_entry(bagel_id, yesterday, move_to=ctx["today"])       # 230 cal moves
    updates = _daily_updates(gateway)
    assert updates[ctx["day0"]].foodCalories == 660.0
    assert updates[ctx["day1"]].foodCalories == 0.0
    assert _server_daily(api, ctx["day0"])["FoodCalories"] == 660.0
    assert _server_daily(api, ctx["day1"])["FoodCalories"] == 0.0


def test_copy_updates_daily_total(api, backend):
    _, gateway, ctx = backend
    yesterday = ctx["today"] - timedelta(days=1)
    api.copy_entries(yesterday, ctx["today"])                       # bagel, +230
    updates = _daily_updates(gateway)
    assert updates[ctx["day0"]].foodCalories == 660.0


def test_pending_log_does_not_change_the_total(api, backend):
    _, gateway, ctx = backend
    api.log_food(EGG_ID, amount=1, unit="each", meal_type="lunch",
                 target_date=ctx["today"], pending=True)
    updates = _daily_updates(gateway)
    # The day's row exists, so it is rewritten — with the counted sum,
    # which a pending entry does not move.
    assert updates[ctx["day0"]].foodCalories == 430.0


def test_day_without_a_server_row_is_skipped(api, backend):
    _, gateway, ctx = backend
    older = ctx["today"] - timedelta(days=2)    # the fixture has no row for it
    result = api.log_food(EGG_ID, amount=1, unit="each", meal_type="lunch",
                          target_date=older, pending=False)
    assert result["calories"] == 70.0           # the write itself lands
    assert _daily_updates(gateway) == {}        # and nothing is fabricated
    assert _server_daily(api, mobile.day_number(older)) is None


def test_future_day_log_fabricates_nothing(api, backend):
    _, gateway, ctx = backend
    tomorrow = ctx["today"] + timedelta(days=1)
    api.log_food(SYRUP_ID, amount=1, unit="fl oz", meal_type="lunch",
                 target_date=tomorrow)
    assert _daily_updates(gateway) == {}


def test_non_entry_write_carries_no_daily_total(api, backend):
    _, gateway, ctx = backend
    api.log_weight(215.0, target_date=ctx["today"])
    assert _daily_updates(gateway) == {}
