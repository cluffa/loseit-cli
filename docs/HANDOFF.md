# HANDOFF — loseit-cli

**Last updated:** 2026-12-16 · **Branch:** `main` · public repo

## What this is

An agent-first Python CLI for Lose It!: log/edit/delete foods by plain text in
one call, read day summaries, recents, recipes and weigh-ins. Since December
2026 it speaks the **mobile app's** protocol — Lose It! retired the GWT-RPC
web service the original client was built on (every method now answers
"IncompatibleRemoteServiceException: The loseit.com web app has moved to
my.loseit.com"). The GWT-era modules (`client/auth.py`, `client/session.py`,
`client/gwt_schema.py`) are still in the tree but are not imported by the
mobile backend; the legacy `login --export/--import/--cookies` options belong
to them and do not carry the mobile session.

Deep protocol notes from the rebuild live outside the repo:
`~/workspace/loseit-mobile-api/` (`PHASE2A.md`, `RECOVERY.md`,
`PHASE2B.md`, `APP-PARITY-DONE.md`, `FITNOW-SEARCH-DONE.md`).

## Quick start

```bash
cd loseit-cli && uv venv && uv pip install -e . pytest
LOSEIT_EMAIL=... LOSEIT_PASSWORD=... .venv/bin/loseit login --password
.venv/bin/loseit log "lunch: 150g chicken breast" "2 eggs"
.venv/bin/loseit summary --date yesterday
.venv/bin/pytest tests/ -q        # 347 passed
```

## Commands (agent-first)

**Agent skill: `src/loseit/skill/SKILL.md`** (`loseit skill install`). Output
is JSON whenever stdout isn't a terminal (or `--json`, or
`LOSEIT_OUTPUT=json|human`). Errors are JSON on stderr:
`{"error": {"type", "message"}}`. Exit codes: 2 invalid/usage, 3 auth,
4 not found/ambiguous, 5 rejected by LoseIt, 6 network, 1 other. Internal
bugs (KeyError/IndexError) exit 1 as `error`, never disguised as `not_found`.
Dates: `today|yesterday|tomorrow|±N|YYYY-MM-DD`.

| Command | Notes |
|---|---|
| `log ITEM...` | ITEM = `"[meal:] [amount][unit] food [~CAL cal]"` or a food id (prefix ok). Resolves recents → local snapshot → live search; a calorie hint picks the closest candidate. Count units fall back to the match's own unit, with a note; a candidate that truly comes in the requested unit beats a unit-swapped default serving. Per-unit calorie outliers vs same-unit peers (<0.6× or >2.5× the median) are swapped out with a note. No amount = last amount used. All items are planned before any write; `--dry-run`. `--pending`/`--counted` control the planned-vs-eaten flag (future dates are pending by default). |
| `edit ENTRY` | ENTRY = entry id prefix or food name. `--amount` without `--unit` is in the entry's **logged unit** (plain edits and `--food` swaps alike). `--servings` = count of the food's default serving. `--meal`, `--move-to`; `--food X` swaps the food in one upsert, keeping meal and (unless overridden) amount. |
| `delete ENTRY...` / `--all` | `--meal` narrows names or `--all`. Deletes are full-object tombstones. |
| `copy --from D [--meal M] [--date D2] [--to-meal M2]` | copy a meal/day. |
| `status`, `summary` | day totals (+ entries with ids, `pending` flags). |
| `recent [QUERY]` | the user's foods ranked (match, recency, frequency), from the snapshot's log history. |
| `search QUERY [--live]`, `food ID` | search is local-first: the snapshot answers on a strong match; `--live` (or a `--brand` filter) merges the live fitnow database search. `food` shows serving sizes + nutrients (absent nutrients are missing keys, not zeros — summaries zero-fill). |
| `barcode CODE`, `nl "TEXT"` | live barcode lookup; free-text → foods. Their results register in the fitnow model cache, so the printed id prefixes log directly. |
| `food-create`, `food-backup ID`, `food-edit ID --set k=v [--add-serving "1 Fluid ounce"]`, `food-restore FILE` | custom foods; edits write the food back as an ActiveFood upsert through the gateway, always after a backup (0600 JSON in `~/.config/loseit/food-backups/`). |
| `weight [--days N] [--set LB] [--delete]` | weigh-ins; set/delete write through the gateway. |
| `recipes [QUERY] [--all]`, `recipe REF [--all]` | list/show recipes (servings, cal/serving, recipe id, `current`, `created`). Current versions only by default, like the app; `--all` includes retired versions. REF = name (best current match) or recipe id prefix (reaches any version). |
| `recipe-create NAME --servings N [--instructions "..."] [--icon ICON \| --no-icon] INGREDIENT...` | one gateway bundle: Recipe + RecipeIngredients + the recipe's own ActiveFood. Icon auto-picked from database evidence unless told otherwise; result carries `icon` + `icon_pick`. |
| `recipe-delete REF [--all]`, `recipe-icon REF [ICON]`, `icons [QUERY]` | delete (tombstones recipe + ingredients + its ActiveFood); set icon (writes BOTH the Recipe imageName and the ActiveFood category — the two-field rule); browse the icon vocabulary. |
| `completion [zsh\|bash\|fish]` | shell completion; completers read only the local recents index. |
| `login --password` | the working login: `POST api.loseit.com/account/login`, env credentials, session cached at `~/.config/loseit/mobile-session.json` (0600). 14-day JWT, no refresh token. |

## Architecture

```
cli/main.py ── client/api.py ──┬─ mobile.py    (gateway client, snapshot store, sync, proto builders)
   formatting.py   parse.py ───┤   recent.py   (local recents index, ranking)
                               ├─ fitnow.py    (live food-database search + barcode)
                               └─ icons.py     (icon vocabulary + evidence-based picking)
```

- **`mobile.py`**: `MobileClient` (login, gateway POSTs, bundle/pull/download),
  `SnapshotStore` (the SQLite read model + sync token in
  `snapshot-meta.json`), `Diary` (read queries over the snapshot),
  `EntryFactory` (protobuf builders for entries, foods, recipes, weights),
  and `apply_transactions` (sync upserts). The proto schema is
  `UserDatabase.proto`, recovered from the app.
- **Read model:** bootstrap = full database download
  (`POST user/database?newschema` → SQLite) + head sync token; steady state =
  sync pulls (`pull_changes`) applying `transactionsToSync`. `deleteByIds`
  payloads in pulls are counted and **never applied** (see Safety). The app's
  DB ships without secondary indexes, so the store adds local-only indexes to
  its cache file (`FoodLogEntries(FoodUniqueId, Deleted, Date)`, `(Date,
  Deleted)`, `ActiveFoodServings(FoodUniqueId, Deleted)`); without them an
  all-foods search took ~30 s of SQLite time. In the real schema `UniqueId`
  is the primary key of every UUID table (verified 2026-12-16, zero
  duplicates); sync upserts nevertheless delete-then-insert by `UniqueId`
  so they don't depend on it.
- **Writes:** one transaction per bundle, app discipline: `version = 2`,
  `context.locallyMigratedRecord`, `context.created`, `food.productName`,
  populated nutrient values; never `foodCurationLevel`. Multi-item logs send
  one bundle per item (each independently verified).
- **Verification:** `_send` requires the gateway ack, then verifies against
  the post-send sync pull — the server's own transactions echo the write
  back (verified live) — with one forced full download as fallback. It never
  reads back a locally applied copy.
- **Conflicts:** bundles carry the snapshot's sync token (not the head
  token), so the gateway's HTTP 409 fires when the account changed since
  the snapshot. On 409 the store refreshes and the write is refused with a
  re-run message (`SyncConflictError`).
- **Resolution (`api.resolve_item` / `plan_items`):** recents first, then
  snapshot search ranked by word match (the food the query is *about* —
  category/first-word match — ranks first; transformed forms like
  chips/cake rank below plain forms), then live fitnow results. Live
  searches are cached per process; non-id item queries are prefetched in
  parallel. Logging a fitnow-only food registers it (ActiveFood + servings)
  in the same bundle.
- **Pending:** the snapshot has no pending flag; an overlay from
  `GET /me/profile` supplies it for recent days, else "future date ⇒
  pending". Summaries exclude pending foods from totals.

## Key protocol facts (verified live, Dec 2026)

- **Auth:** `POST https://api.loseit.com/account/login`
  (`grant_type=password`) → `liauth` + `fn_auth` ES384 JWT cookies, 14-day
  fixed expiry, no refresh token. Login is Cloudflare rate-limited on
  repeats — cache the session; don't re-login per command.
- **Gateway:** `POST https://gateway.loseit.com/user/loseItTransactionBundle`
  (protobuf `DataTransferRequest/Response`); sync tokens are millisecond
  timestamps. No certificate pinning.
- **Day numbers:** days since **2000-12-31**. Meal types 0–3
  (breakfast/lunch/dinner/snacks); snack slots live in `EntityValues`
  (`FoodLogTypeExtra`: 1 morning, 2 afternoon, 3 late; main meals carry 3).
- **Exercise credit:** the app credits only the "Garmin Adjustment" entry
  (total burn − target burn); synced workout entries are inside that burn
  and must not be added on top (the CLI's original ~2× bug).
- **Recipes:** one Recipe object per version, all sharing the recipe's
  UniqueId with its ActiveFood; per-serving nutrients = totals / servings.
  Icons live in two fields (Recipe.imageName + ActiveFood category) and
  must be written together.
- **Sparse nutrients:** a food's nutrient map omits absent keys entirely;
  a missing nutrient is not a stored zero (that's why the app shows
  blanks). The CLI's summary view zero-fills — check the raw map before
  calling macros complete.

## Safety rules (learned the hard way, Dec 16, 2026)

- **Never send `deleteByIds`.** Modern rows all carry legacy int id `-1`;
  one `deleteByIds {id: -1, tableName: "FoodLogEntries"}` tombstoned the
  user's entire 15,448-entry diary. It was restored the same day via
  app-faithful re-upload, but the entries' food links were damaged (all
  point at one food) and only a Lose It! support rollback can restore
  them exactly. Deletes are full-object tombstones, always.
- **All live testing/probing happens on the dedicated test account**
  (credentials in `~/.config/loseit/test-account.env`), never the user's
  production account. Production food logging at the user's direction is
  normal operation.
- Local client state (session + snapshot) is account-bound; re-login when
  switching accounts. `SnapshotStore.ensure()` refuses a snapshot bound
  to a different account.

## Tests

`.venv/bin/pytest tests/ -q` → **347 passed**. `tests/conftest.py` isolates
every test from the real `~/.config/loseit`. `tests/mobile_fakes.py` builds
a fixture database (schema mirrors the real one, incl. `UniqueId` primary
keys) plus a `FakeGateway` that applies bundles to it server-side;
`test_api.py` / `test_recipes.py` / `test_food_edit.py` / `test_flow.py`
exercise log/edit/swap/delete/copy/recipes/food edits and the write
verification + conflict behaviour against it. The legacy GWT fixture tests
remain for the retired modules.

## Known gaps / non-goals

- **Exercise logging:** read-only (entries arrive via Garmin/device sync).
- **Goal/budget editing:** the mobile write path for goals isn't mapped.
- **Not implemented:** image-to-food, recipe import from URL/text via the
  app's REST helpers.
- **`x-Loseit-HoursFromGMT` is hardcoded to `-5`** in gateway headers —
  wrong during daylight saving; untested whether the server uses it for
  day assignment.
- `fill_database_food` (used when registering a live-search food) resets
  usage metadata (`totalUsages`, `visibleInMyFoods`) when reused for food
  edits — flagged in the Dec 16, 2026 code reviews, not yet fixed.

## Dependencies

httpx, click, protobuf. Python ≥3.10, uv + hatchling. (Playwright /
browser-cookie3 remain only for the retired GWT login paths.)
