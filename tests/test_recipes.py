"""Recipe reads on the mobile backend (snapshot Recipes +
RecipeIngredients tables), against the fake gateway fixture."""
import pytest

from loseit.client.api import LoseItAPI, LoseItError
from tests.mobile_fakes import FROSTING_ID, FakeGateway, build_fixture_db


@pytest.fixture
def api(tmp_path):
    build_fixture_db(tmp_path / "server.sqlite")
    return LoseItAPI(client=FakeGateway(tmp_path / "server.sqlite"))


def test_list_recipes(api):
    recipes = api.list_recipes()
    assert len(recipes) == 1
    r = recipes[0]
    assert r["recipe_id"] == FROSTING_ID
    assert r["name"] == "Classic Cream Cheese Frosting"
    assert r["icon"] == "Cream"
    assert r["servings"] == 18.0
    assert r["calories_per_serving"] == round((800.0 + 1440.0) / 18, 1)
    assert r["ingredient_count"] == 2
    assert r["current"] is True


def test_list_recipes_query(api):
    assert len(api.list_recipes("frosting")) == 1
    assert api.list_recipes("zzz") == []


def test_get_recipe(api):
    r = api.get_recipe("cream cheese frosting")
    assert r["instructions"] == "Beat until smooth."
    by_name = {i["name"]: i for i in r["ingredients"]}
    assert by_name["Cream Cheese"]["calories"] == 800.0
    assert by_name["Granulated Sugar"]["amount"] == 2.0
    assert api.get_recipe(FROSTING_ID[:8])["recipe_id"] == FROSTING_ID


def test_get_recipe_missing(api):
    with pytest.raises(LookupError):
        api.get_recipe("no such recipe")


def test_recipe_writes_not_supported_yet(api):
    """Recipe writes stay refused until the gateway's recipe transaction
    shape is verified on the test account — no silent GWT-era behavior."""
    with pytest.raises(LoseItError, match="not supported"):
        api.delete_recipe("frosting")
    with pytest.raises(LoseItError, match="not supported"):
        api.create_recipe("X", 4, "", [])
    with pytest.raises(LoseItError, match="not supported"):
        api.set_recipe_icon("frosting", "Cake")
