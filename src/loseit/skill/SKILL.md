---
name: loseit
description: Log foods and check calories in the user's Lose It! (LoseIt.com) food diary with the `loseit` CLI. Use when the user mentions eating or drinking something, wants a meal logged, edited, moved or deleted, or asks about calories, their budget, deficit, macros or weight.
---

# LoseIt food logging

The `loseit` CLI reads and writes the user's Lose It! diary. When it's piped, output is JSON. Errors go to stderr as `{"error": {"type", "message"}}` with these exit codes: 2 invalid, 3 not logged in, 4 not found or ambiguous, 5 rejected by LoseIt, 6 network. Dates are `today|yesterday|tomorrow|±N|YYYY-MM-DD`.

**Setup check:** if a command exits 3, the session is missing or expired (logins last 14 days; there is no refresh token). Log in with `loseit login --password`, which reads LOSEIT_EMAIL/LOSEIT_PASSWORD from the environment (or prompts in a terminal) and talks to the same login API as the mobile app. The session is cached at `~/.config/loseit/mobile-session.json`. Never guess or look for their password.

## Logging

Log everything the user mentioned in **one** call. Put the meal, amount and any calorie number they gave into each item:

```bash
loseit log --date yesterday \
  "dinner: 6 oz chicken breast" \
  "dinner: 2 slices whole wheat bread" \
  "dinner: 1 slice cheddar cheese" \
  "dinner: 2 tbsp ranch dressing" \
  "snacks: 1 can cola ~140cal"
```

- **Calorie hint:** `~95cal` (also `(95 cal)`, `@95kcal`, or `95 calories` at the end). The user's recent foods and the top search hits are all candidates, and the one closest to the hint for that amount wins. Whenever the user says how many calories something has, pass it. It's the best protection against regular vs. light vs. zero-sugar mix-ups (a regular cola is ~140 cal, a diet one ~0) and bad database entries.
- **No amount:** a recent food is logged at the amount the user used last time.
- **Count units** (`can`, `bottle`, `each`, `slice`): these map onto the best match's own unit ("1 Serving"), with a note. They never pull in a different product. If nothing comes in that unit, the error lists the matches and their units; retry with a weight (`5 oz tuna`) or a calorie hint.
- **Meal:** if no meal is given, today's items are placed by time of day, and other days use the food's usual meal. Snacks have slots: `early-snacks`, `morning-snacks`, `afternoon-snacks`, `late-snacks` — space and singular forms (`afternoon snacks`, `afternoon snack`, etc.) also work as prefixes or `--meal`. Logging to plain `snacks` for today assigns a slot automatically by local time of day (for past/future dates, specify a slot or it stays slotless); as a filter (`delete`/`copy --meal snacks`), it matches every slot. After midnight, "dinner" usually means yesterday, so pass `--date yesterday`.
- **Planning ahead:** entries on a future date are *pending*, like the app's pre-logged foods: listed, but not counted in totals until the user confirms them in the app. `--counted` overrides; `--pending` makes a today/past entry pending.
- **Preview:** `--dry-run` shows what would be logged without writing anything.

## Reading the result

Each item in `logged` has `name`, `amount`, `unit`, `calories`, `meal`, `snack_slot` (`early`/`morning`/`afternoon`/`late` for snacks, else null), `pending` and `entry_id`. In `summary`, pending foods are listed but left out of the totals. It may also have:

- `notes`: a unit was swapped, the hint didn't match, or the entry is unusually large. Mention these to the user.
- `alternatives`: other candidates, with `calories` and `food_id`.

`day` holds the updated totals: `calorie_budget` (what the app shows), `calories_consumed`, `calories_remaining` (negative means over), `calorie_burn_target` and `calorie_deficit` (burn − budget).

Reply briefly: what was logged, with calories, then the day's total versus the budget. If you had to choose between variants (light/regular, brand), say which one you picked.

## Fixing entries

ENTRY is the food's name (`"ranch dressing"`) or an entry id prefix. Add `--date` for days other than today.

```bash
loseit edit "ranch dressing" --amount 1 --date yesterday             # same unit as logged
loseit edit bread --food "sourdough bread" --date yesterday          # swap food, keep meal + amount
loseit edit bread --food 1a2b3c4d --date yesterday                   # swap to an alternative's id
loseit edit coffee --meal breakfast        # or --move-to today
loseit delete cookies --date yesterday     # or --all [--meal dinner]
loseit copy --from yesterday --meal breakfast   # repeat a meal today
```

## Looking things up

- `loseit status [--date D]` shows the day's totals; `loseit summary [--date D]` adds the entries with their ids.
- `loseit search "greek yogurt"` returns results with a default `serving` and `calories`. Search is local-first: the downloaded snapshot answers when it has a strong match; `--live` forces a merge with the live database search.
- `loseit recent chicken` lists the user's own foods, with the last amount and calories.
- `loseit food <id>` shows every serving size and the full nutrients.
- `loseit food-backup <id>` dumps a food's full stored object to `~/.config/loseit/food-backups/` (faithful JSON; the safety net for food edits).
- `loseit food-edit <id> --set NAME=VALUE ... [--add-serving "AMOUNT UNIT" ...]` edits a food's stored nutrients (per base serving) or serving sizes, backing the food up first and verifying what the server stored. Nutrient names: `calories`, `fat_g`, `saturated_fat_g`, `cholesterol_mg`, `sodium_mg`, `carbs_g`, `fiber_g`, `sugar_g`, `protein_g`. A food whose nutrient map lacks a key shows that nutrient blank in the app — setting it (even to 0) is the fix for sparse entries. Food edits write through the same mobile sync API the app uses and are verified against the server afterwards.
- `loseit food-restore <backup file>` writes a backup back (the current state is backed up first).
- `loseit weight [--days N]` lists weigh-ins.
- Ids from `recent` or `search` output work as 8-character prefixes everywhere.

## Recipes

- `loseit recipes [QUERY]` lists the user's recipes with servings, calories per serving, `current` and `created`; each has a `recipe_id` (which is also its food id). LoseIt keeps every version of a recipe on the server (each edit saves a new object), but like the app, the list defaults to current versions only. `--all` includes superseded/retired versions.
- `loseit recipe REF` shows one recipe (ingredients with amounts, instructions, per-serving nutrients). REF is a recipe name (best match among current versions; ambiguous names error and list candidates) or a recipe id prefix — an id reaches any version, including retired ones (shown with `current: false`). A name that matches only retired versions errors and suggests `--all`, which resolves across all versions with current preferred.
- `loseit recipe-create "NAME" --servings N [--instructions "..."] "INGREDIENT" ...` creates a recipe. Ingredients use the same text format and resolution as `log` items. New recipes are counted in Servings. An icon is auto-picked from the name (database foods with similar names vote for their category) and set when the evidence is solid; `--icon ICON` forces one, `--no-icon` skips. The result's `icon` entry is the effective icon; `icon_pick` reports how it was chosen (`explicit`/`auto` + confidence).
- Recipe icons: a recipe's icon is its category, stored in two places that must agree (the result's `icon` field shows the effective one; empty means the default). `loseit icons [QUERY]` lists the icon vocabulary with fuzzy filtering (offline). `loseit recipe-icon REF [ICON]` sets it — without ICON it auto-picks from the recipe's name and shows the pick first; an ICON outside the vocabulary errors with close matches.
- `loseit recipe-delete REF` deletes a recipe (no confirmation, like `delete`). Same resolution as `recipe`: current versions first, `--all` for retired-only names — a delete never silently picks a superseded version over a current one.
- Logging a recipe: `loseit log <recipe food id> --servings 1` (or `--amount 40 --unit g` for gram-counted recipes). Recipe foods have no database entry of their own; the CLI sizes them from the recipe. Name resolution may prefer a same-named regular food from recents/search, so the id form is the reliable one.

## Caveats

- LoseIt's food database includes user-entered errors (for example "2 slices = 90 cal" filed as 1 slice). If a number looks off, check `alternatives` or ask the user.
- Exercise logging isn't supported (exercise entries are read-only; they arrive via device sync). Weight logging (`loseit weight --set/--delete`), custom foods (`loseit food-create`), barcode lookup (`loseit barcode`) and free-text parsing (`loseit nl "2 eggs and a cup of milk"`) are supported.
- If a write fails saying the account changed in the app or on another device, that's a sync conflict: the CLI refreshed its snapshot rather than overwrite the newer state. Just re-run the command.
