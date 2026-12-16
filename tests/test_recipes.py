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


def test_create_recipe(api):
    from loseit.client.parse import parse_item
    items = [parse_item("8 ounces cream cheese"), parse_item("2 cups granulated sugar")]
    r = api.create_recipe("Test Frosting", 18, "Beat until smooth.", items,
                          icon="Cream", auto_icon=False)
    assert r["name"] == "Test Frosting"
    assert r["icon"] == "Cream"
    assert r["servings"] == 18.0
    assert r["calories_per_serving"] == round((800.0 + 1440.0) / 18, 1)
    assert len(r["ingredients"]) == 2
    # The recipe is a loggable food now
    info = api.get_food(r["recipe_id"][:8])
    assert info["name"] == "Test Frosting"
    logged = api.log_food(r["recipe_id"], servings=1, meal_type="snacks")
    assert logged["calories"] == round((800.0 + 1440.0) / 18, 1)


def test_create_recipe_needs_ingredients(api):
    with pytest.raises(ValueError):
        api.create_recipe("X", 4, "", [])


def test_delete_recipe(api):
    out = api.delete_recipe("frosting")
    assert out["deleted"]["name"] == "Classic Cream Cheese Frosting"
    assert api.list_recipes() == []
    assert len(api.list_recipes(all_versions=True)) == 1   # tombstone kept as a version


def test_set_recipe_icon(api):
    out = api.set_recipe_icon("frosting", "Cake")
    assert out["icon"] == "Cake"
    assert out["previous_icon"] == "Cream"
    assert api.get_recipe("frosting")["icon"] == "Cake"
