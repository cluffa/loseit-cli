"""Lose It! mobile-API backend: password auth, gateway protobuf sync and
snapshot (SQLite) reads.

This replaces the retired GWT web service (loseit.com's LoseItRemoteService
was shut down server-side in Dec 2026; see PHASE2A.md / RECOVERY.md in the
loseit-mobile-api workspace). The phone apps talk to two hosts:

- ``api.loseit.com`` — password login (``POST /account/login``) issuing
  14-day JWT cookies (``liauth`` / ``fn_auth``), plus JSON reads such as
  ``GET /me/profile``.
- ``gateway.loseit.com`` — protobuf sync: ``POST user/database?newschema``
  downloads the whole user database as SQLite (the read model), and
  ``POST user/loseItTransactionBundle`` takes transaction bundles (the
  write path). Writes are built EXACTLY as the app builds them
  (RECOVERY.md §1): ``version = 2`` on every transaction,
  ``context.locallyMigratedRecord`` always set, ``food.productName``
  always set, ``food.imagePath`` equal to ``imageName``, the nutrients
  ``values`` map populated, and ``foodCurationLevel`` / ``locale`` never
  set. A bundle that changes a day's food entries also carries that
  day's DailyLogEntry with the recomputed counted total (the app
  displays the cached record; it does not sum entries live).
  ``deleteByIds`` is NEVER constructed: all modern rows share the
  legacy int id -1, so it deletes by that id across the whole table (the
  2026-12-16 incident). Deletes are single-object tombstones only.

Credentials come from the environment (``LOSEIT_EMAIL`` /
``LOSEIT_PASSWORD``) or ``~/.config/loseit/credentials.env``; the session
is cached next to it (mode 600) and re-login happens only when the JWT
is expired or nearly so — the login endpoint is Cloudflare rate-limited.
Passwords and tokens are never printed, logged or returned.
"""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
import statistics
import time
import uuid as _uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx
from google.protobuf import descriptor_pool, message_factory

DAY_EPOCH = date(2000, 12, 31)

LOGIN_URL = "https://api.loseit.com/account/login"
PROFILE_URL = "https://api.loseit.com/me/profile"
GW_BASE = "https://gateway.loseit.com/"
BUNDLE_PATH = "user/loseItTransactionBundle"
DATABASE_PATH = "user/database?newschema"

APP_VERSION = "18.6.304"
API_VERSION_HEADER = "20.6.304"   # app version with first component + 2
TX_VERSION = 2                    # set on every transaction the app sends

SNAPSHOT_TTL = timedelta(minutes=5)
# Re-login when the cached JWT has less than this left (it lives 14 days)
SESSION_REFRESH_MARGIN = timedelta(days=1)

# Nutrient columns shared by FoodLogEntries / RecipeIngredients and the
# LastServing* columns of ActiveFoods: (db column, summary key, proto field,
# values-map key)
NUTRIENT_COLUMNS = [
    ("Calories", "calories", "calories", "energy"),
    ("Fat", "fat_g", "fat", "fat"),
    ("SaturatedFat", "saturated_fat_g", "saturatedFat", "saturated_fat"),
    ("Cholesterol", "cholesterol_mg", "cholesterol", "cholesterol"),
    ("Sodium", "sodium_mg", "sodium", "sodium"),
    ("Carbohydrates", "carbs_g", "carbohydrates", "carbohydrate"),
    ("Fiber", "fiber_g", "fiber", "fiber"),
    ("Sugars", "sugar_g", "sugars", "sugar"),
    ("Protein", "protein_g", "protein", "protein"),
]
EXT_NUTRIENT_COLUMNS = [  # (db column, values-map key) — values map only
    ("MonounsaturatedFat", "monounsaturated_fat"),
    ("PolyunsaturatedFat", "polyunsaturated_fat"),
    ("TransFat", "trans_fat"),
    ("Calcium", "calcium"),
    ("Iron", "iron"),
    ("Magnesium", "magnesium"),
    ("Phosphorus", "phosphorus"),
    ("Potassium", "potassium"),
    ("Zinc", "zinc"),
    ("VitaminA", "vitamin_a"),
    ("VitaminC", "vitamin_c"),
    ("Thiamin", "thiamin"),
    ("Riboflavin", "riboflavin"),
    ("Niacin", "niacin"),
    ("Folate", "folate"),
    ("VitaminB6", "vitamin_b6"),
    ("VitaminB12", "vitamin_b12"),
    ("Caffeine", "caffeine"),
]

# Measure ids (the app's FoodMeasure enum; ids observed in the database —
# the snapshot's own MeasureName strings win wherever they exist)
MEASURE_SEED = {
    0: ("None", "None"), 1: ("Teaspoon", "Teaspoons"), 2: ("Tablespoon", "Tablespoons"),
    3: ("Cup", "Cups"), 4: ("Piece", "Pieces"), 5: ("Each", "Each"),
    6: ("Ounce", "Ounces"), 7: ("Pound", "Pounds"), 8: ("Gram", "Grams"),
    9: ("Kilogram", "Kilograms"), 10: ("Fluid ounce", "Fluid ounces"),
    11: ("Milliliter", "Milliliters"), 12: ("Liter", "Liters"),
    13: ("Gallon", "Gallons"), 14: ("Pint", "Pints"), 15: ("Quart", "Quarts"),
    16: ("Milligram", "Milligrams"), 17: ("Microgram", "Micrograms"),
    31: ("Serving", "Servings"),
}


class LoseItError(RuntimeError):
    """The LoseIt server rejected a call, or a write did not verify."""


class SyncConflictError(LoseItError):
    """The gateway rejected a write bundle with HTTP 409: the account
    state moved past the sync token the bundle was based on (a change
    was made in the app or on another device). The write was NOT
    applied; refresh and rebuild before retrying."""


class LoseItAuthError(LoseItError):
    """The session is expired or rejected; the user must log in again."""

    def __init__(self, reason: str):
        super().__init__(
            f"{reason} Log in again: 'loseit login --password' (LOSEIT_EMAIL/LOSEIT_PASSWORD "
            "or ~/.config/loseit/credentials.env), or 'loseit login --cookies FILE' "
            "(cookies exported from a logged-in browser).")


def day_number(d: date) -> int:
    """Lose It! day number: days since 2000-12-31 (9481 == 2026-12-16)."""
    return (d - DAY_EPOCH).days


def day_date(n: int) -> date:
    return DAY_EPOCH + timedelta(days=int(n))


# ──────────────────────────────────────────────
# Credentials and session cache
# ──────────────────────────────────────────────

def _session_dir() -> Path:
    from . import session as session_mod  # read at call time (tests patch it)
    return Path(session_mod.SESSION_DIR)


def load_credentials() -> tuple[str, str] | None:
    """(email, password) from the environment or credentials.env, else None."""
    email = os.environ.get("LOSEIT_EMAIL", "")
    password = os.environ.get("LOSEIT_PASSWORD", "")
    if email and password:
        return email, password
    path = _session_dir() / "credentials.env"
    try:
        text = path.read_text()
    except OSError:
        return None
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("'\"")
    email = values.get("LOSEIT_EMAIL", "")
    password = values.get("LOSEIT_PASSWORD", "")
    return (email, password) if email and password else None


class MobileSession:
    """Cached login: the JWT cookies + user id, stored mode 600."""

    FILE_NAME = "mobile-session.json"

    def __init__(self, user_id: int = 0, username: str = "", cookies: dict | None = None,
                 device_id: str = ""):
        self.user_id = user_id
        self.username = username
        self.cookies = cookies or {}
        self.device_id = device_id or ("DROID-UID-" + _uuid.uuid4().hex[:16].upper())

    @property
    def path(self) -> Path:
        return _session_dir() / self.FILE_NAME

    def expires_at(self) -> datetime | None:
        from .session import jwt_expiry
        token = self.cookies.get("liauth") or self.cookies.get("fn_auth") or ""
        return jwt_expiry(token) if token else None

    def is_valid(self) -> bool:
        if not (self.user_id and self.cookies.get("liauth")):
            return False
        expires = self.expires_at()
        return expires is not None and expires - datetime.now(timezone.utc) > SESSION_REFRESH_MARGIN

    @classmethod
    def load(cls) -> "MobileSession | None":
        try:
            data = json.loads((_session_dir() / cls.FILE_NAME).read_text())
            return cls(data["user_id"], data.get("username", ""), data.get("cookies", {}),
                       data.get("device_id", ""))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def save(self) -> None:
        directory = _session_dir()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = json.dumps({"user_id": self.user_id, "username": self.username,
                              "cookies": self.cookies, "device_id": self.device_id}, indent=1)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(payload)
        os.chmod(self.path, 0o600)


# ──────────────────────────────────────────────
# Protobuf classes (descriptor recovered from the app)
# ──────────────────────────────────────────────

_CLASSES: dict | None = None


def proto_classes() -> dict:
    """Message classes from the recovered UserDatabase descriptor."""
    global _CLASSES
    if _CLASSES is None:
        pool = descriptor_pool.DescriptorPool()
        pool.AddSerializedFile(Path(__file__).with_name("userdatabase_proto.bin").read_bytes())
        names = {
            "request": "loseit.LoseItGatewayTransactionBundleRequest",
            "response": "loseit.LoseItGatewayTransactionBundleResponse",
        }
        _CLASSES = {}
        for key, name in names.items():
            desc = pool.FindMessageTypeByName(name)
            try:
                _CLASSES[key] = message_factory.GetMessageClass(desc)
            except AttributeError:   # protobuf < 5
                _CLASSES[key] = message_factory.MessageFactory(pool).GetPrototype(desc)
    return _CLASSES


# ──────────────────────────────────────────────
# Gateway / API client
# ──────────────────────────────────────────────

class MobileClient:
    """HTTP client for api.loseit.com + gateway.loseit.com.

    One login session is reused across calls; a 401 triggers one
    re-login + retry (the app does the same). Request volume stays
    app-like: reads come from the snapshot, writes are single bundles.
    """

    def __init__(self, http: httpx.Client | None = None):
        self._http = http or httpx.Client(timeout=httpx.Timeout(30.0, read=300.0))
        self._session: MobileSession | None = None

    # session handling
    def session(self) -> MobileSession:
        if self._session is None:
            cached = MobileSession.load()
            if cached and cached.is_valid():
                self._session = cached
            elif load_credentials():
                self._session = self.login()
            else:
                raise LoseItAuthError("Not authenticated.")
        return self._session

    def has_auth(self) -> bool:
        """True when a cached session or stored credentials exist."""
        cached = MobileSession.load()
        return bool((cached and cached.is_valid()) or load_credentials())

    def login(self, email: str | None = None, password: str | None = None) -> MobileSession:
        if email is None or password is None:
            creds = load_credentials()
            if not creds:
                raise LoseItAuthError("No stored credentials.")
            email, password = creds
        device_id = (MobileSession.load() or MobileSession()).device_id
        resp = self._http.post(LOGIN_URL, headers={"Accept": "application/json"},
                               data={"username": email, "password": password,
                                     "grant_type": "password"})
        if resp.status_code == 429:
            raise LoseItAuthError("Login was rate-limited (HTTP 429); wait before retrying.")
        if resp.status_code != 200:
            raise LoseItAuthError(f"Login failed (HTTP {resp.status_code}).")
        try:
            body = resp.json()
        except ValueError:
            raise LoseItAuthError("Login failed (unexpected response).") from None
        cookies = {k: v for k, v in resp.cookies.items()
                   if k in ("liauth", "fn_auth", "fn_authed")}
        if not cookies.get("liauth"):
            raise LoseItAuthError("Login failed (no session cookie issued).")
        session = MobileSession(int(body.get("user_id") or 0),
                                str(body.get("username") or email), cookies, device_id)
        if not session.user_id:
            raise LoseItAuthError("Login failed (no user id in response).")
        session.save()
        self._session = session
        return session

    def _headers(self, session: MobileSession) -> dict:
        cookie = "; ".join([f"{k}={v}" for k, v in session.cookies.items()] +
                           ["loseitlocale=en-US"])
        return {
            "Content-Type": "application/octet-stream; charset=utf-8",
            "User-Agent": f"LoseIt!/{APP_VERSION} (Android 16; Pixel 8)",
            "x-Loseit-Version": API_VERSION_HEADER,
            "x-Loseit-Device": session.device_id,
            "x-Loseit-Device-Type": "Android",
            "x-Loseit-HoursFromGMT": "-5",
            "Accept": "application/octet-stream",
            "Cookie": cookie,
        }

    def _gateway_post(self, path: str, content: bytes, _retried: bool = False) -> httpx.Response:
        session = self.session()
        resp = self._http.post(GW_BASE + path, headers=self._headers(session), content=content)
        if resp.status_code == 401 and not _retried and load_credentials():
            self._session = self.login()
            return self._gateway_post(path, content, _retried=True)
        if resp.status_code == 401:
            raise LoseItAuthError("The gateway rejected the session (HTTP 401).")
        if resp.status_code == 409:
            raise SyncConflictError("Gateway sync conflict (HTTP 409); the account state "
                                    "changed elsewhere — re-read before writing.")
        if resp.status_code == 429:
            raise LoseItError("Gateway rate-limited the request (HTTP 429); stop and retry later.")
        if resp.status_code != 200:
            raise LoseItError(f"Gateway error (HTTP {resp.status_code}) for {path}.")
        return resp

    # bundle protocol
    def _parse_response(self, content: bytes):
        resp_cls = proto_classes()["response"]
        message = resp_cls()
        message.ParseFromString(content)
        return message

    def bootstrap_token(self) -> int | None:
        """An empty bundle returns the current syncToken (no data moves)."""
        session = self.session()
        req = proto_classes()["request"]()
        req.databaseUserId = session.user_id
        resp = self._gateway_post(BUNDLE_PATH, req.SerializeToString())
        message = self._parse_response(resp.content)
        return message.syncToken if message.HasField("syncToken") else None

    def new_transaction(self, bundle, txid: int | None = None):
        """A transaction on `bundle` with the app's discipline: version=2."""
        tx = bundle.transactions.add()
        tx.transactionId = txid if txid is not None else (
            1_900_000_000 + secrets.randbelow(50_000_000))
        tx.version = TX_VERSION
        return tx

    def pull_changes(self, token: int | None) -> tuple[list, int | None]:
        """The app's steady-state sync pull: an empty bundle carrying the
        stored syncToken returns the server transactions made since that
        token (``transactionsToSync``) plus the next token. This is the
        live read path — the local snapshot is only a cache of what sync
        delivered (bootstrap is the full database download)."""
        session = self.session()
        req = proto_classes()["request"]()
        req.databaseUserId = session.user_id
        if token:
            req.syncToken = token
        resp = self._gateway_post(BUNDLE_PATH, req.SerializeToString())
        message = self._parse_response(resp.content)
        new_token = message.syncToken if message.HasField("syncToken") else None
        return list(message.transactionsToSync), new_token

    def send_bundle(self, build, token: int | None = None) -> tuple[list[int], int | None]:
        """POST one bundle built by `build(bundle)` and return (acked
        transaction ids, new syncToken). Raises LoseItError on any
        non-200 (handled in _gateway_post).

        `token` is the sync token the write was based on — normally the
        local snapshot's stored token. Sending it (instead of always
        bootstrapping the head token) is what lets the gateway's
        conflict check work: if the account changed after that token,
        the POST is rejected with HTTP 409 (SyncConflictError) instead
        of silently overwriting the newer state. With token=None the
        head token is bootstrapped (no conflict detection)."""
        session = self.session()
        if token is None:
            token = self.bootstrap_token()
        req = proto_classes()["request"]()
        req.databaseUserId = session.user_id
        if token:
            req.syncToken = token
        build(req)
        resp = self._gateway_post(BUNDLE_PATH, req.SerializeToString())
        message = self._parse_response(resp.content)
        new_token = message.syncToken if message.HasField("syncToken") else None
        return list(message.transactionId), new_token

    def download_snapshot(self) -> bytes:
        resp = self._gateway_post(DATABASE_PATH, b"")
        if not resp.content.startswith(b"SQLite format 3\x00"):
            raise LoseItError("Snapshot download did not return a database.")
        return resp.content

    def fetch_profile(self) -> dict | None:
        """GET /me/profile (JSON) — best-effort overlay for recent days
        (it carries per-entry `pending` flags the snapshot lacks)."""
        try:
            session = self.session()
            resp = self._http.get(PROFILE_URL, headers=self._headers(session))
            if resp.status_code != 200:
                return None
            return resp.json()
        except (httpx.HTTPError, ValueError, LoseItError):
            return None


# ──────────────────────────────────────────────
# Applying sync transactions to the local snapshot
# ──────────────────────────────────────────────

class SyncResetNeeded(Exception):
    """A pulled transaction asks for a full reset (clearTables); the
    store falls back to a fresh database download."""


def _proto_nutrient_values(nutrients) -> dict:
    """{db column: value} from a FoodNutrients proto: core fields plus
    the extended values map (unknowns stay at the -1.0 sentinel)."""
    out = {}
    for col, _key, proto_field, _map in NUTRIENT_COLUMNS:
        out[col] = float(getattr(nutrients, proto_field))
    values = nutrients.values
    items = values.items() if hasattr(values, "items") else (
        (e.key, e.value) for e in values)
    by_map = {map_key: col for col, map_key in EXT_NUTRIENT_COLUMNS}
    for map_key, value in items:
        if map_key in by_map:
            out[by_map[map_key]] = float(value)
    for col, _map_key in EXT_NUTRIENT_COLUMNS:
        out.setdefault(col, -1.0)
    return out


def _entry_row_from_proto(entry) -> dict:
    ctx, size, nut = entry.context, entry.serving.servingSize, entry.serving.nutrients
    row = {
        "Id": ctx.id, "FoodId": -1, "UniqueId": ctx.uniqueId,
        "FoodUniqueId": entry.food.uniqueId,
        "Date": ctx.date, "MealType": ctx.type, "EntryOrder": ctx.order,
        "Quantity": size.quantity, "MeasureId": size.measure.measureId,
        "MeasureName": size.measure.name, "MeasureNamePlural": size.measure.pluralName,
        "BaseUnits": size.baseUnits, "Deleted": 1 if ctx.deleted else 0,
        "Created": ctx.created if ctx.HasField("created") else None,
        "Timestamp": ctx.timestamp if ctx.HasField("timestamp") else None,
        "TimeZoneOffset": (ctx.timeZoneOffset if ctx.HasField("timeZoneOffset")
                           else None),
        "LocallyMigratedRecord": 1 if ctx.locallyMigratedRecord else 0,
        "LastUpdated": ctx.lastUpdated,
    }
    row.update(_proto_nutrient_values(nut))
    return row


def _table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def _put_row(con: sqlite3.Connection, table: str, row: dict,
             delete_keys: tuple[str, ...] | None = None) -> None:
    """Insert `row` into `table`, restricted to the columns the table
    actually has (the server snapshot and test fixtures differ slightly).
    With `delete_keys`, any existing row with the same key is removed
    first (tables without a usable primary key); otherwise the insert
    relies on the table's UniqueId primary key (INSERT OR REPLACE)."""
    cols = [c for c in row if c in _table_columns(con, table)]
    if not cols:
        return
    if delete_keys:
        where = " AND ".join(f"{k}=?" for k in delete_keys)
        con.execute(f"DELETE FROM {table} WHERE {where}",
                    [row[k] for k in delete_keys])
        verb = "INSERT"
    else:
        verb = "INSERT OR REPLACE"
    con.execute(f"{verb} INTO {table} ({', '.join(cols)}) "
                f"VALUES ({', '.join('?' * len(cols))})", [row[c] for c in cols])


def apply_transactions(con: sqlite3.Connection, transactions) -> dict:
    """Apply pulled sync transactions to the local snapshot database —
    the same upserts the app performs when it syncs. Returns counts per
    table. `deleteByIds` is NEVER applied: it addresses rows by the
    legacy int id (all -1 in the UUID era), so honouring it locally
    could wipe a table on a malformed payload; deletes arrive as
    full-object tombstones in their own table lists and are applied
    there. Raises SyncResetNeeded on clearTables."""
    counts: dict[str, int] = {}
    for tx in transactions:
        if tx.clearTables:
            raise SyncResetNeeded("sync requested clearTables")
        for entry in tx.foodLogEntries:
            _put_row(con, "FoodLogEntries", _entry_row_from_proto(entry),
                    delete_keys=("UniqueId",))
            counts["FoodLogEntries"] = counts.get("FoodLogEntries", 0) + 1
        for ev in tx.entityValues:
            _put_row(con, "EntityValues", {
                "EntityId": ev.entityId, "EntityType": ev.entityType,
                "Name": ev.name, "Value": ev.value,
                "Deleted": 1 if ev.deleted else 0, "LastUpdated": ev.lastUpdated},
                delete_keys=("EntityId", "EntityType", "Name"))
            counts["EntityValues"] = counts.get("EntityValues", 0) + 1
        for af in tx.activeFoods:
            ident, serving = af.foodIdentifier, af.foodServing
            size, nut = serving.servingSize, serving.nutrients
            row = {
                "Id": af.id, "UniqueId": ident.uniqueId, "Name": ident.name,
                "UsdaNum": ident.usdaNumber, "ProductType": int(ident.productType),
                "ProductName": ident.productName, "Image": ident.imageName,
                "LastUsed": af.lastUsed, "TotalUsages": af.totalUsages,
                "MeasureId": size.measure.measureId, "MeasureName": size.measure.name,
                "MeasureNamePlural": size.measure.pluralName,
                "LastServingQuantity": size.quantity,
                "LastServingBaseUnits": size.baseUnits,
                "Visible": 1 if af.visible else 0,
                "VisibleInMyFoods": 1 if af.visibleInMyFoods else 0,
                "LocallyMigratedRecord": 1 if af.locallyMigratedRecord else 0,
                "LastUpdated": af.lastUpdated,
            }
            for col, value in _proto_nutrient_values(nut).items():
                row[f"LastServing{col}"] = value
            _put_row(con, "ActiveFoods", row, delete_keys=("UniqueId",))
            counts["ActiveFoods"] = counts.get("ActiveFoods", 0) + 1
        for sv in tx.activeFoodServings:
            _put_row(con, "ActiveFoodServings", {
                "FoodUniqueId": sv.foodUniqueId, "MeasureId": sv.measureId,
                "Quantity": sv.quantity, "BaseMultiplier": sv.baseMultiplier,
                "Created": sv.created, "LastUpdated": sv.lastUpdated,
                "Deleted": 1 if sv.deleted else 0},
                delete_keys=("FoodUniqueId", "MeasureId"))
            counts["ActiveFoodServings"] = counts.get("ActiveFoodServings", 0) + 1
        for cf in tx.customFoods:
            _put_row(con, "CustomFoods", {
                "Id": cf.id, "Name": cf.name, "Visible": 1 if cf.visible else 0,
                "UniqueId": cf.uniqueId, "Deleted": 1 if cf.deleted else 0,
                "EditingQuantity": int(cf.editingQuantity),
                "LocallyMigratedRecord": 1 if cf.locallyMigratedRecord else 0,
                "LastUpdated": cf.lastUpdated}, delete_keys=("UniqueId",))
            counts["CustomFoods"] = counts.get("CustomFoods", 0) + 1
        for w in tx.recordedWeights:
            _put_row(con, "RecordedWeights", {
                "Date": w.date, "Weight": w.weight, "LastUpdated": w.lastUpdated,
                "Deleted": 1 if w.deleted else 0}, delete_keys=("Date",))
            counts["RecordedWeights"] = counts.get("RecordedWeights", 0) + 1
        for d in tx.dailyLogEntries:
            goals = d.goalsState
            metrics = goals.burnMetrics
            _put_row(con, "DailyLogEntries", {
                "Date": d.date, "CurrentWeight": metrics.weight,
                "CurrentEER": metrics.eer, "CurrentActivityLevel": int(metrics.activityLevel),
                "BudgetCalories": goals.budgetCalories,
                "FoodCalories": d.foodCalories, "ExerciseCalories": d.exerciseCalories,
                "LastUpdated": d.lastUpdated}, delete_keys=("Date",))
            counts["DailyLogEntries"] = counts.get("DailyLogEntries", 0) + 1
        for ex in tx.exerciseLogEntries:
            metrics = ex.burnMetrics
            deleted = 1 if ex.deleted else (4 if ex.forDisplayOnly else 0)
            _put_row(con, "ExerciseLogEntries", {
                "Id": ex.id, "Date": ex.date, "ExerciseName": ex.exercise.name,
                "ExerciseId": ex.exercise.exerciseId,
                "ExerciseCategoryId": ex.exerciseCategory.categoryId,
                "CurrentWeight": metrics.weight, "CurrentEER": metrics.eer,
                "CurrentActivityLevel": int(metrics.activityLevel),
                "Minutes": ex.minutes, "CaloriesBurned": ex.caloriesBurned,
                "UniqueId": ex.uniqueId, "ExerciseUniqueId": ex.exercise.uniqueId,
                "Deleted": deleted,
                "LocallyMigratedRecord": 1 if ex.locallyMigratedRecord else 0,
                "LastUpdated": ex.lastUpdated}, delete_keys=("UniqueId",))
            counts["ExerciseLogEntries"] = counts.get("ExerciseLogEntries", 0) + 1
        for r in tx.recipes:
            _put_row(con, "Recipes", {
                "Id": r.id, "Name": r.name, "Visible": 1 if r.visible else 0,
                "UniqueId": r.uniqueId, "Deleted": 1 if r.deleted else 0,
                "ImageName": r.imageName, "Brand": r.brand,
                "EditingQuantity": r.editingQuantity,
                "RecipeMeasureId": r.recipeMeasureId,
                "PortionQuantity": r.portionQuantity,
                "PortionMeasureId": r.portionMeasureId, "Notes": r.notes,
                "Created": r.created if r.HasField("created") else None,
                "LocallyMigratedRecord": 1 if r.locallyMigratedRecord else 0,
                "LastUpdated": r.lastUpdated}, delete_keys=("UniqueId",))
            counts["Recipes"] = counts.get("Recipes", 0) + 1
        for ing in tx.recipeIngredients:
            size, nut = ing.foodServing.servingSize, ing.foodServing.nutrients
            row = {
                "Id": ing.id, "RecipeId": ing.recipeId,
                "FoodId": ing.foodIdentifier.foodId,
                "UniqueId": ing.uniqueId, "RecipeUniqueId": ing.recipeUniqueId,
                "FoodUniqueId": ing.foodUniqueId,
                "BaseUnits": size.baseUnits, "Quantity": size.quantity,
                "MeasureId": size.measure.measureId, "MeasureName": size.measure.name,
                "MeasureNamePlural": size.measure.pluralName,
                "Deleted": 1 if ing.deleted else 0,
                "LocallyMigratedRecord": 1 if ing.locallyMigratedRecord else 0,
                "LastUpdated": ing.lastUpdated,
            }
            row.update(_proto_nutrient_values(nut))
            _put_row(con, "RecipeIngredients", row, delete_keys=("UniqueId",))
            counts["RecipeIngredients"] = counts.get("RecipeIngredients", 0) + 1
        if len(tx.deleteByIds):
            counts["deleteByIds_skipped"] = (counts.get("deleteByIds_skipped", 0)
                                             + len(tx.deleteByIds))
    return counts


# ──────────────────────────────────────────────
# Snapshot store
# ──────────────────────────────────────────────

class SnapshotStore:
    """The local read model: a SQLite copy of the user's database, kept
    current the way the app keeps its own — an initial full download
    (``user/database?newschema``) at bootstrap, then steady-state sync
    pulls (bundle POSTs carrying the stored syncToken, applying the
    returned transactions locally). The meta file binds the snapshot to
    its account (user id) and stores the sync token; a snapshot whose
    account doesn't match the active session is never read — it is
    replaced by a fresh download for the right account."""

    DB_NAME = "snapshot.sqlite"
    META_NAME = "snapshot-meta.json"

    def __init__(self, client: MobileClient):
        self._client = client

    @property
    def path(self) -> Path:
        return _session_dir() / self.DB_NAME

    @property
    def _meta_path(self) -> Path:
        return _session_dir() / self.META_NAME

    def _read_meta(self) -> dict:
        try:
            data = json.loads(self._meta_path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_meta(self, **updates) -> None:
        meta = self._read_meta()
        meta.update(updates)
        self._meta_path.write_text(json.dumps(meta))

    def _fetched_at(self) -> datetime | None:
        try:
            return datetime.fromisoformat(self._read_meta()["fetched_at"])
        except (ValueError, KeyError, TypeError):
            return None

    def _session_user_id(self) -> int | None:
        try:
            return self._client.session().user_id
        except Exception:
            return None

    # The app's database ships without secondary indexes, so the read
    # model's per-food lookups (FoodLogEntries by food, servings by
    # food) full-scan ~16k rows per food — an all-foods search took
    # ~30 s of pure SQLite time. The snapshot file is a local cache
    # (never uploaded), so local-only indexes are safe; they are
    # (re)created here whenever missing, e.g. after a fresh download
    # replaced the file.
    _INDEXES = {
        "idx_local_fle_food": "CREATE INDEX idx_local_fle_food "
                              "ON FoodLogEntries(FoodUniqueId, Deleted, Date)",
        "idx_local_fle_date": "CREATE INDEX idx_local_fle_date "
                              "ON FoodLogEntries(Date, Deleted)",
        "idx_local_afs_food": "CREATE INDEX idx_local_afs_food "
                              "ON ActiveFoodServings(FoodUniqueId, Deleted)",
        # (No ActiveFoods(UniqueId) index: UniqueId is that table's
        # primary key in the real schema — verified Dec 16, 2026.)
    }

    def sync_token(self) -> int | None:
        """The sync token the local snapshot is based on — the token a
        write bundle must carry for the gateway's conflict check to
        mean anything."""
        token = self._read_meta().get("sync_token")
        return token if isinstance(token, int) else None

    def _ensure_indexes(self) -> None:
        try:
            con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
            try:
                have = {r[0] for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'")}
            finally:
                con.close()
            missing = [sql for name, sql in self._INDEXES.items() if name not in have]
            if not missing:
                return
            con = sqlite3.connect(self.path)
            try:
                for sql in missing:
                    con.execute(sql)
                con.commit()
            finally:
                con.close()
        except sqlite3.Error:
            pass   # indexes are an optimization; never break a read

    def ensure(self, max_age: timedelta = SNAPSHOT_TTL) -> Path:
        fetched = self._fetched_at()
        if (self.path.exists() and fetched is not None
                and datetime.now(timezone.utc) - fetched < max_age):
            # A snapshot bound to a different account is never served,
            # however fresh — it does not describe this session's data.
            user_id = self._session_user_id()
            if user_id is None or self._read_meta().get("user_id") == user_id:
                self._ensure_indexes()
                return self.path
        path = self.refresh()
        self._ensure_indexes()
        return path

    def apply_local(self, transactions) -> None:
        """Apply transactions this client itself just sent (and the
        gateway acked) to the local snapshot — the app updates its own
        database the same way, rather than waiting to pull its own
        writes back. Idempotent (upserts), and a no-op before the first
        download exists."""
        if not self.path.exists():
            return
        con = sqlite3.connect(self.path)
        try:
            apply_transactions(con, transactions)
            con.commit()
        finally:
            con.close()

    def refresh(self, force_download: bool = False) -> Path:
        user_id = self._session_user_id()
        if force_download:
            return self._download(user_id)
        meta = self._read_meta()
        if (self.path.exists() and user_id is not None
                and meta.get("user_id") == user_id and meta.get("sync_token")):
            try:
                transactions, new_token = self._client.pull_changes(meta["sync_token"])
                con = sqlite3.connect(self.path)
                try:
                    apply_transactions(con, transactions)
                    con.commit()
                finally:
                    con.close()
                self._write_meta(
                    fetched_at=datetime.now(timezone.utc).isoformat(),
                    sync_token=new_token or meta["sync_token"], user_id=user_id)
                return self.path
            except Exception:
                pass   # any sync failure falls back to a full download
        return self._download(user_id)

    def _download(self, user_id: int | None) -> Path:
        data = self._client.download_snapshot()
        directory = _session_dir()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_suffix(".sqlite.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, self.path)
        os.chmod(self.path, 0o600)
        token = None
        try:
            token = self._client.bootstrap_token()
        except Exception:
            token = None
        self._meta_path.write_text(json.dumps({
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "user_id": user_id, "sync_token": token}))
        return self.path

    def connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        return con


# ──────────────────────────────────────────────
# Read model over the snapshot
# ──────────────────────────────────────────────

def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


class Diary:
    """Queries over one snapshot database connection."""

    def __init__(self, con: sqlite3.Connection):
        self._con = con
        self._foods: dict[bytes, dict | None] = {}
        self._measures: dict[int, tuple[str, str]] | None = None

    # measures
    def measures(self) -> dict[int, tuple[str, str]]:
        if self._measures is None:
            found = dict(MEASURE_SEED)
            for row in self._con.execute(
                    "SELECT DISTINCT MeasureId, MeasureName, MeasureNamePlural "
                    "FROM FoodLogEntries WHERE MeasureName IS NOT NULL"):
                found[row["MeasureId"]] = (row["MeasureName"],
                                           row["MeasureNamePlural"] or row["MeasureName"])
            for row in self._con.execute(
                    "SELECT DISTINCT MeasureId, MeasureName FROM ActiveFoods "
                    "WHERE MeasureName IS NOT NULL"):
                found.setdefault(row["MeasureId"], (row["MeasureName"], row["MeasureName"]))
            self._measures = found
        return self._measures

    def measure_name(self, measure_id: int) -> tuple[str, str]:
        return self.measures().get(measure_id, (f"unit#{measure_id}", f"unit#{measure_id}"))

    def measure_id(self, name: str) -> int | None:
        wanted = name.strip().lower()
        for mid, (singular, plural) in self.measures().items():
            if wanted in (singular.lower(), plural.lower()):
                return mid
        return None

    # foods
    def food_row(self, uid: bytes) -> dict | None:
        row = self._con.execute("SELECT * FROM ActiveFoods WHERE UniqueId=?", (uid,)).fetchone()
        return dict(row) if row else None

    def custom_food_row(self, uid: bytes) -> dict | None:
        row = self._con.execute("SELECT * FROM CustomFoods WHERE UniqueId=?", (uid,)).fetchone()
        return dict(row) if row else None

    def food(self, uid: bytes) -> dict | None:
        """The food model for one ActiveFoods row: identity, serving
        options and nutrients per base unit (derived from the food's own
        logged entries, falling back to its LastServing* columns)."""
        if uid in self._foods:
            return self._foods[uid]
        row = self.food_row(uid)
        result = self._build_food(row) if row else None
        self._foods[uid] = result
        return result

    def _build_food(self, row: dict) -> dict:
        uid = row["UniqueId"]
        per_base: dict[str, float | None] = {}
        entries = self._con.execute(
            "SELECT * FROM FoodLogEntries WHERE FoodUniqueId=? AND Deleted=0 "
            "AND BaseUnits > 0 ORDER BY Date DESC LIMIT 60", (uid,)).fetchall()
        # The ActiveFoods row's LastServing* nutrients are the food's
        # current stored definition — what the app displays and what an
        # in-app food edit changes — so they win wherever present;
        # logged-entry medians fill the gaps.
        last_base = row.get("LastServingBaseUnits") or 0
        for col, key, _, _ in NUTRIENT_COLUMNS:
            value = None
            if last_base:
                last = row.get(f"LastServing{col}")
                if last is not None and last >= 0:
                    value = last / last_base
            if value is None:
                samples = [r[col] / r["BaseUnits"] for r in entries
                           if r[col] is not None and r[col] >= 0]
                value = _median(samples)
            per_base[key] = value
        ext_per_base: dict[str, float] = {}
        for col, key in EXT_NUTRIENT_COLUMNS:
            value = None
            if last_base:
                last = row.get(f"LastServing{col}")
                if last is not None and last >= 0:
                    value = last / last_base
            if value is None:
                samples = [r[col] / r["BaseUnits"] for r in entries
                           if r[col] is not None and r[col] >= 0]
                value = _median(samples)
            if value is not None:
                ext_per_base[key] = value
        options = []
        for s in self._con.execute(
                "SELECT * FROM ActiveFoodServings WHERE FoodUniqueId=? AND Deleted=0 "
                "ORDER BY MeasureId", (uid,)):
            if not s["Quantity"]:
                continue
            name, plural = self.measure_name(s["MeasureId"])
            options.append({
                "measure_id": s["MeasureId"], "name": name, "plural": plural,
                "quantity": float(s["Quantity"]),
                "base_units": float(s["BaseMultiplier"]),
            })
        # LastServing* records an actual logged conversion for the
        # food's own measure (quantity -> base units). Servings rows
        # can disagree with it (stale app-edit artifacts do — the
        # CarbMaster milk row claims 4 fl oz = 8 base units while its
        # logged history says 14 fl oz = 3.5). Actual history wins.
        last_qty = row.get("LastServingQuantity") or 0
        if last_base and last_qty and row.get("MeasureId"):
            implied = last_base / last_qty   # base units per 1 unit
            for option in options:
                if option["measure_id"] != row["MeasureId"]:
                    continue
                current = option["base_units"] / option["quantity"]
                if abs(current - implied) > 0.01 * max(1.0, implied):
                    option["base_units"] = option["quantity"] * implied
        return {
            "food_id": uid.hex(),
            "uid": uid,
            "name": row["Name"],
            "brand": row.get("ProductName") or "",
            "category": row.get("Image") or "",
            "product_type": row.get("ProductType") or 0,
            "usda": row.get("UsdaNum"),
            "default_measure_id": row.get("MeasureId"),
            "per_base": per_base,
            "ext_per_base": ext_per_base,
            "options": options,
            "row": row,
        }

    def all_foods(self) -> list[dict]:
        out = []
        for row in self._con.execute("SELECT * FROM ActiveFoods ORDER BY Name"):
            food = self.food(row["UniqueId"])
            if food:
                out.append(food)
        return out

    def foods_by_prefix(self, prefix: str) -> list[dict]:
        prefix = prefix.lower()
        out = []
        for row in self._con.execute("SELECT UniqueId FROM ActiveFoods"):
            if row["UniqueId"].hex().startswith(prefix):
                food = self.food(row["UniqueId"])
                if food:
                    out.append(food)
        return out

    # entries
    def entry_rows(self, day: int) -> list[dict]:
        rows = [dict(r) for r in self._con.execute(
            "SELECT * FROM FoodLogEntries WHERE Date=? AND Deleted=0 "
            "ORDER BY MealType, EntryOrder", (day,))]
        extras = self._extras({r["UniqueId"] for r in rows})
        for row in rows:
            row["extra"] = extras.get(row["UniqueId"])
        return rows

    def _extras(self, uids: set[bytes]) -> dict[bytes, int]:
        if not uids:
            return {}
        out = {}
        for row in self._con.execute(
                "SELECT EntityId, Value FROM EntityValues "
                "WHERE Name='FoodLogTypeExtra' AND Deleted=0"):
            if row["EntityId"] in uids:
                try:
                    out[row["EntityId"]] = int(row["Value"])
                except (TypeError, ValueError):
                    pass
        return out

    def entry_row(self, uid: bytes) -> dict | None:
        row = self._con.execute(
            "SELECT * FROM FoodLogEntries WHERE UniqueId=?", (uid,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["extra"] = self._extras({uid}).get(uid)
        return out

    def exercises(self, day: int) -> list[dict]:
        """A day's exercise rows. Deleted=1 rows are gone; Deleted=4 rows
        are tracker workouts folded into the tracker's adjustment entry
        (listed, not credited — see api.summarize)."""
        return [dict(r) for r in self._con.execute(
            "SELECT * FROM ExerciseLogEntries WHERE Date=? AND Deleted != 1 "
            "ORDER BY UniqueId", (day,))]

    def daily_log(self, day: int) -> dict | None:
        row = self._con.execute(
            "SELECT * FROM DailyLogEntries WHERE Date=?", (day,)).fetchone()
        return dict(row) if row else None

    def latest_daily_log(self, day: int) -> dict | None:
        row = self._con.execute(
            "SELECT * FROM DailyLogEntries WHERE Date<=? ORDER BY Date DESC LIMIT 1",
            (day,)).fetchone()
        return dict(row) if row else None

    def goals(self) -> dict[str, str]:
        return {r["Name"]: r["Value"] for r in self._con.execute("SELECT Name, Value FROM Goals")}

    def weights(self, start_day: int, end_day: int) -> list[dict]:
        return [dict(r) for r in self._con.execute(
            "SELECT * FROM RecordedWeights WHERE Deleted=0 AND Date BETWEEN ? AND ? "
            "ORDER BY Date", (start_day, end_day))]

    def latest_weight(self, day: int) -> float | None:
        row = self._con.execute(
            "SELECT Weight FROM RecordedWeights WHERE Deleted=0 AND Date<=? "
            "ORDER BY Date DESC LIMIT 1", (day,)).fetchone()
        return row["Weight"] if row else None

    # recipes
    def recipe_rows(self, include_deleted: bool = False) -> list[dict]:
        sql = "SELECT * FROM Recipes"
        if not include_deleted:
            sql += " WHERE Deleted=0"
        return [dict(r) for r in self._con.execute(sql + " ORDER BY Name")]

    def recipe_ingredients(self, recipe_uid: bytes) -> list[dict]:
        return [dict(r) for r in self._con.execute(
            "SELECT * FROM RecipeIngredients WHERE RecipeUniqueId=? AND Deleted=0 "
            "ORDER BY UniqueId", (recipe_uid,))]


# ──────────────────────────────────────────────
# Entry construction (app-faithful; see RECOVERY.md §1)
# ──────────────────────────────────────────────

_FRACTIONS = [(0.0, ""), (0.25, "1/4"), (1 / 3, "1/3"), (0.5, "1/2"),
              (2 / 3, "2/3"), (0.75, "3/4"), (1.0, "")]


def display_name(quantity: float, name: str, plural: str) -> str:
    """The app's serving display name, e.g. '1/2 Serving', '3 1/2 Fluid ounces'."""
    whole = int(quantity)
    frac = quantity - whole
    best, best_err = "", 2.0
    for val, label in _FRACTIONS:
        err = abs(frac - val)
        if err < best_err:
            best, best_err = label, err
    if best_err > 0.04:
        qstr = f"{quantity:g}"
    elif best == "" and frac > 0.9:
        qstr = str(whole + 1)
    elif best == "":
        qstr = str(whole) if whole else "0"
    elif whole:
        qstr = f"{whole} {best}"
    else:
        qstr = best
    return f"{qstr} {name if quantity <= 1 else (plural or name)}"


def _fill_food(proto_food, food: dict) -> None:
    proto_food.foodId = -1
    proto_food.name = food["name"]
    proto_food.usdaNumber = food["usda"] if food.get("usda") is not None else -1
    proto_food.productType = food.get("product_type") or 0
    proto_food.productName = food.get("brand") or ""
    image = food.get("category") or "Default"
    proto_food.imageName = image
    proto_food.imagePath = image
    proto_food.uniqueId = food["uid"]
    # foodCurationLevel and locale: never set (the app converter doesn't)


def _fill_nutrients(proto_nutrients, totals: dict, base_units: float) -> None:
    """Core nutrient fields are always set (-1.0 = unknown); the values
    map carries every known value ('energy' + snake_case keys)."""
    proto_nutrients.baseUnits = base_units
    values: dict[str, float] = {}
    for _, key, proto_field, map_key in NUTRIENT_COLUMNS:
        value = totals.get(key)
        setattr(proto_nutrients, proto_field, float(value) if value is not None else -1.0)
        if value is not None and value >= 0:
            values[map_key] = float(value)
    for map_key, value in (totals.get("ext") or {}).items():
        if value is not None and value >= 0:
            values[map_key] = float(value)
    field = proto_nutrients.DESCRIPTOR.fields_by_name["values"]
    is_map = (field.message_type is not None
              and field.message_type.GetOptions().map_entry)
    if is_map:
        for key, value in values.items():
            proto_nutrients.values[key] = value
    else:
        for key, value in values.items():
            entry = proto_nutrients.values.add()
            entry.key = key
            entry.value = value


class EntryFactory:
    """Builds FoodLogEntry protos (the classes come from a bundle request
    instance, so no extra descriptor plumbing is needed)."""

    def __init__(self):
        req = proto_classes()["request"]()
        tx = req.transactions.add()
        self._entry_cls = type(tx.foodLogEntries.add())
        self._entity_cls = type(tx.entityValues.add())
        self._named_cls = type(tx.customFoods.add())
        self._active_food_cls = type(tx.activeFoods.add())
        self._serving_row_cls = type(tx.activeFoodServings.add())
        self._recipe_cls = type(tx.recipes.add())
        self._ingredient_cls = type(tx.recipeIngredients.add())
        self._weight_cls = type(tx.recordedWeights.add())

    def new_entry(self):
        return self._entry_cls()

    def new_entity_value(self):
        return self._entity_cls()

    def new_named_entry(self):
        return self._named_cls()

    def new_active_food(self):
        return self._active_food_cls()

    def new_serving_row(self):
        return self._serving_row_cls()

    def new_recipe(self):
        return self._recipe_cls()

    def new_recipe_ingredient(self):
        return self._ingredient_cls()

    def new_recorded_weight(self):
        return self._weight_cls()

    def fill_recipe(self, recipe, *, name: str, recipe_uid: bytes,
                    servings: float, notes: str, icon: str, brand: str = "",
                    now_ms: int, deleted: bool = False,
                    created_ms: int | None = None,
                    portion_quantity: float = 1.0, portion_measure_id: int = 31,
                    recipe_measure_id: int = 31) -> None:
        """Fill a Recipe message (create / edit / tombstone are the same
        full-object upsert; see opus-api-findings.md §1)."""
        recipe.id = -1
        recipe.name = name
        recipe.visible = True
        recipe.uniqueId = recipe_uid
        recipe.deleted = deleted
        recipe.locallyMigratedRecord = False
        recipe.lastUpdated = now_ms
        recipe.editingQuantity = float(servings)
        recipe.recipeMeasureId = recipe_measure_id
        recipe.portionQuantity = float(portion_quantity)
        recipe.portionMeasureId = portion_measure_id
        recipe.notes = notes or ""
        if created_ms is not None:
            recipe.created = created_ms
        recipe.imageName = icon or ""
        recipe.brand = brand or ""
        recipe.isCustom = True

    def fill_recipe_ingredient(self, ing, food: dict, *, recipe_uid: bytes,
                               ingredient_uid: bytes, quantity: float,
                               measure_id: int, name: str, plural: str,
                               base_units: float, totals: dict,
                               now_ms: int, deleted: bool = False) -> None:
        ing.id = -1
        ing.recipeId = -1
        _fill_food(ing.foodIdentifier, food)
        size = ing.foodServing.servingSize
        size.displayName = display_name(quantity, name, plural)
        size.baseUnits = base_units
        size.quantity = quantity
        size.measure.measureId = measure_id
        size.measure.name = name
        size.measure.pluralName = plural or name
        size.isDefault = True
        _fill_nutrients(ing.foodServing.nutrients, totals, base_units)
        ing.uniqueId = ingredient_uid
        ing.foodUniqueId = food["uid"]
        ing.recipeUniqueId = recipe_uid
        ing.deleted = deleted
        ing.locallyMigratedRecord = False
        ing.lastUpdated = now_ms

    def fill_daily_log(self, daily, *, day: int, row: dict,
                       food_calories: float, now_ms: int) -> None:
        """Fill a DailyLogEntry message — the cached per-day totals
        record the app displays (it does not sum FoodLogEntries live).
        Every field except foodCalories is carried verbatim from the
        day's current server row (`row` is a DailyLogEntries snapshot
        row: BudgetCalories, CurrentWeight, CurrentEER,
        CurrentActivityLevel, ExerciseCalories); foodCalories is the
        post-write counted total and lastUpdated is bumped — the same
        recompute the app performs when an entry is saved in it. A day
        with no server row gets no message at all (the caller skips it):
        the app creates the row itself, so one is never fabricated."""
        daily.date = int(day)
        daily.goalsState.budgetCalories = float(row.get("BudgetCalories") or 0.0)
        metrics = daily.goalsState.burnMetrics
        metrics.weight = float(row.get("CurrentWeight") or 0.0)
        metrics.eer = float(row.get("CurrentEER") or 0.0)
        metrics.activityLevel = int(row.get("CurrentActivityLevel") or 0)
        daily.foodCalories = float(food_calories)
        daily.exerciseCalories = float(row.get("ExerciseCalories") or 0.0)
        daily.lastUpdated = now_ms

    def fill_recorded_weight(self, w, *, day: int, weight: float,
                             now_ms: int, deleted: bool = False) -> None:
        """A weigh-in upsert (RecordedWeights is keyed by date; see
        opus-api-findings.md §2)."""
        w.date = int(day)
        w.weight = float(weight)
        w.lastUpdated = now_ms
        w.deleted = deleted

    def fill_custom_food(self, named, active, serving_row, *, name: str,
                         brand: str, category: str, food_uid: bytes,
                         quantity: float, measure_id: int, measure_name: str,
                         measure_plural: str, base_units: float, totals: dict,
                         now_ms: int, day: int) -> None:
        """Fill the three messages that create a custom food, as one
        transaction carries them (verified live on the test account,
        2026-12-16): a NamedEntry in customFoods, an ActiveFood carrying
        the identifier + the food's serving/nutrients, and the serving
        row in activeFoodServings — all under one shared uniqueId (in
        the database every CustomFoods row joins an ActiveFoods row on
        the same UniqueId)."""
        named.id = -1
        named.name = name
        named.visible = True
        named.uniqueId = food_uid
        named.deleted = False
        named.locallyMigratedRecord = False
        named.lastUpdated = now_ms
        named.editingQuantity = quantity

        food = {"name": name, "brand": brand, "category": category,
                "product_type": 0, "usda": None, "uid": food_uid}
        active.id = -1
        _fill_food(active.foodIdentifier, food)
        size = active.foodServing.servingSize
        size.displayName = display_name(quantity, measure_name, measure_plural)
        size.baseUnits = base_units
        size.quantity = quantity
        size.measure.measureId = measure_id
        size.measure.name = measure_name
        size.measure.pluralName = measure_plural or measure_name
        size.isDefault = True
        _fill_nutrients(active.foodServing.nutrients, totals, base_units)
        active.visible = True
        active.lastUsed = day
        active.totalUsages = 0
        active.visibleInMyFoods = True
        active.locallyMigratedRecord = False
        active.lastUpdated = now_ms

        serving_row.foodUniqueId = food_uid
        serving_row.measureId = measure_id
        serving_row.quantity = quantity
        serving_row.baseMultiplier = base_units
        serving_row.created = now_ms
        serving_row.lastUpdated = now_ms
        serving_row.deleted = False

    def fill_database_food(self, active, serving_rows: list, food: dict, *,
                           now_ms: int, day: int) -> None:
        """Fill the ActiveFood + serving rows that register a fitnow
        database food in the user's database, mirroring fill_custom_food
        minus the customFoods NamedEntry (this food is not a custom
        food). `food` is a Diary-shaped model whose per_base nutrients
        are per batch and whose options are normalized to quantity 1.0
        with base_units in batches per unit (see client/fitnow.py); the
        ActiveFood's own serving is the food's default option, with
        totals for one default serving.
        """
        default = None
        for option in food["options"]:
            if option["measure_id"] == food.get("default_measure_id"):
                default = option
                break
        if default is None:
            default = food["options"][0]
        totals = {k: (v * default["base_units"] if v is not None else None)
                  for k, v in food["per_base"].items()}
        totals["ext"] = {k: v * default["base_units"]
                         for k, v in (food.get("ext_per_base") or {}).items()}
        active.id = -1
        _fill_food(active.foodIdentifier, food)
        size = active.foodServing.servingSize
        size.displayName = display_name(default["quantity"], default["name"],
                                        default["plural"])
        size.baseUnits = default["base_units"]
        size.quantity = default["quantity"]
        size.measure.measureId = default["measure_id"]
        size.measure.name = default["name"]
        size.measure.pluralName = default["plural"] or default["name"]
        size.isDefault = True
        _fill_nutrients(active.foodServing.nutrients, totals, default["base_units"])
        active.visible = True
        active.lastUsed = day
        active.totalUsages = 0
        active.visibleInMyFoods = False
        active.locallyMigratedRecord = False
        active.lastUpdated = now_ms
        for row_proto, option in zip(serving_rows, food["options"]):
            row_proto.foodUniqueId = food["uid"]
            row_proto.measureId = option["measure_id"]
            row_proto.quantity = option["quantity"]
            row_proto.baseMultiplier = option["base_units"]
            row_proto.created = now_ms
            row_proto.lastUpdated = now_ms
            row_proto.deleted = False

    def fill_from_spec(self, entry, food: dict, *, day: int, meal_type: int,
                       order: int, quantity: float, measure_id: int,
                       name: str, plural: str, base_units: float,
                       totals: dict, pending: bool, now_ms: int,
                       entry_uid: bytes, created_ms: int | None) -> None:
        ctx = entry.context
        ctx.id = -1
        ctx.date = day
        ctx.type = meal_type
        ctx.order = order
        ctx.uniqueId = entry_uid
        ctx.deleted = False
        ctx.locallyMigratedRecord = False
        if created_ms is not None:
            ctx.created = created_ms
        ctx.lastUpdated = now_ms
        ctx.pending = pending
        _fill_food(entry.food, food)
        size = entry.serving.servingSize
        size.displayName = display_name(quantity, name, plural)
        size.baseUnits = base_units
        size.quantity = quantity
        size.measure.measureId = measure_id
        size.measure.name = name
        size.measure.pluralName = plural or name
        size.isDefault = True
        _fill_nutrients(entry.serving.nutrients, totals, base_units)

    def fill_from_row(self, entry, row: dict, food: dict, *, pending: bool,
                      now_ms: int, deleted: bool | None = None,
                      overrides: dict | None = None) -> None:
        """An entry proto from a snapshot row (edit / tombstone), with the
        app's field discipline: created/timestamp carried only when the
        row has them, nutrients rebuilt from the row's totals."""
        overrides = overrides or {}
        get = lambda key: overrides.get(key, row.get(key))  # noqa: E731
        ctx = entry.context
        ctx.id = row["Id"]
        ctx.date = get("Date")
        ctx.type = get("MealType")
        ctx.order = get("EntryOrder")
        ctx.uniqueId = row["UniqueId"]
        ctx.deleted = row["Deleted"] if deleted is None else deleted
        ctx.locallyMigratedRecord = False
        if row.get("Timestamp") is not None:
            ctx.timestamp = int(row["Timestamp"])
            tzo = row.get("TimeZoneOffset")
            ctx.timeZoneOffset = float(tzo) if tzo is not None else 0.0
        if row.get("Created") is not None:
            ctx.created = int(row["Created"])
        ctx.lastUpdated = now_ms
        ctx.pending = pending
        _fill_food(entry.food, food)
        quantity = float(get("Quantity"))
        base_units = float(get("BaseUnits"))
        name = get("MeasureName")
        plural = get("MeasureNamePlural") or name
        size = entry.serving.servingSize
        size.displayName = display_name(quantity, name, plural)
        size.baseUnits = base_units
        size.quantity = quantity
        size.measure.measureId = get("MeasureId")
        size.measure.name = name
        size.measure.pluralName = plural
        size.isDefault = True
        totals = {key: (float(get(col)) if get(col) is not None and get(col) >= 0 else None)
                  for col, key, _, _ in NUTRIENT_COLUMNS}
        totals["ext"] = {map_key: float(get(col)) for col, map_key in EXT_NUTRIENT_COLUMNS
                         if get(col) is not None and get(col) >= 0}
        _fill_nutrients(entry.serving.nutrients, totals, base_units)

    def fill_slot(self, entity, entry_uid: bytes, slot: int, now_ms: int,
                  deleted: bool = False) -> None:
        """Fill an EntityValue message with the FoodLogTypeExtra that
        carries an entry's snack slot (EntityType 9 = food log entry)."""
        entity.entityId = entry_uid
        entity.entityType = 9
        entity.name = "FoodLogTypeExtra"
        entity.value = str(slot)
        entity.deleted = deleted
        entity.lastUpdated = now_ms


def now_ms() -> int:
    return int(time.time() * 1000)


def new_entry_uid() -> bytes:
    return _uuid.uuid4().bytes
