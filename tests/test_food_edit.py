"""Food backups, edits and restores on the mobile backend: the backup
is a snapshot dump (ActiveFoods row + serving options + derived
per-base nutrients); edits and restores write the food back as an
ActiveFood upsert through the gateway (the shape proven by live food
search registration), always after a backup."""
import json
import stat
from pathlib import Path

import pytest

from loseit.client.api import LoseItAPI, LoseItError
from tests.mobile_fakes import EGG_ID, MILK_ID, FakeGateway, build_fixture_db


@pytest.fixture
def api(tmp_path):
    build_fixture_db(tmp_path / "server.sqlite")
    return LoseItAPI(client=FakeGateway(tmp_path / "server.sqlite"))


def test_backup_food(api, tmp_path):
    out = api.backup_food(MILK_ID[:8])
    assert out["food_id"] == MILK_ID
    path = Path(out["backup"])
    assert path.parent == tmp_path / "food-backups"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    payload = json.loads(path.read_text())
    assert payload["food"]["active_food"]["Name"] == "CarbMaster Vanilla Milk"
    assert payload["food"]["per_base_nutrients"]["calories"] == 40.0
    units = {o["name"] for o in payload["food"]["serving_options"]}
    assert units == {"Cup", "Fluid ounce"}


def test_edit_food_nutrients(api):
    out = api.edit_food(MILK_ID[:8], nutrients={"protein_g": 0.0, "sodium_mg": 55.0})
    assert out["nutrients_set"] == {"protein_g": 0.0, "sodium_mg": 55.0}
    backups = list((Path(api._food_backup_dir())).glob("*.json"))
    assert len(backups) == 1            # a backup was written first
    info = api.get_food(MILK_ID[:8])
    assert info["nutrients_per_serving"]["protein_g"] == 0.0
    # New logs use the edited definition (day protein drops by the edit)
    logged = api.log_food(MILK_ID, amount=1, unit="cup", meal_type="breakfast")
    assert logged["calories"] == 80.0


def test_edit_food_add_weight_serving(api):
    # Egg offers Grams (50 g = 1 base unit); adding an Ounce serving
    # derives its base units from the gram ratio.
    out = api.edit_food(EGG_ID[:8], add_servings=[(1.0, "ounce")])
    assert "1 Ounce" in out["servings"]
    info = api.get_food(EGG_ID[:8])
    ounce = [s for s in info["servings"] if s["unit"] == "Ounce"][0]
    assert ounce["calories"] == pytest.approx(39.7, abs=0.2)   # 28.35 g of a 50 g egg


def test_restore_food(api):
    before = api.backup_food(MILK_ID[:8])
    api.edit_food(MILK_ID[:8], nutrients={"protein_g": 0.0})
    out = api.restore_food(before["backup"])
    assert out["food_id"] == MILK_ID
    info = api.get_food(MILK_ID[:8])
    assert info["nutrients_per_serving"]["protein_g"] == pytest.approx(26.0, abs=0.1)
