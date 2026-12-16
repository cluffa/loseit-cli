"""Live fitnow food search: proto mapping, search merging, and logging
a search-only food (which registers it in the user's database in the
same bundle). All offline — a stub fitnow client and the fake gateway.
"""
import pytest

from loseit.client import fitnow
from loseit.client.api import LoseItAPI
from tests.mobile_fakes import FakeGateway, build_fixture_db

BANANA_ID = "512c00c3b4ec45f2895b9202e3aeba2e"   # the real database uid


def banana_food():
    """A fitnow Food proto for a medium banana, as the live service
    returns it (nutrients per 100 g batch; serving quantities are
    amounts of the measure per batch)."""
    food = fitnow._proto_classes()["food"]()
    food.unique_id = bytes.fromhex(BANANA_ID)
    food.name = "Banana, Medium, 7\" - 7 7/8\" Long"
    food.category = "Banana"
    food.language_tag = "en-US"
    for key, value in {"energy": 89.0, "protein": 1.09, "carbohydrate": 22.84,
                       "sugar": 12.23, "fiber": 2.6, "fat": 0.33, "sodium": 1.0,
                       "weight": 100.0}.items():
        food.nutrients.values[key] = value
    size = food.serving_sizes.add()
    size.food_measure_type = 8    # GRAM
    size.quantity = 100.0
    size = food.serving_sizes.add()
    size.food_measure_type = 5    # EACH
    size.quantity = 0.8474576271186441
    return food


class StubFitNow:
    def __init__(self, foods):
        self._foods = foods
        self.calls = []

    def search(self, query, limit=10, brand=None):
        self.calls.append((query, limit, brand))
        return self._foods[:limit]

    def barcode(self, code):
        return self._foods[0] if code == "012345678905" else None

    def natural_language(self, text):
        return {"matched": [{"food": self._foods[0], "quantity": 2.0,
                             "measure_id": 5, "measure_name": "Each",
                             "original_text": "2 bananas"}],
                "unmatched": ["a mystery"]}


@pytest.fixture
def api(tmp_path):
    db = tmp_path / "server.sqlite"
    build_fixture_db(db)
    stub = StubFitNow([fitnow.food_model(banana_food())])
    return LoseItAPI(client=FakeGateway(db), fitnow_client=stub), stub


def test_food_model_mapping():
    food = fitnow.food_model(banana_food())
    assert food["food_id"] == BANANA_ID
    assert food["per_base"]["calories"] == 89.0
    assert food["per_base"]["protein_g"] == 1.09
    assert food["default_measure_id"] == 5   # Each preferred over Gram
    options = {o["name"]: o for o in food["options"]}
    assert options["Gram"]["quantity"] == 1.0
    assert options["Gram"]["base_units"] == 0.01        # 1 g = 1/100 batch
    assert options["Each"]["base_units"] == pytest.approx(1.18)   # 118 g banana


def test_search_merges_live_results(api):
    api, stub = api
    results = api.search_foods("banana", limit=10)
    assert [r["food_id"] for r in results] == [BANANA_ID]
    assert results[0]["serving"] == "1 Each"
    assert results[0]["calories"] == 105.0   # 89 / 0.847457 per banana
    assert stub.calls == [("banana", 10, None)]


def test_search_snapshot_wins_on_duplicate(api):
    api, _ = api
    results = api.search_foods("carbmaster milk")
    assert results[0]["name"] == "CarbMaster Vanilla Milk"


def test_get_food_from_live_cache(api):
    api, _ = api
    api.search_foods("banana")
    info = api.get_food(BANANA_ID[:8])
    assert info["name"].startswith("Banana, Medium")
    servings = {s["unit"]: s for s in info["servings"]}
    assert servings["Each"]["calories"] == 105.0


def test_log_live_food_registers_it(api):
    api, _ = api
    api.search_foods("banana")
    result = api.log_food(BANANA_ID, amount=1, unit="each", meal_type="breakfast")
    assert result["status"] == "logged"
    assert result["calories"] == 105.0
    # The food is in the snapshot now: a plain snapshot search finds it
    # and a second log does not need the live cache.
    assert api.search_foods("banana")[0]["food_id"] == BANANA_ID
    again = api.log_food(BANANA_ID, amount=100, unit="gram", meal_type="lunch")
    assert again["calories"] == 89.0


def test_barcode_search(api):
    api, _ = api
    hit = api.barcode_search("012345678905")
    assert hit["food_id"] == BANANA_ID
    assert hit["calories"] == 105.0
    assert api.barcode_search("999999999999") is None
    # And the barcode food can be logged by id afterwards
    assert api.log_food(BANANA_ID, amount=1, unit="each",
                        meal_type="breakfast")["calories"] == 105.0


def test_natural_language(api):
    api, _ = api
    out = api.natural_language("2 bananas and a mystery")
    assert out["unmatched"] == ["a mystery"]
    (m,) = out["matched"]
    assert m["food_id"] == BANANA_ID
    assert m["quantity"] == 2.0 and m["unit"] == "Each"
    assert m["calories"] == 210.0


def test_search_brand_filter(api):
    api, stub = api
    assert api.search_foods("milk", brand="Kroger")[0]["brand"] == "Kroger"
    assert stub.calls[-1] == ("milk", 10, "Kroger")
    assert api.search_foods("milk", brand="NoSuchBrand") == []


def test_live_failure_falls_back_to_snapshot(tmp_path):
    class Boom:
        def search(self, query, limit=10):
            raise fitnow.FitNowError("down")

    db = tmp_path / "server.sqlite"
    build_fixture_db(db)
    api = LoseItAPI(client=FakeGateway(db), fitnow_client=Boom())
    assert api.search_foods("egg")[0]["name"] == "Egg"
    assert api.search_foods("zzz-no-match") == []
