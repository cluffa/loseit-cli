"""Food backups on the mobile backend: the backup is a snapshot dump
(ActiveFoods row + serving options + derived per-base nutrients), and
edit/restore refuse cleanly — the gateway's food-write shape is
unverified, so no food save is ever attempted."""
import json
import stat
from pathlib import Path

import pytest

from loseit.client.api import LoseItAPI, LoseItError
from tests.mobile_fakes import MILK_ID, FakeGateway, build_fixture_db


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


def test_edit_food_backs_up_then_refuses(api):
    with pytest.raises(LoseItError, match="can't save foods"):
        api.edit_food(MILK_ID[:8], nutrients={"protein_g": 0.0})
    backups = list((Path(api._food_backup_dir())).glob("*.json"))
    assert len(backups) == 1            # the backup was still written first


def test_restore_food_refuses(api, tmp_path):
    fake = tmp_path / "backup.json"
    fake.write_text("{}")
    with pytest.raises(LoseItError, match="can't save foods"):
        api.restore_food(str(fake))
