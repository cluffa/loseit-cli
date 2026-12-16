"""The snapshot store's live sync path: bootstrap is a full database
download; refreshes after that are sync pulls (bundle POSTs carrying
the stored token) whose transactions are applied locally — the way the
app keeps its own database current. No live account is touched."""
import base64
import json
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest

from loseit.client import mobile
from loseit.client.mobile import (
    Diary, EntryFactory, MobileClient, MobileSession, SnapshotStore, proto_classes,
)
from tests.mobile_fakes import MILK_ID, build_fixture_db
from tests.test_conformance import fake_jwt, milk_food, milk_totals

BOOT_TOKEN = 1_700_000_000_000


class SyncServer:
    """Mock transport: serves the fixture DB on the database path and
    answers bundle POSTs — bootstrap (no token) with BOOT_TOKEN, pulls
    (token set) with the queued transactions + the next token."""

    def __init__(self, db_bytes: bytes):
        self.db_bytes = db_bytes
        self.downloads = 0
        self.pulls: list[int] = []
        self.queued: list = []
        self.clear_tables = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if "database" in str(request.url):
            self.downloads += 1
            return httpx.Response(200, content=self.db_bytes)
        req = proto_classes()["request"]()
        req.ParseFromString(request.content)
        resp = proto_classes()["response"]()
        if req.syncToken:
            self.pulls.append(req.syncToken)
            resp.syncToken = req.syncToken + 1000
            for tx in self.queued:
                resp.transactionsToSync.append(tx)
            self.queued = []
            if self.clear_tables:
                tx = resp.transactionsToSync.add()
                tx.clearTables = True
                self.clear_tables = False
        else:
            resp.syncToken = BOOT_TOKEN
        return httpx.Response(200, content=resp.SerializeToString())


@pytest.fixture
def server(tmp_path):
    db = tmp_path / "server.sqlite"
    ctx = build_fixture_db(db)
    return SyncServer(db.read_bytes()), ctx


@pytest.fixture
def store(server):
    srv, _ = server
    client = MobileClient(http=httpx.Client(transport=httpx.MockTransport(srv)))
    client._session = MobileSession(4242, "tester", {"liauth": fake_jwt()},
                                    "DROID-UID-0123456789ABCDEF")
    return SnapshotStore(client), srv


def _queued_entry_tx(entry_uid: bytes, day: int):
    req = proto_classes()["request"]()
    tx = req.transactions.add()
    tx.transactionId = 555
    tx.version = 2
    EntryFactory().fill_from_spec(
        tx.foodLogEntries.add(), milk_food(), day=day, meal_type=1, order=9,
        quantity=2.0, measure_id=10, name="Fluid ounce", plural="Fluid ounces",
        base_units=0.5, totals=milk_totals(), pending=False,
        now_ms=1_765_900_000_000, entry_uid=entry_uid, created_ms=1_765_900_000_000)
    return tx


def test_bootstrap_downloads_then_refresh_pulls(store):
    store, srv = store
    path = store.refresh()
    assert srv.downloads == 1                       # bootstrap = full download
    meta = json.loads(store._meta_path.read_text())
    assert meta["user_id"] == 4242 and meta["sync_token"] == BOOT_TOKEN

    entry_uid = b"\x07" * 16
    srv.queued.append(_queued_entry_tx(entry_uid, mobile.day_number(date.today())))
    path = store.refresh()
    assert srv.downloads == 1                       # no second download
    assert srv.pulls == [BOOT_TOKEN]
    con = store.connect()
    try:
        diary = Diary(con)
        row = diary.entry_row(entry_uid)
        assert row is not None and row["Calories"] == pytest.approx(120.0)
        assert diary.food(bytes.fromhex(MILK_ID)) is not None
    finally:
        con.close()
    meta = json.loads(store._meta_path.read_text())
    assert meta["sync_token"] == BOOT_TOKEN + 1000  # token advanced


def test_refresh_with_no_changes_still_pulls(store):
    store, srv = store
    store.refresh()
    store.refresh()
    assert srv.downloads == 1 and srv.pulls == [BOOT_TOKEN]


def test_account_mismatch_forces_fresh_download(store):
    store, srv = store
    store.refresh()
    store._client._session = MobileSession(9999, "other", {"liauth": fake_jwt()},
                                           "DROID-UID-0123456789ABCDEF")
    store.refresh()
    assert srv.downloads == 2                       # never reads the other account's DB
    meta = json.loads(store._meta_path.read_text())
    assert meta["user_id"] == 9999


def test_clear_tables_falls_back_to_download(store):
    store, srv = store
    store.refresh()
    srv.clear_tables = True
    store.refresh()
    assert srv.downloads == 2


def test_pulled_tombstone_and_custom_food_apply(store, tmp_path):
    store, srv = store
    store.refresh()
    req = proto_classes()["request"]()
    tx = req.transactions.add()
    tx.transactionId = 556
    tx.version = 2
    factory = EntryFactory()
    uid = b"\x08" * 16
    totals = {key: None for _, key, _, _ in mobile.NUTRIENT_COLUMNS}
    totals.update({"calories": 150.0, "protein_g": 6.0, "ext": {}})
    factory.fill_custom_food(
        tx.customFoods.add(), tx.activeFoods.add(), tx.activeFoodServings.add(),
        name="Test Food Alpha", brand="", category="Default", food_uid=uid,
        quantity=1.0, measure_id=31, measure_name="Serving", measure_plural="Servings",
        base_units=1.0, totals=totals, now_ms=1_765_900_000_000,
        day=mobile.day_number(date.today()))
    srv.queued.append(tx)
    store.refresh()
    con = store.connect()
    try:
        diary = Diary(con)
        custom = diary.custom_food_row(uid)
        assert custom is not None and custom["Name"] == "Test Food Alpha"
        food = diary.food(uid)
        assert food is not None and food["per_base"]["calories"] == pytest.approx(150.0)
        assert food["options"] and food["options"][0]["measure_id"] == 31
    finally:
        con.close()


def test_ensure_never_serves_another_accounts_snapshot(store, tmp_path):
    """A fresh-but-foreign snapshot (bound to a different user id) must
    be treated as stale: ensure() re-downloads instead of serving it.
    Regression: a fixture-bound snapshot once sat in the real session
    directory inside its TTL and reads silently used the wrong data."""
    store, srv = store
    path = store.ensure()
    meta = json.loads((tmp_path / "snapshot-meta.json").read_text())
    meta["user_id"] = 999999   # bind the snapshot to someone else
    (tmp_path / "snapshot-meta.json").write_text(json.dumps(meta))
    downloads = srv.downloads
    again = store.ensure()
    assert again == path
    assert srv.downloads == downloads + 1       # it re-downloaded
    meta = json.loads((tmp_path / "snapshot-meta.json").read_text())
    assert meta["user_id"] == 4242


def test_last_serving_conversion_beats_stale_servings_row(tmp_path):
    """Regression (production CarbMaster milk): the ActiveFoodServings
    row claimed 4 fl oz = 8 base units while the food's logged history
    (LastServing 14 fl oz = 3.5 base units, 140 cal) says 0.25 per
    fl oz. Diary must trust the logged conversion: 12 fl oz = 120 cal,
    not 960."""
    import sqlite3 as _sq
    db = tmp_path / "prod.sqlite"
    build_fixture_db(db)
    con = _sq.connect(db); con.row_factory = _sq.Row
    milk = bytes.fromhex(MILK_ID)
    # The fixture schema predates these columns; the real one has them.
    con.execute("ALTER TABLE ActiveFoods ADD COLUMN LastServingQuantity REAL")
    con.execute("UPDATE ActiveFoodServings SET Quantity=4.0, BaseMultiplier=8.0 "
                "WHERE FoodUniqueId=? AND MeasureId=10", (milk,))
    con.execute("UPDATE ActiveFoods SET MeasureId=10, MeasureName='Fluid ounce', "
                "LastServingQuantity=14.0, LastServingBaseUnits=3.5, "
                "LastServingCalories=140.0 WHERE UniqueId=?", (milk,))
    con.commit()
    food = Diary(con).food(milk)
    option = next(o for o in food["options"] if o["measure_id"] == 10)
    assert option["base_units"] == option["quantity"] * 0.25
    assert food["per_base"]["calories"] * option["base_units"] == 40.0  # per 4 fl oz
