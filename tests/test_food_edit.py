"""Food backups and editing: faithful GObject serialization, the backup
file lifecycle, and edit/restore against a fake in-memory saveFood.

No network: `api.call` is replaced with a fake that serves getFood from a
food built here (the recorded pie response, re-keyed and with its nutrient
map trimmed to the sparse set the real Sugar Cookie Syrup ships) and
records saveFood.
"""
import json
import stat
from pathlib import Path

import pytest

from loseit.client.api import LoseItAPI, LoseItError, key_to_hex, summarize_food
from loseit.client.gwt_schema import (
    GEnum, RequestEncoder, ResponseDecoder, RpcCall, box, data_to_gobject,
    gobject_to_data,
)
from loseit.client.recent import RecentFoods
from loseit.client.session import Session, SessionStore

FIXTURES = Path(__file__).parent / "fixtures"
TYPES = json.loads((FIXTURES / "gwt_schema.json").read_text())["types"]
SYRUP = "1234567890abcdef1234567890abcdef"   # placeholder id for a sparse-map food
SPARSE = {0: 80.0, 1: 29.5735, 10: 20.0, 12: 20.0}   # cal, mL basis, carbs, sugar
FULL = {**SPARSE, 3: 0.0, 4: 0.0, 8: 0.0, 9: 0.0, 11: 0.0, 13: 0.0}


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text().strip()


def make_syrup(api) -> object:
    """The recorded getFood food, re-keyed as the syrup with a sparse map."""
    food = ResponseDecoder(TYPES).decode(fixture("getFood_response_01.txt")).fields[3]
    ident = food.fields[0]
    ident.fields[3] = "Sugar Cookie Syrup"
    ident.fields[4] = "Starbucks"
    ident.fields[9] = api.key(SYRUP)
    double = api.sig("java.lang.Double")
    pairs = food.fields[1].fields[2].fields
    by_ordinal = {k.ordinal: k for k, _ in pairs}
    food.fields[1].fields[2].fields = [
        (by_ordinal.get(o) or GEnum("FoodMeasurement", o, api.sig("FoodMeasurement")),
         box(v, double)) for o, v in SPARSE.items()]
    return food


class FakeFoods:
    """Stands in for LoseItAPI.call: getFood / saveFood over one stored food."""

    def __init__(self, api, food):
        self.api = api
        self.food = food
        self.calls = []

    def __call__(self, method, *params, overload=None):
        self.calls.append((method, params))
        if method == "getFood":
            assert key_to_hex(params[1]) == SYRUP
            return self.food
        if method == "saveFood":
            self.food = params[1]
            return box(1, self.api.sig("java.lang.Integer"))
        raise AssertionError(f"unexpected call {method}")

    def methods(self):
        return [m for m, _ in self.calls]


@pytest.fixture
def api(monkeypatch):
    SessionStore.save(Session(user_id=12345678, username="test", cookies={"liauth": "x"}))
    recent = RecentFoods()
    recent.mark_refreshed()
    recent.save()
    api = LoseItAPI()
    fake = FakeFoods(api, make_syrup(api))
    monkeypatch.setattr(api, "call", fake)
    api.fake = fake
    return api


class TestSerialization:
    def test_round_trip_is_faithful(self, api):
        food = api.fake.food
        data = gobject_to_data(food)
        rebuilt = data_to_gobject(json.loads(json.dumps(data)))
        assert gobject_to_data(rebuilt) == data

    def test_rebuilt_object_encodes_identically(self, api):
        food = api.fake.food
        rebuilt = data_to_gobject(json.loads(json.dumps(gobject_to_data(food))))
        api._prepare_food_save()
        types = api.schema["methods"]["saveFood"][0]
        enc = RequestEncoder(api.schema["types"])
        body = lambda f: enc.encode(RpcCall("saveFood", types, [api.token(), f],
                                            "base", "hash", "svc"))
        assert body(rebuilt) == body(food)

    def test_synthesized_ser_matches_extracted(self, api):
        for name in ("FoodIdentifier", "FoodNutrients", "FoodServingSize",
                     "java.util.HashMap", "SimplePrimaryKey", "[B"):
            sig = api.sig(name)
            spec = api.schema["types"][sig]
            assert spec["ser"] is not None
            assert LoseItAPI._synthesized_ser(spec["de"]) == spec["ser"], name


class TestBackup:
    def test_backup_writes_faithful_json(self, api, tmp_path):
        result = api.backup_food(SYRUP)
        path = Path(result["backup"])
        assert path.parent == tmp_path / "food-backups"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        payload = json.loads(path.read_text())
        assert payload["food_id"] == SYRUP
        rebuilt = data_to_gobject(payload["food"])
        assert api._nutrient_map(rebuilt) == SPARSE
        assert key_to_hex(rebuilt.fields[0].fields[9]) == SYRUP


class TestEdit:
    def test_adds_missing_nutrients_and_verifies(self, api):
        original = api.fake.food
        result = api.edit_food(SYRUP, nutrients={
            "fat_g": 0, "saturated_fat_g": 0, "cholesterol_mg": 0,
            "sodium_mg": 0, "fiber_g": 0, "protein_g": 0})
        assert result["nutrient_keys_before"] == sorted(SPARSE)
        assert result["nutrient_keys_after"] == sorted(FULL)
        assert api._nutrient_map(api.fake.food) == FULL
        # existing values and servings untouched
        after = summarize_food(api.fake.food)
        assert after["nutrients_per_serving"]["calories"] == \
            result["before"]["nutrients_per_serving"]["calories"]
        assert after["servings"] == result["before"]["servings"]
        # the cached original object was not mutated by the edit
        assert api._nutrient_map(original) == SPARSE
        # backup was written before the save
        assert Path(result["backup"]).exists()
        assert api.fake.methods() == ["getFood", "saveFood", "getFood"]

    def test_sets_existing_value_and_adds_serving(self, api):
        result = api.edit_food(SYRUP, nutrients={"sugar_g": 21.0},
                               add_servings=[(1.0, "Fluid ounce")])
        assert api._nutrient_map(api.fake.food)[12] == 21.0
        units = [s["unit"] for s in result["after"]["servings"]]
        assert "Fluid ounce" in units

    def test_unknown_nutrient_rejected(self, api):
        with pytest.raises(ValueError, match="Unknown nutrients"):
            api.edit_food(SYRUP, nutrients={"vitamin_c": 5})
        assert api.fake.calls == []

    def test_nothing_to_edit_rejected(self, api):
        with pytest.raises(ValueError, match="Nothing to edit"):
            api.edit_food(SYRUP)
        assert api.fake.calls == []


class TestRestore:
    def test_restore_undoes_an_edit(self, api, tmp_path):
        backup = api.backup_food(SYRUP)
        api.edit_food(SYRUP, nutrients={"protein_g": 0, "sodium_mg": 0})
        assert api._nutrient_map(api.fake.food) != SPARSE
        result = api.restore_food(backup["backup"])
        assert api._nutrient_map(api.fake.food) == SPARSE
        assert result["restored_from"] == backup["backup"]
        assert Path(result["safety_backup"]).exists()
        backups = list((tmp_path / "food-backups").glob("*.json"))
        assert len(backups) == 3   # standalone + edit's + restore's safety


class TestSaveFoodRejection:
    def test_server_rejection_is_translated(self, api, monkeypatch):
        def reject(method, *params, overload=None):
            raise LoseItError("LoseIt rejected the call: "
                              "IncompatibleRemoteServiceException even with the "
                              "current app version")
        monkeypatch.setattr(api, "call", reject)
        with pytest.raises(LoseItError, match="no saveFood method"):
            api.save_food(api.fake.food)
