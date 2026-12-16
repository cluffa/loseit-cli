"""Live food-database search via the fitnow food-search service.

The phone app's food search does not go through api.loseit.com or the
gateway: it talks to ``food-search.prod.fitnowinc.com``, a protobuf
service authenticated by a static API key compiled into the app (the
same constant in every install — see opus-api-findings.md §4 in the
loseit-mobile-api workspace) plus a stable per-install device id. No
account login is involved.

Response semantics (verified live 2026-12-16, query "banana"):
``Food.nutrients.values`` is a map of nutrient name -> value for one
nutrient batch (the batch size is the ``weight`` nutrient, 100 g for
database foods). Each ``FoodServingSize`` is (measure type, quantity)
where quantity is how much of that measure makes up one batch — a
medium banana is 0.847457 Each per 100 g batch, i.e. one banana is
1/0.847457 batches = 118 g = 105 cal at 89 cal/batch.

The food models returned here use the snapshot Diary shape (see
mobile.Diary._build_food): ``per_base`` holds nutrients per batch and
each option is normalized to {measure_id, name, plural, quantity=1.0,
base_units=1/quantity_per_batch} — one unit of the measure is
1/quantity_per_batch batches — so the existing sizing math
(amount / quantity * base_units) works unchanged.
"""
from __future__ import annotations

from pathlib import Path

import httpx
from google.protobuf import descriptor_pool, message_factory

from .mobile import MEASURE_SEED

SEARCH_URL = "https://food-search.prod.fitnowinc.com/food/search"

# Static key from the app's fitnow header interceptor (opus-api-findings.md
# §4): a hardcoded string literal in the app's HTTP layer, identical in
# every install. It is not a user credential.
FITNOW_API_KEY = "70D980AE-FEA1-4058-82EC-E5C5FC229647"

DEFAULT_DEVICE_ID = "DROID-UID-LOSEITCLI001"

# Measure names for fitnow FoodMeasureType values that MEASURE_SEED does
# not cover (ids are the proto enum values).
_EXTRA_MEASURES = {
    18: ("Intake", "Intakes"), 20: ("Bottle", "Bottles"), 21: ("Box", "Boxes"),
    22: ("Can", "Cans"), 24: ("Cube", "Cubes"), 25: ("Jar", "Jars"),
    26: ("Stick", "Sticks"), 27: ("Tablet", "Tablets"), 30: ("Slice", "Slices"),
    37: ("Scoop", "Scoops"), 38: ("Metric cup", "Metric cups"),
    39: ("Dry cup", "Dry cups"), 40: ("Imperial fluid ounce", "Imperial fluid ounces"),
    41: ("Imperial gallon", "Imperial gallons"), 42: ("Imperial quart", "Imperial quarts"),
    43: ("Imperial pint", "Imperial pints"), 44: ("Tablespoon (AU)", "Tablespoons (AU)"),
    45: ("Dessert spoon", "Dessert spoons"), 46: ("Pot", "Pots"),
    47: ("Punnet", "Punnets"), 99: ("As entered", "As entered"),
    640: ("Container", "Containers"), 650: ("Package", "Packages"),
    660: ("Pouch", "Pouches"),
}
MEASURE_NAMES = {**MEASURE_SEED, **_EXTRA_MEASURES}

# fitnow nutrient key -> summary key for the core nutrients (the
# mobile.NUTRIENT_COLUMNS summary names); everything else that the
# snapshot model knows goes to ext_per_base under its fitnow key.
_CORE_KEYS = {
    "energy": "calories", "fat": "fat_g", "saturated_fat": "saturated_fat_g",
    "cholesterol": "cholesterol_mg", "sodium": "sodium_mg",
    "carbohydrate": "carbs_g", "fiber": "fiber_g", "sugar": "sugar_g",
    "protein": "protein_g",
}
_EXT_KEYS = {
    "monounsaturated_fat", "polyunsaturated_fat", "trans_fat", "calcium",
    "iron", "magnesium", "phosphorus", "potassium", "zinc", "vitamin_a",
    "vitamin_c", "thiamin", "riboflavin", "niacin", "folate", "vitamin_b6",
    "vitamin_b12", "caffeine",
}
# Count-style measures preferred as a food's default serving, in order.
_COUNT_MEASURES = (5, 4, 31, 30, 37, 21, 22, 20, 650, 660, 640)


class FitNowError(RuntimeError):
    """The fitnow food-search service rejected a call or was unreachable."""


_CLASSES: dict | None = None


def _proto_classes() -> dict:
    global _CLASSES
    if _CLASSES is None:
        pool = descriptor_pool.DescriptorPool()
        pool.AddSerializedFile(Path(__file__).with_name("fitnow_food_proto.bin").read_bytes())
        _CLASSES = {}
        for key, name in {"search_response": "fitnow.foundation.food.v1.FoodSearchResponse",
                          "brand_response": "fitnow.foundation.food.v1.BrandSearchResponse",
                          "food": "fitnow.foundation.food.v1.Food"}.items():
            desc = pool.FindMessageTypeByName(name)
            try:
                _CLASSES[key] = message_factory.GetMessageClass(desc)
            except AttributeError:   # protobuf < 5
                _CLASSES[key] = message_factory.MessageFactory(pool).GetPrototype(desc)
    return _CLASSES


def _nutrient_map(nutrients) -> dict[str, float]:
    """{fitnow key: value} from a FoodNutrients message — its `values`
    field is a map in the shipped descriptor (the recovered .proto
    text says repeated entry; handle both)."""
    raw = nutrients.values
    if hasattr(raw, "items"):
        return {k: float(v.value if hasattr(v, "value") else v) for k, v in raw.items()}
    return {e.key: float(e.value) for e in raw}


def food_model(food) -> dict:
    """A fitnow Food message as a Diary-shaped food model dict."""
    nutrients = _nutrient_map(food.nutrients)
    per_base: dict[str, float | None] = {}
    for fitnow_key, summary_key in _CORE_KEYS.items():
        per_base[summary_key] = nutrients.get(fitnow_key)
    ext = {k: nutrients[k] for k in _EXT_KEYS if k in nutrients}
    options = []
    for size in food.serving_sizes:
        measure_id = int(size.food_measure_type)
        if not size.quantity:
            continue
        name, plural = MEASURE_NAMES.get(measure_id, (f"unit#{measure_id}", f"unit#{measure_id}"))
        options.append({"measure_id": measure_id, "name": name, "plural": plural,
                        "quantity": 1.0, "base_units": 1.0 / float(size.quantity)})
    default_measure_id = None
    for wanted in _COUNT_MEASURES:
        if any(o["measure_id"] == wanted for o in options):
            default_measure_id = wanted
            break
    if default_measure_id is None and options:
        # Avoid a bare gram/milligram as the headline serving when the
        # food offers a volume or weight measure people actually use.
        non_bare = [o for o in options if o["measure_id"] not in (8, 9, 16, 17)]
        default_measure_id = (non_bare or options)[0]["measure_id"]
    return {
        "food_id": food.unique_id.hex(),
        "uid": bytes(food.unique_id),
        "name": food.name,
        "brand": food.brand_name or "",
        "category": food.category or "",
        "product_type": int(food.product_type or 0),
        "usda": None,
        "default_measure_id": default_measure_id,
        "per_base": per_base,
        "ext_per_base": ext,
        "options": options,
        "row": None,
        "source": "fitnow",
    }


def model_to_json(food: dict) -> dict:
    return {k: food[k] for k in ("food_id", "name", "brand", "category", "product_type",
                                 "default_measure_id", "per_base", "ext_per_base", "options")}


def model_from_json(data: dict) -> dict:
    food = dict(data)
    food["uid"] = bytes.fromhex(food["food_id"])
    food["usda"] = None
    food["row"] = None
    food["source"] = "fitnow"
    return food


_MM_CLASSES: dict | None = None


def _multimodal_classes() -> dict:
    """TextToFoodRequest / MultimodalFoodResponse (the app's
    natural-language food parsing). The file imports
    google/protobuf/duration.proto, seeded from the stdlib module."""
    global _MM_CLASSES
    if _MM_CLASSES is None:
        from google.protobuf import duration_pb2
        pool = descriptor_pool.DescriptorPool()
        pool.AddSerializedFile(duration_pb2.DESCRIPTOR.serialized_pb)
        pool.AddSerializedFile(Path(__file__).with_name("fitnow_food_proto.bin").read_bytes())
        pool.AddSerializedFile(
            Path(__file__).with_name("fitnow_multimodal_proto.bin").read_bytes())
        _MM_CLASSES = {}
        for key, name in {"request": "fitnow.foundation.multimodal.v1.TextToFoodRequest",
                          "response": "fitnow.foundation.multimodal.v1.MultimodalFoodResponse"}.items():
            desc = pool.FindMessageTypeByName(name)
            try:
                _MM_CLASSES[key] = message_factory.GetMessageClass(desc)
            except AttributeError:   # protobuf < 5
                _MM_CLASSES[key] = message_factory.MessageFactory(pool).GetPrototype(desc)
    return _MM_CLASSES


class FitNowClient:
    """HTTP client for the fitnow food-search service (no account auth)."""

    def __init__(self, http: httpx.Client | None = None, device_id: str = DEFAULT_DEVICE_ID):
        self._http = http or httpx.Client(timeout=httpx.Timeout(30.0))
        self._device_id = device_id or DEFAULT_DEVICE_ID

    def _headers(self) -> dict:
        return {"X-FitNow-Api-Key": FITNOW_API_KEY,
                "X-FitNow-Device-Id": self._device_id,
                "Accept": "application/x-protobuf",
                "User-Agent": "LoseIt/18.6.304 (Android)"}

    def _get(self, path: str, params: dict):
        try:
            return self._http.get(
                "https://food-search.prod.fitnowinc.com" + path,
                params=params, headers=self._headers())
        except httpx.HTTPError as exc:
            raise FitNowError(f"Fitnow service unreachable: {exc}") from exc

    def search(self, query: str, limit: int = 10, brand: str | None = None,
               locale: str = "en-US") -> list[dict]:
        params = {"q": query, "locale": locale, "limit": limit}
        if brand:
            params["brand"] = brand
        resp = self._get("/food/search", params)
        if resp.status_code != 200:
            raise FitNowError(f"Food search failed: HTTP {resp.status_code}")
        msg = _proto_classes()["search_response"]()
        msg.ParseFromString(resp.content)
        return [food_model(f) for f in msg.matches if not f.is_deleted]

    def barcode(self, code: str, locale: str = "en-US") -> dict | None:
        """The database food for a UPC/barcode, or None when the service
        has no match. (The endpoint wants `barcode` + `preferred_locale`
        — live-verified 2026-12-16.)"""
        resp = self._get("/food/barcode",
                         {"barcode": code, "preferred_locale": locale})
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise FitNowError(f"Barcode lookup failed: HTTP {resp.status_code}")
        if not resp.content:
            return None
        food = _proto_classes()["food"]()
        food.ParseFromString(resp.content)
        if food.is_deleted or not food.unique_id:
            return None
        return food_model(food)

    def brands(self, query: str, locale: str = "en-US") -> list[str]:
        """Brand name suggestions for a prefix. (Live check 2026-12-16:
        the endpoint answers 200 but returned no brands for common
        queries; the working brand path is search(brand=...).)"""
        resp = self._get("/brand/search",
                         {"q": query, "preferred_locale": locale})
        if resp.status_code != 200:
            raise FitNowError(f"Brand search failed: HTTP {resp.status_code}")
        msg = _proto_classes()["brand_response"]()
        msg.ParseFromString(resp.content)
        return [b.name for b in msg.brands if b.name]

    def natural_language(self, text: str) -> dict:
        """Parse free text ('2 eggs and a cup of milk') into matched
        foods with quantities, the app's text-to-food feature.
        Returns {"matched": [{food, quantity, measure_id, measure_name,
        original_text}], "unmatched": [str]}."""
        classes = _multimodal_classes()
        request = classes["request"]()
        request.input = text
        try:
            resp = self._http.post(
                "https://food-search.prod.fitnowinc.com/food/natural-language",
                content=request.SerializeToString(),
                headers={**self._headers(), "Content-Type": "application/x-protobuf"})
        except httpx.HTTPError as exc:
            raise FitNowError(f"Fitnow service unreachable: {exc}") from exc
        if resp.status_code != 200:
            raise FitNowError(f"Natural-language parse failed: HTTP {resp.status_code}")
        msg = classes["response"]()
        msg.ParseFromString(resp.content)
        matched = []
        for m in msg.matched:
            if m.food.is_deleted or not m.food.unique_id:
                continue
            matched.append({
                "food": food_model(m.food),
                "quantity": float(m.quantity) if m.quantity else 1.0,
                "measure_id": int(m.measure_type),
                "measure_name": MEASURE_NAMES.get(int(m.measure_type), ("", ""))[0],
                "original_text": m.original_text,
            })
        return {"matched": matched, "unmatched": list(msg.unmatched)}
