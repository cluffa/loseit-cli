"""API client against the fake mobile backend (tests/mobile_fakes.py):
a fixture snapshot DB plus a gateway that applies bundles to it."""
from datetime import date, timedelta

import pytest

from loseit.client.api import (
    LoseItAPI, LoseItError, PartialLogError, default_pending, find_measure,
    measure_name, parse_meal,
)
from loseit.client.parse import parse_item
from tests.mobile_fakes import (
    EGG_ID, MILK_ID, SYRUP_ID, FakeGateway, build_fixture_db,
)

FIXTURE_DB = "server.sqlite"


@pytest.fixture
def backend(tmp_path):
    ctx = build_fixture_db(tmp_path / FIXTURE_DB)
    gateway = FakeGateway(tmp_path / FIXTURE_DB)
    return LoseItAPI(client=gateway), gateway, ctx


@pytest.fixture
def api(backend):
    return backend[0]


# ── summaries ──

def test_summary_totals(api, backend):
    _, _, ctx = backend
    s = api.get_daily_summary(ctx["today"])
    assert s["calorie_budget"] == 1672.3
    assert s["calorie_burn_target"] == 2422.3
    assert s["calorie_deficit"] == 750.0
    assert s["calories_consumed"] == 430.0     # 140 milk + 140 egg + 80 syrup + 70 snack egg
    # The Garmin adjustment is credited; the workouts inside it are not
    assert s["exercise_calories"] == 799.0
    assert s["calories_remaining"] == 2041.3
    assert s["weight"] == 216.6
    assert s["goal_weight"] == 195.0
    assert s["nutrients"]["protein_g"] == 63.5  # 45.5 + 12 + 6


def test_summary_entries(api, backend):
    _, _, ctx = backend
    s = api.get_daily_summary(ctx["today"])
    by_name = {f["name"]: f for f in s["foods"]}
    assert by_name["CarbMaster Vanilla Milk"]["meal"] == "breakfast"
    assert by_name["CarbMaster Vanilla Milk"]["amount"] == 14.0
    snack = [f for f in s["foods"] if f["meal"] == "snacks"]
    assert len(snack) == 1 and snack[0]["snack_slot"] == "morning"
    assert all(f["pending"] is False for f in s["foods"])
    exercises = {x["name"]: x for x in s["exercises"]}
    assert exercises["Garmin Adjustment"]["credited"] is True
    assert exercises["Running with Garmin"]["credited"] is False
    assert exercises["Running with Garmin"]["source"] == "Garmin"


def test_summary_yesterday(api, backend):
    _, _, ctx = backend
    s = api.get_daily_summary(ctx["today"] - timedelta(days=1))
    assert s["calories_consumed"] == 230.0
    assert [f["name"] for f in s["foods"]] == ["Bagel"]


def test_day_totals_shape(api, backend):
    _, _, ctx = backend
    totals = api.day_totals(api.get_daily_summary(ctx["today"]))
    assert set(totals) == {"date", "calorie_budget", "calorie_burn_target",
                           "calorie_deficit", "calories_consumed",
                           "exercise_calories", "calories_remaining"}


# ── foods ──

def test_search_foods(api):
    results = api.search_foods("carbmaster milk")
    assert results[0]["food_id"] == MILK_ID
    assert results[0]["serving"] == "1 Cup"
    assert results[0]["calories"] == 80.0
    assert api.search_foods("egg")[0]["food_id"] == EGG_ID
    assert api.search_foods("zzz-no-match") == []


def test_get_food(api):
    info = api.get_food(MILK_ID[:8])
    assert info["name"] == "CarbMaster Vanilla Milk"
    servings = {s["unit"]: s for s in info["servings"]}
    assert servings["Cup"]["calories"] == 80.0
    assert servings["Fluid ounce"]["calories"] == 10.0
    assert info["nutrients_per_serving"]["protein_g"] == 26.0  # 13 per base x 2


def test_resolve_food_id(api):
    assert api.resolve_food_id(MILK_ID) == MILK_ID
    assert api.resolve_food_id(MILK_ID[:8]) == MILK_ID
    with pytest.raises(LookupError):
        api.resolve_food_id("ffffffff")


def test_recent_foods_rebuild(api):
    foods = api.recent_foods()
    names = [f["name"] for f in foods]
    assert "CarbMaster Vanilla Milk" in names and "Bagel" in names
    milk = next(f for f in foods if f["name"] == "CarbMaster Vanilla Milk")
    assert milk["last_amount"] == 14.0 and milk["last_unit"] == "Fluid ounce"


# ── logging ──

def test_log_food_counts_and_verifies(api, backend):
    _, gateway, ctx = backend
    result = api.log_food(MILK_ID, amount=12, unit="fl oz", meal_type="lunch",
                          target_date=ctx["today"], pending=False)
    assert result["calories"] == 120.0
    assert result["meal"] == "lunch" and result["pending"] is False
    assert api.get_daily_summary(ctx["today"])["calories_consumed"] == 550.0
    tx = gateway.bundles[-1].transactions[0]
    assert tx.version == 2
    assert len(tx.deleteByIds) == 0


def test_log_food_future_day_is_pending(api, backend):
    _, _, ctx = backend
    tomorrow = ctx["today"] + timedelta(days=1)
    result = api.log_food(SYRUP_ID, amount=1, unit="fl oz", meal_type="lunch",
                          target_date=tomorrow)
    assert result["pending"] is True
    s = api.get_daily_summary(tomorrow)
    assert s["calories_consumed"] == 0.0       # pending doesn't count
    assert s["foods"][0]["pending"] is True


def test_log_items_quicklog(api, backend):
    _, _, ctx = backend
    out = api.log_items([parse_item("2 eggs"),
                         parse_item("lunch: 12 fl oz carbmaster vanilla milk")],
                        None, ctx["today"], pending=False)
    logged = {x["name"]: x for x in out["logged"]}
    assert logged["Egg"]["calories"] == 140.0
    assert logged["CarbMaster Vanilla Milk"]["calories"] == 120.0
    assert out["day"]["calories_consumed"] == 690.0


def test_log_items_bad_item_writes_nothing(api, backend):
    _, gateway, ctx = backend
    with pytest.raises(LookupError):
        api.log_items([parse_item("2 eggs"), parse_item("qqq zzz nonexistent")],
                      None, ctx["today"], pending=False)
    assert gateway.bundles == []               # planning happens before any write


def test_log_items_partial_failure(api, backend, monkeypatch):
    _, gateway, ctx = backend
    real_send = gateway.send_bundle
    calls = {"n": 0}

    def flaky(build, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise LoseItError("gateway exploded")
        return real_send(build, **kwargs)

    monkeypatch.setattr(gateway, "send_bundle", flaky)
    with pytest.raises(PartialLogError) as excinfo:
        api.log_items([parse_item("2 eggs"), parse_item("1 egg")],
                      None, ctx["today"], pending=False)
    assert len(excinfo.value.logged) == 1


# ── write verification & conflict handling (Dec 16, 2026 fix pass) ──

def _tracking_refresh(api, monkeypatch, events, heads):
    """Wrap the store's refresh so each call is recorded in `events` and
    leaves the meta at the next token from `heads` — standing in for a
    delta pull (or full download) that lands on the server head."""
    real_refresh = api._store.refresh

    def refresh(force_download=False):
        path = real_refresh(force_download=force_download)
        token = next(heads)
        api._store._write_meta(sync_token=token)
        events.append(("refresh", force_download, token))
        return path

    monkeypatch.setattr(api._store, "refresh", refresh)


def test_send_refreshes_then_carries_the_head_token(api, backend, monkeypatch):
    """A write is based on the server head at send time, not on a
    snapshot token the TTL cache may have let go stale."""
    _, gateway, ctx = backend
    api.get_daily_summary(ctx["today"])          # prime the snapshot + meta
    api._store._write_meta(sync_token=424242)    # stale: the head moved on
    events: list = []
    _tracking_refresh(api, monkeypatch, events, iter([500001, 500002, 500003]))
    real_send = gateway.send_bundle

    def send(build, **kwargs):
        events.append(("send", kwargs.get("token")))
        return real_send(build, **kwargs)

    monkeypatch.setattr(gateway, "send_bundle", send)
    api.log_food(EGG_ID, amount=1, unit="each", meal_type="lunch",
                 target_date=ctx["today"], pending=False)
    assert events[:2] == [("refresh", False, 500001), ("send", 500001)]
    assert gateway.sent_tokens == [500001]


def test_send_unacked_resyncs_and_retries_once(api, backend, monkeypatch):
    """The gateway's silent drop (HTTP 200, our txid not acked): force a
    full download, rebuild a fresh transaction, and retry with the
    post-resync token — which then lands and verifies."""
    _, gateway, ctx = backend
    before = api.get_daily_summary(ctx["today"])["calories_consumed"]
    events: list = []
    _tracking_refresh(api, monkeypatch, events, iter([600001, 600002, 600003, 600004]))
    real_send = gateway.send_bundle
    txids = iter([1_900_000_001, 1_900_000_002])
    real_new_tx = gateway.new_transaction
    calls = {"n": 0}

    def new_transaction(bundle, txid=None):
        return real_new_tx(bundle, txid=next(txids))

    def send(build, **kwargs):
        calls["n"] += 1
        events.append(("send", kwargs.get("token")))
        if calls["n"] == 1:                      # dropped: nothing acked, nothing stored
            from loseit.client import mobile as m
            build(m.proto_classes()["request"]())
            return [], 999
        return real_send(build, **kwargs)

    monkeypatch.setattr(gateway, "new_transaction", new_transaction)
    monkeypatch.setattr(gateway, "send_bundle", send)
    api.log_food(EGG_ID, amount=1, unit="each", meal_type="lunch",
                 target_date=ctx["today"], pending=False)
    assert events[:4] == [("refresh", False, 600001), ("send", 600001),
                          ("refresh", True, 600002), ("send", 600002)]
    assert gateway.sent_tokens == [600002]
    assert [tx.transactionId for tx in gateway.bundles[-1].transactions] == [1_900_000_002]
    assert api.get_daily_summary(ctx["today"])["calories_consumed"] == before + 70.0


def test_send_unacked_twice_raises(api, backend, monkeypatch):
    _, gateway, ctx = backend
    before = api.get_daily_summary(ctx["today"])["calories_consumed"]
    events: list = []
    _tracking_refresh(api, monkeypatch, events, iter(range(700001, 700010)))

    def dropping(build, **kwargs):
        from loseit.client import mobile as m
        events.append(("send", kwargs.get("token")))
        build(m.proto_classes()["request"]())
        return [], 999

    monkeypatch.setattr(gateway, "send_bundle", dropping)
    with pytest.raises(LoseItError, match="did not acknowledge the write"):
        api.log_food(EGG_ID, amount=1, unit="each", meal_type="lunch",
                     target_date=ctx["today"], pending=False)
    assert [e for e in events if e[0] == "send"] == [("send", 700001), ("send", 700002)]
    assert ("refresh", True, 700002) in events
    assert api.get_daily_summary(ctx["today"])["calories_consumed"] == before


def test_send_conflict_refreshes_and_refuses(api, backend, monkeypatch):
    from loseit.client import mobile
    _, gateway, ctx = backend
    before = api.get_daily_summary(ctx["today"])["calories_consumed"]

    def conflict(build, **kwargs):
        raise mobile.SyncConflictError("409")

    monkeypatch.setattr(gateway, "send_bundle", conflict)
    with pytest.raises(LoseItError, match="changed in the app"):
        api.log_food(EGG_ID, amount=1, unit="each", meal_type="lunch",
                     target_date=ctx["today"], pending=False)
    assert api.get_daily_summary(ctx["today"])["calories_consumed"] == before


def test_send_verifies_against_server_state_not_local_copy(api, backend, monkeypatch):
    _, gateway, ctx = backend

    def dropping(build, **kwargs):
        req_holder = {}
        from loseit.client import mobile as m
        req = m.proto_classes()["request"]()
        build(req)
        return [tx.transactionId for tx in req.transactions], 999

    monkeypatch.setattr(gateway, "send_bundle", dropping)
    with pytest.raises(LoseItError, match="did not appear in the server's data"):
        api.log_food(EGG_ID, amount=1, unit="each", meal_type="lunch",
                     target_date=ctx["today"], pending=False)


def test_log_snack_slot(api, backend):
    _, _, ctx = backend
    result = api.log_food(EGG_ID, amount=1, unit="each", meal_type="afternoon-snacks",
                          target_date=ctx["today"], pending=False)
    assert result["meal"] == "snacks" and result["snack_slot"] == "afternoon"
    s = api.get_daily_summary(ctx["today"])
    slots = {f["entry_id"]: f["snack_slot"] for f in s["foods"] if f["meal"] == "snacks"}
    assert slots[result["entry_id"]] == "afternoon"


@pytest.mark.parametrize("slot_name, slot_idx", [
    ("early", 0), ("morning", 1), ("afternoon", 2), ("late", 3),
])
def test_log_plain_snacks_assigns_time_of_day_slot(api, backend, monkeypatch, slot_name, slot_idx):
    import loseit.client.api as api_mod
    from loseit.client.parse import parse_item

    _, gateway, ctx = backend
    monkeypatch.setattr(api_mod, "default_snack_slot", lambda hour=None: slot_name)

    plans = api.plan_items([parse_item("snacks: 1 egg")], meal=None, target_date=ctx["today"])
    assert plans[0]["meal"] == f"{slot_name}-snacks"

    out = api.log_items([parse_item("snacks: 1 egg")], meal=None, target_date=ctx["today"],
                        pending=False)
    entry = out["logged"][0]
    assert entry["meal"] == "snacks"
    assert entry["snack_slot"] == slot_name

    tx = gateway.bundles[-1].transactions[0]
    slot_evs = [ev for ev in tx.entityValues if ev.name == "FoodLogTypeExtra"]
    assert len(slot_evs) == 1
    assert slot_evs[0].value == str(slot_idx)
    assert slot_evs[0].deleted is False

    s = api.get_daily_summary(ctx["today"])
    slots = {f["entry_id"]: f["snack_slot"] for f in s["foods"] if f["meal"] == "snacks"}
    assert slots[entry["entry_id"]] == slot_name


@pytest.mark.parametrize("day_offset", [-1, 1])
def test_log_plain_snacks_non_today_leaves_slotless(api, backend, monkeypatch, day_offset):
    import loseit.client.api as api_mod
    from loseit.client.parse import parse_item

    _, gateway, ctx = backend
    monkeypatch.setattr(api_mod, "default_snack_slot", lambda hour=None: "late")
    other_day = ctx["today"] + timedelta(days=day_offset)

    # plan_items / log_items with plain snacks on yesterday or tomorrow: no auto-slot
    plans = api.plan_items([parse_item("snacks: 1 egg")], meal=None, target_date=other_day)
    assert plans[0]["meal"] == "snacks"

    out = api.log_items([parse_item("snacks: 1 egg")], meal=None, target_date=other_day,
                        pending=False)
    entry = out["logged"][0]
    assert entry["meal"] == "snacks"
    assert entry["snack_slot"] is None
    tx = gateway.bundles[-1].transactions[0]
    assert [ev for ev in tx.entityValues if ev.name == "FoodLogTypeExtra"] == []

    # log_food directly with plain snacks on non-today: also no auto-slot
    direct = api.log_food(EGG_ID, amount=1, unit="each", meal_type="snacks",
                          target_date=other_day, pending=False)
    assert direct["meal"] == "snacks"
    assert direct["snack_slot"] is None

    # Explicit slot on yesterday/tomorrow still writes the requested slot
    explicit = api.log_items([parse_item("morning snacks: 1 egg")], meal=None,
                             target_date=other_day, pending=False)
    assert explicit["logged"][0]["meal"] == "snacks"
    assert explicit["logged"][0]["snack_slot"] == "morning"


@pytest.mark.parametrize("prefix, expected_slot", [
    ("early snacks: 1 egg", "early"),
    ("morning snack: 1 egg", "morning"),
    ("afternoon snacks: 1 egg", "afternoon"),
    ("late snack: 1 egg", "late"),
])
def test_log_space_snack_prefix(api, backend, prefix, expected_slot):
    from loseit.client.parse import parse_item

    _, _, ctx = backend
    out = api.log_items([parse_item(prefix)], meal=None, target_date=ctx["today"], pending=False)
    entry = out["logged"][0]
    assert entry["meal"] == "snacks"
    assert entry["snack_slot"] == expected_slot
    s = api.get_daily_summary(ctx["today"])
    slots = {f["entry_id"]: f["snack_slot"] for f in s["foods"] if f["meal"] == "snacks"}
    assert slots[entry["entry_id"]] == expected_slot


# ── edit / delete / copy ──

def test_edit_amount(api, backend):
    _, _, ctx = backend
    milk_id = ctx["ids"]["milk"].hex()
    out = api.edit_entry(milk_id, ctx["today"], amount=8, unit="fl oz")
    assert out["updated"]["calories"] == 80.0
    assert out["day"]["calories_consumed"] == 370.0


def test_edit_amount_without_unit_uses_the_logged_unit(api, backend):
    # --amount alone means "in the logged unit" (the --help contract):
    # the milk entry is logged in Fluid ounces, so 8 = 8 fl oz = 80 cal.
    # The old code sized it as 8 of the default serving (a Cup) = 640.
    _, _, ctx = backend
    milk_id = ctx["ids"]["milk"].hex()
    out = api.edit_entry(milk_id, ctx["today"], amount=8)
    assert out["updated"]["calories"] == 80.0
    assert out["updated"]["amount"] == 8.0
    assert out["updated"]["unit"] == "Fluid ounce"


def test_edit_swap_amount_without_unit_uses_the_logged_unit(api, backend):
    # Same contract on a food swap: the syrup entry is logged as
    # 1 Fluid ounce; --food milk --amount 8 (no --unit) is 8 fl oz of
    # milk = 80 cal, not 8 servings of milk's default (Cup) = 640.
    _, _, ctx = backend
    syrup_id = ctx["ids"]["syrup"].hex()
    out = api.edit_entry(syrup_id, ctx["today"], food="milk", amount=8)
    assert out["updated"]["status"] == "replaced"
    assert out["updated"]["name"] == "CarbMaster Vanilla Milk"
    assert out["updated"]["calories"] == 80.0


def test_edit_meal_drops_snack_slot(api, backend):
    _, _, ctx = backend
    snack_id = ctx["ids"]["snack_egg"].hex()
    out = api.edit_entry(snack_id, ctx["today"], meal="breakfast")
    assert out["updated"]["meal"] == "breakfast"
    assert out["updated"]["snack_slot"] is None


@pytest.mark.parametrize("meal_arg, expected_slot", [
    ("early snacks", "early"),
    ("morning snack", "morning"),
    ("afternoon snacks", "afternoon"),
    ("afternoon-snacks", "afternoon"),
    ("late-snack", "late"),
])
def test_edit_meal_into_named_snack_slot(api, backend, meal_arg, expected_slot):
    _, _, ctx = backend
    egg_id = ctx["ids"]["egg"].hex()
    out = api.edit_entry(egg_id, ctx["today"], meal=meal_arg)
    assert out["updated"]["meal"] == "snacks"
    assert out["updated"]["snack_slot"] == expected_slot
    s = api.get_daily_summary(ctx["today"])
    by_id = {f["entry_id"]: f for f in s["foods"]}
    assert by_id[egg_id]["meal"] == "snacks"
    assert by_id[egg_id]["snack_slot"] == expected_slot


def test_edit_meal_switches_snack_slot_and_drops_early_slot(api, backend):
    _, _, ctx = backend
    snack_id = ctx["ids"]["snack_egg"].hex()
    # morning (1) -> early (0) using space form
    out = api.edit_entry(snack_id, ctx["today"], meal="early snacks")
    assert out["updated"]["meal"] == "snacks"
    assert out["updated"]["snack_slot"] == "early"
    # early (0) -> breakfast must drop slot 0 (not misread 0 as falsy)
    out = api.edit_entry(snack_id, ctx["today"], meal="breakfast")
    assert out["updated"]["meal"] == "breakfast"
    assert out["updated"]["snack_slot"] is None


def test_edit_meal_to_plain_snacks_assigns_slot_for_non_snack_and_keeps_existing(api, backend, monkeypatch):
    import loseit.client.api as api_mod

    _, _, ctx = backend
    monkeypatch.setattr(api_mod, "default_snack_slot", lambda hour=None: "afternoon")

    # Non-snack moved to plain "snacks" gets the time-of-day slot
    egg_id = ctx["ids"]["egg"].hex()
    out = api.edit_entry(egg_id, ctx["today"], meal="snacks")
    assert out["updated"]["meal"] == "snacks"
    assert out["updated"]["snack_slot"] == "afternoon"

    # Existing morning snack edited with plain "snacks" keeps its morning slot
    snack_id = ctx["ids"]["snack_egg"].hex()
    out = api.edit_entry(snack_id, ctx["today"], meal="snacks")
    assert out["updated"]["meal"] == "snacks"
    assert out["updated"]["snack_slot"] == "morning"


def test_edit_meal_plain_snacks_non_today_leaves_slotless(api, backend, monkeypatch):
    import loseit.client.api as api_mod

    _, _, ctx = backend
    monkeypatch.setattr(api_mod, "default_snack_slot", lambda hour=None: "late")
    yesterday = ctx["today"] - timedelta(days=1)

    # Yesterday's entry edited to plain "snacks" stays slotless
    bagel_id = ctx["ids"]["bagel"].hex()
    out = api.edit_entry(bagel_id, yesterday, meal="snacks")
    assert out["updated"]["meal"] == "snacks"
    assert out["updated"]["snack_slot"] is None

    # Explicit slot on yesterday still works
    out = api.edit_entry(bagel_id, yesterday, meal="morning snacks")
    assert out["updated"]["meal"] == "snacks"
    assert out["updated"]["snack_slot"] == "morning"

    # Today's entry moved to yesterday with plain "snacks" stays slotless
    egg_id = ctx["ids"]["egg"].hex()
    out = api.edit_entry(egg_id, ctx["today"], meal="snacks", move_to=yesterday)
    assert out["updated"]["meal"] == "snacks"
    assert out["updated"]["snack_slot"] is None

    # Yesterday's slotless entry moved to today with plain "snacks" auto-slots
    out = api.edit_entry(egg_id, yesterday, meal="snacks", move_to=ctx["today"])
    assert out["updated"]["meal"] == "snacks"
    assert out["updated"]["snack_slot"] == "late"


def test_copy_and_delete_accept_space_snack_slots(api, backend, monkeypatch):
    import loseit.client.api as api_mod

    _, _, ctx = backend
    monkeypatch.setattr(api_mod, "default_snack_slot", lambda hour=None: "late")
    yesterday = ctx["today"] - timedelta(days=1)

    # Copy into space-form slot
    out = api.copy_entries(yesterday, ctx["today"], to_meal="afternoon snacks")
    assert out["copied"][0]["meal"] == "snacks"
    assert out["copied"][0]["snack_slot"] == "afternoon"

    # Copy into plain snacks gets time-of-day slot
    out_plain = api.copy_entries(yesterday, ctx["today"], to_meal="snacks")
    assert out_plain["copied"][0]["meal"] == "snacks"
    assert out_plain["copied"][0]["snack_slot"] == "late"

    # Delete filtering by space-form slot only deletes that slot
    deleted = api.delete_entries(ctx["today"], all_entries=True, meal="afternoon snacks")
    assert len(deleted["deleted"]) == 1
    assert deleted["deleted"][0]["snack_slot"] == "afternoon"

    # Delete filtering by plain "snacks" still matches all remaining snack slots
    deleted_all = api.delete_entries(ctx["today"], all_entries=True, meal="snacks")
    assert {d["snack_slot"] for d in deleted_all["deleted"]} == {"morning", "late"}


@pytest.mark.parametrize("day_offset", [-1, 1])
def test_copy_plain_snacks_non_today_leaves_slotless(api, backend, monkeypatch, day_offset):
    import loseit.client.api as api_mod

    _, _, ctx = backend
    monkeypatch.setattr(api_mod, "default_snack_slot", lambda hour=None: "late")
    other_day = ctx["today"] + timedelta(days=day_offset)

    # Copy to yesterday/tomorrow with plain "snacks" stays slotless
    out = api.copy_entries(ctx["today"], other_day, meal="lunch", to_meal="snacks")
    assert out["copied"][0]["meal"] == "snacks"
    assert out["copied"][0]["snack_slot"] is None

    # Copy to yesterday/tomorrow with explicit slot sets that slot
    out_explicit = api.copy_entries(ctx["today"], other_day, meal="lunch",
                                    to_meal="morning snacks")
    assert out_explicit["copied"][0]["meal"] == "snacks"
    assert out_explicit["copied"][0]["snack_slot"] == "morning"


def test_edit_swap_food(api, backend):
    _, _, ctx = backend
    egg_id = ctx["ids"]["egg"].hex()
    out = api.edit_entry(egg_id, ctx["today"], food="bagel")
    assert out["updated"]["status"] == "replaced"
    assert out["updated"]["name"] == "Bagel"
    assert out["updated"]["calories"] == 460.0   # kept amount: 2 Each
    assert out["updated"]["replaced"]["name"] == "Egg"


def test_edit_move_day(api, backend):
    _, _, ctx = backend
    syrup_id = ctx["ids"]["syrup"].hex()
    yesterday = ctx["today"] - timedelta(days=1)
    out = api.edit_entry(syrup_id, ctx["today"], move_to=yesterday)
    assert out["updated"]["date"] == yesterday.isoformat()
    assert out["day"]["calories_consumed"] == 310.0
    assert out["from_day"]["calories_consumed"] == 350.0


def test_delete_entry(api, backend):
    _, gateway, ctx = backend
    syrup_id = ctx["ids"]["syrup"].hex()
    out = api.delete_entries(ctx["today"], [syrup_id])
    assert [d["name"] for d in out["deleted"]] == ["Sugar Cookie Syrup"]
    assert out["day"]["calories_consumed"] == 350.0
    tx = gateway.bundles[-1].transactions[0]
    assert tx.foodLogEntries[0].context.deleted is True
    assert len(tx.deleteByIds) == 0            # tombstones only, never deleteByIds


def test_delete_all_for_meal(api, backend):
    _, _, ctx = backend
    out = api.delete_entries(ctx["today"], all_entries=True, meal="breakfast")
    assert len(out["deleted"]) == 2
    assert out["day"]["calories_consumed"] == 150.0


def test_copy_entries(api, backend):
    _, _, ctx = backend
    yesterday = ctx["today"] - timedelta(days=1)
    out = api.copy_entries(yesterday, ctx["today"])
    assert [c["name"] for c in out["copied"]] == ["Bagel"]
    assert out["day"]["calories_consumed"] == 660.0


# ── custom foods ──

def test_create_custom_food_then_log_it(api, backend):
    _, gateway, ctx = backend
    food = api.create_custom_food(
        "Test Food Alpha",
        {"calories": 150, "protein_g": 6, "carbs_g": 20, "fat_g": 5,
         "saturated_fat_g": 1.5, "cholesterol_mg": 10, "sodium_mg": 200,
         "fiber_g": 2, "sugar_g": 8})
    assert food["name"] == "Test Food Alpha"
    assert food["nutrients_per_serving"]["calories"] == 150.0
    assert food["nutrients_per_serving"]["protein_g"] == 6.0
    assert food["servings"] == [{"amount": 1.0, "unit": "Serving", "calories": 150.0}]
    # the food is in the account's database and searchable/loggable
    assert api.search_foods("test food alpha")[0]["food_id"] == food["food_id"]
    result = api.log_food(food["food_id"], meal_type="lunch",
                          target_date=ctx["today"])
    assert result["calories"] == 150.0
    summary = api.get_daily_summary(ctx["today"])
    names = {f["name"] for f in summary["foods"]}
    assert "Test Food Alpha" in names


def test_create_custom_food_requires_calories(api):
    with pytest.raises(ValueError, match="calories"):
        api.create_custom_food("No Cal Food", {"protein_g": 5})


def test_recents_stay_with_their_account(tmp_path):
    """Two APIs on two accounts sharing one config dir: the second
    account's refresh must not prune the first account's recents."""
    import sqlite3
    from types import SimpleNamespace

    class GatewayFor(FakeGateway):
        def __init__(self, db_path, user_id):
            super().__init__(db_path)
            self._user_id = user_id

        def session(self):
            return SimpleNamespace(user_id=self._user_id)

    ctx = build_fixture_db(tmp_path / "a.sqlite")
    api_a = LoseItAPI(client=GatewayFor(tmp_path / "a.sqlite", 4242))
    api_a.get_daily_summary(ctx["today"])       # records A's recents
    from loseit.client.recent import RecentFoods
    assert RecentFoods.load("4242").ranked()

    build_fixture_db(tmp_path / "b.sqlite")
    con = sqlite3.connect(tmp_path / "b.sqlite")
    con.execute("DELETE FROM FoodLogEntries")   # B's diary is empty
    con.commit()
    con.close()
    api_b = LoseItAPI(client=GatewayFor(tmp_path / "b.sqlite", 7777))
    assert api_b.recent_foods(refresh=True) == []
    assert RecentFoods.load("4242").ranked()    # A's cache untouched
    assert RecentFoods.load("7777").ranked() == []


# ── weight / helpers ──

def test_weight_history(api):
    history = api.get_weight_history(30)
    assert [h["weight"] for h in history] == [218.0, 216.6]


def test_meal_parsing():
    assert parse_meal("lunch") == ("lunch", None)
    assert parse_meal("snack") == ("snacks", None)
    assert parse_meal("snacks") == ("snacks", None)
    assert parse_meal("morning-snacks") == ("snacks", 1)
    assert parse_meal("morning-snack") == ("snacks", 1)
    assert parse_meal("morning snacks") == ("snacks", 1)
    assert parse_meal("Afternoon Snack") == ("snacks", 2)
    assert parse_meal("early snacks") == ("snacks", 0)
    assert parse_meal("late snacks") == ("snacks", 3)
    with pytest.raises(ValueError):
        parse_meal("brunch")
    assert default_pending(date.today() + timedelta(days=1)) is True
    assert default_pending(date.today()) is False


def test_measure_helpers():
    assert measure_name(10) == "Fluid ounce"
    assert find_measure("fl oz") == 10
    assert find_measure("g") == 8
