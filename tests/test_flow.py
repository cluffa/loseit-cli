"""Logging-flow optimizations (Dec 16, 2026): local-first search,
primary-food ranking, parallel-prefetch caching, and the plausibility
guard — the fixes for the day a plain log call priced chicken thighs
at 104 cal and matched 'cooked potato' to perogies."""
import pytest

from loseit.client.api import LoseItAPI, _demote_implausible
from loseit.client.recent import rank_search_results
from tests.mobile_fakes import FakeGateway, build_fixture_db


def _hit(name, category="", brand=""):
    return {"food_id": name, "name": name, "brand": brand, "category": category}


def test_rank_prefers_the_food_the_query_is_about():
    results = [
        _hit("Perogies, Potato Cheese, Cooked from Frozen", "Perogies"),
        _hit("Potatoes, boiled with skin", "Potato"),
        _hit("Potato Chips, Kettle Cooked", "Potato Chips"),
    ]
    ranked = rank_search_results("cooked potato", results)
    assert ranked[0]["name"] == "Potatoes, boiled with skin"


def test_rank_keeps_carrot_preference():
    results = [
        _hit("Carrot Cake w/ Cream Cheese Frosting", "Cake"),
        _hit("Carrots, Medium", "Carrot"),
    ]
    ranked = rank_search_results("carrot", results)
    assert ranked[0]["name"] == "Carrots, Medium"


def _cand(name, calories, amount=5.4, unit="Ounce"):
    return {"name": name, "calories": calories, "amount": amount,
            "unit_used": unit, "fits": True}


def test_demote_implausible_low_outlier():
    bad = _cand("Chicken Thighs", 104.4)
    peers = [_cand("Chicken Thighs Grilled", 355.3),
             _cand("Chicken thighs skinless boneless", 176.0),
             _cand("Chicken, Thigh, Meat Only, Raw", 185.5)]
    choice, warning = _demote_implausible(bad, [bad] + peers)
    assert choice["name"] == "Chicken Thighs Grilled"   # best-ranked plausible
    assert warning and "skipped Chicken Thighs" in warning


def test_demote_leaves_plausible_choice_alone():
    good = _cand("Chicken, Thigh, Skinless, Cooked, Meat Only", 273.8)
    peers = [_cand("Chicken Thighs Grilled", 355.3),
             _cand("Chicken thighs skinless boneless", 176.0)]
    choice, warning = _demote_implausible(good, [good] + peers)
    assert choice is good and warning is None


def test_demote_needs_two_peers():
    bad = _cand("Chicken Thighs", 104.4)
    choice, warning = _demote_implausible(bad, [bad, _cand("Other", 300.0)])
    assert choice is bad and warning is None


def test_demote_implausible_high_outlier():
    bad = _cand("Salmon, Wild, Grilled", 2340.0, amount=5.0)
    peers = [_cand("Fish, Salmon, Cooked", 211.2, amount=5.0),
             _cand("Sashimi, Salmon", 253.1, amount=5.0)]
    choice, warning = _demote_implausible(bad, [bad] + peers)
    assert choice["name"] == "Fish, Salmon, Cooked"
    assert warning and "implausibly high" in warning


def test_demote_replacement_must_share_the_unit():
    # Neon review catch (Dec 16, 2026): the replacement search compared
    # per-unit rates across different units. A Gram candidate whose
    # rate lands in the Ounce band must not be picked.
    bad = _cand("Chicken Thighs", 104.4)
    peers = [_cand("Chicken Thighs Grilled", 355.3),
             _cand("Chicken thighs skinless boneless", 176.0),
             _cand("Chicken, Thigh, Meat Only, Raw", 185.5)]
    other_unit = {"name": "Chicken (grams)", "calories": 185.5, "amount": 5.4,
                  "unit_used": "Gram", "fits": True}
    choice, warning = _demote_implausible(bad, [bad, other_unit] + peers)
    assert choice["name"] == "Chicken Thighs Grilled"
    assert warning and "skipped Chicken Thighs" in warning


class _StubLive:
    def __init__(self):
        self.calls = []

    def search(self, query, limit=10, brand=None):
        self.calls.append(query)
        return []


@pytest.fixture
def api(tmp_path):
    db = tmp_path / "server.sqlite"
    build_fixture_db(db)
    stub = _StubLive()
    return LoseItAPI(client=FakeGateway(db), fitnow_client=stub), stub


def test_search_skips_live_on_strong_local_match(api):
    api, stub = api
    results = api.search_foods("milk")
    assert results and "Milk" in results[0]["name"]
    assert stub.calls == []          # local-first: no ~30 s live call


def test_search_uses_live_when_local_misses_and_caches(api):
    api, stub = api
    api.search_foods("banana")
    api.search_foods("banana")
    assert stub.calls == ["banana"]  # second call served from the cache


def test_search_live_flag_forces_merge(api):
    api, stub = api
    api.search_foods("milk", live=True)
    assert stub.calls == ["milk"]
