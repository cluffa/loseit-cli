"""A fake mobile-API backend for tests: a small snapshot database plus a
gateway that applies transaction bundles to a server-side copy of it,
the way the real sync does. No network, no live account."""
from __future__ import annotations

import base64
import sqlite3
from datetime import date, timedelta
from pathlib import Path

from loseit.client import mobile
from loseit.client.mobile import EXT_NUTRIENT_COLUMNS, NUTRIENT_COLUMNS

MILK_ID = "db12cbc118484696bef658eccb4bdec4"
SYRUP_ID = "2feba71a1a4946abbe33922a8415cae5"
EGG_ID = "aa" * 16
BAGEL_ID = "bb" * 16
FROSTING_ID = "848cc74604e428089281f4240a76b311"
CREAM_CHEESE_ID = "cc" * 16
SUGAR_ID = "dd" * 16

_NUT_COLS = [col for col, *_ in NUTRIENT_COLUMNS]
_EXT_COLS = [col for col, _ in EXT_NUTRIENT_COLUMNS]
_ALL_NUT = _NUT_COLS + _EXT_COLS

_SCHEMA = f"""
CREATE TABLE ActiveFoods (UniqueId BLOB PRIMARY KEY, Name TEXT, ProductName TEXT,
    Image TEXT, ProductType INTEGER, UsdaNum INTEGER, MeasureId INTEGER,
    MeasureName TEXT, LastServingBaseUnits REAL,
    {", ".join(f"LastServing{c} REAL" for c in _NUT_COLS)});
CREATE TABLE ActiveFoodServings (UniqueId BLOB, FoodUniqueId BLOB, MeasureId INTEGER,
    Quantity REAL, BaseMultiplier REAL, Deleted INTEGER);
CREATE TABLE FoodLogEntries (Id INTEGER, FoodId INTEGER NOT NULL, UniqueId BLOB PRIMARY KEY,
    FoodUniqueId BLOB,
    Date INTEGER, MealType INTEGER, EntryOrder INTEGER, Quantity REAL, MeasureId INTEGER,
    MeasureName TEXT, MeasureNamePlural TEXT, BaseUnits REAL, Deleted INTEGER,
    Created INTEGER, Timestamp INTEGER, TimeZoneOffset REAL,
    {", ".join(f"{c} REAL" for c in _ALL_NUT)});
CREATE TABLE EntityValues (EntityId BLOB, EntityType INTEGER, Name TEXT, Value TEXT,
    Deleted INTEGER, LastUpdated INTEGER);
CREATE TABLE CustomFoods (UniqueId BLOB PRIMARY KEY, Name TEXT, Visible INTEGER,
    Deleted INTEGER, EditingQuantity REAL, LastUpdated INTEGER);
CREATE TABLE ExerciseLogEntries (UniqueId BLOB PRIMARY KEY, Date INTEGER, Deleted INTEGER,
    ExerciseName TEXT, CaloriesBurned REAL, Minutes REAL);
CREATE TABLE DailyLogEntries (Date INTEGER PRIMARY KEY, CurrentWeight REAL,
    CurrentEER REAL, CurrentActivityLevel INTEGER, BudgetCalories REAL,
    FoodCalories REAL, ExerciseCalories REAL, LastUpdated INTEGER);
CREATE TABLE Goals (Name TEXT, Value TEXT);
CREATE TABLE RecordedWeights (UniqueId BLOB, Date INTEGER, Weight REAL, Deleted INTEGER);
CREATE TABLE Recipes (UniqueId BLOB PRIMARY KEY, Name TEXT, Brand TEXT, ImageName TEXT,
    Deleted INTEGER, Created INTEGER, EditingQuantity REAL, RecipeMeasureId INTEGER,
    PortionQuantity REAL, PortionMeasureId INTEGER, Notes TEXT);
CREATE TABLE RecipeIngredients (UniqueId BLOB PRIMARY KEY, RecipeUniqueId BLOB, FoodUniqueId BLOB,
    Quantity REAL, MeasureName TEXT, Deleted INTEGER,
    {", ".join(f"{c} REAL" for c in _NUT_COLS)});
"""


def _uid(n: int) -> bytes:
    return n.to_bytes(16, "big")


def _food(con, hex_id, name, brand, image, measure_id, servings, last_base, last_cal):
    uid = bytes.fromhex(hex_id)
    cols = ["UniqueId", "Name", "ProductName", "Image", "ProductType", "UsdaNum",
            "MeasureId", "LastServingBaseUnits"] + [f"LastServing{c}" for c in _NUT_COLS]
    values = {c: -1.0 for c in _NUT_COLS}
    values["Calories"] = last_cal
    row = [uid, name, brand, image, 0, -1, measure_id, last_base] + [values[c] for c in _NUT_COLS]
    con.execute(f"INSERT INTO ActiveFoods ({', '.join(cols)}) "
                f"VALUES ({', '.join('?' * len(cols))})", row)
    for i, (mid, qty, mult) in enumerate(servings):
        con.execute("INSERT INTO ActiveFoodServings VALUES (?,?,?,?,?,0)",
                    (_uid(9000 + i), uid, mid, qty, mult))


def _entry(con, n, food_hex, day, meal, order, qty, mid, mname, base, cal, extra=None, **nuts):
    uid = _uid(n)
    values = {c: -1.0 for c in _ALL_NUT}
    values["Calories"] = cal
    values.update(nuts)
    con.execute(
        f"INSERT INTO FoodLogEntries (Id, FoodId, UniqueId, FoodUniqueId, Date, MealType, "
        f"EntryOrder, Quantity, MeasureId, MeasureName, MeasureNamePlural, BaseUnits, "
        f"Deleted, Created, Timestamp, TimeZoneOffset, {', '.join(_ALL_NUT)}) VALUES "
        f"(-1, -1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1765000000000, NULL, NULL, "
        f"{', '.join('?' * len(_ALL_NUT))})",
        (uid, bytes.fromhex(food_hex), day, meal, order, qty, mid, mname, mname + "s",
         base, *[values[c] for c in _ALL_NUT]))
    if extra is not None:
        con.execute("INSERT INTO EntityValues VALUES (?, 9, 'FoodLogTypeExtra', ?, 0, 0)",
                    (uid, str(extra)))
    return uid


def build_fixture_db(path: Path) -> dict:
    """Create the server-side database; returns context (days, entry ids)."""
    today = date.today()
    day0 = mobile.day_number(today)
    day1 = mobile.day_number(today - timedelta(days=1))
    con = sqlite3.connect(path)
    con.executescript(_SCHEMA)
    # Foods. Per-base nutrients derive from the seeded entries below.
    _food(con, MILK_ID, "CarbMaster Vanilla Milk", "Kroger", "Milk", 3,
          [(3, 1.0, 2.0), (10, 1.0, 0.25)], 2.0, 80.0)          # 40 cal per base unit
    _food(con, SYRUP_ID, "Sugar Cookie Syrup", "Starbucks", "Syrup", 10,
          [(10, 1.0, 2.0)], 2.0, 80.0)                          # 40 cal per base unit
    _food(con, EGG_ID, "Egg", "", "Egg", 5,
          [(5, 1.0, 1.0), (8, 50.0, 1.0)], 1.0, 70.0)           # 70 cal each
    _food(con, BAGEL_ID, "Bagel", "Kroger", "Bagel", 5,
          [(5, 1.0, 1.0)], 1.0, 230.0)
    _food(con, FROSTING_ID, "Classic Cream Cheese Frosting", "", "Cream", 31,
          [(31, 1.0, 1.0)], 1.0, 124.4)
    _food(con, CREAM_CHEESE_ID, "Cream Cheese", "Philadelphia", "Cheese", 6,
          [(6, 1.0, 1.0)], 1.0, 100.0)
    _food(con, SUGAR_ID, "Granulated Sugar", "Domino", "Sugar", 3,
          [(3, 1.0, 1.0)], 1.0, 720.0)
    # Entries
    ids = {}
    ids["milk"] = _entry(con, 1, MILK_ID, day0, 0, 0, 14.0, 10, "Fluid ounce", 3.5, 140.0,
                         Protein=45.5)
    ids["egg"] = _entry(con, 2, EGG_ID, day0, 0, 1, 2.0, 5, "Each", 2.0, 140.0, Protein=12.0)
    ids["syrup"] = _entry(con, 3, SYRUP_ID, day0, 1, 0, 1.0, 10, "Fluid ounce", 2.0, 80.0)
    ids["snack_egg"] = _entry(con, 4, EGG_ID, day0, 3, 0, 1.0, 5, "Each", 1.0, 70.0,
                              Protein=6.0, extra=1)
    ids["bagel"] = _entry(con, 5, BAGEL_ID, day1, 1, 0, 1.0, 5, "Each", 1.0, 230.0)
    # Exercises: a Garmin adjustment that already includes the run
    con.execute("INSERT INTO ExerciseLogEntries VALUES (?, ?, 0, 'Garmin Adjustment', 799.0, NULL)",
                (_uid(50), day0))
    con.execute("INSERT INTO ExerciseLogEntries VALUES (?, ?, 0, 'Running with Garmin', 600.0, 45.0)",
                (_uid(51), day0))
    con.execute("INSERT INTO ExerciseLogEntries VALUES (?, ?, 4, 'Strength Training with Garmin', 150.0, 30.0)",
                (_uid(52), day0))
    # Day rows, goals, weights
    con.execute("INSERT INTO DailyLogEntries VALUES "
                "(?, 216.6, 2422.28, 1, 1672.28, 430.0, 799.0, 1765000000000)", (day0,))
    con.execute("INSERT INTO DailyLogEntries VALUES "
                "(?, 216.6, 2422.28, 1, 1672.28, 230.0, 0.0, 1765000000000)", (day1,))
    con.execute("INSERT INTO Goals VALUES ('currentWeight', '216.6')")
    con.execute("INSERT INTO Goals VALUES ('goalWeight', '195.0')")
    con.execute("INSERT INTO RecordedWeights VALUES (?, ?, 216.6, 0)", (_uid(60), day0))
    con.execute("INSERT INTO RecordedWeights VALUES (?, ?, 218.0, 0)",
                (_uid(61), mobile.day_number(today - timedelta(days=7))))
    # Recipe (also an ActiveFoods row, like the real snapshot)
    con.execute("INSERT INTO Recipes VALUES (?, 'Classic Cream Cheese Frosting', '', 'Cream', "
                "0, 1764000000000, 18.0, 31, 1.0, 31, 'Beat until smooth.')",
                (bytes.fromhex(FROSTING_ID),))
    for i, (food_hex, qty, unit, cal) in enumerate([
            (CREAM_CHEESE_ID, 8.0, "Ounce", 800.0), (SUGAR_ID, 2.0, "Cup", 1440.0)]):
        values = {c: -1.0 for c in _NUT_COLS}
        values["Calories"] = cal
        con.execute(f"INSERT INTO RecipeIngredients (UniqueId, RecipeUniqueId, FoodUniqueId, "
                    f"Quantity, MeasureName, Deleted, {', '.join(_NUT_COLS)}) VALUES "
                    f"(?, ?, ?, ?, ?, 0, {', '.join('?' * len(_NUT_COLS))})",
                    (_uid(100 + i), bytes.fromhex(FROSTING_ID), bytes.fromhex(food_hex),
                     qty, unit, *[values[c] for c in _NUT_COLS]))
    con.commit()
    con.close()
    return {"today": today, "day0": day0, "day1": day1, "ids": ids}


def _entry_to_row(entry) -> dict:
    ctx, size, nut = entry.context, entry.serving.servingSize, entry.serving.nutrients
    row = {
        "Id": ctx.id, "FoodId": -1, "UniqueId": ctx.uniqueId,
        "FoodUniqueId": entry.food.uniqueId,
        "Date": ctx.date, "MealType": ctx.type, "EntryOrder": ctx.order,
        "Quantity": size.quantity, "MeasureId": size.measure.measureId,
        "MeasureName": size.measure.name, "MeasureNamePlural": size.measure.pluralName,
        "BaseUnits": size.baseUnits, "Deleted": 1 if ctx.deleted else 0,
        "Created": ctx.created or None, "Timestamp": ctx.timestamp or None,
        "TimeZoneOffset": ctx.timeZoneOffset,
    }
    for col, _key, proto_field, _map in NUTRIENT_COLUMNS:
        row[col] = getattr(nut, proto_field)
    ext_by_map = {map_key: col for col, map_key in EXT_NUTRIENT_COLUMNS}
    for col in _EXT_COLS:
        row[col] = -1.0
    values = {e.key: e.value for e in nut.values} if not hasattr(nut.values, "items") \
        else dict(nut.values.items())
    for map_key, value in values.items():
        if map_key in ext_by_map:
            row[ext_by_map[map_key]] = value
    return row


class FakeGateway:
    """Stands in for MobileClient: serves the fixture DB as the snapshot
    and applies bundles to it, remembering pending flags like /me/profile."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.bundles: list = []
        self.sent_tokens: list = []
        self.pending: dict[bytes, bool] = {}
        self.token = 7

    def has_auth(self) -> bool:
        return True

    def session(self):
        from types import SimpleNamespace
        return SimpleNamespace(user_id=4242)

    def download_snapshot(self) -> bytes:
        return self.db_path.read_bytes()

    def fetch_profile(self):
        con = sqlite3.connect(self.db_path)
        rows = con.execute("SELECT UniqueId FROM FoodLogEntries WHERE Deleted=0").fetchall()
        con.close()
        entries = [{"context": {
            "uniqueId": base64.b64encode(r[0]).decode(),
            "pending": bool(self.pending.get(r[0], False))}} for r in rows]
        return {"recently_logged": {"foodLogEntries": entries}}

    def new_transaction(self, bundle, txid=None):
        tx = bundle.transactions.add()
        tx.transactionId = txid if txid is not None else 1_900_000_123
        tx.version = mobile.TX_VERSION
        return tx

    def send_bundle(self, build, token=None):
        req = mobile.proto_classes()["request"]()
        req.databaseUserId = 4242
        req.syncToken = self.token if token is None else token
        self.sent_tokens.append(req.syncToken)
        build(req)
        self.bundles.append(req)
        con = sqlite3.connect(self.db_path)
        acked = []
        for tx in req.transactions:
            acked.append(tx.transactionId)
            for entry in tx.foodLogEntries:
                row = _entry_to_row(entry)
                self.pending[row["UniqueId"]] = bool(entry.context.pending)
                cols = list(row)
                con.execute(
                    f"INSERT OR REPLACE INTO FoodLogEntries ({', '.join(cols)}) "
                    f"VALUES ({', '.join('?' * len(cols))})", [row[c] for c in cols])
            for entity in tx.entityValues:
                con.execute(
                    "DELETE FROM EntityValues WHERE EntityId=? AND EntityType=? AND Name=?",
                    (entity.entityId, entity.entityType, entity.name))
                con.execute("INSERT INTO EntityValues (EntityId, EntityType, "
                            "Name, Value, Deleted, LastUpdated) VALUES (?,?,?,?,?,?)",
                            (entity.entityId, entity.entityType, entity.name, entity.value,
                             1 if entity.deleted else 0, entity.lastUpdated))
            for cf in tx.customFoods:
                con.execute("INSERT OR REPLACE INTO CustomFoods (UniqueId, Name, Visible, "
                            "Deleted, EditingQuantity, LastUpdated) VALUES (?,?,?,?,?,?)",
                            (cf.uniqueId, cf.name, 1 if cf.visible else 0,
                             1 if cf.deleted else 0, cf.editingQuantity, cf.lastUpdated))
            for af in tx.activeFoods:
                ident, size, nut = (af.foodIdentifier, af.foodServing.servingSize,
                                    af.foodServing.nutrients)
                cols = ["UniqueId", "Name", "ProductName", "Image", "ProductType",
                        "UsdaNum", "MeasureId", "MeasureName", "LastServingBaseUnits"] + \
                    [f"LastServing{c}" for c in _NUT_COLS]
                values = {c: -1.0 for c in _NUT_COLS}
                for c, _k, proto_field, _m in NUTRIENT_COLUMNS:
                    values[c] = getattr(nut, proto_field)
                row = [ident.uniqueId, ident.name, ident.productName, ident.imageName,
                       int(ident.productType), ident.usdaNumber, size.measure.measureId,
                       size.measure.name, size.baseUnits] + [values[c] for c in _NUT_COLS]
                con.execute(f"INSERT OR REPLACE INTO ActiveFoods ({', '.join(cols)}) "
                            f"VALUES ({', '.join('?' * len(cols))})", row)
            for sv in tx.activeFoodServings:
                con.execute("INSERT OR REPLACE INTO ActiveFoodServings VALUES (?,?,?,?,?,?)",
                            (mobile.new_entry_uid(), sv.foodUniqueId, sv.measureId,
                             sv.quantity, sv.baseMultiplier, 1 if sv.deleted else 0))
            for r in tx.recipes:
                con.execute("INSERT OR REPLACE INTO Recipes VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (r.uniqueId, r.name, r.brand, r.imageName,
                             1 if r.deleted else 0, r.created or None, r.editingQuantity,
                             r.recipeMeasureId, r.portionQuantity, r.portionMeasureId,
                             r.notes))
            for ing in tx.recipeIngredients:
                size, nut = ing.foodServing.servingSize, ing.foodServing.nutrients
                values = {c: getattr(nut, f) for c, _k, f, _m in NUTRIENT_COLUMNS}
                con.execute(
                    f"INSERT OR REPLACE INTO RecipeIngredients (UniqueId, RecipeUniqueId, "
                    f"FoodUniqueId, Quantity, MeasureName, Deleted, {', '.join(_NUT_COLS)}) "
                    f"VALUES (?, ?, ?, ?, ?, ?, {', '.join('?' * len(_NUT_COLS))})",
                    (ing.uniqueId, ing.recipeUniqueId, ing.foodUniqueId, size.quantity,
                     size.measure.name, 1 if ing.deleted else 0,
                     *[values[c] for c in _NUT_COLS]))
            for d in tx.dailyLogEntries:
                goals = d.goalsState
                metrics = goals.burnMetrics
                con.execute(
                    "INSERT OR REPLACE INTO DailyLogEntries (Date, CurrentWeight, "
                    "CurrentEER, CurrentActivityLevel, BudgetCalories, FoodCalories, "
                    "ExerciseCalories, LastUpdated) VALUES (?,?,?,?,?,?,?,?)",
                    (d.date, metrics.weight, metrics.eer, int(metrics.activityLevel),
                     goals.budgetCalories, d.foodCalories, d.exerciseCalories,
                     d.lastUpdated))
            for w in tx.recordedWeights:
                con.execute("DELETE FROM RecordedWeights WHERE Date=?", (w.date,))
                if not w.deleted:
                    con.execute("INSERT INTO RecordedWeights VALUES (?, ?, ?, 0)",
                                (mobile.new_entry_uid(), w.date, w.weight))
        con.commit()
        con.close()
        self.token += 1
        return acked, self.token
