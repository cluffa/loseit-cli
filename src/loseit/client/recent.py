"""Local index of foods the user has logged, ranked like the app's recents.

Built from DailyDetails (any summary/log call feeds it, and it backfills the
last REFRESH_DAYS with one range call when stale). Lets "log a bagel" pick
the bagel the user actually ate yesterday — with the amount they logged —
instead of the first generic search hit.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from .parse import normalize_words

REFRESH_DAYS = 30
STALE_AFTER = timedelta(hours=6)
MAX_ENTRIES_PER_FOOD = 30
MAX_SEEN = 500


def _path():
    from . import session as session_mod  # read at call time (tests patch it)
    return session_mod.SESSION_DIR / "recent-foods.json"


DEFAULT_ACCOUNT = "default"


def _read_file() -> dict:
    """The whole index file, normalized to per-account sections:
    {"version": 2, "accounts": {<user id>: section}}. A legacy flat file
    (written before the index was keyed by account) becomes the
    'default' section — real accounts always load under their own key,
    so one account's refresh can never prune another's recents (the
    2026-12-16 test-account refresh wiped the production cache)."""
    try:
        raw = json.loads(_path().read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {"version": 2, "accounts": {}}
    if isinstance(raw, dict) and isinstance(raw.get("accounts"), dict):
        return raw
    if isinstance(raw, dict):
        return {"version": 2, "accounts": {DEFAULT_ACCOUNT: raw}}
    return {"version": 2, "accounts": {}}


class RecentFoods:
    """One account's section of the index. `data` is the section itself
    ({"refreshed_at": ..., "foods": {...}}); save() writes back only
    this account's section, preserving every other account's."""

    def __init__(self, data: dict | None = None, account: str = DEFAULT_ACCOUNT):
        self.data = data or {"refreshed_at": None, "foods": {}}
        self.account = account

    @classmethod
    def load(cls, account: str | None = None) -> "RecentFoods":
        key = account or DEFAULT_ACCOUNT
        return cls(_read_file()["accounts"].get(key), account=key)

    @classmethod
    def completion_data(cls) -> dict:
        """Every account's foods merged (shell completion reads names
        only; ranking always happens inside one account's section)."""
        foods: dict = {}
        for section in _read_file()["accounts"].values():
            if isinstance(section, dict):
                foods.update(section.get("foods", {}))
        return {"foods": foods}

    def save(self) -> None:
        store = _read_file()
        store["accounts"][self.account] = self.data
        p = _path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(store))

    @property
    def stale(self) -> bool:
        ts = self.data.get("refreshed_at")
        if not ts:
            return True
        return datetime.now(timezone.utc) - datetime.fromisoformat(ts) > STALE_AFTER

    def mark_refreshed(self) -> None:
        self.data["refreshed_at"] = datetime.now(timezone.utc).isoformat()

    def record_day(self, day: str, foods: list[dict]) -> None:
        """Record a day's food entries (summary 'foods' dicts). Replaces that
        day's previous record so deleted/edited entries are reflected."""
        index = self.data["foods"]
        for info in index.values():
            info["entries"] = {k: v for k, v in info["entries"].items() if v["date"] != day}
        for f in foods:
            info = index.setdefault(f["food_id"], {"entries": {}})
            info.update(name=f["name"], brand=f.get("brand", ""), category=f.get("category", ""))
            info["entries"][f["entry_id"]] = {
                "date": day, "amount": f["amount"], "unit": f["unit"],
                "meal": f["meal"], "calories": f["calories"],
            }
            if len(info["entries"]) > MAX_ENTRIES_PER_FOOD:
                keep = sorted(info["entries"].items(), key=lambda kv: kv[1]["date"])[-MAX_ENTRIES_PER_FOOD:]
                info["entries"] = dict(keep)
        self.data["foods"] = {k: v for k, v in index.items() if v["entries"]}

    def ranked(self, query: str | None = None, limit: int = 20) -> list[dict]:
        """Foods ordered by (match quality, last eaten, times eaten)."""
        words = normalize_words(query) if query else []
        out = []
        for food_id, info in self.data["foods"].items():
            entries = sorted(info["entries"].values(), key=lambda e: e["date"])
            if not entries:
                continue
            score = _match_score(words, info) if words else 1.0
            if score <= 0:
                continue
            primary = _primary_hit(words, info) if words else True
            last = entries[-1]
            out.append({
                "food_id": food_id, "name": info["name"], "brand": info.get("brand", ""),
                "category": info.get("category", ""), "times": len(entries),
                "last_date": last["date"], "last_amount": last["amount"], "last_unit": last["unit"],
                "last_meal": last["meal"], "last_calories": last["calories"],
                "_key": (score, primary, last["date"], len(entries)),
            })
        out.sort(key=lambda r: r["_key"], reverse=True)
        for r in out:
            del r["_key"]
        return out[:limit]

    def remember(self, foods: list[dict]) -> None:
        """Remember foods seen in search results so their id prefixes resolve."""
        seen = self.data.setdefault("seen", {})
        for f in foods:
            seen.pop(f["food_id"], None)
            seen[f["food_id"]] = {"name": f["name"], "brand": f.get("brand", "")}
        for fid in list(seen)[:-MAX_SEEN]:
            del seen[fid]

    def find_by_prefix(self, prefix: str) -> list[str]:
        ids = list(self.data["foods"]) + [f for f in self.data.get("seen", {}) if f not in self.data["foods"]]
        return [fid for fid in ids if fid.startswith(prefix)]


def _match_score(words: list[str], info: dict) -> float:
    """1.0 when every query word is in the name/brand/category; partial
    matches score lower; 0 when fewer than all-but-one words match."""
    hay = set(normalize_words(f"{info['name']} {info.get('brand', '')} {info.get('category', '')}"))
    hits = sum(1 for w in words if w in hay or any(h.startswith(w) for h in hay if len(w) >= 3))
    if hits < len(words) - (1 if len(words) >= 3 else 0) or hits == 0:
        return 0.0
    return hits / len(words)


def _primary_hit(words: list[str], info: dict) -> bool:
    """Is the query about this food's main thing (category or first name word)?
    e.g. "eggs" -> "Eggs, Large" (category Egg), not "Sausage, Egg & Cheese"."""
    primary = set(normalize_words(info.get("category", ""))) | set(normalize_words(info["name"])[:1])
    return any(w in primary for w in words)


def _word_hit(word: str, name_words: list[str]) -> bool:
    return word in name_words or any(
        h.startswith(word) for h in name_words if len(word) >= 3)


def _primary_match(words: list[str], info: dict) -> bool:
    """Like _primary_hit but prefix-tolerant ("potato" matches the
    primary word "potatoes")."""
    primary = normalize_words(info.get("category", "")) + normalize_words(info["name"])[:1]
    return any(_word_hit(w, primary) for w in words)


# A different dish *form* is a different food: "cooked potato" is not
# potato chips, "carrot" is not carrot cake. When the query doesn't
# name the form, results carrying one rank below plainer matches.
_FORM_WORDS = {"chip", "cake", "pie", "frie"}   # normalize_words() singulars


def rank_search_results(query: str, results: list[dict]) -> list[dict]:
    """Re-rank server search hits: foods the query is *about* first
    (the query word names the food itself — its category or first name
    word — so "cooked potato" prefers "Potatoes, boiled" over
    "Perogies, Potato Cheese"), then plain forms over transformed
    ones (no chips/cake/pie/fries unless asked), then all words
    matched, then fewer extra words (so "carrot" prefers "Carrots,
    Medium" over "Carrot cake w/…"), keeping server order as the
    tiebreak."""
    words = normalize_words(query)

    def key(pair):
        i, r = pair
        name = normalize_words(f"{r['name']} {r.get('brand', '')}")
        hits = sum(1 for w in words if _word_hit(w, name))
        form = any(w in _FORM_WORDS and w not in words for w in name)
        return (not _primary_match(words, r), form, -hits, len(name) - hits, i)

    return [r for _, r in sorted(enumerate(results), key=key)]

