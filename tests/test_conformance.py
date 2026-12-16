"""Transport conformance: the client must be indistinguishable from the
official app on the wire. These tests pin the shapes documented in
RECOVERY.md §1 and PHASE2A.md — login handling, the header set, the
sync-token discipline, and the transaction builder field-for-field —
using golden payloads and mocked transports. No live account is touched.
"""
import base64
import json
import re
from datetime import date
from urllib.parse import parse_qs

import httpx
import pytest

from loseit.client import mobile
from loseit.client.mobile import (
    EntryFactory, LoseItAuthError, MobileClient, MobileSession, proto_classes,
)

MILK_UID = bytes.fromhex("db12cbc118484696bef658eccb4bdec4")
NOW_MS = 1_765_900_000_000


def fake_jwt(exp: int = 4_102_444_800) -> str:
    def b64(obj) -> str:
        return base64.urlsafe_b64encode(
            json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{b64({'alg': 'ES384', 'typ': 'JWT'})}.{b64({'exp': exp, 'sub': '4242'})}.sig"


def milk_food() -> dict:
    return {"uid": MILK_UID, "name": "CarbMaster Vanilla Milk", "brand": "Kroger",
            "category": "Milk", "usda": -1, "product_type": 0}


def milk_totals() -> dict:
    totals = {key: None for _, key, _, _ in mobile.NUTRIENT_COLUMNS}
    totals.update({"calories": 120.0, "protein_g": 39.0, "carbs_g": 9.0, "ext": {}})
    return totals


# ── login ──

def test_login_request_and_session_cache():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["form"] = parse_qs(request.content.decode())
        jwt = fake_jwt()
        return httpx.Response(200, json={"user_id": 4242, "username": "tester"},
                              headers=[("Set-Cookie", f"liauth={jwt}; Path=/"),
                                       ("Set-Cookie", f"fn_auth={jwt}; Path=/")])

    client = MobileClient(http=httpx.Client(transport=httpx.MockTransport(handler)))
    session = client.login("carl@example.com", "s3cret-value")
    assert seen["url"] == mobile.LOGIN_URL
    assert seen["method"] == "POST"
    assert seen["form"] == {"username": ["carl@example.com"],
                            "password": ["s3cret-value"],
                            "grant_type": ["password"]}
    assert session.user_id == 4242 and session.username == "tester"
    saved = MobileSession.load()
    assert saved is not None and saved.user_id == 4242
    assert saved.cookies["liauth"] == fake_jwt()
    assert saved.is_valid()
    # the password is never persisted
    assert "s3cret-value" not in saved.path.read_text()


def test_login_rate_limit_stops():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429)

    client = MobileClient(http=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(LoseItAuthError, match="429"):
        client.login("carl@example.com", "pw")


def test_login_bad_credentials():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    client = MobileClient(http=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(LoseItAuthError, match="401"):
        client.login("carl@example.com", "pw")


# ── headers ──

def test_header_set():
    jwt = fake_jwt()
    session = MobileSession(4242, "tester", {"liauth": jwt, "fn_auth": jwt},
                            "DROID-UID-0123456789ABCDEF")
    client = MobileClient(http=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200))))
    headers = client._headers(session)
    assert headers["User-Agent"] == f"LoseIt!/{mobile.APP_VERSION} (Android 16; Pixel 8)"
    assert headers["x-Loseit-Version"] == mobile.API_VERSION_HEADER
    assert headers["x-Loseit-Device"] == "DROID-UID-0123456789ABCDEF"
    assert headers["x-Loseit-Device-Type"] == "Android"
    assert headers["x-Loseit-HoursFromGMT"] == "-5"
    assert headers["Content-Type"] == "application/octet-stream; charset=utf-8"
    assert headers["Accept"] == "application/octet-stream"
    cookie = headers["Cookie"]
    assert f"liauth={jwt}" in cookie and f"fn_auth={jwt}" in cookie
    assert "loseitlocale=en-US" in cookie


def test_version_mapping_rule():
    """x-Loseit-Version is the app version with the first component + 2."""
    app = mobile.APP_VERSION.split(".")
    header = mobile.API_VERSION_HEADER.split(".")
    assert int(header[0]) == int(app[0]) + 2
    assert header[1:] == app[1:]


def test_device_id_format():
    session = MobileSession()
    assert re.fullmatch(r"DROID-UID-[0-9A-F]+", session.device_id)


# ── sync flow ──

def _bundle_client(captured: list, bootstrap_token: int):
    def handler(request: httpx.Request) -> httpx.Response:
        req = proto_classes()["request"]()
        req.ParseFromString(request.content)
        captured.append(req)
        resp = proto_classes()["response"]()
        if len(req.transactions) == 0:
            resp.syncToken = bootstrap_token
        else:
            resp.syncToken = bootstrap_token + 1
            resp.transactionId.extend(tx.transactionId for tx in req.transactions)
        return httpx.Response(200, content=resp.SerializeToString())

    client = MobileClient(http=httpx.Client(transport=httpx.MockTransport(handler)))
    client._session = MobileSession(4242, "tester", {"liauth": fake_jwt()},
                                    "DROID-UID-0123456789ABCDEF")
    return client


def test_sync_token_discipline():
    captured: list = []
    client = _bundle_client(captured, bootstrap_token=42)

    def build(bundle):
        tx = client.new_transaction(bundle)
        EntryFactory().fill_from_spec(
            tx.foodLogEntries.add(), milk_food(),
            day=mobile.day_number(date(2026, 12, 16)), meal_type=1, order=0,
            quantity=12.0, measure_id=10, name="Fluid ounce", plural="Fluid ounces",
            base_units=3.0, totals=milk_totals(), pending=True, now_ms=NOW_MS,
            entry_uid=b"\x01" * 16, created_ms=NOW_MS)

    acked, new_token = client.send_bundle(build)
    bootstrap, bundle = captured
    assert len(bootstrap.transactions) == 0          # bootstrap moves no data
    assert bootstrap.databaseUserId == 4242
    assert bootstrap.syncToken == 0                  # no token before bootstrap
    assert bundle.syncToken == 42                    # fresh bootstrap token used
    assert bundle.databaseUserId == 4242
    tx = bundle.transactions[0]
    assert tx.version == 2                           # every transaction, always
    assert acked == [tx.transactionId]
    assert new_token == 43


def test_sync_token_zero_is_omitted():
    """A bootstrap token of 0 must not be sent back explicitly (HTTP 409)."""
    captured: list = []
    client = _bundle_client(captured, bootstrap_token=0)
    client.send_bundle(lambda bundle: client.new_transaction(bundle))
    _, bundle = captured
    assert bundle.syncToken == 0
    field = bundle.DESCRIPTOR.fields_by_name["syncToken"]
    if field.has_presence:
        assert not bundle.HasField("syncToken")


# ── transaction builder (golden payload) ──

def test_insert_transaction_shape():
    factory = EntryFactory()
    entry = factory.new_entry()
    factory.fill_from_spec(
        entry, milk_food(), day=mobile.day_number(date(2026, 12, 16)), meal_type=1,
        order=0, quantity=12.0, measure_id=10, name="Fluid ounce",
        plural="Fluid ounces", base_units=3.0, totals=milk_totals(), pending=True,
        now_ms=NOW_MS, entry_uid=b"\x01" * 16, created_ms=NOW_MS)
    ctx = entry.context
    assert ctx.id == -1
    assert ctx.date == mobile.day_number(date(2026, 12, 16))
    assert ctx.type == 1 and ctx.order == 0
    assert ctx.uniqueId == b"\x01" * 16
    assert ctx.deleted is False
    assert ctx.locallyMigratedRecord is False        # always present, always false
    assert ctx.created == NOW_MS
    assert ctx.lastUpdated == NOW_MS
    assert ctx.pending is True
    food = entry.food
    assert food.foodId == -1
    assert food.name == "CarbMaster Vanilla Milk"
    assert food.productName == "Kroger"              # brand rides in productName
    assert food.imageName == "Milk"
    assert food.imagePath == "Milk"                  # imagePath mirrors imageName
    assert food.uniqueId == MILK_UID
    assert food.usdaNumber == -1
    curation = food.DESCRIPTOR.fields_by_name.get("foodCurationLevel")
    if curation is not None and curation.has_presence:
        assert not food.HasField("foodCurationLevel")   # never set (RECOVERY.md §1)
    size = entry.serving.servingSize
    assert size.displayName == "12 Fluid ounces"
    assert size.quantity == 12.0 and size.baseUnits == 3.0
    assert size.measure.measureId == 10
    assert size.measure.name == "Fluid ounce"
    assert size.measure.pluralName == "Fluid ounces"
    assert size.isDefault is True
    nut = entry.serving.nutrients
    assert nut.calories == pytest.approx(120.0)
    assert nut.protein == pytest.approx(39.0)
    assert nut.fat == -1.0                           # unknown stays -1.0
    assert nut.baseUnits == 3.0
    values = dict(nut.values.items()) if hasattr(nut.values, "items") else {
        e.key: e.value for e in nut.values}
    assert values["energy"] == pytest.approx(120.0)
    assert values["protein"] == pytest.approx(39.0)
    assert "fat" not in values                       # the map carries known values only
    # round-trip: the bytes on the wire parse back to the same shape
    again = type(entry)()
    again.ParseFromString(entry.SerializeToString())
    assert again.context.uniqueId == b"\x01" * 16
    assert again.food.productName == "Kroger"
    assert again.serving.nutrients.calories == pytest.approx(120.0)


def test_tombstone_is_a_full_object():
    """Deletes are full-object tombstones (context.deleted), never id-only
    deletes — and deleteByIds is never populated, anywhere."""
    factory = EntryFactory()
    row = {"Id": -1, "Date": mobile.day_number(date(2026, 12, 16)), "MealType": 1,
           "EntryOrder": 0, "UniqueId": b"\x02" * 16, "Deleted": 0,
           "Created": NOW_MS - 1000, "Timestamp": None, "TimeZoneOffset": None,
           "Quantity": 1.0, "BaseUnits": 2.0, "MeasureId": 10,
           "MeasureName": "Fluid ounce", "MeasureNamePlural": "Fluid ounces",
           "Calories": 80.0}
    entry = factory.new_entry()
    factory.fill_from_row(entry, row, milk_food(), pending=False, now_ms=NOW_MS,
                          deleted=True)
    assert entry.context.deleted is True
    assert entry.context.created == NOW_MS - 1000    # carried from the row
    assert entry.food.name == "CarbMaster Vanilla Milk"   # still a full object
    assert entry.serving.nutrients.calories == pytest.approx(80.0)

    req = proto_classes()["request"]()
    tx = req.transactions.add()
    tx.foodLogEntries.append(entry)
    assert len(tx.deleteByIds) == 0


def test_pull_changes_shape():
    """The steady-state sync pull: an empty bundle carrying the stored
    token (and nothing else) — the app's read path after bootstrap."""
    captured: list = []
    client = _bundle_client(captured, bootstrap_token=42)
    transactions, new_token = client.pull_changes(424242)
    (req,) = captured
    assert len(req.transactions) == 0
    assert req.databaseUserId == 4242
    assert req.syncToken == 424242
    assert transactions == []
    assert new_token == 42


def test_custom_food_transaction_shape():
    """Custom-food creation (verified live on the test account): one
    transaction with a NamedEntry, an ActiveFood and a serving row,
    all sharing one uniqueId; the usual discipline applies (productName
    always set, imagePath mirrors imageName, no foodCurationLevel)."""
    factory = EntryFactory()
    named, active, serving = (factory.new_named_entry(), factory.new_active_food(),
                              factory.new_serving_row())
    totals = {key: None for _, key, _, _ in mobile.NUTRIENT_COLUMNS}
    totals.update({"calories": 150.0, "protein_g": 6.0, "carbs_g": 20.0, "ext": {}})
    uid = b"\x09" * 16
    factory.fill_custom_food(
        named, active, serving, name="Test Food Alpha", brand="", category="Default",
        food_uid=uid, quantity=1.0, measure_id=31, measure_name="Serving",
        measure_plural="Servings", base_units=1.0, totals=totals, now_ms=NOW_MS,
        day=mobile.day_number(date(2026, 12, 16)))
    assert named.id == -1 and named.name == "Test Food Alpha"
    assert named.visible is True and named.deleted is False
    assert named.uniqueId == uid and named.locallyMigratedRecord is False
    assert named.lastUpdated == NOW_MS and named.editingQuantity == 1.0
    ident = active.foodIdentifier
    assert ident.foodId == -1 and ident.name == "Test Food Alpha"
    assert ident.productName == ""                       # always set
    assert ident.imageName == "Default" and ident.imagePath == "Default"
    assert ident.uniqueId == uid
    curation = ident.DESCRIPTOR.fields_by_name.get("foodCurationLevel")
    if curation is not None and curation.has_presence:
        assert not ident.HasField("foodCurationLevel")   # never set
    size = active.foodServing.servingSize
    assert size.displayName == "1 Serving"
    assert size.quantity == 1.0 and size.baseUnits == 1.0
    assert size.measure.measureId == 31 and size.isDefault is True
    nut = active.foodServing.nutrients
    assert nut.calories == pytest.approx(150.0)
    assert nut.protein == pytest.approx(6.0)
    assert nut.fat == -1.0
    values = dict(nut.values.items()) if hasattr(nut.values, "items") else {
        e.key: e.value for e in nut.values}
    assert values["energy"] == pytest.approx(150.0)
    assert active.visible is True and active.visibleInMyFoods is True
    assert active.locallyMigratedRecord is False and active.lastUpdated == NOW_MS
    assert serving.foodUniqueId == uid and serving.measureId == 31
    assert serving.quantity == 1.0 and serving.baseMultiplier == 1.0
    assert serving.created == NOW_MS and serving.deleted is False
    # round-trip
    req = proto_classes()["request"]()
    tx = req.transactions.add()
    tx.transactionId = 1
    tx.version = 2
    tx.customFoods.append(named)
    tx.activeFoods.append(active)
    tx.activeFoodServings.append(serving)
    again = proto_classes()["request"]()
    again.ParseFromString(req.SerializeToString())
    assert again.transactions[0].customFoods[0].name == "Test Food Alpha"
    assert again.transactions[0].activeFoods[0].foodIdentifier.uniqueId == uid


def test_slot_entity_shape():
    factory = EntryFactory()
    entity = factory.new_entity_value()
    factory.fill_slot(entity, b"\x03" * 16, 2, NOW_MS)
    assert entity.entityId == b"\x03" * 16
    assert entity.entityType == 9
    assert entity.name == "FoodLogTypeExtra"
    assert entity.value == "2"
    assert entity.deleted is False
    assert entity.lastUpdated == NOW_MS
