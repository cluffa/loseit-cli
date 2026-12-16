"""Weight writes through the gateway (RecordedWeights upsert by date)."""
from datetime import date, timedelta

import pytest

from loseit.client.api import LoseItAPI
from tests.mobile_fakes import FakeGateway, build_fixture_db


@pytest.fixture
def api(tmp_path):
    build_fixture_db(tmp_path / "server.sqlite")
    return LoseItAPI(client=FakeGateway(tmp_path / "server.sqlite"))


def test_log_and_delete_weight(api):
    today = date.today()
    out = api.log_weight(199.5, today)
    assert out == {"date": today.isoformat(), "weight": 199.5}
    history = api.get_weight_history(1, end=today)
    assert history[-1] == {"date": today.isoformat(), "weight": 199.5}
    # Upsert: a second weigh-in the same day replaces the first
    api.log_weight(198.9, today)
    history = api.get_weight_history(1, end=today)
    assert [h["weight"] for h in history] == [198.9]
    gone = api.delete_weight(today)
    assert gone["deleted"] is True
    assert api.get_weight_history(1, end=today) == []


def test_delete_missing_weight(api):
    with pytest.raises(LookupError):
        api.delete_weight(date.today() - timedelta(days=3))


def test_log_weight_validates(api):
    with pytest.raises(ValueError):
        api.log_weight(0)
