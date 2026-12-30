"""LoseIt API client on the mobile backend (see client/mobile.py).

The command surface and JSON shapes are the ones the CLI has always
exposed; the transport underneath is now the phone apps' API: reads are
served from the downloaded user-database snapshot, writes are protobuf
transaction bundles built exactly as the app builds them. The GWT web
service this module used until Dec 2026 was retired server-side.

Data notes:
- Entry nutrients in the snapshot are totals for the logged amount;
  -1.0 / NULL means "unknown" and reads as 0 in totals (as before).
- The snapshot has no per-entry `pending` column: pending comes from the
  /me/profile overlay for recent days, and from the date itself (future
  days are pending) otherwise. The server's own counted total for a day
  is DailyLogEntries.FoodCalories; entry sums matched it on every
  verified day. The app displays that cached record rather than a live
  sum, so every write bundle that changes a day's entries also carries
  the day's DailyLogEntry with the recomputed total (see
  _sync_daily_totals).
- Snack slots live in EntityValues (FoodLogTypeExtra), not on the entry.
"""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timedelta, timezone

from . import mobile
from .mobile import Diary, EntryFactory, LoseItAuthError, LoseItError
from .parse import (Item, default_meal, default_snack_slot, normalize_meal,
                    normalize_words, query_variants)
from .recent import REFRESH_DAYS, RecentFoods, _match_score, _primary_match, rank_search_results
from .session import SessionStore  # noqa: F401  (kept for legacy importers)

__all__ = ["LoseItAPI", "LoseItError", "LoseItAuthError", "PartialLogError",
           "MEALS", "MEAL_NAMES", "SNACK_SLOTS", "parse_meal", "default_snack_slot",
           "default_pending", "key_to_hex", "measure_name", "find_measure"]

# Meal names in type order (FoodLogEntryContext.type): Breakfast 0,
# Lunch 1, Dinner 2, Snacks 3.
MEALS = ["breakfast", "lunch", "dinner", "snacks"]
# FoodLogTypeExtra values: the snack slot, for snacks entries only
SNACK_SLOTS = ["early", "morning", "afternoon", "late"]
MEAL_NAMES = MEALS + [f"{slot}-snacks" for slot in SNACK_SLOTS]

NUTRIENT_KEYS = [key for _, key, _, _ in mobile.NUTRIENT_COLUMNS]

# Measure dimensions for unit conversion: name -> (dimension, size in
# grams or millilitres). Count units have dimension None.
_MEASURE_INFO = {
    "teaspoon": ("vol", 4.92892), "tablespoon": ("vol", 14.7868), "cup": ("vol", 236.588),
    "piece": (None, 0), "each": (None, 0), "ounce": ("wt", 28.3495), "pound": ("wt", 453.592),
    "gram": ("wt", 1.0), "kilogram": ("wt", 1000.0), "fluid ounce": ("vol", 29.5735),
    "milliliter": ("vol", 1.0), "liter": ("vol", 1000.0), "gallon": ("vol", 3785.41),
    "pint": ("vol", 473.176), "quart": ("vol", 946.353), "milligram": ("wt", 0.001),
    "microgram": ("wt", 1e-6), "intake": (None, 0), "bottle": (None, 0), "box": (None, 0),
    "can": (None, 0), "cube": (None, 0), "jar": (None, 0), "stick": (None, 0),
    "tablet": (None, 0), "slice": (None, 0), "serving": (None, 0), "scoop": (None, 0),
    "container": (None, 0), "package": (None, 0), "pouch": (None, 0),
}
_UNIT_ALIASES = {"g": "gram", "grams": "gram", "kg": "kilogram", "mg": "milligram",
                 "oz": "ounce", "ounces": "ounce", "lb": "pound", "lbs": "pound",
                 "ml": "milliliter", "l": "liter", "floz": "fluid ounce",
                 "fl oz": "fluid ounce", "tsp": "teaspoon", "tbsp": "tablespoon",
                 "cups": "cup", "servings": "serving", "pieces": "piece", "slices": "slice"}

_HEX_PREFIX = re.compile(r"^[0-9a-f]{4,32}$")

# A single entry above this gets a "check the amount" note
LARGE_ENTRY_CALORIES = 2000


class PartialLogError(RuntimeError):
    """A multi-item log failed partway; `logged` lists what was saved."""

    def __init__(self, logged: list[dict], failed_input: str, cause: Exception):
        super().__init__(f"Logged {len(logged)} item(s), then failed on {failed_input!r}: {cause}")
        self.logged, self.failed_input, self.cause = logged, failed_input, cause


def parse_meal(meal: str) -> tuple[str, int | None]:
    """"lunch" -> ("lunch", None); "morning-snacks" / "morning snacks" -> ("snacks", 1)."""
    canonical = normalize_meal(meal)
    if canonical is None:
        raise ValueError(f"Meal must be one of {', '.join(MEAL_NAMES)}")
    if canonical in MEALS:
        return canonical, None
    slot = canonical.removesuffix("-snacks")
    return "snacks", SNACK_SLOTS.index(slot)


def _resolve_write_meal(meal: str, target_date: date) -> tuple[str, int | None]:
    """Parse a meal for writing; plain 'snacks' gets the local time-of-day
    slot only when target_date is today (past/future dates stay slotless)."""
    base, slot = parse_meal(meal)
    if base == "snacks" and slot is None and target_date == date.today():
        slot = SNACK_SLOTS.index(default_snack_slot())
    return base, slot


def default_pending(day: date) -> bool:
    """New entries on a future day are pending, like the app's pre-logged foods."""
    return day > date.today()


def key_to_hex(raw) -> str:
    """A 16-byte id as 32-char hex (bytes pass through; str is lowercased)."""
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).hex()
    return str(raw).lower()


def _canonical_unit(unit: str) -> str:
    u = unit.strip().lower()
    return _UNIT_ALIASES.get(u, u)


def measure_name(measure_id: int, diary: Diary | None = None) -> str:
    if diary is not None:
        return diary.measure_name(measure_id)[0]
    return mobile.MEASURE_SEED.get(measure_id, (f"unit#{measure_id}",))[0]


def find_measure(unit: str, diary: Diary | None = None) -> int:
    """The measure id for a user-supplied unit name."""
    if diary is not None:
        found = diary.measure_id(_canonical_unit(unit))
        if found is not None:
            return found
    wanted = _canonical_unit(unit)
    for mid, (name, _) in mobile.MEASURE_SEED.items():
        if name.lower() == wanted:
            return mid
    raise ValueError(f"Unknown unit: {unit}")


def _meal_of(row: dict) -> tuple[str, str | None]:
    """(meal, snack slot) for a snapshot entry row."""
    meal = MEALS[row["MealType"]] if 0 <= row["MealType"] < len(MEALS) else "other"
    slot = None
    if meal == "snacks" and row.get("extra") is not None and 0 <= row["extra"] < len(SNACK_SLOTS):
        slot = SNACK_SLOTS[row["extra"]]
    return meal, slot


def _meal_name(row: dict) -> str:
    meal, slot = _meal_of(row)
    return f"{slot}-snacks" if slot else meal


def _row_calories(row: dict) -> float:
    value = row.get("Calories")
    return float(value) if value is not None and value >= 0 else 0.0


def _row_totals(row: dict) -> dict:
    """Nutrient totals of a snapshot entry row (unknown reads as None)."""
    totals = {key: (float(row[col]) if row.get(col) is not None and row[col] >= 0 else None)
              for col, key, _, _ in mobile.NUTRIENT_COLUMNS}
    totals["ext"] = {map_key: float(row[col]) for col, map_key in mobile.EXT_NUTRIENT_COLUMNS
                     if row.get(col) is not None and row[col] >= 0}
    return totals


# ──────────────────────────────────────────────
# Client
# ──────────────────────────────────────────────

class LoseItAPI:
    """High-level LoseIt API client (mobile backend)."""

    def __init__(self, client: mobile.MobileClient | None = None, fitnow_client=None):
        self._client = client or mobile.MobileClient()
        if not self._client.has_auth():
            raise LoseItAuthError("Not authenticated.")
        self._store = mobile.SnapshotStore(self._client)
        self._factory = EntryFactory()
        self._overlay: dict[str, bool] | None = None
        # Live food search (client/fitnow.py). An explicit client wins;
        # the default real client is only built against the real mobile
        # backend (test fakes stay offline), and any live failure falls
        # back to snapshot-only search.
        self._fitnow_client = fitnow_client
        self._fitnow_auto = fitnow_client is None and isinstance(
            self._client, mobile.MobileClient)
        self._fitnow_cache: dict[str, dict] | None = None

    # ── live (fitnow) food search ──
    def _fitnow(self):
        if self._fitnow_client is None and self._fitnow_auto:
            from . import fitnow as fitnow_mod
            device_id = fitnow_mod.DEFAULT_DEVICE_ID
            session = mobile.MobileSession.load()
            if session is not None and session.device_id:
                device_id = session.device_id
            self._fitnow_client = fitnow_mod.FitNowClient(device_id=device_id)
        return self._fitnow_client

    def _fitnow_cache_path(self):
        from pathlib import Path
        from . import session as session_mod  # read at call time (tests patch it)
        return Path(session_mod.SESSION_DIR) / "fitnow-foods.json"

    def _fitnow_models(self) -> dict[str, dict]:
        """Cached fitnow food models by food id (memory + the
        fitnow-foods.json sidecar, so an id found by `search` in one
        process can be logged by a later one)."""
        if self._fitnow_cache is None:
            self._fitnow_cache = {}
            try:
                data = json.loads(self._fitnow_cache_path().read_text())
                from .fitnow import model_from_json
                for food_id, model in data.items():
                    self._fitnow_cache[food_id] = model_from_json(model)
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return self._fitnow_cache

    def _remember_fitnow(self, foods: list[dict]) -> None:
        import threading
        lock = self.__dict__.setdefault("_remember_lock", threading.Lock())
        with lock:
            self._remember_fitnow_locked(foods)

    def _remember_fitnow_locked(self, foods: list[dict]) -> None:
        cache = self._fitnow_models()
        changed = False
        for food in foods:
            if cache.get(food["food_id"]) != food:
                cache[food["food_id"]] = food
                changed = True
        if changed:
            from .fitnow import model_to_json
            path = self._fitnow_cache_path()
            try:
                path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                path.write_text(json.dumps(
                    {fid: model_to_json(f) for fid, f in cache.items()}, indent=1))
            except OSError:
                pass

    def _live_search(self, query: str, limit: int, brand: str | None = None) -> list[dict]:
        """Live fitnow search, cached per (query, limit, brand) for the
        life of this process — one multi-item log used to pay the ~30 s
        live call once per item (plus retries of near-identical
        variant queries)."""
        key = (query.strip().lower(), limit, (brand or "").lower())
        cache = self.__dict__.setdefault("_live_cache", {})
        if key in cache:
            return cache[key]
        client = self._fitnow()
        if client is None:
            cache[key] = []
            return []
        try:
            foods = client.search(query, limit=limit, brand=brand)
        except Exception:
            foods = []   # live search is best-effort; the snapshot still answers
        cache[key] = foods
        self._remember_fitnow(foods)
        return foods

    def _prefetch_live(self, queries: list[str]) -> None:
        """Warm the live-search cache for several queries in parallel
        (the calls are independent HTTP requests; serially they cost
        ~30 s each). Best-effort: failures land in the cache as []."""
        todo = [q for q in dict.fromkeys(queries)
                if (q.strip().lower(), 15, "") not in self.__dict__.get("_live_cache", {})]
        if not todo or self._fitnow() is None:
            return
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(4, len(todo))) as pool:
            list(pool.map(lambda q: self._live_search(q, limit=15), todo))

    def barcode_search(self, code: str) -> dict | None:
        """Look a barcode/UPC up in the live database; returns a
        search-style result (loggable by its food_id) or None."""
        client = self._fitnow()
        if client is None:
            return None
        food = client.barcode(code)
        if food is None:
            return None
        self._remember_fitnow([food])
        result = {"food_id": food["food_id"], "name": food["name"],
                  "brand": food["brand"], "category": food["category"]}
        option = self._default_option(food)
        calories = food["per_base"].get("calories")
        if option is not None and calories is not None:
            result["serving"] = f"{option['quantity']:g} {option['name']}"
            result["calories"] = round(calories * option["base_units"], 1)
        return result

    def natural_language(self, text: str) -> dict:
        """Parse free text into foods via the app's text-to-food
        service: matched foods with quantities/units and per-item
        calories, plus anything the service couldn't match. Matched
        foods are cached, so they can be logged by food_id."""
        client = self._fitnow()
        if client is None:
            raise LoseItError("Natural-language parsing needs the live food service.")
        parsed = client.natural_language(text)
        matched = []
        for m in parsed["matched"]:
            food = m["food"]
            self._remember_fitnow([food])
            option = next((o for o in food["options"]
                           if o["measure_id"] == m["measure_id"]), None)
            calories = None
            if option is not None and food["per_base"].get("calories") is not None:
                calories = round(food["per_base"]["calories"] * m["quantity"]
                                 / option["quantity"] * option["base_units"], 1)
            matched.append({
                "food_id": food["food_id"], "name": food["name"], "brand": food["brand"],
                "quantity": m["quantity"], "unit": m["measure_name"],
                "calories": calories, "original_text": m["original_text"],
            })
        return {"matched": matched, "unmatched": parsed["unmatched"]}

    def _account_key(self) -> str:
        """The recents index is keyed per account (by user id) so one
        account's refresh can never prune another's cached recents.
        Derived from the session without forcing a login."""
        client = self._client
        sess = getattr(client, "_session", None)
        if sess is not None and getattr(sess, "user_id", 0):
            return str(sess.user_id)
        cached = mobile.MobileSession.load()
        if cached is not None and cached.user_id:
            return str(cached.user_id)
        fn = getattr(client, "session", None)
        if callable(fn):
            try:
                return str(fn().user_id)
            except Exception:
                pass
        return "default"

    # snapshot access
    def _diary(self, refresh: bool = False) -> Diary:
        if refresh:
            self._store.refresh()
        else:
            self._store.ensure()
        return Diary(self._store.connect())

    def _pending_overlay(self) -> dict[str, bool]:
        """{entry id hex: pending} from /me/profile's recently logged
        entries (the only read surface that exposes the flag)."""
        if self._overlay is None:
            self._overlay = {}
            profile = self._client.fetch_profile()
            recent = (profile or {}).get("recently_logged") or {}
            import base64
            for entry in recent.get("foodLogEntries") or []:
                ctx = entry.get("context") or {}
                uid = ctx.get("uniqueId")
                if uid:
                    try:
                        self._overlay[base64.b64decode(uid).hex()] = bool(ctx.get("pending"))
                    except (ValueError, TypeError):
                        pass
        return self._overlay

    def _is_pending(self, row: dict, day: date) -> bool:
        overlay = self._pending_overlay()
        uid = row["UniqueId"].hex()
        if uid in overlay:
            return overlay[uid]
        return day > date.today()

    # ── daily summary ──
    def _entry_dicts(self, diary: Diary, target: date) -> list[dict]:
        out = []
        for row in diary.entry_rows(mobile.day_number(target)):
            food = diary.food(row["FoodUniqueId"])
            meal, slot = _meal_of(row)
            out.append({
                "entry_id": row["UniqueId"].hex(),
                "food_id": row["FoodUniqueId"].hex(),
                "name": food["name"] if food else "Unknown food",
                "brand": food["brand"] if food else "",
                "category": food["category"] if food else "",
                "meal": meal,
                "snack_slot": slot,
                "pending": self._is_pending(row, target),
                "amount": round(float(row["Quantity"]), 2),
                "unit": row["MeasureName"] or "",
                "calories": round(_row_calories(row), 1),
                "_row": row,
            })
        return out

    def get_daily_summary(self, target_date: date | None = None) -> dict:
        target = target_date or date.today()
        diary = self._diary()
        entries = self._entry_dicts(diary, target)
        totals = {k: 0.0 for k in NUTRIENT_KEYS}
        for entry in entries:
            if entry["pending"]:
                continue   # pending (planned) entries don't count until confirmed
            row = entry["_row"]
            for col, key, _, _ in mobile.NUTRIENT_COLUMNS:
                value = row.get(col)
                if value is not None and value >= 0:
                    totals[key] += float(value)
        foods_out = [{k: v for k, v in e.items() if k != "_row"} for e in entries]

        exercises_out, exercise = self._summarize_exercises(diary, target)
        day = mobile.day_number(target)
        daily = diary.daily_log(day) or diary.latest_daily_log(day)
        budget = float(daily["BudgetCalories"]) if daily and daily.get("BudgetCalories") else 0.0
        burn = float(daily["CurrentEER"]) if daily and daily.get("CurrentEER") else None
        consumed = totals["calories"]
        goals = diary.goals()
        weight = diary.latest_weight(day)
        if weight is None and goals.get("currentWeight"):
            weight = float(goals["currentWeight"])
        goal_weight = float(goals["goalWeight"]) if goals.get("goalWeight") else None

        recent = RecentFoods.load(self._account_key())
        recent.record_day(target.isoformat(), foods_out)
        recent.save()

        return {
            "date": target.isoformat(),
            "calorie_budget": round(budget, 1),
            "calorie_burn_target": round(burn, 1) if burn else None,
            "calorie_deficit": round(burn - budget, 1) if burn else None,
            "calories_consumed": round(consumed, 1),
            "exercise_calories": round(exercise, 1),
            "calories_remaining": round(budget + exercise - consumed, 1),
            "weight": weight,
            "goal_weight": goal_weight,
            "nutrients": {k: round(v, 1) for k, v in totals.items() if k != "calories"},
            "foods": foods_out,
            "exercises": exercises_out,
        }

    def _summarize_exercises(self, diary: Diary, target: date) -> tuple[list[dict], float]:
        """List a day's exercises and total the calories LoseIt credits.

        A tracker (e.g. Garmin) logs a "<Tracker> Adjustment" entry — its
        calorie burn bonus — alongside the workouts it synced ("Running
        with Garmin"). The adjustment already includes those workouts, so
        they're listed but not counted again ("credited": false).
        """
        out = []
        for row in diary.exercises(mobile.day_number(target)):
            name = row.get("ExerciseName") or ""
            source = ""
            if " with " in name:
                source = name.rsplit(" with ", 1)[1]
            out.append({
                "name": name,
                "source": source,
                "calories": round(float(row.get("CaloriesBurned") or 0), 1),
                "minutes": row.get("Minutes") or None,
                "adjustment": name.endswith(" Adjustment"),
            })
        trackers = {x["name"].removesuffix(" Adjustment") for x in out if x["adjustment"]}
        for x in out:
            x["credited"] = x["adjustment"] or not any(
                x["source"] == t or x["name"].endswith(f" with {t}") for t in trackers)
        return out, float(sum(x["calories"] for x in out if x["credited"]))

    @staticmethod
    def day_totals(summary: dict) -> dict:
        keys = ("date", "calorie_budget", "calorie_burn_target", "calorie_deficit",
                "calories_consumed", "exercise_calories", "calories_remaining")
        return {k: summary[k] for k in keys}

    # ── recents ──
    def recent_foods(self, query: str | None = None, limit: int = 20,
                     refresh: bool = False) -> list[dict]:
        return self._recent(refresh).ranked(query, limit)

    def _recent(self, refresh: bool = False) -> RecentFoods:
        recent = RecentFoods.load(self._account_key())
        if refresh or recent.stale:
            diary = self._diary(refresh=True)
            end = date.today()
            for offset in range(REFRESH_DAYS):
                day = end - timedelta(days=offset)
                entries = self._entry_dicts(diary, day)
                recent.record_day(day.isoformat(),
                                  [{k: v for k, v in e.items() if k != "_row"} for e in entries])
            recent.mark_refreshed()
            recent.save()
        return recent

    # ── foods ──
    def search_foods(self, query: str, limit: int = 10, details: bool = True,
                     brand: str | None = None, live: bool = False) -> list[dict]:
        """Search foods: the user's database snapshot first (their
        foods, custom foods and recipes, best name matches first), then
        the live fitnow database search (the app's server search; see
        client/fitnow.py), de-duplicated by food id. Live search is
        best-effort — if it is unavailable the snapshot still answers.

        Local-first: when the snapshot already has a full-score match
        the query is *about* (its category or first name word), or
        enough snapshot hits to fill the page, the live call is skipped
        — it costs ~30 s and the local answer is the one the user
        almost always means. Pass live=True (or give a brand) to force
        the live merge."""
        diary = self._diary()
        words = normalize_words(query)
        scored = []
        for food in diary.all_foods():
            score = _match_score(words, food)
            if score > 0:
                scored.append((score, food))
        scored.sort(key=lambda x: (-x[0], x[1]["name"]))
        if brand:
            scored = [(s, f) for s, f in scored
                      if brand.lower() in (f["brand"] or "").lower()]
        results = [{"food_id": f["food_id"], "name": f["name"], "brand": f["brand"],
                    "category": f["category"]} for _, f in scored[:limit]]
        strong_local = bool(scored) and scored[0][0] >= 1.0 and (
            len(results) >= limit or _primary_match(words, scored[0][1]))
        if details:
            for result in results:
                food = diary.food(bytes.fromhex(result["food_id"]))
                option = self._default_option(food) if food else None
                if option is not None and food["per_base"].get("calories") is not None:
                    result["serving"] = f"{option['quantity']:g} {option['name']}"
                    result["calories"] = round(
                        food["per_base"]["calories"] * option["base_units"], 1)
        seen = {r["food_id"] for r in results}
        live_hits = [] if (strong_local and not live and not brand) \
            else self._live_search(query, limit=limit, brand=brand)
        for food in live_hits:
            if food["food_id"] in seen or len(results) >= limit:
                continue
            if brand and brand.lower() not in (food["brand"] or "").lower():
                continue
            seen.add(food["food_id"])
            result = {"food_id": food["food_id"], "name": food["name"],
                      "brand": food["brand"], "category": food["category"]}
            if details:
                option = self._default_option(food)
                calories = food["per_base"].get("calories")
                if option is not None and calories is not None:
                    result["serving"] = f"{option['quantity']:g} {option['name']}"
                    result["calories"] = round(calories * option["base_units"], 1)
            results.append(result)
        recent = RecentFoods.load(self._account_key())
        recent.remember(results)
        recent.save()
        return results

    @staticmethod
    def _default_option(food: dict) -> dict | None:
        options = food["options"]
        if not options:
            return None
        for option in options:
            if option["measure_id"] == food.get("default_measure_id"):
                return option
        return options[0]

    def _food_model(self, food_id: str) -> dict:
        diary = self._diary()
        food = diary.food(bytes.fromhex(food_id))
        if food is None:
            food = self._fitnow_models().get(food_id)
        if food is None:
            raise LookupError(f"No food found for id {food_id}")
        return food

    def get_food(self, food_id: str) -> dict:
        food = self._food_model(self.resolve_food_id(food_id))
        servings = []
        for option in food["options"]:
            cal = food["per_base"].get("calories")
            servings.append({
                "amount": round(option["quantity"], 3),
                "unit": option["name"],
                "calories": round(cal * option["base_units"], 1) if cal is not None else 0.0,
            })
        default = self._default_option(food)
        per_serving = {}
        if default is not None:
            per_serving = {k: round(v * default["base_units"], 1)
                           for k, v in food["per_base"].items() if v is not None}
        return {"food_id": food["food_id"], "name": food["name"], "brand": food["brand"],
                "servings": servings, "nutrients_per_serving": per_serving}

    def resolve_food_id(self, text: str) -> str:
        """Full food id from a full id or a prefix of a known food."""
        text = text.lower()
        if len(text) == 32:
            return text
        matches = RecentFoods.load(self._account_key()).find_by_prefix(text)
        if not matches:
            diary = self._diary()
            matches = [f["food_id"] for f in diary.foods_by_prefix(text)]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise LookupError(f"No recent or searched food with id prefix {text!r}; "
                              "use the full 32-char id")
        raise LookupError(f"Food id prefix {text!r} is ambiguous: {', '.join(matches)}")

    # ── food backups / editing ──
    def _food_backup_dir(self):
        from pathlib import Path
        from . import session as session_mod  # read at call time (tests patch it)
        return Path(session_mod.SESSION_DIR) / "food-backups"

    def backup_food(self, food_id: str) -> dict:
        """Dump a food's snapshot record (ActiveFoods row + serving sizes
        + derived per-base nutrients) to the food-backups directory."""
        food_id = self.resolve_food_id(food_id)
        food = self._food_model(food_id)
        directory = self._food_backup_dir()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            directory.chmod(0o700)
        except OSError:
            pass
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y%m%dT%H%M%S") + f"{now.microsecond // 1000:03d}Z"
        path = directory / f"{food_id[:8]}-{stamp}.json"
        n = 2
        while path.exists():
            path = directory / f"{food_id[:8]}-{stamp}-{n}.json"
            n += 1
        row = {k: (v.hex() if isinstance(v, bytes) else v)
               for k, v in (food.get("row") or {}).items()}
        payload = {"food_id": food_id, "backed_up_at": now.isoformat(),
                   "food": {"active_food": row, "serving_options": food["options"],
                            "per_base_nutrients": food["per_base"],
                            "ext_per_base_nutrients": food.get("ext_per_base") or {}}}
        path.write_text(json.dumps(payload, indent=1))
        path.chmod(0o600)
        return {"food_id": food_id, "backup": str(path), "name": food["name"]}

    _GRAMS_PER_UNIT = {8: 1.0, 9: 1000.0, 6: 28.349523125, 7: 453.59237}

    def _send_food_model(self, food: dict) -> None:
        """Write a food model back as an ActiveFood upsert (all serving
        options as rows) through the gateway, verified on a fresh diary."""
        now = mobile.now_ms()
        day = mobile.day_number(date.today())

        def build(tx):
            self._factory.fill_database_food(
                tx.activeFoods.add(),
                [tx.activeFoodServings.add() for _ in food["options"]],
                food, now_ms=now, day=day)

        def verify(d: Diary) -> bool:
            fresh = d.food(food["uid"])
            if fresh is None:
                return False
            want, got = food["per_base"].get("calories"), fresh["per_base"].get("calories")
            return want is None or got is None or abs(want - got) < 0.01

        self._send(build, verify)

    def edit_food(self, food_id: str, nutrients: dict[str, float] | None = None,
                  add_servings: list[tuple[float, str]] | None = None) -> dict:
        """Edit a food's stored nutrients (per base unit) and/or add
        serving sizes, through the gateway. The food is backed up first
        (see backup_food); existing logged entries keep the nutrients
        they were recorded with — the edit changes the food's stored
        definition, which is what new logs and the app use."""
        backup = self.backup_food(food_id)
        food_id = backup["food_id"]
        food = self._food_model(food_id)
        updated = dict(food)
        updated["per_base"] = dict(food["per_base"])
        updated["ext_per_base"] = dict(food.get("ext_per_base") or {})
        for key, value in (nutrients or {}).items():
            if key in updated["per_base"] or key in NUTRIENT_KEYS:
                updated["per_base"][key] = float(value)
            else:
                updated["ext_per_base"][key] = float(value)
        options = [dict(o) for o in food["options"]]
        diary = self._diary()
        for amount, unit in (add_servings or []):
            measure_id = find_measure(unit, diary)
            name, plural = diary.measure_name(measure_id)
            if any(o["measure_id"] == measure_id for o in options):
                continue   # the food already offers this measure
            base_units = None
            for other in options:
                grams = self._GRAMS_PER_UNIT.get(other["measure_id"])
                if measure_id in self._GRAMS_PER_UNIT and grams is not None and other["quantity"]:
                    per_gram = other["base_units"] / (other["quantity"] * grams)
                    base_units = amount * self._GRAMS_PER_UNIT[measure_id] * per_gram
                    break
            if base_units is None:
                raise LoseItError(
                    f"Can't add a {name} serving to {food['name']!r}: its size "
                    "relative to the food's existing servings can't be derived "
                    "(no shared or weight-based measure). Nothing was changed "
                    f"beyond the backup at {backup['backup']}.")
            options.append({"measure_id": measure_id, "name": name, "plural": plural,
                            "quantity": float(amount), "base_units": base_units})
        updated["options"] = options
        self._send_food_model(updated)
        return {"food_id": food_id, "name": food["name"], "backup": backup["backup"],
                "nutrients_set": dict(nutrients or {}),
                "servings": [f"{o['quantity']:g} {o['name']}" for o in options]}

    def restore_food(self, backup_path: str) -> dict:
        """Write a food backup (from backup_food) back through the
        gateway. The food's current state is backed up first."""
        from pathlib import Path
        payload = json.loads(Path(backup_path).read_text())
        saved = payload["food"]
        row = saved.get("active_food") or {}
        food_id = payload["food_id"]
        current = self.backup_food(food_id)
        uid = bytes.fromhex(food_id)
        model = {
            "food_id": food_id, "uid": uid,
            "name": row.get("Name") or saved.get("name") or "Food",
            "brand": row.get("ProductName") or "",
            "category": row.get("Image") or "",
            "product_type": row.get("ProductType") or 0,
            "usda": row.get("UsdaNum"),
            "default_measure_id": row.get("MeasureId"),
            "per_base": dict(saved.get("per_base_nutrients") or {}),
            "ext_per_base": dict(saved.get("ext_per_base_nutrients") or {}),
            "options": [dict(o) for o in saved.get("serving_options") or []],
            "row": None, "source": "restore",
        }
        if not model["options"]:
            raise LoseItError(f"Backup {backup_path} has no serving sizes to restore.")
        self._send_food_model(model)
        return {"food_id": food_id, "name": model["name"],
                "restored_from": str(backup_path), "backup": current["backup"]}

    # ── recipes ──
    def _recipe_dict(self, diary: Diary, row: dict, ingredients: bool = True) -> dict:
        servings = float(row.get("EditingQuantity") or 1.0)
        ing_rows = diary.recipe_ingredients(row["UniqueId"])
        totals = {k: 0.0 for k in NUTRIENT_KEYS}
        for ing in ing_rows:
            for col, key, _, _ in mobile.NUTRIENT_COLUMNS:
                value = ing.get(col)
                if value is not None and value >= 0:
                    totals[key] += float(value)
        per_serving = {k: v / servings for k, v in totals.items()}
        icon = row.get("ImageName") or ""
        if not icon:
            # App-era recipes carry the icon on their ActiveFood instead
            food = diary.food(row["UniqueId"])
            if food and food.get("category") and food["category"] != "Recipe":
                icon = food["category"]
        if icon == "Recipe":
            icon = ""
        out = {
            "recipe_id": row["UniqueId"].hex(),
            "food_id": row["UniqueId"].hex(),
            "name": row["Name"],
            "brand": row.get("Brand") or "",
            "icon": icon,
            "current": not row.get("Deleted"),
            "created": (datetime.fromtimestamp(row["Created"] / 1000, timezone.utc)
                        .date().isoformat() if row.get("Created") else None),
            "servings": servings,
            "serving_unit": diary.measure_name(row.get("RecipeMeasureId") or 31)[0],
            "serving_size": {"amount": float(row.get("PortionQuantity") or 1.0),
                             "unit": diary.measure_name(row.get("PortionMeasureId") or 31)[0]},
            "calories_per_serving": round(per_serving["calories"], 1),
            "nutrients_per_serving": {k: round(v, 1) for k, v in per_serving.items()
                                      if k != "calories"},
            "instructions": row.get("Notes") or "",
        }
        if ingredients:
            out["ingredients"] = []
            for ing in ing_rows:
                food = diary.food(ing["FoodUniqueId"])
                out["ingredients"].append({
                    "food_id": ing["FoodUniqueId"].hex(),
                    "name": food["name"] if food else "Unknown food",
                    "brand": food["brand"] if food else "",
                    "amount": round(float(ing["Quantity"]), 2),
                    "unit": ing["MeasureName"] or "",
                    "calories": round(_row_calories(ing), 1),
                })
        else:
            out["ingredient_count"] = len(ing_rows)
        return out

    def list_recipes(self, query: str | None = None, all_versions: bool = False) -> list[dict]:
        """The user's recipes from the snapshot; `query` keeps the name
        matches, best first. Deleted recipes count as superseded versions
        and are listed only with `all_versions`."""
        diary = self._diary()
        recipes = [self._recipe_dict(diary, r, ingredients=False)
                   for r in diary.recipe_rows(include_deleted=all_versions)]
        if query:
            scored = [(_match_score(normalize_words(query), r), r) for r in recipes]
            recipes = [r for sc, r in sorted((x for x in scored if x[0] > 0),
                                             key=lambda x: -x[0])]
        return recipes

    def _resolve_recipe(self, ref: str, all_versions: bool = False) -> dict:
        diary = self._diary()
        rows = diary.recipe_rows(include_deleted=True)
        if _HEX_PREFIX.match(ref.lower()):
            matches = [r for r in rows if r["UniqueId"].hex().startswith(ref.lower())]
            current = [r for r in matches if not r.get("Deleted")]
            if current:
                matches = current
        else:
            def best_of(pool):
                scored = [(_match_score(normalize_words(ref),
                                        {"name": r["Name"], "brand": r.get("Brand") or "",
                                         "category": "Recipe"}), r) for r in pool]
                best = max((sc for sc, _ in scored), default=0)
                return [r for sc, r in scored if sc == best and sc > 0]
            current = [r for r in rows if not r.get("Deleted")]
            matches = best_of(rows if all_versions else current)
            if not matches and not all_versions and best_of(
                    [r for r in rows if r.get("Deleted")]):
                raise LookupError(
                    f"{ref!r} matches only retired recipe versions (superseded or "
                    "deleted in the app); use --all to show it")
        if not matches:
            raise LookupError(f"No recipe matching {ref!r}")
        if len(matches) > 1:
            options = ", ".join(f"{r['UniqueId'].hex()[:8]} {r['Name']}" for r in matches)
            raise LookupError(f"{ref!r} matches {len(matches)} recipes: {options}")
        return matches[0]

    def get_recipe(self, ref: str, all_versions: bool = False) -> dict:
        diary = self._diary()
        return self._recipe_dict(diary, self._resolve_recipe(ref, all_versions))

    def _recipe_targets(self, ref: str, all_versions: bool) -> list[dict]:
        row = self._resolve_recipe(ref, all_versions)
        if not all_versions:
            return [row]
        diary = self._diary()
        return [r for r in diary.recipe_rows(include_deleted=True)
                if r["Name"] == row["Name"]]

    def delete_recipe(self, ref: str, all_versions: bool = False) -> dict:
        """Tombstone a recipe (and its ingredients) through the gateway;
        with all_versions, every version under the same name. The
        recipe's ActiveFood is hidden (visible=False) in the same
        bundle. Returns the last state of the primary target."""
        targets = self._recipe_targets(ref, all_versions)
        diary = self._diary()
        now = mobile.now_ms()
        ingredients = {r["UniqueId"]: diary.recipe_ingredients(r["UniqueId"])
                       for r in targets}
        foods = {r["UniqueId"]: diary.food(r["UniqueId"]) for r in targets}

        def build(tx):
            for row in targets:
                uid = row["UniqueId"]
                recipe = tx.recipes.add()
                self._factory.fill_recipe(
                    recipe, name=row["Name"], recipe_uid=uid,
                    servings=float(row.get("EditingQuantity") or 1.0),
                    notes=row.get("Notes") or "", icon=row.get("ImageName") or "",
                    brand=row.get("Brand") or "", now_ms=now, deleted=True,
                    created_ms=int(row["Created"]) if row.get("Created") else None,
                    portion_quantity=float(row.get("PortionQuantity") or 1.0),
                    portion_measure_id=int(row.get("PortionMeasureId") or 31),
                    recipe_measure_id=int(row.get("RecipeMeasureId") or 31))
                for ing in ingredients[uid]:
                    food = diary.food(ing["FoodUniqueId"])
                    if food is None:
                        continue
                    proto = tx.recipeIngredients.add()
                    self._factory.fill_recipe_ingredient(
                        proto, food, recipe_uid=uid, ingredient_uid=ing["UniqueId"],
                        quantity=float(ing["Quantity"]),
                        measure_id=int(ing.get("MeasureId") or 31),
                        name=ing.get("MeasureName") or "Serving",
                        plural=ing.get("MeasureNamePlural") or ing.get("MeasureName") or "Servings",
                        base_units=float(ing.get("BaseUnits") or ing["Quantity"]),
                        totals={key: (float(ing[col]) if ing.get(col) is not None
                                      and ing[col] >= 0 else None)
                                for col, key, _, _ in mobile.NUTRIENT_COLUMNS},
                        now_ms=now, deleted=True)
                food = foods[uid]
                if food is not None:
                    active = tx.activeFoods.add()
                    self._factory.fill_database_food(active, [], food, now_ms=now,
                                                     day=mobile.day_number(date.today()))
                    active.visible = False

        def verify(d: Diary) -> bool:
            return all(r.get("Deleted") for r in
                       (next((x for x in d.recipe_rows(include_deleted=True)
                              if x["UniqueId"] == t["UniqueId"]), None)
                        for t in targets))

        self._send(build, verify)
        return {"deleted": {"recipe_id": targets[0]["UniqueId"].hex(),
                            "name": targets[0]["Name"]},
                "versions_deleted": len(targets)}

    def create_recipe(self, name: str, servings: float, instructions: str,
                      items: list[Item], icon: str | None = None,
                      auto_icon: bool = True) -> dict:
        """Create a recipe through the gateway: one bundle with the
        Recipe, its RecipeIngredients, and the recipe's own ActiveFood
        (per-serving nutrients) so it can be searched and logged like
        any food. Ingredients are log-style items, resolved and sized
        before anything is written."""
        if servings <= 0:
            raise ValueError("A recipe needs a positive number of servings")
        if not items:
            raise ValueError("A recipe needs at least one ingredient")
        plans = self.plan_items(items, "snacks", date.today())
        totals: dict[str, float | None] = {}
        ext_totals: dict[str, float] = {}
        for plan in plans:
            for key, value in plan["sized"]["totals"].items():
                if key == "ext":
                    for ekey, evalue in value.items():
                        ext_totals[ekey] = ext_totals.get(ekey, 0.0) + evalue
                elif value is not None:
                    totals[key] = (totals.get(key) or 0.0) + value
        per_serving = {k: (v / servings if v is not None else None)
                       for k, v in totals.items()}
        if per_serving.get("calories") is None:
            raise ValueError("The ingredients have no nutrition data to build a recipe from")
        if icon is not None:
            icon_info = {"icon": icon, "source": "explicit"}
        elif auto_icon:
            picked = self.pick_icon(name)
            if picked:
                icon = picked["icon"]
                icon_info = {"icon": icon, "source": "auto",
                             "confidence": picked["confidence"]}
            else:
                icon_info = {"icon": None, "source": "auto", "suggested": None}
        else:
            icon_info = {"icon": None, "source": "none"}
        icon = icon or "Recipe"
        recipe_uid = mobile.new_entry_uid()
        now = mobile.now_ms()
        day = mobile.day_number(date.today())
        diary = self._diary()
        recipe_model = {
            "food_id": recipe_uid.hex(), "uid": recipe_uid, "name": name,
            "brand": "", "category": icon, "product_type": 0, "usda": None,
            "default_measure_id": 31,
            "per_base": per_serving,
            "ext_per_base": {k: v / servings for k, v in ext_totals.items()},
            "options": [{"measure_id": 31, "name": "Serving", "plural": "Servings",
                         "quantity": 1.0, "base_units": 1.0}],
            "row": None, "source": "recipe",
        }

        def build(tx):
            for plan in plans:
                food = plan["food"]
                if food.get("source") == "fitnow" and diary.food(food["uid"]) is None:
                    self._factory.fill_database_food(
                        tx.activeFoods.add(),
                        [tx.activeFoodServings.add() for _ in food["options"]],
                        food, now_ms=now, day=day)
            self._factory.fill_recipe(
                tx.recipes.add(), name=name, recipe_uid=recipe_uid,
                servings=float(servings), notes=instructions or "", icon=icon,
                now_ms=now, created_ms=now)
            for plan in plans:
                sized = plan["sized"]
                self._factory.fill_recipe_ingredient(
                    tx.recipeIngredients.add(), plan["food"], recipe_uid=recipe_uid,
                    ingredient_uid=mobile.new_entry_uid(),
                    quantity=sized["quantity"], measure_id=sized["measure_id"],
                    name=sized["measure_name"], plural=sized["measure_plural"],
                    base_units=sized["base_units"], totals=sized["totals"],
                    now_ms=now)
            self._factory.fill_database_food(
                tx.activeFoods.add(), [tx.activeFoodServings.add()],
                recipe_model, now_ms=now, day=day)

        def verify(d: Diary) -> bool:
            row = next((r for r in d.recipe_rows() if r["UniqueId"] == recipe_uid), None)
            return bool(row) and d.food(recipe_uid) is not None

        self._send(build, verify)
        out = self.get_recipe(recipe_uid.hex())
        out["icon_pick"] = icon_info
        return out

    def set_recipe_icon(self, ref: str, icon: str, all_versions: bool = False) -> dict:
        """Set a recipe's icon: the Recipe's imageName and its
        ActiveFood's image are updated together (both carry the icon
        in the app's data; see the recipe rows in the snapshot)."""
        targets = self._recipe_targets(ref, all_versions)
        diary = self._diary()
        previous = self._recipe_dict(diary, targets[0])["icon"]
        now = mobile.now_ms()
        day = mobile.day_number(date.today())

        def build(tx):
            for row in targets:
                uid = row["UniqueId"]
                self._factory.fill_recipe(
                    tx.recipes.add(), name=row["Name"], recipe_uid=uid,
                    servings=float(row.get("EditingQuantity") or 1.0),
                    notes=row.get("Notes") or "", icon=icon,
                    brand=row.get("Brand") or "", now_ms=now,
                    created_ms=int(row["Created"]) if row.get("Created") else None,
                    portion_quantity=float(row.get("PortionQuantity") or 1.0),
                    portion_measure_id=int(row.get("PortionMeasureId") or 31),
                    recipe_measure_id=int(row.get("RecipeMeasureId") or 31))
                food = diary.food(uid)
                if food is not None:
                    updated = dict(food)
                    updated["category"] = icon
                    self._factory.fill_database_food(
                        tx.activeFoods.add(), [], updated, now_ms=now, day=day)

        def verify(d: Diary) -> bool:
            return all(next((r for r in d.recipe_rows(include_deleted=True)
                             if r["UniqueId"] == t["UniqueId"]), {}).get("ImageName") == icon
                       for t in targets)

        self._send(build, verify)
        out = self.get_recipe(targets[0]["UniqueId"].hex(), all_versions)
        out["previous_icon"] = previous
        return out

    def pick_icon(self, name: str) -> dict | None:
        """Auto-pick an icon for a food/recipe name (see client.icons)."""
        from .icons import pick_icon as _pick_icon
        return _pick_icon(name, self.search_foods)

    # ── sizing and resolving ──
    def _serving_for(self, food: dict, amount: float | None, unit: str | None,
                     servings: float | None = None) -> tuple[dict, str | None]:
        """Size a serving of `food`: `amount` in `unit` (default: the
        food's default serving option), or `servings` of that option.

        A count unit the food doesn't have ("can", "each", "slice") falls
        back to the food's own count unit; the note says so.
        Returns (sized, note) where sized has quantity / measure / base
        units / nutrient totals.
        """
        options = food["options"]
        if not options:
            raise ValueError(f"{food['name']} has no serving sizes")
        default = self._default_option(food)

        def sized(option: dict, quantity: float) -> dict:
            base = quantity / option["quantity"] * option["base_units"]
            totals = {k: (v * base if v is not None else None)
                      for k, v in food["per_base"].items()}
            totals["ext"] = {k: v * base for k, v in food["ext_per_base"].items()}
            return {"quantity": quantity, "measure_id": option["measure_id"],
                    "measure_name": option["name"], "measure_plural": option["plural"],
                    "base_units": base, "totals": totals,
                    "calories": totals.get("calories")}

        if servings is not None:
            return sized(default, default["quantity"] * servings), None
        if unit is None:
            return sized(default, default["quantity"] * (amount if amount is not None else 1.0)), None
        if amount is None:
            amount = 1.0
        wanted = _canonical_unit(unit)
        option = next((o for o in options if o["name"].lower() == wanted), None)
        if option is not None:
            return sized(option, amount), None
        dim_size = _MEASURE_INFO.get(wanted)
        if dim_size and dim_size[0]:
            dim, size = dim_size
            for option in options:
                info = _MEASURE_INFO.get(option["name"].lower())
                if info and info[0] == dim:
                    return sized(option, amount * size / info[1]), None
        option = next((o for o in options
                       if not _MEASURE_INFO.get(o["name"].lower(), (None, 0))[0]), None)
        if option is not None:
            return sized(option, amount), f"no '{unit}' unit for this food; used {option['name']}"
        units = ", ".join(o["name"] for o in options)
        raise ValueError(f"Unit '{unit}' not available for {food['name']} (try: {units})")

    def resolve_item(self, item: Item) -> dict:
        """Pick the food for a quick-log item.

        Order: explicit id -> the user's recent foods (best match, then
        most recent, then most often) -> snapshot search re-ranked by word
        match. With a calorie hint ("~95cal") recents and search hits are
        all candidates and the one closest to the hint for the amount wins.
        Returns {food_id, source, name, brand, amount, unit, alternatives}.
        """
        if item.is_id:
            return {"food_id": self.resolve_food_id(item.query), "source": "id", "name": None,
                    "alternatives": [], "amount": item.amount, "unit": item.unit}
        candidates = []
        for r in self._recent().ranked(item.query, limit=4):
            amount, unit = item.amount, item.unit
            if amount is None and unit is None:
                amount, unit = r["last_amount"], r["last_unit"]
            candidates.append({"food_id": r["food_id"], "source": "recent", "name": r["name"],
                               "brand": r["brand"], "amount": amount, "unit": unit,
                               "calories": r["last_calories"] if (amount, unit) == (
                                   r["last_amount"], r["last_unit"]) else None})
        self._estimate_calories(candidates)
        if not any(c["fits"] for c in candidates) or item.calories is not None:
            hits = self._add_search_candidates(item.query, item, candidates)
            if item.calories is not None and not any(
                    c["fits"] and _near(c["calories"], item.calories) for c in candidates):
                for variant in query_variants(item.query,
                                              [f"{h['name']} {h['brand']}" for h in hits])[:2]:
                    self._add_search_candidates(variant, item, candidates)
        if not candidates:
            raise LookupError(f"No foods found for {item.query!r}")
        fits = [c for c in candidates if c["fits"]]
        if item.calories is not None and fits:
            known_cal = [c for c in fits if c["calories"] is not None] or fits
            choice = min(known_cal, key=lambda c: abs((c["calories"] or 0) - item.calories))
        elif candidates[0]["fits"]:
            choice = candidates[0]
            if choice["fallback"] and item.unit and choice["source"] == "search":
                # The top search match only "fits" by swapping the
                # requested unit for its default serving (a whole-fish
                # entry sized as 1 Serving for a '5 oz salmon'
                # request). A candidate that truly comes in the
                # requested unit is the better default. (Recents keep
                # priority — a unit swap on the user's own food is
                # normal.)
                true_fit = next((c for c in fits if not c["fallback"]), None)
                if true_fit is not None:
                    choice = true_fit
        elif any(c["fits"] and not c["fallback"] for c in candidates):
            choice = next(c for c in candidates if c["fits"] and not c["fallback"])
        else:
            choice = None
        if choice is not None and item.calories is not None and choice["fallback"] and not _near(
                choice["calories"], item.calories):
            choice = None   # a swapped unit that doesn't match the hint is a guess
        demote_warning = None
        if choice is not None and item.calories is None:
            choice, demote_warning = _demote_implausible(choice, fits)
        if choice is None:
            options = "; ".join(
                f"{c['name']} ({c['food_id'][:8]}: {', '.join(c.get('units') or ['?'])})"
                + (f" {c['calories']:g} cal per {c['unit_used']}" if c["fits"] else "")
                for c in candidates[:5])
            hint = "" if item.calories is not None else ", or a calorie hint ('~CAL cal')"
            raise ValueError(f"No match for {item.query!r} comes in '{item.unit}'"
                             + (f" at ~{item.calories:g} cal" if item.calories is not None else "")
                             + f". Matches: {options}. Give a weight/volume "
                             f"(e.g. '12 oz {item.query}') or a food id{hint}")
        out = {k: v for k, v in choice.items() if k not in ("fits", "fallback", "units", "unit_used")}
        out["alternatives"] = [_alt(c) for c in fits if c is not choice][:3]
        if demote_warning:
            out["warning"] = demote_warning
        if item.calories is not None:
            if not _near(choice["calories"], item.calories):
                out["warning"] = (f"closest match is {choice['calories']:g} cal, not ~{item.calories:g}"
                                  if choice["calories"] is not None else "couldn't check calories")
        return out

    def _add_search_candidates(self, query: str, item: Item, candidates: list[dict]) -> list[dict]:
        hits = rank_search_results(query, self.search_foods(query, limit=15, details=False))
        known = {c["food_id"] for c in candidates}
        found = [{"food_id": h["food_id"], "source": "search", "name": h["name"],
                  "brand": h["brand"], "amount": item.amount, "unit": item.unit,
                  "calories": None}
                 for h in hits[:8] if h["food_id"] not in known]
        self._estimate_calories(found)
        candidates += found
        return hits

    def _estimate_calories(self, candidates: list[dict]) -> None:
        """Fill in calories for the amount/unit each candidate would be
        logged at, and whether that amount/unit works at all ("fits")."""
        for c in candidates:
            c.update(fits=True, fallback=False, units=None, unit_used=None)
            if c["calories"] is not None:
                continue
            try:
                food = self._food_model(c["food_id"])
            except LookupError:
                c["fits"] = False
                continue
            c["units"] = [o["name"] for o in food["options"]]
            try:
                amount, unit, servings = _size_args(c["amount"], c["unit"])
                sized, note = self._serving_for(food, amount, unit, servings)
                if sized["calories"] is None:
                    c["fits"] = False
                    continue
                c.update(calories=round(sized["calories"], 1), fallback=note is not None,
                         unit_used=sized["measure_name"])
            except (ValueError, TypeError, IndexError):
                c["fits"] = False

    # ── writing ──
    def _sync_daily_totals(self, tx) -> None:
        """Append a DailyLogEntry update to a write bundle for every
        date whose FoodLogEntries the bundle changes.

        The app does not sum entries live: it displays the cached
        FoodCalories on the day's DailyLogEntries record, and only
        recomputes it when an entry is saved in the app. A CLI write
        that moved entries but not the record left the app showing a
        stale total (seen live 2026-12-17). So each affected date gets
        a DailyLogEntry in the SAME bundle: foodCalories = the counted
        (non-pending) entry sum as it will stand after the write,
        rounded to whole calories the way the app stores it, and every
        other field carried verbatim from the day's current server
        row. A date with no server row is skipped — the app creates
        the row itself, so one is never fabricated here.

        Runs per send attempt (inside _send's build), against a fresh
        snapshot connection, so a resync-and-retry recomputes from the
        refreshed state."""
        entries = list(tx.foodLogEntries)
        if not entries:
            return
        con = self._store.connect()
        try:
            diary = Diary(con)
            before: dict[bytes, dict] = {}
            affected: set[int] = set()
            for entry in entries:
                uid = bytes(entry.context.uniqueId)
                row = diary.entry_row(uid)
                if row is not None:
                    before[uid] = row
                    affected.add(int(row["Date"]))
                affected.add(int(entry.context.date))
            now = mobile.now_ms()
            for day in sorted(affected):
                daily = diary.daily_log(day)
                if daily is None:
                    continue
                target = mobile.day_date(day)
                state: dict[bytes, tuple[float, bool]] = {}
                for row in diary.entry_rows(day):
                    state[row["UniqueId"]] = (_row_calories(row),
                                              self._is_pending(row, target))
                for entry in entries:
                    uid = bytes(entry.context.uniqueId)
                    ctx = entry.context
                    old = before.get(uid)
                    if old is not None and int(old["Date"]) == day \
                            and int(ctx.date) != day:
                        state.pop(uid, None)   # the entry moved off this day
                    if int(ctx.date) == day:
                        if ctx.deleted:
                            state.pop(uid, None)
                        else:
                            calories = float(entry.serving.nutrients.calories)
                            state[uid] = (calories if calories >= 0 else 0.0,
                                          bool(ctx.pending))
                total = sum(cal for cal, pending in state.values() if not pending)
                self._factory.fill_daily_log(
                    tx.dailyLogEntries.add(), day=day, row=daily,
                    food_calories=float(math.floor(total + 0.5)), now_ms=now)
        finally:
            con.close()

    def _send(self, build, verify) -> Diary:
        """Send one bundle (built by `build(tx, factory)`) and verify it
        against server state.

        The bundle carries the local snapshot's sync token, so the
        snapshot is first brought current with a delta pull: inside
        SNAPSHOT_TTL `ensure()` serves the cache without pulling, and a
        write based on a token the server head has moved past (the app
        wrote since) is dropped by the gateway. If the account still
        changed between that pull and the send, the gateway rejects the
        bundle with a conflict instead of letting the write silently
        overwrite the newer state; the snapshot is refreshed and the
        caller is told to re-run.

        A stale token can also be dropped silently — HTTP 200, a new
        token, but our transactionId missing from the ack list (seen
        live, Dec 16, 2026). On that, the snapshot is force-downloaded
        (resyncing the token to the head), a fresh transaction is built
        and the bundle is retried ONCE; only a second unacknowledged
        send is reported as a failure.

        Verification deliberately does NOT read back a locally applied
        copy of the write (the old flow did, which proved nothing):
        the post-send refresh pulls the server's own transactions —
        which echo the write back if the server committed it — and
        `verify` runs against that. If the echo is not visible yet,
        one full download decides before the write is declared
        unsaved."""
        holder: dict = {}

        def _build(bundle):
            tx = self._client.new_transaction(bundle)
            holder["txid"] = tx.transactionId
            build(tx)
            self._sync_daily_totals(tx)

        def _attempt() -> bool:
            try:
                acked, _ = self._client.send_bundle(
                    _build, token=self._store.sync_token())
            except mobile.SyncConflictError as e:
                self._store.refresh()
                raise LoseItError(
                    "The account changed in the app or on another device since "
                    "the last sync, so the write was not sent (it would have "
                    "overwritten the newer state). The snapshot is refreshed "
                    "now — re-run the command.") from e
            return holder.get("txid") in acked

        self._store.refresh()
        if not _attempt():
            self._store.refresh(force_download=True)
            if not _attempt():
                raise LoseItError("The gateway did not acknowledge the write "
                                  "(even after a resync and one retry); "
                                  "nothing was verified as saved.")
        diary = self._diary(refresh=True)
        if verify(diary):
            return diary
        self._store.refresh(force_download=True)
        diary = self._diary()
        if verify(diary):
            return diary
        raise LoseItError("The write was acknowledged but did not appear "
                          "in the server's data; treating it as not saved.")

    def create_custom_food(self, name: str, nutrients: dict, brand: str = "",
                           category: str = "Default", unit: str = "Serving",
                           amount: float = 1.0) -> dict:
        """Create a custom food: one transaction carrying the NamedEntry,
        the ActiveFood (identifier + serving/nutrients) and the serving
        row, all under a fresh shared uniqueId — the shape verified live
        on the test account (2026-12-16). `nutrients` uses the summary
        keys (calories, fat_g, protein_g, ...) for one serving of
        `amount` `unit`. Returns the new food as get_food() reports it."""
        totals = {key: nutrients.get(key) for _, key, _, _ in mobile.NUTRIENT_COLUMNS}
        if totals.get("calories") is None:
            raise ValueError("A custom food needs at least calories")
        totals = {k: (float(v) if v is not None else None) for k, v in totals.items()}
        totals["ext"] = {}
        diary = self._diary()
        measure_id = find_measure(unit, diary)
        measure_name, measure_plural = diary.measure_name(measure_id)
        food_uid = mobile.new_entry_uid()
        now = mobile.now_ms()
        day = mobile.day_number(date.today())

        def build(tx):
            self._factory.fill_custom_food(
                tx.customFoods.add(), tx.activeFoods.add(), tx.activeFoodServings.add(),
                name=name, brand=brand, category=category, food_uid=food_uid,
                quantity=float(amount), measure_id=measure_id,
                measure_name=measure_name, measure_plural=measure_plural,
                base_units=float(amount), totals=totals, now_ms=now, day=day)

        def verify(d: Diary) -> bool:
            custom = d.custom_food_row(food_uid)
            return bool(custom) and not custom["Deleted"] and d.food(food_uid) is not None

        self._send(build, verify)
        return self.get_food(food_uid.hex())

    def _plan(self, food_id: str, amount: float | None, unit: str | None,
              servings: float | None, meal: str, target_date: date | None = None) -> dict:
        """Resolve everything needed to log a food, without writing."""
        day = target_date or date.today()
        base, slot = _resolve_write_meal(meal, day)
        resolved_meal = f"{SNACK_SLOTS[slot]}-snacks" if slot is not None else base
        food = self._food_model(food_id)
        sized, note = self._serving_for(food, amount, unit, servings)
        if sized["calories"] is None:
            raise ValueError(f"{food['name']} has no nutrition data to log")
        notes = [note] if note else []
        if sized["calories"] > LARGE_ENTRY_CALORIES:
            notes.append(f"unusually large: {sized['calories']:g} cal for "
                         f"{sized['quantity']:g} {sized['measure_name']}; check the amount")
        return {"food_id": food_id, "food": food, "sized": sized, "meal": resolved_meal,
                "calories": round(sized["calories"], 1), "notes": notes}

    def _commit(self, plan: dict, target_date: date, pending: bool = False) -> dict:
        food, sized = plan["food"], plan["sized"]
        meal_base, slot = _resolve_write_meal(plan["meal"], target_date)
        day = mobile.day_number(target_date)
        diary = self._diary()
        order = max((r["EntryOrder"] for r in diary.entry_rows(day)
                     if r["MealType"] == MEALS.index(meal_base)), default=-1) + 1
        entry_uid = mobile.new_entry_uid()
        now = mobile.now_ms()
        # A live-search (fitnow) food that is not in the snapshot yet is
        # registered in the same bundle (ActiveFood + serving rows), the
        # way the app adds a database food to the user's database the
        # first time it is logged.
        register = (food.get("source") == "fitnow"
                    and diary.food(food["uid"]) is None)

        def build(tx):
            if register:
                self._factory.fill_database_food(
                    tx.activeFoods.add(),
                    [tx.activeFoodServings.add() for _ in food["options"]],
                    food, now_ms=now, day=day)
            entry = tx.foodLogEntries.add()
            self._factory.fill_from_spec(
                entry, food, day=day, meal_type=MEALS.index(meal_base), order=order,
                quantity=sized["quantity"], measure_id=sized["measure_id"],
                name=sized["measure_name"], plural=sized["measure_plural"],
                base_units=sized["base_units"], totals=sized["totals"],
                pending=pending, now_ms=now, entry_uid=entry_uid, created_ms=now)
            if slot is not None:
                self._factory.fill_slot(tx.entityValues.add(), entry_uid, slot, now)

        def verify(d: Diary) -> bool:
            row = d.entry_row(entry_uid)
            if not row or row["Deleted"] or row["Date"] != day:
                return False
            if slot is not None and row.get("extra") != slot:
                return False
            return True

        diary = self._send(build, verify)
        row = diary.entry_row(entry_uid)
        return self._entry_result(row, food, target_date, pending)

    def _entry_result(self, row: dict, food: dict | None, day: date, pending: bool) -> dict:
        meal, slot = _meal_of(row)
        return {
            "status": "logged",
            "entry_id": row["UniqueId"].hex(),
            "food_id": row["FoodUniqueId"].hex(),
            "name": food["name"] if food else "Unknown food",
            "brand": food["brand"] if food else "",
            "amount": round(float(row["Quantity"]), 2),
            "unit": row["MeasureName"] or "",
            "calories": round(_row_calories(row), 1),
            "meal": meal,
            "snack_slot": slot,
            "pending": pending,
            "date": day.isoformat(),
        }

    def log_food(self, food_id: str, amount: float | None = None, unit: str | None = None,
                 servings: float | None = None, meal_type: str = "breakfast",
                 target_date: date | None = None, pending: bool | None = None) -> dict:
        day = target_date or date.today()
        plan = self._plan(self.resolve_food_id(food_id), amount, unit, servings, meal_type,
                          target_date=day)
        return self._commit(plan, day, default_pending(day) if pending is None else pending)

    def plan_items(self, items: list[Item], meal: str | None, target_date: date) -> list[dict]:
        """Resolve, size and validate every item before anything is written."""
        # Warm the live-search cache for all name items in parallel:
        # resolving serially paid one ~30 s live call per item.
        self._prefetch_live([it.query for it in items if not it.is_id])
        default = meal or (default_meal(datetime.now().hour) if target_date == date.today() else None)
        plans = []
        for item in items:
            choice = self.resolve_item(item)
            item_meal = item.meal or meal or default
            if item_meal is None:
                usual = next((r for r in RecentFoods.load(self._account_key()).ranked(None, 1000)
                              if r["food_id"] == choice["food_id"]), None)
                item_meal = usual["last_meal"] if usual else "snacks"
            plan = self._plan(choice["food_id"], *_size_args(choice["amount"], choice["unit"]),
                              item_meal, target_date=target_date)
            if choice.get("warning"):
                plan["notes"].append(choice["warning"])
            plan.update(input=item.raw or item.query, matched_by=choice["source"],
                        alternatives=choice["alternatives"])
            plans.append(plan)
        return plans

    @staticmethod
    def describe_plan(plan: dict) -> dict:
        sized, food = plan["sized"], plan["food"]
        out = {"input": plan["input"], "matched_by": plan["matched_by"], "food_id": plan["food_id"],
               "name": food["name"], "brand": food["brand"],
               "amount": round(sized["quantity"], 2), "unit": sized["measure_name"],
               "calories": plan["calories"], "meal": plan["meal"]}
        if plan["alternatives"]:
            out["alternatives"] = plan["alternatives"]
        if plan["notes"]:
            out["notes"] = plan["notes"]
        return out

    def log_items(self, items: list[Item], meal: str | None, target_date: date,
                  pending: bool | None = None) -> dict:
        """Log several quick-log items, then return them with the day's totals.

        All items are planned first, so a bad item fails before anything
        is logged. If a write fails midway, PartialLogError carries what
        was logged. Entries on a future day are pending (planned, not
        counted) unless `pending` says otherwise, like the app's pre-logging.
        """
        if pending is None:
            pending = default_pending(target_date)
        plans = self.plan_items(items, meal, target_date)
        logged = []
        for plan in plans:
            try:
                result = self._commit(plan, target_date, pending)
            except Exception as e:
                raise PartialLogError(logged, plan["input"], e) from e
            result.update(input=plan["input"], matched_by=plan["matched_by"])
            for key in ("alternatives", "notes"):
                if plan[key]:
                    result[key] = plan[key]
            logged.append(result)
        summary = self.get_daily_summary(target_date)
        return {"logged": logged, "day": self.day_totals(summary)}

    def _find_entries(self, diary: Diary, target: date, refs: list[str],
                      meal: str | None = None) -> list[dict]:
        """Entry rows by id prefix (hex) or by food name words."""
        rows = diary.entry_rows(mobile.day_number(target))
        if meal:
            want, want_slot = parse_meal(meal)
            rows = [r for r in rows if _meal_of(r)[0] == want
                    and (want_slot is None or _meal_of(r)[1] == SNACK_SLOTS[want_slot])]
        found = []
        for ref in refs:
            ref_l = ref.lower()
            if _HEX_PREFIX.match(ref_l):
                matches = [r for r in rows if r["UniqueId"].hex().startswith(ref_l)]
            else:
                scored = []
                for r in rows:
                    food = diary.food(r["FoodUniqueId"])
                    info = {"name": food["name"] if food else "",
                            "brand": food["brand"] if food else "",
                            "category": food["category"] if food else ""}
                    scored.append((_match_score(normalize_words(ref), info), r))
                best = max((sc for sc, _ in scored), default=0)
                matches = [r for sc, r in scored if sc == best and sc > 0]
            if not matches:
                raise LookupError(f"No food entry matching {ref!r} on that day")
            if len(matches) > 1:
                options = ", ".join(f"{r['UniqueId'].hex()[:8]} "
                                    f"{(diary.food(r['FoodUniqueId']) or {}).get('name', '?')}"
                                    for r in matches)
                raise LookupError(f"{ref!r} matches {len(matches)} entries: {options}")
            found.append(matches[0])
        return found

    def edit_entry(self, entry_id: str, target_date: date, amount: float | None = None,
                   unit: str | None = None, servings: float | None = None,
                   meal: str | None = None, move_to: date | None = None,
                   food: str | None = None) -> dict:
        """Change a logged food's amount/unit, meal or day, or swap the food.

        One upsert transaction, built from the entry's snapshot row the
        way the app builds an edit (RECOVERY.md §1); the entry keeps its
        id, including across a day move.
        """
        from .parse import parse_item
        diary = self._diary()
        row = self._find_entries(diary, target_date, [entry_id])[0]
        entry_uid = row["UniqueId"]
        old_food = diary.food(row["FoodUniqueId"])
        if old_food is None and food is None:
            raise LoseItError("The entry's food is not in your foods list, "
                              "so the edit can't be built.")
        overrides: dict = {}
        new_food = old_food
        status = "updated"
        replaced = None
        swap_sized: dict | None = None
        slot_entity: tuple[int, bool] | None = None   # (slot, deleted)

        if food is not None:
            item = parse_item(food)
            if servings is not None:
                item.amount, item.unit = servings, None
            else:
                if amount is not None:
                    item.amount = amount
                    if unit is None and item.unit is None:
                        # --amount without --unit is in the entry's
                        # logged unit (the --help contract) — NOT
                        # servings of the new food. (The old code read
                        # it as servings: "--amount 150" on a 150 g
                        # entry logged 150 servings.)
                        item.unit = row["MeasureName"]
                if unit is not None:
                    item.unit = unit
                if amount is None and unit is None and item.amount is None \
                        and item.unit is None:
                    item.amount, item.unit = (round(float(row["Quantity"]), 4),
                                              row["MeasureName"])
            choice = self.resolve_item(item)
            new_food = self._food_model(choice["food_id"])
            swap_sized, _ = self._serving_for(new_food, *_size_args(choice["amount"], choice["unit"]))
            overrides.update(self._sized_overrides(swap_sized))
            status = "replaced"
            replaced = {"entry_id": entry_uid.hex(), "name": old_food["name"] if old_food else ""}
        elif amount is not None or unit is not None or servings is not None:
            if old_food is not None:
                if amount is not None and unit is None and servings is None:
                    # --amount alone is in the entry's logged unit (the
                    # --help contract). Sizing it against the food's
                    # default serving instead multiplies that serving —
                    # the 150 g → 22,500 g blow-up class.
                    logged_unit = row.get("MeasureName")
                    if not logged_unit:
                        raise LoseItError("The entry has no logged unit to "
                                          "size the new amount in; give --unit.")
                    sized, _ = self._serving_for(old_food, amount, logged_unit)
                else:
                    sized, _ = self._serving_for(old_food, amount, unit, servings)
                overrides.update(self._sized_overrides(sized))
            else:
                if unit is not None or servings is not None:
                    raise LoseItError("Changing the unit needs the entry's food, "
                                      "which is not in your foods list.")
                if not row["Quantity"]:
                    raise LoseItError("The entry's logged quantity is 0, so "
                                      "it can't be rescaled by amount.")
                ratio = amount / float(row["Quantity"])
                overrides.update(self._scaled_overrides(row, ratio))

        target_day = move_to or target_date
        if move_to is not None and move_to != target_date:
            overrides["Date"] = mobile.day_number(move_to)
        if meal is not None:
            base, slot = parse_meal(meal)
            overrides["MealType"] = MEALS.index(base)
            if slot is not None:
                slot_entity = (slot, False)
            elif base == "snacks" and _meal_of(row)[1] is None:
                _, auto_slot = _resolve_write_meal(meal, target_day)
                if auto_slot is not None:
                    slot_entity = (auto_slot, False)
            elif _meal_of(row)[0] == "snacks" and base != "snacks":
                cur_extra = row.get("extra")
                if cur_extra is not None:
                    slot_entity = (cur_extra, True)   # leaving snacks: drop the slot
        pending = self._is_pending(row, target_day)
        now = mobile.now_ms()

        def build(tx):
            entry = tx.foodLogEntries.add()
            if swap_sized is not None:
                # A food swap rebuilds the entry from the new food, the
                # way the app does (the old row's nutrients don't carry).
                self._factory.fill_from_spec(
                    entry, new_food,
                    day=overrides.get("Date", row["Date"]),
                    meal_type=overrides.get("MealType", row["MealType"]),
                    order=row["EntryOrder"],
                    quantity=swap_sized["quantity"], measure_id=swap_sized["measure_id"],
                    name=swap_sized["measure_name"], plural=swap_sized["measure_plural"],
                    base_units=swap_sized["base_units"], totals=swap_sized["totals"],
                    pending=pending, now_ms=now, entry_uid=entry_uid,
                    created_ms=row.get("Created") or now)
            else:
                self._factory.fill_from_row(entry, row, new_food, pending=pending,
                                            now_ms=now, overrides=overrides)
            if slot_entity is not None:
                self._factory.fill_slot(tx.entityValues.add(), entry_uid,
                                        slot_entity[0], now, deleted=slot_entity[1])

        def verify(d: Diary) -> bool:
            # Structural fields only: nutrient columns round-trip through
            # protobuf float32, so exact float equality would misfire.
            new_row = d.entry_row(entry_uid)
            if not new_row or new_row["Deleted"]:
                return False
            for key in ("Quantity", "BaseUnits"):
                if key in overrides and abs(float(new_row[key]) - float(overrides[key])) > 1e-4:
                    return False
            for key in ("MeasureId", "MeasureName", "MealType", "Date"):
                if key in overrides and new_row.get(key) != overrides[key]:
                    return False
            if slot_entity is not None:
                want_slot, want_deleted = slot_entity
                if want_deleted:
                    if new_row.get("extra") is not None:
                        return False
                elif new_row.get("extra") != want_slot:
                    return False
            return True

        diary = self._send(build, verify)
        new_row = diary.entry_row(entry_uid)
        result = self._entry_result(new_row, new_food, target_day, pending)
        result["status"] = status
        if replaced is not None:
            result["replaced"] = replaced
        out = {"updated": result, "day": self.day_totals(self.get_daily_summary(target_day))}
        if target_day != target_date:
            out["from_day"] = self.day_totals(self.get_daily_summary(target_date))
        return out

    @staticmethod
    def _sized_overrides(sized: dict) -> dict:
        overrides = {"Quantity": sized["quantity"], "MeasureId": sized["measure_id"],
                     "MeasureName": sized["measure_name"],
                     "MeasureNamePlural": sized["measure_plural"],
                     "BaseUnits": sized["base_units"]}
        for col, key, _, _ in mobile.NUTRIENT_COLUMNS:
            value = sized["totals"].get(key)
            overrides[col] = value if value is not None else -1.0
        for col, map_key in mobile.EXT_NUTRIENT_COLUMNS:
            if map_key in sized["totals"].get("ext", {}):
                overrides[col] = sized["totals"]["ext"][map_key]
        return overrides

    @staticmethod
    def _scaled_overrides(row: dict, ratio: float) -> dict:
        overrides = {"Quantity": float(row["Quantity"]) * ratio,
                     "BaseUnits": float(row["BaseUnits"]) * ratio}
        for col, _, _, _ in mobile.NUTRIENT_COLUMNS:
            if row.get(col) is not None and row[col] >= 0:
                overrides[col] = float(row[col]) * ratio
        for col, _ in mobile.EXT_NUTRIENT_COLUMNS:
            if row.get(col) is not None and row[col] >= 0:
                overrides[col] = float(row[col]) * ratio
        return overrides

    def delete_entries(self, target_date: date, entry_ids: list[str] | None = None,
                       all_entries: bool = False, meal: str | None = None) -> dict:
        """Delete entries by id prefix or food name, or all for the day.

        Deletes are single-object tombstones in one bundle — never
        deleteByIds (see mobile.py)."""
        diary = self._diary()
        if all_entries:
            rows = diary.entry_rows(mobile.day_number(target_date))
            if meal:
                want, want_slot = parse_meal(meal)
                rows = [r for r in rows if _meal_of(r)[0] == want
                        and (want_slot is None or _meal_of(r)[1] == SNACK_SLOTS[want_slot])]
        else:
            rows = self._find_entries(diary, target_date, entry_ids or [], meal)
        now = mobile.now_ms()
        foods = {}
        for row in rows:
            food = diary.food(row["FoodUniqueId"])
            if food is None:
                raise LoseItError("An entry's food is not in your foods list, "
                                  "so its delete can't be built.")
            foods[row["UniqueId"]] = food

        def build(tx):
            for row in rows:
                entry = tx.foodLogEntries.add()
                self._factory.fill_from_row(
                    entry, row, foods[row["UniqueId"]],
                    pending=self._is_pending(row, target_date), now_ms=now, deleted=True)

        def verify(d: Diary) -> bool:
            for row in rows:
                new_row = d.entry_row(row["UniqueId"])
                if new_row is not None and not new_row["Deleted"]:
                    return False
            return True

        self._send(build, verify)
        deleted = []
        for row in rows:
            meal_name, slot = _meal_of(row)
            deleted.append({"entry_id": row["UniqueId"].hex(),
                            "name": foods[row["UniqueId"]]["name"],
                            "meal": meal_name, "snack_slot": slot})
        return {"deleted": deleted,
                "day": self.day_totals(self.get_daily_summary(target_date))}

    def delete_food_log_entry(self, entry_id: str, target_date: date | None = None) -> dict:
        return self.delete_entries(target_date or date.today(), [entry_id])

    def copy_entries(self, from_date: date, to_date: date, meal: str | None = None,
                     to_meal: str | None = None) -> dict:
        """Copy a day's (or one meal's) foods to another day/meal, like the app."""
        diary = self._diary()
        rows = diary.entry_rows(mobile.day_number(from_date))
        if meal:
            want, want_slot = parse_meal(meal)
            rows = [r for r in rows if _meal_of(r)[0] == want
                    and (want_slot is None or _meal_of(r)[1] == SNACK_SLOTS[want_slot])]
        if not rows:
            raise LookupError(f"Nothing logged{' for ' + meal if meal else ''} on {from_date}")
        if to_meal:
            parse_meal(to_meal)
        pending = default_pending(to_date)
        now = mobile.now_ms()
        day = mobile.day_number(to_date)
        plans = []
        for row in rows:
            food = diary.food(row["FoodUniqueId"])
            if food is None:
                raise LoseItError("An entry's food is not in your foods list, "
                                  "so the copy can't be built.")
            meal_name = to_meal or _meal_name(row)
            base, slot = _resolve_write_meal(meal_name, to_date)
            plans.append((row, food, base, slot, mobile.new_entry_uid()))

        def build(tx):
            orders: dict[int, int] = {}
            existing = diary.entry_rows(day)
            for meal_idx in range(len(MEALS)):
                orders[meal_idx] = max((r["EntryOrder"] for r in existing
                                        if r["MealType"] == meal_idx), default=-1) + 1
            for row, food, base, slot, uid in plans:
                meal_idx = MEALS.index(base)
                entry = tx.foodLogEntries.add()
                self._factory.fill_from_spec(
                    entry, food, day=day, meal_type=meal_idx, order=orders[meal_idx],
                    quantity=float(row["Quantity"]), measure_id=row["MeasureId"],
                    name=row["MeasureName"] or "", plural=row["MeasureNamePlural"] or "",
                    base_units=float(row["BaseUnits"]), totals=_row_totals(row),
                    pending=pending, now_ms=now, entry_uid=uid, created_ms=now)
                orders[meal_idx] += 1
                if slot is not None:
                    self._factory.fill_slot(tx.entityValues.add(), uid, slot, now)

        def verify(d: Diary) -> bool:
            return all(d.entry_row(uid) is not None and not d.entry_row(uid)["Deleted"]
                       for _, _, _, _, uid in plans)

        diary = self._send(build, verify)
        copied = [self._entry_result(diary.entry_row(uid), food, to_date, pending)
                  for _, food, _, _, uid in plans]
        return {"copied": copied, "day": self.day_totals(self.get_daily_summary(to_date))}

    # ── weight ──
    def get_weight_history(self, days: int = 30, end: date | None = None) -> list[dict]:
        """Recorded weigh-ins, oldest first."""
        end = end or date.today()
        diary = self._diary()
        rows = diary.weights(mobile.day_number(end - timedelta(days=days - 1)),
                             mobile.day_number(end))
        return [{"date": mobile.day_date(r["Date"]).isoformat(),
                 "weight": round(float(r["Weight"]), 1)} for r in rows]

    def log_weight(self, weight: float, target_date: date | None = None) -> dict:
        """Record a weigh-in (upsert by date — RecordedWeights is keyed
        by date; see opus-api-findings.md §2)."""
        if weight <= 0:
            raise ValueError("Weight must be positive")
        day_date_ = target_date or date.today()
        day = mobile.day_number(day_date_)
        now = mobile.now_ms()

        def build(tx):
            self._factory.fill_recorded_weight(
                tx.recordedWeights.add(), day=day, weight=float(weight), now_ms=now)

        def verify(d: Diary) -> bool:
            rows = d.weights(day, day)
            return bool(rows) and abs(float(rows[0]["Weight"]) - float(weight)) < 0.001

        self._send(build, verify)
        return {"date": day_date_.isoformat(), "weight": round(float(weight), 1)}

    def delete_weight(self, target_date: date | None = None) -> dict:
        """Delete a day's weigh-in (tombstone by date)."""
        day_date_ = target_date or date.today()
        day = mobile.day_number(day_date_)
        diary = self._diary()
        rows = diary.weights(day, day)
        if not rows:
            raise LookupError(f"No weigh-in recorded on {day_date_.isoformat()}")
        now = mobile.now_ms()

        def build(tx):
            self._factory.fill_recorded_weight(
                tx.recordedWeights.add(), day=day,
                weight=float(rows[0]["Weight"]), now_ms=now, deleted=True)

        def verify(d: Diary) -> bool:
            return not d.weights(day, day)

        self._send(build, verify)
        return {"date": day_date_.isoformat(), "deleted": True,
                "weight": round(float(rows[0]["Weight"]), 1)}


def _demote_implausible(choice: dict, fits: list[dict]) -> tuple[dict, str | None]:
    """Guard against bad database entries: when the chosen food's
    calories per unit are an outlier next to the other fitting
    candidates measured in the same unit — implausibly low (a generic
    "Chicken Thighs" at 19 cal/oz beside peers at 33–66) or
    implausibly high (a whole-fish "Salmon, Wild, Grilled" serving at
    ~468 cal/oz beside peers at ~42–50) — swap to the best-ranked
    in-band candidate and say so. Returns (choice, warning|None)."""
    if not choice.get("calories") or not choice.get("amount") or not choice.get("unit_used"):
        return choice, None
    peers = [c for c in fits if c is not choice and c.get("calories")
             and c.get("amount") and c.get("unit_used") == choice["unit_used"]]
    if len(peers) < 2:
        return choice, None
    per = choice["calories"] / choice["amount"]
    rates = sorted(c["calories"] / c["amount"] for c in peers)
    median = rates[len(rates) // 2] if len(rates) % 2 else (
        rates[len(rates) // 2 - 1] + rates[len(rates) // 2]) / 2
    if median <= 0 or 0.6 * median <= per <= 2.5 * median:
        return choice, None
    direction = "low" if per < 0.6 * median else "high"
    for cand in fits:
        if cand is choice or not cand.get("calories") or not cand.get("amount"):
            continue
        if cand.get("unit_used") != choice["unit_used"]:
            continue   # per-unit rates are only comparable within one unit
        if 0.6 * median <= cand["calories"] / cand["amount"] <= 2.5 * median:
            warning = (f"skipped {choice['name']} ({per:g} cal per {choice['unit_used']}) — "
                       f"implausibly {direction} next to similar foods (~{median:g}); "
                       f"logged {cand['name']} instead")
            return cand, warning
    return choice, None


def _alt(r: dict) -> dict:
    return {k: r[k] for k in ("food_id", "name", "brand", "calories") if r.get(k) is not None}


def _near(calories: float | None, hint: float) -> bool:
    """Is `calories` within 10% (or 10 cal) of a calorie hint?"""
    return calories is not None and abs(calories - hint) <= max(10.0, 0.10 * hint)


def _size_args(amount: float | None, unit: str | None) -> tuple:
    """(amount, unit, servings) for _serving_for: a bare number counts servings."""
    return (None, None, amount) if unit is None else (amount, unit, None)
